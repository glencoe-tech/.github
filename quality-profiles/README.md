# quality-profiles

The technology quality profiles of the Engineering Code Quality Standard (GECQ-001): for each
technology Glencoe uses, one directory that pins established tools, configures them, records what
that configuration actually enforces, and proves it against fixtures.

**Status:** built and qualified in the pinned toolchain image. Nothing calls these profiles yet: no
workflow in this or any other repository runs them, and no repository is enrolled. Version 0.1.0 is
uncalibrated: it has not been tuned against real repositories and must not be wired to a gate as is.

## Coverage

| Technology in the estate | Profile | Tools (pinned) | Material rules |
|---|---|---|---|
| TypeScript, JavaScript | `typescript` | ESLint 9.39.5 with typescript-eslint 8.75.0 (strict, type-aware for TypeScript), Prettier 3.10.2, TypeScript 5.9.3 | 18 |
| React (`*.tsx`, `*.jsx`) | `typescript` | react-hooks and jsx-a11y rules | included above |
| Next.js | `typescript`, overlay `next` | `@next/eslint-plugin-next` 16.5.1, on only where the tree holds a `next.config.*` | included above |
| Astro (`*.astro`) | `typescript` | eslint-plugin-astro 1.7.0 | included above |
| Vite | `typescript` | No Vite-specific lint exists; Vite projects are covered as TypeScript and React | |
| Python | `python` | Ruff 0.15.20 (lint and format), mypy 2.2.0 strict | 11 |
| Go | `go` | golangci-lint 2.12.2, gofmt (Go 1.26.5) | 6 |
| OpenTofu and Terraform | `opentofu` | OpenTofu 1.11.5 `fmt`, tflint 0.63.1 | 5 |
| PostgreSQL migrations | `sql-postgres` | squawk 2.43.0 | 5 |
| Shell | `shell` | ShellCheck 0.11.0, shfmt 3.13.1 | 4 |
| GitHub Actions | `github-actions` | actionlint 1.7.12 (with ShellCheck for `run:` steps), zizmor 1.33.1 | 6 |
| Dockerfiles | `docker` | hadolint 2.16.1 | 6 |
| CSS and SCSS | `styles` | Stylelint 18.2.0 (standard and standard-scss), Prettier | 6 |
| JSON and YAML | `config-files` | Prettier 3.10.2: must parse, and one format | 3 |
| Markdown and MDX | none here | GEDS-001 `docs-standard/` already checks documentation; no second control | |
| Secrets | none here | `repo-minimum-gates.yml` (gitleaks) and the required policy workflow | |
| Test code (unit, integration, end-to-end) | the profile of its language | Linted, formatted and type-checked like other code; a focused test and an unconditional skip are findings. Contract tests are GACS-1's (`api-contract/`) | |

Seventy material rules in all. No profile exists for a technology the estate does not use.

## What a profile holds

```text
<profile>/
  profile.json           name, version, pinned tools, the checks, material rules, exclusions, thresholds
  <tool configuration>   passed to the tool explicitly; the target's own configuration is not read
  effective.lock.json    what the profile enforces (generated, never edited)
  fixtures/pass/<case>   correct code: must produce no finding
  fixtures/fail/<case>   one per material rule: must fail with that rule's identity
package.json, package-lock.json   the Node toolchain, shared by the profiles that need it
toolchain/               the pinned image every tool is qualified in
```

## Rules a profile follows

- **Central configuration only.** Each tool is run with the profile's configuration and an explicit
  file list or ignore file. A repository's own configuration, its `.gitignore` and its ignore files
  do not decide what is checked. TypeScript strictness is forced flag by flag on the command line,
  including against `"noCheck": true`.
- **A switch-off directive is a finding.** `# noqa`, `# type: ignore`, `# mypy:` comments,
  `# fmt: off`, `eslint-disable`, `@ts-ignore`, `prettier-ignore`, `//nolint`, `# shellcheck disable`,
  `tflint-ignore`, `squawk-ignore`, `stylelint-disable`, `hadolint ignore`, `zizmor: ignore`,
  `continue-on-error: true` and `|| true` are reported whether or not the tool honoured them.
- **Fail closed.** A missing tool, a tool at another version (matched as a whole token, and the
  version command must succeed), an unexpected exit status, an empty or misshapen report, an output
  line the check does not recognize, a finding outside the checked directory, or no file to check is
  an error (exit 2), never "no findings".
