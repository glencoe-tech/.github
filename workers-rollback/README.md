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
     - a FAIL is `recovery_failed`, which escalates. A revert is never reverted automatically;
     - no verdict (for example, `main` moved on first) escalates as unverified, with the time
       measured so far. It is never recorded as nothing.
   - **Otherwise it refuses** unless all of these hold:
     - the run is a completed `push` run of the smoke workflow on `main`;
     - the smoke **step** failed, and its `post-deploy-smoke` annotation names the run's commit;
     - that commit is still `main`'s head;
     - no issue already exists for it;
     - the first parent has a verified PASS.

   Both Workers versions come from Cloudflare's own Workers Builds check runs, never from the
   annotations. It **escalates, and never reverts**, when:
   - an annotation disagrees with Cloudflare's version, or the two versions are the same;
   - the failed commit changes, adds, deletes or renames anything under `.github/workflows/`. The
     recovery App has no `workflows` permission;
   - it changes `migrations/**` (at any depth);
   - it changes Durable Object `migrations` or a data binding (`durable_objects`, `d1_databases`,
     `kv_namespaces`, `r2_buckets`, `queues`, `workflows`, `vectorize`, `hyperdrive`) in a
     Wrangler file. Both versions are parsed and compared, at the top level and per environment. A
     file that cannot be read or parsed escalates;
   - the comparison is too large to check.
3. **reprobe** (no credentials). It builds the failed commit and probes three times. 3 of 3
   passing is `transient`, which is recorded with a low-priority issue and an HQ fact. 1 or 2
   passing is flapping, which escalates.
