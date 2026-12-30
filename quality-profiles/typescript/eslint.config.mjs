// GECQ-001 typescript profile (TypeScript, JavaScript, React, Next.js, Astro). The gate passes this
// file with --config and --no-inline-config, so a repository's own ESLint configuration and its
// eslint-disable comments have no effect.
import { readFileSync } from "node:fs";

import js from "@eslint/js";
import nextPlugin from "@next/eslint-plugin-next";
import astro from "eslint-plugin-astro";
import jsxA11y from "eslint-plugin-jsx-a11y";
import reactHooks from "eslint-plugin-react-hooks";
import simpleImportSort from "eslint-plugin-simple-import-sort";
import globals from "globals";
import tseslint from "typescript-eslint";

const TS = ["**/*.ts", "**/*.tsx", "**/*.mts", "**/*.cts"];
const JS = ["**/*.js", "**/*.jsx", "**/*.mjs", "**/*.cjs"];
const TESTS = ["**/*.test.*", "**/*.spec.*", "**/test/**", "**/tests/**", "**/e2e/**"];

const config = [
  { ignores: ["**/node_modules/**", "**/.next/**", "**/.open-next/**", "**/.wrangler/**", "**/.astro/**"] },
  js.configs.recommended,
  ...tseslint.configs.strictTypeChecked,
  ...tseslint.configs.stylisticTypeChecked,
  {
    files: [...TS, ...JS],
    languageOptions: { globals: { ...globals.browser, ...globals.node } },
    linterOptions: { reportUnusedDisableDirectives: "error" },
    plugins: { "simple-import-sort": simpleImportSort },
    rules: {
      // Imports: grouped and ordered mechanically, never by hand.
      "simple-import-sort/imports": "error",
      "simple-import-sort/exports": "error",
      // Correctness.
      eqeqeq: ["error", "always"],
      "no-console": ["error", { allow: ["warn", "error"] }],
      // Ceilings, set well above the level at which review should already be asking questions.
      complexity: ["error", 20],
      "max-depth": ["error", 5],
      "max-params": ["error", 8],
      "max-statements": ["error", 60],
    },
  },
  {
    files: TS,
    // Every TypeScript file is linted with the tsconfig typescript-eslint finds for it. A file no tsconfig
    // includes (often a tool's `*.config.ts`) is linted again without type information (GECQ_UNTYPED_FILE,
    // at the end). A default project is not used: typescript-eslint refuses any file it covers that a
    // tsconfig also includes, which turned a correctly included config into a fatal.
    languageOptions: {
      parserOptions: {
        projectService: true,
        // The project is the repository being checked (the working directory), not this profile.
        tsconfigRootDir: process.cwd(),
      },
    },
    rules: {
      "@typescript-eslint/consistent-type-imports": "error",
      "@typescript-eslint/naming-convention": [
        "error",
        { selector: "typeLike", format: ["PascalCase"] },
        { selector: "variable", format: ["camelCase", "UPPER_CASE", "PascalCase"], leadingUnderscore: "allow" },
        { selector: "function", format: ["camelCase", "PascalCase"] },
      ],
      "@typescript-eslint/switch-exhaustiveness-check": "error",
      "@typescript-eslint/no-unused-vars": ["error", { argsIgnorePattern: "^_", varsIgnorePattern: "^_" }],
    },
  },
  // JavaScript has no type information: the type-aware rules are switched off for it, the rest stay.
  { files: JS, ...tseslint.configs.disableTypeChecked },
  {
    files: JS,
    rules: { "no-unused-vars": ["error", { argsIgnorePattern: "^_", varsIgnorePattern: "^_" }] },
  },
  {
    files: ["**/*.tsx", "**/*.jsx"],
    plugins: { "react-hooks": reactHooks, "jsx-a11y": jsxA11y },
    languageOptions: { parserOptions: { ecmaFeatures: { jsx: true } } },
    rules: {
      "react-hooks/rules-of-hooks": "error",
      "react-hooks/exhaustive-deps": "error",
      ...jsxA11y.flatConfigs.recommended.rules,
    },
  },
  // Astro components.
  ...astro.configs.recommended,
  // The frontmatter and <script> blocks of an Astro component are TypeScript. eslint-plugin-astro picks a
  // parser for them by looking for @typescript-eslint/parser from the repository being linted, so a
  // repository without that package had `interface Props` refused as a parse error (eslint:fatal).
  // Name the profile's own parser instead: the result no longer depends on the repository's packages.
  { files: ["**/*.astro"], languageOptions: { parserOptions: { parser: tseslint.parser, extraFileExtensions: [".astro"] } } },
  { files: ["**/*.astro", "**/*.astro/*.ts", "**/*.astro/*.js"], ...tseslint.configs.disableTypeChecked },
  {
    files: TESTS,
    rules: {
      // Matchers are passed unbound by design.
      "@typescript-eslint/unbound-method": "off",
    },
  },
];

// Next.js rules apply only where the tree holds a next.config file. The profile runner sets this
// from the files it finds; a repository cannot switch it.
if (process.env.GECQ_NEXT === "1") {
  config.push({
    files: ["**/*.ts", "**/*.tsx", "**/*.js", "**/*.jsx"],
    plugins: { "@next/next": nextPlugin },
    rules: {
      ...nextPlugin.configs["core-web-vitals"].rules,
      "@next/next/no-img-element": "error",
    },
  });
}

// Files typescript-eslint could not type: on the first pass each gave only "was not found by the project
// service". The profile runner lints exactly those again with GECQ_UNTYPED_FILE naming a JSON list of
// them (a file, since a list in the environment has a size limit); a repository cannot set it. They get
// every rule that needs no type information, instead of failing to parse and not being linted at all.
const untypedFile = process.env.GECQ_UNTYPED_FILE;
const untyped = untypedFile ? JSON.parse(readFileSync(untypedFile, "utf8")) : [];
if (untyped.length > 0) {
  // Paths, not globs: a bracket in a route directory (`app/[id]/page.ts`) must match itself, and a
  // leading `#` would make the pattern a comment.
  config.push({
    files: untyped.map((path) => path.replace(/[[\]{}()*?!+@#\\]/g, "\\$&")),
    ...tseslint.configs.disableTypeChecked,
  });
}

export default config;
