import { request } from '@playwright/test';

import {
  ADMIN_STATE,
  BASE,
  createDevice,
  createUser,
  expect,
  flash,
  mqttCredentials,
  mqttPublish,
  postForm,
  q,
  randomMac,
  signIn,
  sql,
  test,
} from './support';

/* The devices page: register, rename and delete counters, their alert threshold, the no-pepper state,
 * and that nobody can touch another user's devices. Provisioning reaching
 * Mosquitto is mqtt.spec.ts. */

test('register a device: credentials derived like the firmware, listed as not yet seen', async ({ open }) => {
  const user = createUser();
  const page = await open(await signIn(user.username));
  const mac = randomMac();
  const { id } = mqttCredentials(mac, user.pepper!);
  await page.goto('/devices');
  await page.getByLabel('MAC Address').fill(mac.toLowerCase());
  await page.getByLabel('Display Name (optional)').fill('Rooftop');
  await page.getByRole('button', { name: 'Register Device' }).click();
  await expect(flash(page)).toHaveText(`Device ${id} registered and provisioned.`);

  const row = page.getByRole('row').filter({ hasText: id });
  await expect(row.getByRole('cell')).toHaveText([id, '', 'Save', mac, 'offline', '—', 'Yes', 'Delete']);
  await expect(row.getByRole('textbox')).toHaveValue('Rooftop');
  expect(sql(`SELECT mac_address FROM devices WHERE device_id = ${q(id)};`)).toBe(mac);
  // The derived password goes to Mosquitto only, as a hash (mqtt.spec.ts logs in with it), never into the DB.
  expect(
    sql(
      `SELECT COUNT(*) FROM information_schema.columns WHERE table_schema = DATABASE() AND table_name = 'devices' AND column_name = 'mqtt_password';`,
    ),
  ).toBe('0');
});

test('a malformed MAC is refused, in the browser and by the server', async ({ open }) => {
  const user = createUser();
  const page = await open(await signIn(user.username));
  await page.goto('/devices');
  const mac = page.getByLabel('MAC Address');
  await mac.fill('5C:CF:7F:3A:91');
  await page.getByRole('button', { name: 'Register Device' }).click();
  expect(await mac.evaluate((el: HTMLInputElement) => el.validity.patternMismatch)).toBe(true);

  await mac.evaluate((el) => {
    el.removeAttribute('pattern');
  });
  await page.getByRole('button', { name: 'Register Device' }).click();
  await expect(flash(page)).toHaveText('Invalid MAC address format. Use AA:BB:CC:DD:EE:FF.');
  await expect(mac).toHaveValue('5C:CF:7F:3A:91');
  expect(sql(`SELECT COUNT(*) FROM devices WHERE user_id = ${user.id};`)).toBe('0');
});

test('a MAC whose device ID is taken, by anyone, is refused; the form keeps what was typed', async ({ open }) => {
  const other = createUser();
  const taken = createDevice(other);
  const user = createUser();
  const page = await open(await signIn(user.username));
  await page.goto('/devices');
  await page.getByLabel('MAC Address').fill(taken.mac);
  await page.getByLabel('Display Name (optional)').fill('Garden');
  await page.getByRole('button', { name: 'Register Device' }).click();
  await expect(flash(page)).toHaveText(`Device ${taken.id} already registered.`);
  await expect(page.getByText('No devices registered yet.')).toBeVisible();
  // What was typed stays, to correct it.
  await expect(page.getByLabel('MAC Address')).toHaveValue(taken.mac);
  await expect(page.getByLabel('Display Name (optional)')).toHaveValue('Garden');
});

test('without a pepper there is no form, only a link to the account page', async ({ open }) => {
  const user = createUser({ pepper: null });
  const state = await signIn(user.username);
  const page = await open(state);
  await page.goto('/devices');
  await expect(page.getByLabel('MAC Address')).toHaveCount(0);
  await expect(page.getByText('No devices registered yet.')).toBeVisible();
  await page.getByRole('link', { name: 'account settings' }).click();
  await expect(page.getByRole('heading', { name: 'Profile' })).toBeVisible();

  // The form's POST without a pepper is refused by the server too.
  const api = await request.newContext({ baseURL: BASE, storageState: state });
  const res = await postForm(
    api,
    '/devices',
    { action: 'add_device', mac_address: randomMac(), display_name: '' },
    '/account',
  );
  expect(await res.text()).toContain('Set a pepper in your account settings first.');
  await api.dispose();
  expect(sql(`SELECT COUNT(*) FROM devices WHERE user_id = ${user.id};`)).toBe('0');
});

