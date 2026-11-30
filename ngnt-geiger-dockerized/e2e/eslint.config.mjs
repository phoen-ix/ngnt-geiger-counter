import { defineConfig } from 'eslint/config';
import eslintConfigPrettier from 'eslint-config-prettier';
import tseslint from 'typescript-eslint';

// Type-aware linting with typescript-eslint's strict and stylistic presets. The rule that matters most here is
// no-floating-promises: a Playwright call without its `await` runs on unawaited while the test goes on, and passes or
// fails by timing. Findings that existed when the presets were switched on are recorded in eslint-suppressions.json:
// they don't fail `npm run lint`, but any new one does. Rewritten code sheds its entries; drop them with
// `npx eslint . --prune-suppressions`. Never add entries by hand.
export default defineConfig(
  { ignores: ['test-results/', 'playwright-report/', '.auth/'] },
  {
    files: ['**/*.ts'],
    extends: [tseslint.configs.strictTypeChecked, tseslint.configs.stylisticTypeChecked],
    languageOptions: { parserOptions: { projectService: true, tsconfigRootDir: import.meta.dirname } },
  },
  eslintConfigPrettier,
);
