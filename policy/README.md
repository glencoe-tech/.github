# policy

The security and quality policy a repository's `main` is protected by. GitHub runs
[`policy.yml`](../.github/workflows/policy.yml) as an organization ruleset's **required workflow**,
pinned by commit SHA, so a pull request cannot change, skip or replace it. Merging here changes
nothing anywhere until a ruleset's pin moves, which is a reviewed change in the Terraform that owns it.

Status: GECI-001 pilot. No ruleset requires it yet.

| Job | Runs the repository's code? | Refuses |
| --- | --- | --- |
| `policy security` | Never | a workflow that breaks the rules below; a secret gitleaks finds in the history; a medium or high zizmor finding |
| `policy quality` | Yes, with no credential | a failing contract command; a failed, skipped or todo test; fewer passing tests than the contract's floor |
| `policy gate` | Never | anything but success from both. A skipped or cancelled job is not success |

Exit code 2 means the policy could not check something. It fails the job like a refusal does.

## The contract

Each repository holds `.github/policy/contract.json`, read from its **protected base branch**, never
from the pull request. A pull request that changes anything under `.github/policy/` is refused: the
contract changes only through the ruleset's recorded bypass.

| Field | Meaning |
| --- | --- |
| `locked` | per workflow file, the digest (`policy.py lock`) of every workflow that can reach a credential. The whole file is fixed; only the commit SHA (and its ` # v…` comment) of an action a step already pins may change |
| `runners` | the only runner labels any job may use |
| `quality` | the commands `policy quality` runs (`{policy}` is the base's `.github/policy/`, `{report}` a Vitest JSON report) and `min_tests` |

`.github/policy/gitleaksignore` holds known false positives, one fingerprint (commit, file, rule, line) each.

## Workflow rules

A **locked** workflow must match its digest. Rules about what a release job may contain were tried first
and could be walked around (a default shell, `BASH_ENV`, `!success()`, a bridge job, a reusable workflow),
so nothing in such a file changes without its contract. zizmor's online audits refuse an action SHA that
is not in that action's own history.

Every other workflow must have no way to a credential, and no repository can relax this:

- triggers are `pull_request`, `push`, `workflow_dispatch`, `schedule` or `workflow_call`;
- top-level `permissions`, and no write permission at any level;
- no `environment`, no called workflow, and no `secrets` in any string that holds an expression;
- every action is pinned to a full commit SHA; no local or Docker action; only the contract's runners;
- no YAML alias, anchor, tag, merge key, duplicate key or upper-case structural key, and no link under `.github`.

Scanner settings in the repository (`.gitleaks.toml`, `.gitleaksignore`, `.gitattributes`, `zizmor.yml`,
inline ignores) have no effect.

## What it does not prove

- A determined author can make a test pass without proving anything, and code in a pull request can
  forge its own `policy quality` result. `policy security` cannot be forged that way. A person still reviews.
- gitleaks finds leaks made by accident, not hidden ones: its default rules skip lock files, images and
  some other paths, and it does not read UTF-16, encrypted or archived content, or submodules.
- It checks what would merge. A branch's own workflow runs before any merge, so a credential must also
  be unreachable from a branch: an environment that admits only `main`, and no repository or
  organization secret.
- Whoever can change the ruleset, its bypass or its pin can remove it.

## Self-test

`python3 -I -m unittest discover -s policy/tests` (PyYAML from `requirements.txt`; gitleaks and zizmor
tests skip when the tool is absent, except in CI).