- **Tools declare what they depend on.** actionlint's ShellCheck integration is pinned and passed
  explicitly; its pyflakes integration is switched off explicitly. golangci-lint gets a fresh cache
  for every run, because its cache can return findings from another directory.
- **The lock records what is enforced.** Rule identity, severity and options where the tool can
  report them; every check's invocation; how each tool is started; which files the profile covers;
  the exclusions; and the content hash of every file of the profile. `classify` compares two locks
  and names each difference. A removed rule is a weakening even if another appears beside it. A
  weakening, or any change to options, invocations, tool commands, coverage or a configuration
  file, is refused unless the profile's major version rises.
- **Material rules are proven.** Each has a fixture that must fail with that rule. Switch the rule
  off and no lock can be produced; drop the rule and its fixture together and `classify` reports both.
- **Maintainability ceilings, not targets.** Complexity 20, parameters 8, nesting 5. The level at
  which review should ask questions is recorded under `thresholds` and is not a failure.

## Findings and the ratchet

`collect` runs every profile the tree needs (derived from the files, not chosen by the repository)
and gives each finding a fingerprint: its rule, its file, the flagged text and the chain of blocks
that enclose it (class, function). Line numbers and neighbouring statements are not part of it.

`ratchet` compares fingerprints with a remediation inventory. A finding in neither the inventory nor
a live exception is new and fails, whatever the totals are. `shrink` removes resolved entries from
the inventory and never adds one.

Limits: renaming a file or the enclosing function makes its findings new; replacing a statement
with an identical one in the same block cannot be seen; a finding whose file cannot be read is an
error. The false-new rate on real repositories has not been measured.

This is a prototype. It is not wired to any merge control: today it reports, it prevents nothing.

## Qualification

Two kinds of run, and only one of them qualifies a release.

| Run | Command | Tools | Result |
|---|---|---|---|
| Development | `python3 -I -m unittest discover -s quality-profiles/tests` | none needed | 46 tests run, 8 are skipped and say so. **Not a qualification** |
| **Release qualification** | `quality-profiles/toolchain/qualify.sh > qualification.json` | every tool, in the pinned image | `QUALIFIED` only if every tool is present at its pin, every profile passes its self-test and all 54 tests run with none skipped |

`toolchain/Dockerfile` builds the image: each binary by exact URL and SHA-256 for linux/arm64 and
linux/amd64 (`toolchain/assets.txt`), the Python tools by version and wheel hash
(`toolchain/requirements.txt`), the Node toolchain from the committed lockfile. The qualification
container has no network and the checkout is mounted read-only.

```sh
docker build -f quality-profiles/toolchain/Dockerfile -t gecq-qp-toolchain quality-profiles
quality-profiles/toolchain/qualify.sh > qualification.json     # exit 0 only when QUALIFIED
quality-profiles/toolchain/qualify.sh selftest                 # any other qp.py command
```

No workflow runs this. Where the image runs in CI is the infrastructure owner's decision, and the
required policy workflow that will call these profiles is GECI-001's.

## Use

```sh
python3 -I quality-profiles/qp.py census    path/to/repo              # which profiles the tree needs
python3 -I quality-profiles/qp.py run       python path/to/repo       # findings as JSON; exit 1 if any, 2 on error
python3 -I quality-profiles/qp.py lock      python --check            # is the committed lock current?
python3 -I quality-profiles/qp.py classify  old.lock.json new.lock.json
python3 -I quality-profiles/qp.py inventory path/to/repo -o inventory.json
python3 -I quality-profiles/qp.py ratchet   path/to/repo --inventory inventory.json
```

## Known limits

- `tsc` checks the files the repository's `tsconfig.json` includes. A file left out of every project
  is linted but not type-checked, and nothing reports that yet.
- Type-aware ESLint reads the repository's `tsconfig.json`; in a non-strict project several
  type-aware rules report that strict null checks are off.
- Astro files are linted but not formatted (no Prettier plugin is installed for them).
- Container base images pinned by digest: hadolint has no rule for it.
- Only the linux/arm64 image has been built and run. The linux/amd64 checksums are pinned but that
  build is untested.

## Changing a profile

1. Change the configuration or `profile.json`.
2. In the image, `qp.py lock <profile> --write`; read the lock's diff.
3. `qp.py classify` the old lock against the new. A refusal means a major version and the CTO's
   approval.
4. Add or update fixtures so every material rule still has one that fails with it.
5. `toolchain/qualify.sh` reports `QUALIFIED`.