test('rename a device, and clear its name back to the device ID', async ({ open }) => {
  const user = createUser();
  const dev = createDevice(user, { name: 'Kitchen' });
  const page = await open(await signIn(user.username));
  await page.goto('/devices');
  const name = page.getByRole('row').filter({ hasText: dev.id }).getByRole('textbox');
  await name.fill('Attic');
  await page.getByRole('row').filter({ hasText: dev.id }).getByRole('button', { name: 'Save' }).click();
  await expect(flash(page)).toHaveText('Device updated.');
  await expect(name).toHaveValue('Attic');

  await name.fill('');
  await page.getByRole('row').filter({ hasText: dev.id }).getByRole('button', { name: 'Save' }).click();
  await expect(flash(page)).toHaveText('Device updated.');
  await expect(name).toHaveValue('');
  await expect(name).toHaveAttribute('placeholder', dev.id);
  expect(sql(`SELECT display_name IS NULL FROM devices WHERE device_id = ${q(dev.id)};`)).toBe('1');
});

test("a counter's alert threshold: set, cleared back to the default, refused unless a number of at least 0", async ({
  open,
}) => {
  const user = createUser();
  const dev = createDevice(user);
  const dbId = sql(`SELECT id FROM devices WHERE device_id = ${q(dev.id)};`);
  const stored = () => sql(`SELECT IFNULL(alert_threshold, 'default') FROM devices WHERE device_id = ${q(dev.id)};`);
  const state = await signIn(user.username);
  const page = await open(state);
  await page.goto('/devices');
  const row = page.getByRole('row').filter({ hasText: dev.id });
  const alert = row.getByLabel('Alert threshold');
  // Empty: the admin's default applies, and the field says which.
  await expect(alert).toHaveValue('');
  await expect(alert).toHaveAttribute('placeholder', '0.5');

  await alert.fill('0.25');
  await alert.press('Enter');
  await expect(flash(page)).toHaveText('Device updated.');
  await expect(alert).toHaveValue('0.25');
  expect(stored()).toBe('0.25');

  await alert.fill('');
  await row.getByRole('button', { name: 'Save' }).click();
  await expect(flash(page)).toHaveText('Device updated.');
  await expect(alert).toHaveValue('');
  expect(stored()).toBe('default');

  // The browser stops a negative number; past it, as a script would post it, the server refuses.
  await alert.fill('-1');
  await row.getByRole('button', { name: 'Save' }).click();
  expect(await alert.evaluate((el: HTMLInputElement) => el.validity.rangeUnderflow)).toBe(true);
  const api = await request.newContext({ baseURL: BASE, storageState: state });
  for (const typed of ['-1', 'abc', 'inf']) {
    const res = await postForm(api, '/devices', {
      action: 'update_device',
      device_db_id: dbId,
      display_name: '',
      alert_threshold: typed,
    });
    expect(await res.text(), typed).toContain('Alert threshold must be a number of at least 0.');
  }
  await api.dispose();
  expect(stored()).toBe('default');
});

test('delete a device after confirming; cancelling keeps it', async ({ open }) => {
  const user = createUser();
  const page = await open(await signIn(user.username));
  await page.goto('/devices');
  const mac = randomMac();
  const { id } = mqttCredentials(mac, user.pepper!);
  await page.getByLabel('MAC Address').fill(mac);
  await page.getByRole('button', { name: 'Register Device' }).click();
  const row = page.getByRole('row').filter({ hasText: id });

  page.once('dialog', (d) => d.dismiss());
  await row.getByRole('button', { name: 'Delete' }).click();
  await expect(row).toBeVisible();

  let message = '';
  page.once('dialog', (d) => {
    message = d.message();
    return d.accept();
  });
  await row.getByRole('button', { name: 'Delete' }).click();
  await expect(flash(page)).toHaveText('Device deleted and unprovisioned.');
  expect(message).toBe('Delete this device? This will also remove it from Mosquitto.');
  await expect(row).toHaveCount(0);
  expect(sql(`SELECT COUNT(*) FROM devices WHERE device_id = ${q(id)};`)).toBe('0');
});