4. **revert** (the site's `main`-only environment, GitHub-hosted VM). It mints a token for the
   site's recovery App, scoped to the one repository with `contents` and `pull_requests` write.
   The App has no `workflows` permission.
   - **The identity is missing** (`RECOVERY_APP_ID`, `RECOVERY_APP_CLIENT_ID`, `RECOVERY_APP_KEY`):
     it escalates with "revert identity not provisioned" and the owner's command. That command
     pushes `manual-revert/<sha12>`, never `revert/<sha12>`: the revert-branch ruleset admits
     only the recovery App, so break-glass must not need it.
   - **Before anything is opened:**
     - it re-checks `main`'s head;
     - at most **one automatic revert per repository per 6 hours**: a second failure in that
       window escalates;
     - an existing `revert/<sha12>` branch escalates;
     - it runs **OSV on what the revert would reintroduce**: the package versions the parent's
       lockfile installs that the failed commit's does not. The policy's vulnerability gate would
       refuse such a PR, so a finding, or an OSV outage, means the PR is opened for a person but
       never armed.
   - **It opens the revert.** One commit through the Git API: parent = the failed commit, tree =
     its first parent's tree. It opens `revert/<sha12>` → `main`.
   - **It proves the PR from Git, with a separate read token**, before arming. The PR must have:
     - base `main` and head `revert/<sha12>`;
     - exactly one commit;
     - that commit's parents equal to `[failed]` and its tree equal to the first parent's tree;
     - an opener that is the recovery App **by App ID**, not by login.
   - **It reads the live rules.** It arms only when `main` has a `pull_request` rule
     (glencoe-infra#692), and `revert/<sha12>` has an `update` rule (glencoe-infra's
     revert-branch ruleset, whose only bypass actor is the recovery App). Otherwise the PR stays
     open, unarmed, and the flow escalates. Every unarmed escalation names the PR, with
     `auto_merge: not_armed`.
   - **It arms auto-merge** (squash, pinned to the proven head OID), on this PR only, and sends
     the signed `revert_opened` HQ fact (`auto_merge: armed`) at once, before the watch.
   - **It watches the PR for up to 30 minutes.** It escalates when:
     - the PR is not merged by then;
     - it is closed;
     - auto-merge is turned off;
     - a check or status that `main`'s rulesets require fails on the proven head. When they
       require none (glencoe-web's gate is a ruleset-required workflow, which is not a required
       status check), any failing check or status counts. A cancelled or stale run (usually
       superseded by a newer one) never counts; a real stall reaches the timeout;
     - the head moves from the proven commit. Auto-merge is disarmed first;
     - the PR cannot be read: a transient API error (5xx, 429, no answer) is retried up to 3 polls
       in a row, any other error stops at once.

     A merge whose head is not the proven commit escalates too. Every watch escalation carries the
     PR and its auto-merge state. When auto-merge is still armed, the issue says the merge may
     still land and recover by itself; its merge runs this flow again, which records the result.
5. **Redeploy and verify.** The merge deploys through Workers Builds like any other commit. It
   is a **fresh build of the reverted tree, not the artifact that was deployed before**
   (toolchain, lockfile resolution and runtime can differ). Its smoke run triggers this flow
   again, and `assess` records the recovery.
6. **record.** Nothing is recorded for a refusal. For everything else:
   1. It sends the signed `deploy.rollback` HQ fact **first**. It is capped at HQ's limits (reason
      1,000 characters, 1,000 changes, 64 KiB), and the reason counts what was left out.
   2. It writes the issue for the failed commit: a comment per stage, closed at recovery.
   3. When a revert merged (seen by the revert job's watch, or known from the assessment of the
      revert's own deploy), it opens **one dependency-quarantine issue** (label
      `dependency-quarantine`, a ` ```json quarantine ` block of `quarantine.json` entries for
      each direct dependency whose version the failed commit changed, each expiring after 30
      days). It is **recorded; enforced once the Renovate reader lands** (glencoe-tech/renovate#58).
      From then, Renovate holds those versions **in this repository only** (`matchRepositories`)
      until each entry expires or the issue is closed. Innocent co-bumps in the failed commit are
      held in this repository too. An escalation reverted nothing, so it quarantines nothing; its
      fact still lists the dependency changes. The issue is never edited after it is opened: the
      reader ignores an edited one.

   Transitive versions are listed but not enforced. Renovate does not update them directly, so a
   package rule cannot hold them. An issue created without its label is red.

   A failure of either the fact or the issue never stops the other. If the run broke before a
   verdict (the wait timed out, or a job crashed or never started), the caller still records it,
   as unknown. At recovery, the record re-proves that the merged PR is the App's pure revert, and
   runs OSV on what the recovered lockfile reintroduced relative to the failed commit. A finding,
   or an OSV outage, is never reported as healthy. The run is red whenever a person must act.

The recovery time is the time from the failed deploy (Cloudflare's build completion) to the smoke
PASS on the revert's merge commit.

## Limits

- Recovery takes as long as the revert PR's required checks, plus one build and deploy. Phase 2
  (native restore with a Worker-scoped token) is approved in principle. Its activation conditions
  are recorded in glencoe-infra `docs/cloudflare-accounts/POLICY.md` §8.
- A revert cannot undo Durable Object migrations or data writes. Those commits escalate.
- The revert is limited to "revert only" by this code and by the `main`-only environment, not by
  the App's permission: the App can write any commit on a branch. The revert-branch ruleset and
  `main`'s pull-request rule keep it from landing anything unreviewed.
- **Cost.** `wait` runs on the site's self-hosted lane. `assess` runs on every push to `main`, on a
  GitHub-hosted VM for about a minute. `revert` and `record` run only after a confirmed failure,
  transient or real. The revert watch can hold a VM for up to 30 minutes. All of it counts against
  the included Actions allowance: $0 while it lasts. When the budget stops usage at $0, GitHub-hosted
  jobs stop starting. Neither the revert nor the record can report that, because both run
  GitHub-hosted. A revert job that never ran is recorded as "did not run or did not finish",
  naming that cause, whenever the record itself still runs. Otherwise the red smoke run on `main`
  is the only signal.

## Adopt it

The site needs:

- a post-deploy smoke workflow whose smoke step writes the annotation above;
- Workers Builds connected to the repository; its check run (`build-check`) carries each version;
- a `main`-only environment holding `RECOVERY_APP_ID`, `RECOVERY_APP_CLIENT_ID` (variables),
  `RECOVERY_APP_KEY` and `HQ_SIGNING_KEY` (secrets), with the environment in Terraform;
- `allow_auto_merge` on the repository, a `pull_request` rule on `main`, the revert-branch ruleset (glencoe-infra), the
  `dependency-quarantine` label (the record creates it), and its name in glencoe-tech/renovate's list of
  quarantine-issue repositories;
- a thin caller, **locked** in its policy contract, that calls `workers-rollback.yml` and
  `workers-rollback-record.yml` pinned by SHA and passes the same SHA as `tools-sha`.

glencoe-web's `.github/workflows/rollback.yml` is the reference caller.

The org policy workflow skips its jobs in this repository, so `workers-rollback-selftest.yml` also
runs zizmor (the policy's pinned build and flags, pedantic) and actionlint on these workflows,
with no ignores.

```sh
python3 -I -m unittest discover -s workers-rollback/tests
```
