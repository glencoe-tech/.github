# policy

The security and quality policy a repository's `main` is protected by. GitHub runs
[`policy.yml`](../.github/workflows/policy.yml) as an organization ruleset's **required workflow**,
at the revision the ruleset names, so a pull request cannot change, skip or replace it. Merging
here changes nothing anywhere until the ruleset's reference moves, which is a reviewed change in the
Terraform that owns it.

**The ruleset's reference is the control.** GitHub does not accept a commit SHA as a required
workflow's `ref` (stage 1 test N9), so the reference is the tag `policy-v1`. One tag ruleset lets no
one move or delete a `policy-v*` tag, with no bypass; another lets only an admin create one. Each job
also refuses a revision that is not on this repository's `main`: that catches a mistaken reference,
not a deliberate one, because a revision without the check skips it, and an older revision on `main`
passes it.

Status: required by organization ruleset on glencoe-website-template's default branch (policy-v3,
since 2026-12-18) and on glencoe-hq-bot's `geci-pilot` branch. GECQ-001 rolls it out to the rest of
glencoe-tech through one ruleset that targets the repository property `gecq_enforced=true`.

**Callers.** Organizations without rulesets (GitHub Free) cannot require it, so a repository there
calls it with `uses: glencoe-tech/.github/.github/workflows/policy.yml@<commit>`, pinned by SHA and
listed in its contract's `locked`. That is a check that reports; it is not merge enforcement. A
caller may also run on `schedule` to detect drift. The base is then the branch the run is on
(`github.ref_name`), so the whole default branch is checked against its own contract.

**Deploy and release gate.** In a GitHub Free organization nothing can stop a red pull request from
merging, but a deploy or release job in GitHub Actions can refuse to ship it: call the policy as a job
with `base` set to the commit last deployed or released, and make the deploy job need it.

```yaml
jobs:
  policy:
    uses: glencoe-tech/.github/.github/workflows/policy.yml@<commit> # policy-vN
    with:
      base: ${{ github.event.before }} # a push to the default branch: the previous head
  deploy:
    needs: policy # nothing ships unless every policy job passed on exactly what ships
```

