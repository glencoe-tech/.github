# workers-rollback

Automated native rollback of a Workers Builds site when its post-deploy smoke check fails on
`main`'s head. It restores the Worker version the last verified run saw, records the event, and
hands the owner one command that reconciles `main`. It does not merge, push or revert anything.

| File | What it is |
|---|---|
| [`../.github/workflows/workers-rollback.yml`](../.github/workflows/workers-rollback.yml) | Reusable: `assess` → `reprobe` → `restore` |
| [`../.github/workflows/workers-rollback-record.yml`](../.github/workflows/workers-rollback-record.yml) | Reusable: the issue, the OSV check, the HQ fact |
| [`rollback.py`](rollback.py) | The logic, standard-library Python |
| [`tests/`](tests/) | Unit tests at 100% line and branch coverage, plus the owner's revert command run against a real Git repository |

## Why it lives here

The commit that failed is not trusted to decide or perform its own rollback. Both workflows check
out **this repository at the commit the caller pinned** (`job.workflow_sha`) and run
`rollback.py` from there. Each job first checks that the pinned commit is on this repository's
`main`, so a caller cannot pin an unreviewed branch. The only code from the site that runs is its
build and smoke probe, and only in `reprobe` and `verify`, jobs with no credentials.

## Flow

1. **wait** (GitHub reads only, the site's self-hosted lane). The caller runs on every push to
   `main` and passes that commit. This job waits up to 50 minutes for the commit's smoke run, and
   only a failed run goes further. An operator can dispatch the caller with a smoke run ID
   instead. The org policy's zizmor audit refuses a `workflow_run` trigger (`dangerous-triggers`,
   high), and dispatching from the smoke workflow would need `actions: write`, so the caller
   waits instead.
2. **assess** (GitHub reads only). Everything is read back from the API. It refuses unless all of
   these hold:
   - the run is a completed `push` run of the named smoke workflow on `main` in the same repository;
   - the named smoke **step** failed, and its `post-deploy-smoke` annotation
     (`sha=… version=… verdict=FAIL`) names the run's commit;
   - that commit is still `main`'s head;
   - no rollback issue already exists for that commit, so a commit is never rolled back twice;
   - the first parent has a verified run (step success, `verdict=PASS`, same commit).

   Both Workers versions, failed and previous, come from Cloudflare's own Workers Builds check runs
   on the two commits, never from the annotations, which code in the smoke job could write. An
   annotation naming a different version escalates.
3. **reprobe** (no credentials). Builds the failed commit once, then probes three times, at 1, 2
   and 4 minutes. 3 of 3 passing means a transient failure, so nothing happens. 1 or 2 passing
   means it is flapping: the rollback is escalated to the owner.
4. **restore** (the site's main-only environment, Worker-scoped token, GitHub-hosted VM). It
   re-checks `main`'s head and the live 100% version. It stops in four cases:
   - the deployment history already holds `auto-rollback of <commit>` (refuse);
   - another auto-rollback ran in the last 6 hours (escalate);
   - the deployment immediately before the failed one is not the previous version at 100%, for
     example after an out-of-band deploy or a gradual rollout (escalate);
   - Cloudflare's history cannot be read (escalate, nothing changed).

   Then it deploys the previous version at 100% through the Create Deployment API. `force` is never
   used, so a version whose secrets changed is not restored. A failed request, or a failed
   read-back, is escalated with the state it actually found.
5. **verify** (no credentials). Builds the restored commit and runs the caller's probe against the live site.
6. **record**. Nothing is recorded for a refusal. A transient failure gets one low-priority issue,
   whose marker does not count as the commit's rollback. Every other outcome opens one issue holding:
   - the **urgent** reconcile command (`git revert` of the exact commit, pushed from the owner's
     clone, `gh pr create`), which merges through the normal queue;
   - the lockfile changes, with quarantine entries for `renovate/quarantine.json`;
   - an OSV check of **every** entry in the restored lockfile, nested copies included.

   It sends the HQ fact only when the environment holds `HQ_SIGNING_KEY` and the site is a
   registered producer. The run is red whenever a person must act.

Until the reconciling PR merges, `main` still holds the failed change, and **the next merge to
`main` deploys it again**. The revert is rebuilt from source. It is not the restored artifact, so
its own post-deploy check verifies it.

## Limits

- Native rollback cannot undo Durable Object migrations or restore deleted bindings (R2, KV,
  queues). The site's README says whether it has either.
- A Worker-scoped **Editor** token can also deploy arbitrary code to that Worker, and that code
  could read its Secrets Store bindings. That is why the credential job runs only this
  repository's pinned code, on a fresh GitHub-hosted VM, in a `main`-only environment.

## Adopt it

The site needs:

- a post-deploy smoke workflow whose smoke step writes the annotation above;
- Workers Builds connected to the repository: its check run (`build-check`) carries each version;
- a Worker-scoped `CF_ROLLBACK_TOKEN` in a `main`-only environment (Terraform plus the owner-run
  script, in glencoe-infra);
- a thin caller, **locked** in its policy contract, that runs on pushes to `main` and calls
  `workers-rollback.yml` and `workers-rollback-record.yml` pinned by SHA.

glencoe-web's `.github/workflows/rollback.yml` is the reference caller.

The org policy workflow skips its jobs in this repository (`policy.yml`), so
`workers-rollback-selftest.yml` also runs zizmor (the policy's pinned build and flags, pedantic)
and actionlint on these workflows. actionlint 1.7.12 ignores one message: it does not know the
`job.workflow_repository` and `job.workflow_sha` context yet.

```sh
python3 -I -m unittest discover -s workers-rollback/tests
```