test("another user and an admin can neither see, rename nor delete someone's counter; it keeps logging in", async ({
  open,
}) => {
  const owner = createUser();
  const page = await open(await signIn(owner.username));
  const register = async (mac: string) => {
    await page.goto('/devices');
    await page.getByLabel('MAC Address').fill(mac);
    await page.getByRole('button', { name: 'Register Device' }).click();
    await expect(flash(page)).toHaveText(
      `Device ${mqttCredentials(mac, owner.pepper!).id} registered and provisioned.`,
    );
  };
  const mac = randomMac();
  const counter = mqttCredentials(mac, owner.pepper!);
  await register(mac);
  await page.getByRole('row').filter({ hasText: counter.id }).getByRole('textbox').fill('Not yours');
  await page.getByRole('row').filter({ hasText: counter.id }).getByRole('button', { name: 'Save' }).click();
  await expect(flash(page)).toHaveText('Device updated.');
  await expect
    .poll(() => mqttPublish(counter.id, counter.password, { id: counter.id, status: 'connected' }).ok)
    .toBe(true);
  const dbId = sql(`SELECT id FROM devices WHERE device_id = ${q(counter.id)};`);

  for (const [who, state] of [
    ['another user', await signIn(createUser().username)],
    ['an admin', ADMIN_STATE],
  ] as const) {
    const other = await open(state);
    await other.goto('/devices');
    await expect(other.getByRole('heading', { name: 'Your Devices' })).toBeVisible();
    await expect(other.getByRole('row').filter({ hasText: counter.id })).toHaveCount(0);
    // No button leads there; a forged form does (its token from the account page: an
    // admin without a pepper and counters has no form on /devices).
    const api = await request.newContext({ baseURL: BASE, storageState: state });
    for (const form of [
      { action: 'update_device', device_db_id: dbId, display_name: 'Hijacked', alert_threshold: '9' },
      { action: 'delete_device', device_db_id: dbId },
    ] as Record<string, string>[]) {
      const res = await postForm(api, '/devices', form, '/account');
      expect(res.status(), `${who}: ${form.action}`).toBe(200);
      expect(await res.text(), `${who}: ${form.action}`).toContain('Device not found.');
    }
    await api.dispose();
  }
  expect(sql(`SELECT display_name, alert_threshold IS NULL FROM devices WHERE device_id = ${q(counter.id)};`)).toBe(
    'Not yours\t1',
  );
  // Mosquitto reloads its logins every 5 s: once a counter registered after
  // those posts logs in, a removed login would be gone too.
  const later = randomMac();
  const laterDev = mqttCredentials(later, owner.pepper!);
  await register(later);
  await expect
    .poll(() => mqttPublish(laterDev.id, laterDev.password, { id: laterDev.id, status: 'connected' }).ok)
    .toBe(true);
  expect(mqttPublish(counter.id, counter.password, { id: counter.id, status: 'connected' }).ok).toBe(true);
});

test('a counter deleted in another tab cannot be renamed there', async ({ open }) => {
  const user = createUser();
  const dev = createDevice(user, { name: 'Stale' });
  const state = await signIn(user.username);
  const stale = await open(state);
  await stale.goto('/devices');
  const page = await open(state);
  await page.goto('/devices');
  page.once('dialog', (d) => d.accept());
  await page.getByRole('row').filter({ hasText: dev.id }).getByRole('button', { name: 'Delete' }).click();
  await expect(flash(page)).toHaveText('Device deleted and unprovisioned.');

  await stale.getByRole('row').filter({ hasText: dev.id }).getByRole('textbox').fill('Renamed');
  await stale.getByRole('row').filter({ hasText: dev.id }).getByRole('button', { name: 'Save' }).click();
  await expect(flash(stale)).toHaveText('Device not found.');
  await expect(stale.getByRole('row').filter({ hasText: dev.id })).toHaveCount(0);
});

test('a display name over 100 characters is refused, not a server error', async ({ open }) => {
  const user = createUser();
  const dev = createDevice(user, { name: 'Short' });
  const dbId = sql(`SELECT id FROM devices WHERE device_id = ${q(dev.id)};`);
  const state = await signIn(user.username);
  const page = await open(state);
  await page.goto('/devices');
  await expect(page.getByLabel('Display Name (optional)')).toHaveAttribute('maxlength', '100');
  await expect(page.getByRole('row').filter({ hasText: dev.id }).getByRole('textbox')).toHaveAttribute(
    'maxlength',
    '100',
  );

  // Past the browser's limit, as a script would post it.
  const api = await request.newContext({ baseURL: BASE, storageState: state });
  for (const form of [
    { action: 'add_device', mac_address: randomMac(), display_name: 'x'.repeat(101) },
    { action: 'update_device', device_db_id: dbId, display_name: 'x'.repeat(101) },
  ] as Record<string, string>[]) {
    const res = await postForm(api, '/devices', form);
    expect(res.status(), form.action).toBe(200);
    expect(await res.text()).toContain('Display name can be at most 100 characters.');
  }
  await api.dispose();
  expect(sql(`SELECT GROUP_CONCAT(display_name) FROM devices WHERE user_id = ${user.id};`)).toBe('Short');
});
