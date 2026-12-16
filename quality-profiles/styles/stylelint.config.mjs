// GECQ-001 styles profile. Passed with --config and --ignore-disables: a repository's own Stylelint
// configuration and stylelint-disable comments have no effect.
export default {
  extends: ["stylelint-config-standard"],
  overrides: [{ files: ["**/*.scss"], extends: ["stylelint-config-standard-scss"] }],
  rules: {
    // Tailwind's at-rules are part of the stack in use.
    "at-rule-no-unknown": [
      true,
      { ignoreAtRules: ["tailwind", "apply", "config", "theme", "source", "utility", "variant", "custom-variant", "plugin", "reference"] },
    ],
    // Class and keyframe naming differs legitimately between BEM, CSS modules and utility classes.
    "selector-class-pattern": null,
    "keyframes-name-pattern": null,
    "custom-property-pattern": null,
  },
};
