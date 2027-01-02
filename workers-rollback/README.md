# workers-rollback

Automated recovery of a Workers Builds site when its post-deploy smoke check fails on `main`'s
head (Phase 1: no Cloudflare credential). It opens a pure-revert pull request of the exact failed
commit and arms auto-merge on it. The revert merges through every normal required check. Workers
Builds redeploys the merge, and the smoke PASS on that merge commit is the recovery. The job
records every stage in one issue and one signed HQ fact, including the measured recovery time.

| File | What it is |
|---|---|
| [`../.github/workflows/workers-rollback.yml`](../.github/workflows/workers-rollback.yml) | Reusable: `wait` → `assess` → `reprobe` → `revert` |
| [`../.github/workflows/workers-rollback-record.yml`](../.github/workflows/workers-rollback-record.yml) | Reusable: the issue, the OSV check, the HQ fact |
| [`rollback.py`](rollback.py) | The logic, standard-library Python |
| [`tests/`](tests/) | Unit tests at 100% line and branch coverage. Real-Git tests prove that the commit built through the API equals `git revert` |

## Why it lives here

The commit that failed is not trusted to decide or perform its own recovery. Both workflows check
out **this repository at the `tools-sha` the caller passes**, which must equal the SHA the caller
pins in `uses:`. The caller is locked in its repository's policy contract. Each job first checks
that this commit is on this repository's `main`, so an unreviewed branch cannot be used. The
only site code that runs is its build and smoke probe. It runs only in `reprobe`, a job with no
credentials.

## Flow

1. **wait** (GitHub reads only, on the site's runner). The caller runs on every push to `main`.
   This job waits up to 50 minutes for that commit's smoke run. An operator can dispatch the caller
   with a smoke run ID instead. The org policy's zizmor audit refuses a `workflow_run` trigger.
2. **assess** (GitHub reads only). Everything is read back from the API.
   - **The pushed commit is a merged automatic revert** (marker, `revert/<sha12>` branch, into
     `main`):
     - a smoke PASS is `recovered`, with the timeline of failed deploy, detection, revert opened,
       merged, deployed and recovered;
     - a FAIL is `recovery_failed`, which escalates. A revert is never reverted automatically.
   - **Otherwise it refuses** unless all of these hold:
     - the run is a completed `push` run of the smoke workflow on `main`;
     - the smoke **step** failed, and its `post-deploy-smoke` annotation names the run's commit;
     - that commit is still `main`'s head;
     - no issue already exists for it;
     - the first parent has a verified PASS.

   Both Workers versions come from Cloudflare's own Workers Builds check runs, never from the
   annotations. It **escalates** in four cases:
   - an annotation disagrees with Cloudflare's version;
   - the two versions are the same;
   - the failed commit changes anything under `.github/workflows/` (the recovery App has no
     `workflows` permission);
   - the comparison is too large to prove otherwise.
3. **reprobe** (no credentials). It builds the failed commit and probes three times. 3 of 3
   passing is `transient`, and nothing happens. 1 or 2 passing is flapping, which escalates.
4. **revert** (the site's `main`-only environment, GitHub-hosted VM). It mints a token for the
   site's recovery App, scoped to the one repository with `contents` and `pull_requests` write.
   The App has no `workflows` permission and no ruleset bypass.
   - **The identity is missing** (`RECOVERY_APP_ID`, `RECOVERY_APP_CLIENT_ID`, `RECOVERY_APP_KEY`):
     it escalates with "revert identity not provisioned" and the owner's command. It never fails
     silently.
   - **It opens the revert:**
     1. It re-checks `main`'s head.
     2. It creates one commit through the Git API: parent = the failed commit, tree = its first
        parent's tree.
     3. It opens `revert/<sha12>` → `main`.
   - **It proves the PR from Git, with a separate read token**, before arming. The PR must have:
     - base `main` and head `revert/<sha12>`;
     - exactly one commit;
     - that commit's parents equal to `[failed]` and its tree equal to the first parent's tree;
     - an opener that is the recovery App **by App ID**, not by login.

     Anything else escalates unarmed.
   - **It reads `main`'s live rules.** If they contain no `pull_request` rule, auto-merge is
     **not armed** and the flow escalates. Auto-merge is safe only once glencoe-infra#692 (the
     estate PR rule) is applied. Until then an armed PR would merge before review.
   - **It arms auto-merge** (squash, pinned to the proven head OID). It does this only on this PR.
5. **Redeploy and verify.** The merge deploys through Workers Builds like any other commit. Its
   smoke run triggers this flow again, and `assess` records the recovery.
6. **record.** Nothing is recorded for a refusal. One issue per failed commit holds:
   - every later stage, as comments;
   - the lockfile changes;
   - quarantine entries for direct upgrades, which the owner adds to `renovate/quarantine.json`
     by PR (the App cannot write Renovate config).

   At recovery it re-proves the merged PR is the App's pure revert. It also runs an OSV check of
   every entry in the recovered lockfile, and closes the issue. Every stage sends the signed
   `deploy.rollback` HQ fact. The run is red whenever a person must act.

The recovery time is the time from the failed deploy (Cloudflare's build completion) to the smoke
PASS on the revert's merge commit.

## Limits

- Recovery takes as long as the revert PR's required checks, plus one build and deploy. Phase 2
  (native restore with a Worker-scoped token) is approved in principle. Its activation conditions
  are recorded in glencoe-infra `docs/cloudflare-accounts/POLICY.md` §8.
- A revert cannot undo Durable Object migrations or data writes.

## Adopt it

The site needs:

- a post-deploy smoke workflow whose smoke step writes the annotation above;
- Workers Builds connected to the repository; its check run (`build-check`) carries each version;
- a `main`-only environment holding `RECOVERY_APP_ID`, `RECOVERY_APP_CLIENT_ID` (variables),
  `RECOVERY_APP_KEY` and `HQ_SIGNING_KEY` (secrets), with the environment in Terraform;
- `allow_auto_merge` on the repository and a `pull_request` rule on `main`;
- a thin caller, **locked** in its policy contract, that calls `workers-rollback.yml` and
  `workers-rollback-record.yml` pinned by SHA and passes the same SHA as `tools-sha`.

glencoe-web's `.github/workflows/rollback.yml` is the reference caller.

The org policy workflow skips its jobs in this repository, so `workers-rollback-selftest.yml` also
runs zizmor (the policy's pinned build and flags, pedantic) and actionlint on these workflows,
with no ignores.

```sh
python3 -I -m unittest discover -s workers-rollback/tests
```
