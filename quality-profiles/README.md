# quality-profiles

The technology quality profiles of the Engineering Code Quality Standard (GECQ-001): for each
technology Glencoe uses, one directory that pins established tools, configures them, records what
that configuration actually enforces, and proves it against fixtures.

**Status:** built and tested here. Nothing calls these profiles yet: no workflow in this or any
other repository runs them, and no repository is enrolled.

| Profile | Applies to | Tools (pinned) | Material rules proven by a failing fixture |
|---|---|---|---|
| `typescript` | `*.ts`, `*.tsx` | ESLint 9.39.5 with typescript-eslint 8.75.0 (strict, type-aware), Prettier 3.10.2, TypeScript 5.9.3 | 12 |
| `python` | `*.py` | Ruff 0.15.20 (lint and format), mypy 2.2.0 strict | 8 |
| `go` | `*.go` | golangci-lint 2.12.2, gofmt | 6 |
| `opentofu` | `*.tf` | OpenTofu 1.11.5 `fmt`, tflint 0.63.1 | 4 |
| `sql-postgres` | `migrations/*.sql` | squawk 2.43.0 | 4 |
| `shell` | `*.sh`, `*.bash` | ShellCheck 0.11.0, shfmt 3.13.1 | 4 |
| `github-actions` | `.github/workflows/*` | actionlint 1.7.12, zizmor 1.33.1 | 5 |

Not implemented: Dockerfiles (hadolint), stylesheets (Stylelint), and secret scanning, which stays
with `repo-minimum-gates.yml` and the required policy workflow. React rules are part of
`typescript` and apply to `*.tsx`.

## What a profile holds

```text
<profile>/
  profile.json           name, version, pinned tools, the checks, material rules, exclusions, thresholds
  <tool configuration>   passed to the tool explicitly; the target's own configuration is not read
  effective.lock.json    what the tools say the configuration enforces (generated, never edited)
  fixtures/pass/<case>   correct code: must produce no finding
  fixtures/fail/<case>   one per material rule: must fail with that rule's identity
```

## Rules a profile follows

- **Central configuration only.** Each tool is run with the profile's configuration file. Ruff is
  given `--config` and `--ignore-noqa`; ESLint `--config` and `--no-inline-config`; the type
  checkers get their strict flags on the command line.
- **A suppression directive is a finding.** `# noqa`, `eslint-disable`, `@ts-ignore`, `//nolint`,
  `# shellcheck disable`, `continue-on-error: true` and `|| true` are reported, whether or not the
  tool honoured them.
- **Fail closed.** A missing tool, a tool at another version, an unexpected exit status, unreadable
  output, or no file to check is an error (exit 2), never "no findings".
- **The lock records identities, not counts.** `effective.lock.json` lists every enabled rule with
  its severity and options, the tool invocations, the exclusions and the settings. `classify`
  compares two locks and names each difference. A rule that disappears is a weakening even if
  another appears in the same change. A weakening, or any change to options, settings, thresholds or
  an invocation, is refused unless the profile's major version rises.
- **Material rules are proven.** Each has a fixture that must fail with that rule. Switch the rule
  off and `effective` refuses to produce a lock; drop the rule and its fixture together and
  `classify` reports both.
- **Maintainability ceilings, not targets.** Complexity 20, parameters 8, nesting 5. The level at
  which review should ask questions (complexity 10) is recorded under `thresholds` and is not a
  failure.

## Findings and the ratchet

`collect` runs every profile the tree needs (derived from the files, not chosen by the repository)
and gives each finding a fingerprint: its rule, file, the flagged text and one non-blank line either
side. Line numbers are not part of it.

`ratchet` compares fingerprints with a remediation inventory. A finding in neither the inventory nor
a live exception is new and fails, whatever the totals are: fixing one finding and adding another
fails. `shrink` removes resolved entries from the inventory and never adds one.

This is a prototype. It is not wired to any merge control, so today it reports; it prevents nothing.

## Use

```sh
python3 -I quality-profiles/qp.py selftest                 # every profile against its lock and fixtures
python3 -I quality-profiles/qp.py lock python --check      # is the committed lock what the tools report?
python3 -I quality-profiles/qp.py run python path/to/repo  # findings as JSON; exit 1 if any, 2 on error
python3 -I quality-profiles/qp.py classify old.lock.json new.lock.json
python3 -I quality-profiles/qp.py inventory path/to/repo -o inventory.json
python3 -I quality-profiles/qp.py ratchet path/to/repo --inventory inventory.json
```

The TypeScript toolchain is installed from the committed lockfile: `npm ci --prefix quality-profiles/typescript`.
The other tools must be on `PATH` at the versions `profile.json` pins.

## Tests

```sh
python3 -I -m unittest discover -s quality-profiles/tests            # needs only Python: 36 run, 5 skip
QP_LIVE=1 python3 -I -m unittest discover -s quality-profiles/tests  # runs the real tools: 41 run
```

The five live tests are skipped unless `QP_LIVE=1`, because no runner carries the pinned toolchain
yet. There is no self-test workflow for this directory yet for the same reason: installing ten
pinned tools in CI is a runner workload and belongs with the required policy workflow (GECI-001).

## Changing a profile

1. Change the configuration or `profile.json`.
2. `qp.py lock <profile> --write`, then read the lock's diff: it names every rule that changed.
3. `qp.py classify` the old lock against the new. A refusal means a major version and the CTO's
   approval.
4. Add or update fixtures so every material rule still has one that fails with it.
5. `QP_LIVE=1` tests pass.