The policy then checks everything between `base` and the commit being shipped, under `base`'s contract,
as a pull request from one to the other. A `base` that is not the full SHA of an earlier commit fails
the run (a new branch's all-zero `before`, a rewritten history). For a release workflow, `base` is the
previous release's commit. This blocks the deploy, not the merge, and only where GitHub Actions does
the deploying: a platform that builds and deploys from the branch itself (Cloudflare Workers Builds)
does not wait for it, so there the caller's result is a detective control only.

| Job | Runs the repository's code? | Refuses |
| --- | --- | --- |
| `policy security` | Never (GitHub-hosted) | a workflow that breaks the rules below; a secret gitleaks finds in the history; a medium or high zizmor finding; a dependency vulnerability the pull request adds |
| `policy quality` | Yes, with no credential | a failing contract command; a failed, skipped or todo test; fewer passing tests than the contract's floor |
| `policy profiles` (policy-v3, draft) | Yes, inside the qualified toolchain image, with no credential and, for every check, no network | a finding from a mandatory profile (1.0.0 or later) on a clean-only repository; on a no-regressions repository, any finding from a mandatory profile outside its baseline (a 0.x profile's new findings are shown as warnings, as in clean-only), a fixed finding still in the baseline, a baseline that grows, a baseline holding a security finding (ruff `S`, gosec and its suppressions, the eval family: never debt, whatever the ratchet says); past the cleanup deadline, every mandatory finding, as on a clean-only repository; an empty census; a source file no profile checks; setup that changes a tracked file |
| `policy gate` | Never (GitHub-hosted) | anything but success from all three. A skipped or cancelled job is not success |

Exit code 2 means the policy could not check something. It fails the job like a refusal does.

## The contract

Each repository holds `.github/policy/contract.json`, read from its **protected base branch**, never
from the pull request.

**Changing the contract is ordinary maintenance, not a bypass.** A pull request that changes only
`.github/policy/` is flagged "Contract change" on the pull request and must pass under **both** the
base's contract and the one it proposes. Under the base's, it cannot loosen the rules it is checked by.
Under its own, it cannot leave a contract that every later pull request fails, its own repair included.
Whoever may merge to the base (today the admin, through the merge ruleset) merges it, and it applies to
every pull request after it. A pull request that changes `.github/policy/` together with anything else
is refused.

Its secret scan covers only its own commits, still with the base's exceptions. That is how a repository
records a fingerprint for a finding already on its base: after a squash merge, the base holds a new
commit that no fingerprint names, and every full scan refuses until a contract-only pull request adds one.

To change a locked workflow: first a contract-only pull request lists the new digest beside the old one
(`"verify.yml": ["<old>", "<new>"]`, from `policy.py lock`), then the workflow change, then optionally a
contract-only pull request that drops the old digest. Action SHA updates (Renovate) need no contract change.

The ruleset's break-glass bypass is only for when the policy itself cannot run or is wrong. It is never
the route for routine maintenance.

| Field | Meaning |
| --- | --- |
| `locked` | per workflow file, the digest, or a list of allowed digests during a change (`policy.py lock`) of every workflow that can reach a credential. The whole file is fixed; only the commit SHA (and its ` # v…` comment) of an action a step already pins may change |
| `runners` | the only runner labels any job may use |
| `profiles` | optional; absent means clean-only. `mode`: `clean` or `no-regressions`. `setup`: the commands that install the repository's dependencies (with a network, inside the image; `{python_env}` is the venv the python profile reads and never runs). `build_tags`: Go build-tag sets, each linted as well, in both modes. `baseline` (no-regressions only): `inventory` (a file in `.github/policy/`, a `qp.py inventory`), `owner`, `deadline` (after it the repository is held to clean-only until its contract says so). Any pull request may shrink the baseline, together with the fix, never grow it, and never hold a security finding (`SECURITY_RULE` in policy.py); a clean-only repository never returns to no-regressions; a contract change must also pass under the configuration it proposes |
| `quality` | the commands `policy quality` runs (`{policy}` is the base's `.github/policy/`, `{report}` a Vitest JSON report: when a command writes it, every test must pass, skipped and todo ones included) and, optionally, `min_tests`, a floor on passing tests. The quality job provides Python 3.15, Node from `.nvmrc` (or `.node-version`) and Go from `go.mod`; anything else a command needs it installs itself |

`.github/policy/gitleaksignore` holds known false positives, one fingerprint (commit, file, rule, line) each.
Every entry names its commit and excepts only the finding with exactly that fingerprint; a `file:rule:line` entry, which gitleaks would apply to every commit, is refused (comments and blank lines are fine).
`policy secrets` also runs on a repository with no `contract.json` (`repo-minimum-gates.yml` uses it so):
the same scan, the same fingerprint file, and the same rule that `.github/policy/` changes in a pull request of its own.

`.github/policy/osv-scanner.toml` holds exceptions to the vulnerability check, in osv-scanner's own
format and only as `[[IgnoredVulns]]` entries, each with an `id`, a `reason` and an unquoted
`effectiveUntil` date after today and no more than 366 days ahead, each `id` once. No exception is
silent or indefinite: the policy hands osv-scanner only the entries whose date is still ahead (osv-scanner
itself would read a year-1 date as never ending), so once the date passes the finding is refused again.
The `id` and `reason` may hold any Unicode text: the policy writes them to osv-scanner's configuration as
UTF-8 TOML strings, so a character outside the Basic Multilingual Plane (an emoji, say) reaches the
scanner intact.

## Dependency vulnerabilities

osv-scanner (pinned, checksum-verified) scans the files committed at the pull request's head and at its
merge base, in the same job, against the same OSV data. A finding is a vulnerability in a package in a
file: `(file, ecosystem, package, vulnerability)`.

- **New findings are refused, at any severity**, unrated ones included. A version change that keeps
  a vulnerability is not new; the same vulnerable package in another file is.
- **Existing findings never refuse.** An advisory published today for a dependency already on the base
  is not the pull request's. Critical, high and unrated ones are listed as a warning on every run.
  Renovate raises a security pull request for each one with a fix, and its Dependency Dashboard lists
  them all, with or without a fix.
- **An untrustworthy scan is not a pass** (exit 2): osv-scanner exiting anything but 0 or 1, logging
  any error, writing no complete report, or a report that disagrees with its exit code. That includes
  an OSV outage (osv-scanner v2.7.1 logs the failed query and exits 127) and a scan past 300 s. If only
  the base cannot be scanned, for any of these reasons, a warning names the error, the baseline is empty
  and every finding counts as new: stricter, never looser. The 300 s limit stays at or under
  osv-scanner's own OSV query timeout, so a slow OSV fails here first (a test pins it).
- **A dependency it cannot see is not a pass** (exit 2). Every `package.json`, `pyproject.toml`,
  `setup.py`, `setup.cfg`, `Pipfile` or `*requirements*.in` that declares dependencies needs a lockfile
  osv-scanner read, beside it or in a parent directory whose lockfile names it as a member: npm
  `package-lock.json` (`packages`), `pnpm-lock.yaml` (`importers`), `uv.lock` (editable or virtual
  sources) or a requirements file's local `-e`. Other lockfiles cover their own directory only. Locks:
  npm `package-lock.json`, `pnpm-lock.yaml`,
  `yarn.lock` or `bun.lock`; Python `uv.lock`, `poetry.lock`, `pdm.lock`, `Pipfile.lock`, `pylock.toml`,
  `*requirements*.txt` or pip-compile `*requirements*.lock` (passed to osv-scanner as requirements files,
  which it would not read by name). A `go.mod` with a `require` is its own lockfile. Dependencies count
  in any form npm or the Python tools install: `peerDependencies`, Poetry groups, PDM and uv dev
  dependencies, and `dynamic` dependencies. `node_modules/`,
  `vendor/` and `testdata/` are not checked for manifests or pins; lockfiles osv-scanner reads by name
  there are still scanned.
- **Requirements files are in the form pip-compile writes, or the check cannot run** (exit 2). pip and
  osv-scanner parse these files differently, so the check accepts a narrow form and interprets nothing
  else. Each line is an exact pin, `name[extras]==version`, optionally followed by an environment
  marker in plain characters and `--hash=sha256:…`, or a comment, or an option from a short list
  (`-r`, `-e`, `-c`, index and binary options). osv-scanner cannot match a URL, a variable or most
  ranges to an advisory, and drops a line holding `${…}`. Further rules:
  - `-e` must be a directory in the repository, whose own manifest is then covered as above.
  - `-r` must name a requirements file in the repository (a name listed above), which is checked in turn.
  - Neither `-e` nor `-r` may point into `node_modules/`, `vendor/` or `testdata/`, or through a symbolic link.
  - The file is plain UTF-8: no BOM and no coding declaration.
  - Lines end in `\n` or `\r\n` only. pip also splits on a bare carriage return, a form feed or a
    Unicode separator; osv-scanner does not.
  - Lines join as pip joins them: a backslash continues a line, except on a comment line.
- **Dependency files are not symbolic links** (exit 2): osv-scanner does not read a link, while pip and
  npm do.
- A repository that must take a vulnerability with no fix records an exception first, in a
  contract-only pull request. That pull request is scanned within `.github/policy/` only, the one place
  it can add a file, and its exceptions must be valid. If the base's exceptions file is invalid, such a
  pull request can still repair it: it is scanned with no exceptions applied. A pull request that changes `.github/policy/`
  with anything else is refused (see the contract).
- Call analysis and dependency resolution are off: the first would build the pull request's code, the
  second would query package registries (including for private packages) and needs no lockfile.
  A vulnerable module whose vulnerable code is never called is still a finding. Package names and
  versions, private ones included, are sent to api.osv.dev to look up advisories.
- **Go standard-library advisories are not part of this check.** osv-scanner ignores the `go` line of a
  `go.mod`, which is a minimum version, not the toolchain that builds (`filterAndOverrideGoVersion`).
  The repository's own `govulncheck` gate and Renovate's toolchain security updates cover them.
- The job log shows each scan's duration and package count.
- It trusts that a lockfile matches its manifest: a stale lockfile without a newly declared package
  passes. `npm ci` and `uv sync --locked` refuse such a lockfile where a repository's CI runs them.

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

Scanner settings in the repository (`.gitleaks.toml`, `.gitleaksignore`, `.gitattributes`, `.gitignore`,
`zizmor.yml`, `osv-scanner.toml`, inline ignores) have no effect.

## Operating it

- **The admin merges with `gh pr merge --admin`** (or the pull request page's bypass option). Only
  the admin may update a protected branch, so a plain `gh pr merge` stops before it asks GitHub.
  The required workflow still applies on that path: a red pull request is refused.
- **A pull request with no policy run cannot merge.** Retargeting a pull request onto a protected
  branch starts no run, and neither does a head commit whose message contains `[skip ci]`. Push a
  new commit to start one.
- **Use the REST API for policy runs.** The workflow lives in this repository, so `gh run view` and
  `gh run cancel` in the protected repository return 404. Read `/repos/{owner}/{repo}/actions/runs/{id}`
  and its `jobs` instead.
- **Break-glass** is for when the policy cannot run: the owner joins the `breakglass` team, merges,
  and leaves. Rule insights record the merge as a bypass.
- **When the vulnerability scan cannot run** (exit 2, "osv-scanner exited 127" naming a failed OSV query, or a timeout): re-run
  the job once; check https://osv.dev and GitHub's status. An outage holds every pull request, which is
  the intent. Only a change that cannot wait for the outage to end (a security fix in production) is
  merged by break-glass, and its pull request records why and the failing run. Never add an exception
  to get past an outage: an exception names a vulnerability, not a scanner failure.

## What it does not prove

- `policy profiles` runs the repository's dependencies for type checks. Installs are lockfile-exact and
  run no install scripts, qp never starts the repository's Python, and no check has a network or a
  credential, but a dependency a pull request adds can still try to make a check pass falsely. The
  containers get a throwaway clone of the pull request's commit, never the checkout, with its `.git`
  read-only, so nothing run there reaches a Git command on the runner: not the job's own, not the
  checkout action's cleanup. OSV finds
  known vulnerabilities only; it is not complete supply-chain protection. Which profiles apply, their
  configuration and their maturity come from this policy revision, never from the repository.

- `policy quality` runs the pull request's own code and tools, so it can be weakened without touching
  the contract: the repository's `tsconfig.json` decides what is type-checked, `/* v8 ignore */`
  comments and code outside the coverage paths escape coverage, the lockfile chooses the binaries,
  and the code can forge its own result. `policy security` runs on separate hosted machines and
  never runs that code.
- **Nothing here proves a person reviewed a change.** The merge ruleset controls who may merge;
  with one engineer, review is that person's practice, not an enforced rule. That includes a
  contract-only pull request: it is flagged, and the merge control is what stands behind it. With more
  engineers, a CODEOWNERS rule on `.github/policy/` adds an enforced review without changing this design.
- A pull request checked green before a contract change on its base keeps that result until it is
  updated. This only matters when the contract tightens.
- A locked release workflow still runs code the pull request controls (its scripts, configs and
  dependencies) with the production credentials once merged. Only the merge control stands between
  them.
- An action SHA change in a locked workflow is accepted when zizmor's online audit finds the commit
  in the action's own history. That excludes fork commits, not old or vulnerable releases.
- gitleaks finds leaks made by accident, not hidden ones: its default rules skip lock files, images and
  some other paths, and it does not read UTF-16, encrypted or archived content, or submodules.
- It checks what would merge. A branch's own workflow runs before any merge, so a credential must also
  be unreachable from a branch: an environment that admits only `main`, and no repository or
  organization secret.
- The vulnerability check sees only what osv-scanner extracts: lockfiles and manifests it supports, not
  vendored or copied code, binaries, or container images. It refuses what the OSV database knew at the
  time of the run. Python requirements under other names (`requirements/base.txt`, `*.pip`) are read by
  neither osv-scanner nor the coverage rule: keep them named `*requirements*.txt` or `*requirements*.lock`.
- Whoever can change the ruleset, its bypass or its pin can remove it.

## Self-test

`python3 -I -m unittest discover -s policy/tests` (PyYAML from `requirements.txt`; gitleaks, zizmor
and osv-scanner tests skip when the tool is absent, except in CI. The vulnerability rules also run against
a stand-in scanner everywhere).
