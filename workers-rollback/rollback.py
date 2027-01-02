#!/usr/bin/env -S python3 -I
"""Automated recovery of a Workers Builds site after a failed post-deploy smoke check (Phase 1: revert, no Cloudflare
credential).

Run only by .github/workflows/workers-rollback.yml and workers-rollback-record.yml in this repository, checked out at
the commit the site's locked caller pins (`tools-sha`), never from the site's repository: the commit that failed is
not trusted to decide or perform its own recovery. README.md in this folder has the design.

  wait    GitHub reads only, credential-free lane: the smoke run of the pushed commit, once it has completed
  assess  GitHub reads only: a confirmed FAIL of main's head with a verified parent (revert it), or the smoke PASS of
          a merged automatic revert (recovered), or the FAIL of one (escalate: never a revert of a revert)
  revert  with the recovery App's token: one commit on the failed commit whose tree is its first parent's, a PR, a
          check from Git that the PR is exactly that, then auto-merge, only while main requires pull requests, the
          revert branch is ruleset-guarded and the revert brings back no vulnerability; then it watches the PR
          until it merges, and escalates if it stalls, a check fails or its head moves
  record  the signed HQ fact, then the issue, for every stage, and the dependency-quarantine issue Renovate reads;
          at recovery, the timeline and an OSV check of what the revert reintroduced. Exits 1 whenever a person
          must act.
"""
from __future__ import annotations

import base64
import datetime
import hashlib
import hmac
import json
import os
import re
import sys
import time
import tomllib
import urllib.error
import urllib.parse
import urllib.request

SHA = re.compile(r"[0-9a-f]{40}")
UUID = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}")
# The line post-deploy-smoke annotates on its smoke job: the commit, the Workers version it checked, and the verdict.
NOTICE = re.compile(r"sha=([0-9a-f]{40}) version=(\S*) verdict=(PASS|FAIL)")
NOTICE_TITLE = "post-deploy-smoke"
PROBES = 3
QUARANTINE_DAYS = 30
OSV_BATCH = 1000  # OSV's querybatch limit
WAIT_POLLS, WAIT_PAUSE = 100, 30  # 50 minutes: the smoke job's own timeout is 35
HQ_URL = "https://hq-events.glencoetech.com/notify"
GH = "https://api.github.com"
BUILD_APP = "cloudflare-workers-and-pages"
VERSION_LINE = re.compile(r"^Version ID: *([0-9a-f-]{36})\s*$", re.M)
WORKFLOWS_DIR = ".github/workflows/"
COMPARE_FILES_CAP = 300  # GitHub's compare lists at most 300 files
WATCH_POLLS, WATCH_PAUSE = 60, 30  # 30 minutes for the revert PR's checks and merge
REVERT_WINDOW = datetime.timedelta(hours=6)  # at most one automatic revert per repository in this window
# A cancelled or stale run is usually superseded by a newer one not yet reported; a real stall hits the timeout.
BAD_CONCLUSIONS = {"failure", "timed_out", "action_required", "startup_failure"}
WATCH_RETRIES = 3  # consecutive unreadable polls before the watchdog gives up
TRANSIENT = re.compile(r"HTTP (?:5\d\d|429)\b|unreachable")
ADVISORY_MAX = 50  # advisory IDs per package in the fact
WRANGLER_FILES = ("wrangler.json", "wrangler.jsonc", "wrangler.toml")
# Configuration a revert cannot undo safely: Durable Object migrations and bindings to stored data.
STATEFUL_KEYS = ("migrations", "durable_objects", "d1_databases", "kv_namespaces", "r2_buckets", "queues",
                 "workflows", "vectorize", "hyperdrive")
QUARANTINE_LABEL = "dependency-quarantine"
# glencoe-hq-bot's deploy.rollback limits (src/events/rollback.ts).
REASON_MAX, FACT_MAX = 1000, 64 * 1024
LIST_MAX = {"dependency_changes": 1000, "quarantine": 100, "restored_vulnerabilities": 500}


class Stop(Exception):
    """Stop acting: `decision` is refuse (nothing to do) or escalate (a person must look)."""

    def __init__(self, decision: str, reason: str, **extra):
        super().__init__(reason)
        self.decision, self.reason, self.extra = decision, reason, extra


def client(base: str, token: str, opener=urllib.request.urlopen, extra: dict | None = None):
    """call(method, path, body=None) -> parsed JSON; raises RuntimeError on a non-2xx answer or no answer."""

    def call(method: str, path: str, body=None):
        req = urllib.request.Request(base + path, method=method,
                                     data=None if body is None else json.dumps(body).encode(),
                                     headers={"Authorization": f"Bearer {token}", "Accept": "application/json",
                                              "Content-Type": "application/json", **(extra or {})})
        try:
            with opener(req, timeout=30) as r:
                raw = r.read()
        except urllib.error.HTTPError as e:
            raise RuntimeError(f"{method} {path}: HTTP {e.code}") from None
        except urllib.error.URLError as e:
            raise RuntimeError(f"{method} {path}: unreachable ({e.reason})") from None
        return json.loads(raw or b"null")

    return call


def github(token: str, opener=urllib.request.urlopen):
    return client(GH + "/", token, opener, {"X-GitHub-Api-Version": "2022-11-28"})


def graphql(gh, query: str, variables: dict) -> dict:
    answer = gh("POST", "graphql", {"query": query, "variables": variables}) or {}
    if answer.get("errors"):
        raise RuntimeError(f"GraphQL: {'; '.join(str(e.get('message')) for e in answer['errors'])}")
    return answer.get("data") or {}


def smoke(gh, repo: str, run_id: int, job_name: str, step_name: str) -> dict:
    """The smoke STEP's conclusion in a run (never the run's), and the commit/version/verdict its job annotated."""
    jobs = (gh("GET", f"repos/{repo}/actions/runs/{run_id}/jobs?per_page=100") or {}).get("jobs") or []
    job = next((j for j in jobs if j.get("name") == job_name), None)
    if job is None:
        return {"step": None, "sha": None, "version": None, "verdict": None, "at": None}
    step = next((s for s in job.get("steps") or [] if s.get("name") == step_name), {})
    notes = gh("GET", f"repos/{repo}/check-runs/{job['id']}/annotations?per_page=100") or []
    found = [NOTICE.search(str(a.get("message"))) for a in notes if a.get("title") == NOTICE_TITLE]
    found = [m for m in found if m]
    sha, version, verdict = found[-1].groups() if found else (None, None, None)
    return {"step": step.get("conclusion"), "sha": sha, "version": version if UUID.fullmatch(version or "") else None,
            "verdict": verdict, "at": step.get("completed_at") or job.get("completed_at")}


def smoke_runs(gh, repo: str, workflow: str, sha: str) -> list:
    name = workflow.rsplit("/", 1)[-1]
    runs = (gh("GET", f"repos/{repo}/actions/workflows/{name}/runs?head_sha={sha}&event=push&per_page=20")
            or {}).get("workflow_runs") or []
    return sorted((r for r in runs if r.get("head_branch") == "main"), key=lambda r: r.get("id") or 0)


def wait(gh, repo: str, workflow: str, sha: str, sleep=time.sleep) -> dict:
    """The newest push run of the smoke workflow on `sha`, once completed. Raises Stop when none completes in time."""
    for i in range(WAIT_POLLS):
        runs = smoke_runs(gh, repo, workflow, sha)
        if runs and runs[-1].get("status") == "completed":
            return {"run_id": str(runs[-1]["id"]), "conclusion": str(runs[-1].get("conclusion"))}
        if i + 1 < WAIT_POLLS:
            sleep(WAIT_PAUSE)
    raise Stop("escalate", f"no completed {workflow.rsplit('/', 1)[-1]} run for {sha} after "
                           f"{WAIT_POLLS * WAIT_PAUSE // 60} minutes")


def build_run(gh, repo: str, sha: str, check: str) -> dict | None:
    """Cloudflare's own latest Workers Builds check run on `sha`: written by the Workers Builds app, never by a job of
    the site's, so no code in the failed commit can set it."""
    runs = (gh("GET", f"repos/{repo}/commits/{sha}/check-runs?check_name={urllib.parse.quote(check)}&per_page=100")
            or {}).get("check_runs") or []
    runs = sorted((r for r in runs if (r.get("app") or {}).get("slug") == BUILD_APP and r.get("name") == check),
                  key=lambda r: (str(r.get("started_at")), r.get("id") or 0))
    return runs[-1] if runs else None


def build_version(run: dict | None) -> str | None:
    """The version a successful build run reports, else None."""
    if not run or run.get("conclusion") != "success":
        return None
    m = VERSION_LINE.search(str((run.get("output") or {}).get("summary")))
    return m.group(1) if m else None


def marker(sha: str) -> str:
    """On the one issue for a failed commit: its presence means the commit was already handled."""
    return f"<!-- workers-rollback:{sha} -->"


def transient_marker(sha: str) -> str:
    """A different marker: a transient record must not count as this commit's one automatic recovery."""
    return f"<!-- workers-rollback-transient:{sha} -->"


def revert_marker(sha: str) -> str:
    """In the revert PR's body: names the failed commit it reverts."""
    return f"<!-- workers-rollback-revert:{sha} -->"


def revert_branch(sha: str) -> str:
    return f"revert/{sha[:12]}"


def bot_issues(gh, repo: str) -> list:
    """Every issue the job token opened, newest first, up to 1,000."""
    found: list = []
    page = 0
    while True:  # one exit path, bounded at 10 pages
        page += 1
        batch = gh("GET", f"repos/{repo}/issues?state=all&creator=github-actions%5Bbot%5D&per_page=100&page={page}") or []
        found += batch
        if len(batch) < 100 or page == 10:
            return found


def quarantine_marker(sha: str) -> str:
    return f"<!-- workers-rollback-quarantine:{sha} -->"


def contents(gh, repo: str, path: str, ref: str) -> str | None:
    """A file's text at `ref`, or None when it does not exist there."""
    try:
        answer = gh("GET", f"repos/{repo}/contents/{urllib.parse.quote(path)}?ref={ref}") or {}
    except RuntimeError as e:
        if "HTTP 404" in str(e):
            return None
        raise
    return base64.b64decode(answer.get("content") or "").decode("utf-8")


def jsonc(text: str):
    """JSON with comments and trailing commas (wrangler.jsonc). Raises ValueError on anything else."""
    out, i = [], 0
    while i < len(text):
        if text[i] == '"':
            j = i + 1
            while j < len(text) and text[j] != '"':
                j += 2 if text[j] == "\\" else 1
            out.append(text[i:j + 1])
            i = j + 1
        elif text.startswith("//", i):
            j = text.find("\n", i)
            i = len(text) if j < 0 else j
        elif text.startswith("/*", i):
            j = text.find("*/", i + 2)
            if j < 0:
                raise ValueError("unterminated comment")
            i = j + 2
        else:
            out.append(text[i])
            i += 1
    return json.loads(re.sub(r",(\s*[}\]])", r"\1", "".join(out)))


def stateful(text: str | None, path: str) -> dict:
    """The stateful part of a Wrangler configuration, top level and per environment."""
    if text is None:
        return {}
    cfg = tomllib.loads(text) if path.endswith(".toml") else jsonc(text)
    if not isinstance(cfg, dict):
        raise ValueError("not an object")
    envs = {"": cfg, **{f"env.{k}": e for k, e in (cfg.get("env") or {}).items() if isinstance(e, dict)}}
    return {f"{n}:{k}": c[k] for n, c in envs.items() for k in STATEFUL_KEYS if c.get(k) is not None}


def merged_revert(gh, repo: str, sha: str) -> dict | None:
    """The automatic revert PR whose merge `sha` is, if it is one: merged into main from a revert/ branch whose body
    names the failed commit. Whose PR it is (the App) is checked where the App's ID is known, in `record`."""
    for p in gh("GET", f"repos/{repo}/commits/{sha}/pulls") or []:
        body = str(p.get("body"))
        m = re.search(r"<!-- workers-rollback-revert:([0-9a-f]{40}) -->", body)
        head = p.get("head") or {}
        if (m and p.get("merged_at") and (p.get("base") or {}).get("ref") == "main"
                and head.get("ref") == revert_branch(m.group(1))):
            return {"failed": m.group(1), "pr": p.get("number"), "url": p.get("html_url"),
                    "opened_at": p.get("created_at"), "merged_at": p.get("merged_at"), "head": head.get("sha")}
    return None


def assess(gh, repo: str, run_id: int, cfg: dict) -> dict:
    """Decide from GitHub alone. Returns a verdict whose `decision` is rollback, recovered, refuse or escalate."""
    try:
        return _assess(gh, repo, run_id, cfg)
    except Stop as s:
        return {"decision": s.decision, "reason": s.reason, "smoke_run": run_id, **s.extra}


def _assess(gh, repo, run_id, cfg):
    run = gh("GET", f"repos/{repo}/actions/runs/{run_id}") or {}
    if (run.get("path") != cfg["workflow"] or run.get("event") != "push" or run.get("head_branch") != "main"
            or (run.get("repository") or {}).get("full_name") != repo or run.get("status") != "completed"):
        raise Stop("refuse", f"run {run_id} is not a completed push run of {cfg['workflow']} on main")
    sha = str(run.get("head_sha"))
    seen = smoke(gh, repo, run_id, cfg["job"], cfg["step"])
    revert = merged_revert(gh, repo, sha)
    if revert:
        return _assess_recovery(gh, repo, run_id, cfg, sha, seen, revert)
    if seen["step"] != "failure" or seen["verdict"] != "FAIL":
        raise Stop("refuse", f"the smoke step did not fail ({seen['step']}, verdict {seen['verdict']}): no regression")
    if seen["sha"] != sha:
        raise Stop("escalate", f"the smoke run annotated {seen['sha']}, not the run's commit {sha}", sha=sha)
    head = (gh("GET", f"repos/{repo}/commits/main") or {}).get("sha")
    if head != sha:
        raise Stop("refuse", f"stale: main is now {head}; its own check decides")
    parents = [p.get("sha") for p in (gh("GET", f"repos/{repo}/commits/{sha}") or {}).get("parents") or []]
    if not parents or not SHA.fullmatch(str(parents[0])):
        raise Stop("escalate", f"{sha} has no first parent to restore", sha=sha)
    parent = parents[0]
    done = next((i for i in bot_issues(gh, repo) if marker(sha) in str(i.get("body"))), None)
    if done:
        raise Stop("refuse", f"{sha} was already handled (issue #{done.get('number')}): one automatic recovery per commit")
    verified = next((ok for ok in (smoke(gh, repo, r.get("id"), cfg["job"], cfg["step"])
                                   for r in reversed(smoke_runs(gh, repo, cfg["workflow"], parent)))
                     if ok["step"] == "success" and ok["verdict"] == "PASS" and ok["sha"] == parent), None)
    if verified is None:
        raise Stop("escalate", f"the previous commit {parent} has no verified deploy", sha=sha, parent=parent)
    # Both versions come from Cloudflare's check runs, not from the annotations, which the smoke job's code can write.
    failed_run = build_run(gh, repo, sha, cfg["check"])
    failed, previous = build_version(failed_run), build_version(build_run(gh, repo, parent, cfg["check"]))
    if not failed or not previous:
        raise Stop("escalate", f"no successful Workers Build version for {sha if not failed else parent}",
                   sha=sha, parent=parent)
    for note, built, commit in ((seen["version"], failed, sha), (verified["version"], previous, parent)):
        if note and note != built:
            raise Stop("escalate", f"the smoke check of {commit} annotated version {note}; Cloudflare built {built}",
                       sha=sha, parent=parent)
    if previous == failed:
        raise Stop("escalate", f"the failed and the verified commit have the same version {previous}",
                   sha=sha, parent=parent)
    context = {"sha": sha, "parent": parent, "failed_version": failed, "previous_version": previous,
               "failed_deploy_at": failed_run.get("completed_at"), "detected_at": seen["at"]}
    # The recovery App holds no workflows permission: a revert touching workflow files could not be pushed.
    files = (gh("GET", f"repos/{repo}/compare/{parent}...{sha}") or {}).get("files") or []
    if len(files) >= COMPARE_FILES_CAP:
        raise Stop("escalate", f"{sha} changes {len(files)}+ files: too many to prove none is a workflow", **context)
    names = sorted({str(n) for f in files for n in (f.get("filename"), f.get("previous_filename")) if n})
    touched = [n for n in names if n.startswith(WORKFLOWS_DIR)]
    if touched:
        raise Stop("escalate", f"{sha} changes workflow files ({', '.join(touched)}): not reverted automatically",
                   **context)
    migrations = [n for n in names if n.startswith("migrations/") or "/migrations/" in n]
    if migrations:
        raise Stop("escalate", f"{sha} changes migrations ({', '.join(migrations[:10])}): a revert cannot undo them",
                   **context)
    for name in (n for n in names if n.rsplit("/", 1)[-1] in WRANGLER_FILES):
        try:
            changed = stateful(contents(gh, repo, name, parent), name) != stateful(contents(gh, repo, name, sha), name)
        except (ValueError, RuntimeError) as e:
            raise Stop("escalate", f"cannot read {name} to check its bindings: {e}", **context) from None
        if changed:
            raise Stop("escalate", f"{sha} changes Durable Object migrations or data bindings in {name}: a revert "
                                   "cannot undo them", **context)
    return {"decision": "rollback", "reason": "confirmed smoke FAIL of main's head", "smoke_run": run_id,
            "merge": len(parents) > 1, **context}


def _assess_recovery(gh, repo, run_id, cfg, sha, seen, revert):
    """The pushed commit is the merge of an automatic revert: its smoke verdict is the recovery verification."""
    failed = revert["failed"]
    failed_run = build_run(gh, repo, failed, cfg["check"])
    parents = [p.get("sha") for p in (gh("GET", f"repos/{repo}/commits/{failed}") or {}).get("parents") or []]
    detected = next((ok for ok in (smoke(gh, repo, r.get("id"), cfg["job"], cfg["step"])
                                   for r in reversed(smoke_runs(gh, repo, cfg["workflow"], failed)))
                     if ok["step"] == "failure" and ok["verdict"] == "FAIL"), {})
    deployed = build_run(gh, repo, sha, cfg["check"])
    # Auto-merge merges as the App that armed it; a person's merge means it was not armed (reporting only).
    merger = ((gh("GET", f"repos/{repo}/pulls/{revert['pr']}") or {}).get("merged_by") or {}).get("type")
    context = {"sha": failed, "parent": parents[0] if parents else None,
               "failed_version": build_version(failed_run), "previous_version": build_version(deployed),
               "failed_deploy_at": (failed_run or {}).get("completed_at"), "detected_at": detected.get("at"),
               "revert_pr": revert["pr"], "revert_url": revert["url"], "revert_head": revert["head"],
               "revert_opened_at": revert["opened_at"], "merged_at": revert["merged_at"],
               "auto_merge": "armed" if merger == "Bot" else "not_armed",
               "revert_merge_commit": sha, "deployed_at": (deployed or {}).get("completed_at"), "smoke_run": run_id}
    if seen["step"] == "success" and seen["verdict"] == "PASS" and seen["sha"] == sha:
        return {"decision": "recovered", "reason": f"the revert of {failed[:12]} deployed and passed its smoke check",
                "recovered_at": seen["at"], **context}
    if seen["step"] == "failure" and seen["verdict"] == "FAIL":
        return {"decision": "escalate", "stage": "recovery_failed", **context,
                "reason": f"the automatic revert of {failed[:12]} deployed and FAILED its smoke check: "
                          "no automatic revert of a revert"}
    # Superseded (main moved on before the verdict) or no verdict for another reason: never silently nothing.
    so_far = seconds_between(context["failed_deploy_at"], context["deployed_at"])
    return {"decision": "escalate", "stage": "escalated", **context,
            "reason": f"recovery unverified: the revert of {failed[:12]} deployed but its smoke run gave no verdict "
                      f"({seen['step']}; main may have moved on); failed deploy to the revert's deploy: "
                      f"{duration(so_far)}"}


def seconds_between(start, end) -> int | None:
    a, b = when(start), when(end)
    return int((b - a).total_seconds()) if a and b else None


def duration(seconds: int | None) -> str:
    return "unknown" if seconds is None else f"{seconds // 60} min {seconds % 60} s"


def tree_of(gh, repo: str, sha: str) -> str:
    return str(((gh("GET", f"repos/{repo}/git/commits/{sha}") or {}).get("tree") or {}).get("sha"))


def pure_revert(gh, repo: str, number: int, failed: str, parent_tree: str, app_id: str) -> str:
    """Proves from Git that PR `number` is exactly the automatic revert of `failed`, opened by the App. Returns its
    head commit; raises Stop otherwise."""
    pr = gh("GET", f"repos/{repo}/pulls/{number}") or {}
    head = str((pr.get("head") or {}).get("sha"))
    problems = []
    if (pr.get("base") or {}).get("ref") != "main" or (pr.get("head") or {}).get("ref") != revert_branch(failed):
        problems.append("its branches are not revert/<commit> into main")
    commits = gh("GET", f"repos/{repo}/pulls/{number}/commits?per_page=3") or []
    if [c.get("sha") for c in commits] != [head]:
        problems.append(f"it has {len(commits)} commits, not exactly one")
    commit = gh("GET", f"repos/{repo}/git/commits/{head}") or {}
    if [p.get("sha") for p in commit.get("parents") or []] != [failed]:
        problems.append(f"its commit's parent is not {failed}")
    if (commit.get("tree") or {}).get("sha") != parent_tree:
        problems.append("its tree is not the failed commit's first parent's tree")
    opener = ((gh("GET", f"repos/{repo}/issues/{number}") or {}).get("performed_via_github_app") or {}).get("id")
    if str(opener) != str(app_id):
        problems.append(f"it was opened by App {opener}, not the recovery App {app_id}")
    if problems:
        raise Stop("escalate", f"PR #{number} is not a pure revert of {failed[:12]}: {'; '.join(problems)}")
    return head


def has_rule(gh, repo: str, branch: str, kind: str) -> bool:
    """Live: the branch's active rules include one of `kind`."""
    rules = gh("GET", f"repos/{repo}/rules/branches/{urllib.parse.quote(branch, safe='')}") or []
    return any(r.get("type") == kind for r in rules)


def recent_revert(gh, repo: str, now: datetime.datetime) -> dict | None:
    """An automatic revert PR opened in the last REVERT_WINDOW, if any."""
    for p in gh("GET", f"repos/{repo}/pulls?state=all&sort=created&direction=desc&per_page=50") or []:
        opened = when(p.get("created_at"))
        if (opened and now - opened < REVERT_WINDOW and str((p.get("head") or {}).get("ref")).startswith("revert/")
                and "<!-- workers-rollback-revert:" in str(p.get("body"))):
            return p
    return None


def reintroduced(post, restored: str, failed: str) -> list[dict]:
    """OSV findings for the package versions `restored` installs that `failed` did not: what a revert brings back."""
    return osv(post, set(lock_entries(restored).values()) - set(lock_entries(failed).values()))


def required_checks(gh, repo: str) -> set[str]:
    """The status checks main's rulesets require: the only ones that can stop auto-merge."""
    rules = gh("GET", f"repos/{repo}/rules/branches/main") or []
    return {str(c.get("context")) for r in rules if r.get("type") == "required_status_checks"
            for c in (r.get("parameters") or {}).get("required_status_checks") or []}


def failing_checks(gh, repo: str, sha: str, required: set[str]) -> list[str]:
    """The required checks and statuses on `sha` whose latest result failed. With no required status check (a ruleset's
    required workflow is not one), every failing check counts."""
    latest: dict = {}
    for r in (gh("GET", f"repos/{repo}/commits/{sha}/check-runs?per_page=100") or {}).get("check_runs") or []:
        if r.get("id", 0) >= latest.get(r.get("name"), {}).get("id", -1):
            latest[r.get("name")] = r
    bad = [str(n) for n, r in latest.items() if r.get("status") == "completed" and r.get("conclusion") in BAD_CONCLUSIONS]
    statuses = (gh("GET", f"repos/{repo}/commits/{sha}/status") or {}).get("statuses") or []
    bad += [str(s.get("context")) for s in statuses if s.get("state") in ("failure", "error")]
    return sorted(b for b in bad if b in required or not required)


ARM = ("mutation($id: ID!, $head: GitObjectID!) { enablePullRequestAutoMerge(input: "
       "{pullRequestId: $id, mergeMethod: SQUASH, expectedHeadOid: $head}) { pullRequest { number } } }")
DISARM = "mutation($id: ID!) { disablePullRequestAutoMerge(input: {pullRequestId: $id}) { pullRequest { number } } }"


def watch(gh, app, repo: str, number: int, node_id: str, head: str, armed: dict, sleep=time.sleep) -> dict:
    """Until the armed revert merges: escalate when it stalls, is closed, loses auto-merge, fails a required check, or
    its head moves from the proven commit (then auto-merge is disarmed first). A transient API error is retried; when
    the PR cannot be read, the escalation still carries the armed PR."""
    off = misses = 0
    required = None
    for i in range(WATCH_POLLS):
        try:
            pr = gh("GET", f"repos/{repo}/pulls/{number}") or {}
            if required is None:
                required = required_checks(gh, repo)
            failed = [] if pr.get("merged") or pr.get("state") != "open" else failing_checks(gh, repo, head, required)
        except RuntimeError as e:
            misses += 1
            if misses >= WATCH_RETRIES or not TRANSIENT.search(str(e)):
                raise Stop("escalate", f"revert PR #{number} could not be watched ({e}); auto-merge is still "
                                       f"{armed['auto_merge']}, so it may still merge and recover by itself",
                           **armed) from None
            sleep(WATCH_PAUSE)
            continue
        misses = 0
        now_head = (pr.get("head") or {}).get("sha")
        if pr.get("merged"):
            if now_head != head:
                raise Stop("escalate", f"PR #{number} merged at {now_head}, not the proven {head}", **armed)
            return {"merged_at": pr.get("merged_at"), "revert_merge_commit": pr.get("merge_commit_sha")}
        if pr.get("state") != "open":
            raise Stop("escalate", f"revert PR #{number} was closed without merging", **armed)
        if now_head != head:
            try:
                graphql(app, DISARM, {"id": node_id})
                state, done = "not_armed", "auto-merge disarmed"
            except RuntimeError as e:
                state, done = "armed", f"auto-merge could NOT be disarmed ({e})"
            raise Stop("escalate", f"revert PR #{number} was pushed to after it was proven (now {now_head}): {done}",
                       **{**armed, "auto_merge": state})
        off = off + 1 if pr.get("auto_merge") is None else 0
        if off >= 2:
            raise Stop("escalate", f"auto-merge was turned off on revert PR #{number}",
                       **{**armed, "auto_merge": "not_armed"})
        if failed:
            raise Stop("escalate", f"revert PR #{number} will not merge by itself: {'required ' if required else 'check '}{', '.join(failed[:10])} "
                                   "failed", **armed)
        if i + 1 < WATCH_POLLS:
            sleep(WATCH_PAUSE)
    raise Stop("escalate", f"revert PR #{number} has not merged within {WATCH_POLLS * WATCH_PAUSE // 60} minutes; "
                           "auto-merge is still armed, so it may still merge and recover by itself", **armed)


def revert(gh, app, repo: str, v: dict, app_id: str, run_url: str, post, raw, now: datetime.datetime,
           sleep=time.sleep, on_armed=lambda armed: None) -> dict:
    """Open the pure revert of the failed commit with the App's token `app`, prove it from Git with `gh`, then arm
    auto-merge only while main requires pull requests, the revert branch is guarded and the revert brings back no
    vulnerability; then watch it merge. Every required check still runs on the PR; nothing bypasses."""
    sha, parent = v["sha"], v["parent"]
    head = (gh("GET", f"repos/{repo}/commits/main") or {}).get("sha")
    if head != sha:
        raise Stop("refuse", f"stale at action time: main is now {head}")
    recent = recent_revert(gh, repo, now)
    if recent:
        raise Stop("escalate", f"an automatic revert already ran at {recent.get('created_at')} (PR "
                               f"#{recent.get('number')}): at most one per {int(REVERT_WINDOW.total_seconds() // 3600)} "
                               "hours per repository")
    branch = revert_branch(sha)
    try:
        gh("GET", f"repos/{repo}/git/ref/heads/{branch}")
    except RuntimeError as e:
        if "HTTP 404" not in str(e):
            raise Stop("escalate", f"cannot check for an existing {branch}: {e}") from None
    else:
        raise Stop("escalate", f"{branch} already exists: not opening a second revert")
    # What the policy's vulnerability gate would refuse on the revert PR, known before anything is opened.
    try:
        brought_back = reintroduced(post, raw(parent), raw(sha))
        unsafe = (f"the revert reintroduces {len(brought_back)} vulnerable package(s) ("
                  + ", ".join(f"{x['name']}@{x['version']}" for x in brought_back[:5])
                  + "): the policy's vulnerability gate would refuse it") if brought_back else ""
    except (RuntimeError, ValueError) as e:
        brought_back, unsafe = [], f"the vulnerability check of the revert could not run ({e}): its safety is unknown"
    parent_tree = tree_of(gh, repo, parent)
    subject = str((gh("GET", f"repos/{repo}/git/commits/{sha}") or {}).get("message", "")).split("\n", 1)[0]
    try:
        commit = app("POST", f"repos/{repo}/git/commits", {
            "message": f'Revert "{subject}"\n\nThis reverts commit {sha}: its deploy failed the post-deploy smoke '
                       f"check.\nAutomated recovery: {run_url}", "tree": parent_tree, "parents": [sha]}) or {}
        app("POST", f"repos/{repo}/git/refs", {"ref": f"refs/heads/{branch}", "sha": commit.get("sha")})
        pr = app("POST", f"repos/{repo}/pulls", {
            "title": f"Revert {sha[:12]}: {subject}"[:250], "head": branch, "base": "main", "body": "\n".join([
                revert_marker(sha), f"Automatic revert of `{sha}`, whose deploy failed its post-deploy smoke check "
                f"({run_url}).", "", "One commit on the failed commit, whose tree is its first parent's. It merges "
                "through every required check; nothing bypasses them."])}) or {}
    except RuntimeError as e:
        raise Stop("escalate", f"the revert PR could not be opened: {e}") from None
    number = pr.get("number")
    opened = {"revert_pr": number, "revert_url": pr.get("html_url"), "revert_opened_at": pr.get("created_at"),
              "reintroduced": brought_back}
    try:
        checked = pure_revert(gh, repo, number, sha, parent_tree, app_id)
    except Stop as s:
        raise Stop("escalate", f"{s.reason}; auto-merge not armed", **opened, auto_merge="not_armed") from None
    problems = [unsafe] if unsafe else []
    if not has_rule(gh, repo, "main", "pull_request"):
        problems.append("main has no pull-request rule (glencoe-infra#692 not applied)")
    if not has_rule(gh, repo, branch, "update"):
        problems.append(f"no ruleset restricts updates to {branch} (glencoe-infra)")
    if problems:
        raise Stop("escalate", f"{'; '.join(problems)}: auto-merge not armed; a person merges or closes PR #{number}",
                   **opened, auto_merge="not_armed")
    try:
        graphql(app, ARM, {"id": pr.get("node_id"), "head": checked})
    except RuntimeError as e:
        raise Stop("escalate", f"auto-merge could not be armed on PR #{number}: {e}", **opened,
                   auto_merge="not_armed") from None
    armed = {**opened, "revert_head": checked, "auto_merge": "armed"}
    on_armed(armed)
    return {**armed, **watch(gh, app, repo, number, pr.get("node_id"), checked, armed, sleep)}


def lock_entries(text: str) -> dict[str, tuple[str, str]]:
    """Every installed copy in a package-lock v2/v3, nested ones included: path -> (name, version)."""
    out = {}
    for path, p in (json.loads(text).get("packages") or {}).items():
        if "node_modules/" in path and isinstance(p, dict) and p.get("version") and not p.get("link"):
            out[path] = (path.rsplit("node_modules/", 1)[1], str(p["version"]))
    return out


def dep_changes(before: str, after: str) -> list[dict]:
    """Each lockfile path whose version the failed commit changed; `direct` for the root's own dependencies."""
    a, b = lock_entries(before), lock_entries(after)
    root = (json.loads(after).get("packages") or {}).get("") or {}
    top = set(root.get("dependencies") or {}) | set(root.get("devDependencies") or {})
    changed = []
    for path in sorted(set(a) | set(b)):
        old, new = (a.get(path) or (None, None))[1], (b.get(path) or (None, None))[1]
        if old != new:
            name = (b.get(path) or a.get(path))[0]
            changed.append({"path": path, "name": name, "from": old, "to": new,
                            "direct": path == f"node_modules/{name}" and name in top})
    return changed


def quarantine(changes: list[dict], evidence: str, today: datetime.date) -> list[dict]:
    """glencoe-tech/renovate quarantine.json entries for each direct dependency the failed commit upgraded."""
    expires = (today + datetime.timedelta(days=QUARANTINE_DAYS)).isoformat()
    return [{"datasource": "npm", "packageName": c["name"], "versions": [c["to"]],
             "reason": "the site failed its post-deploy smoke check after this upgrade and was reverted",
             "evidence": evidence, "addedBy": "github-actions[bot]", "added": today.isoformat(), "expires": expires}
            for c in changes if c["direct"] and c["to"]]


def osv(post, pairs: set[tuple[str, str]]) -> list[dict]:
    """OSV findings for each (name, version). An outage raises, never passes."""
    ordered = sorted(pairs)
    found = []
    for i in range(0, len(ordered), OSV_BATCH):
        chunk = ordered[i:i + OSV_BATCH]
        answer = post({"queries": [{"package": {"ecosystem": "npm", "name": n}, "version": v} for n, v in chunk]})
        results = answer.get("results") or []
        if len(results) != len(chunk):
            raise RuntimeError(f"OSV answered {len(results)} results for {len(chunk)} queries")
        found += [{"name": n, "version": v, "ids": sorted(x.get("id") for x in r.get("vulns") or [])}
                  for (n, v), r in zip(chunk, results) if r.get("vulns")]
    return found


def osv_post(opener=urllib.request.urlopen):
    def post(body):
        req = urllib.request.Request("https://api.osv.dev/v1/querybatch", data=json.dumps(body).encode(),
                                     method="POST", headers={"Content-Type": "application/json"})
        try:
            with opener(req, timeout=60) as r:
                return json.loads(r.read())
        except (urllib.error.URLError, ValueError) as e:
            raise RuntimeError(f"OSV querybatch failed: {e}") from None
    return post


def owner_command(repo: str, sha: str, merge: bool) -> str:
    """The fallback when automation cannot open the revert: one command from the owner's clone."""
    short = sha[:12]
    mainline = "-m 1 " if merge else ""
    branch = f"manual-revert/{short}"  # never revert/: that ruleset admits only the recovery App
    return (f"git fetch origin main && git switch -c {branch} origin/main && "
            f"git revert --no-edit {mainline}{sha} && git push -u origin {branch} && "
            f"gh pr create -R {repo} --base main --head {branch} --fill")


def sign(secret: str, ts: str, body: str) -> str:
    return "sha256=" + hmac.new(secret.encode(), f"{ts}.{body}".encode(), hashlib.sha256).hexdigest()


def send_fact(secret: str, fact: dict, now: datetime.datetime, producer: str, opener=urllib.request.urlopen) -> int:
    body = json.dumps(fact, sort_keys=True)
    ts = str(int(now.timestamp()))
    req = urllib.request.Request(HQ_URL, data=body.encode(), method="POST", headers={
        "Content-Type": "application/json", "X-HQ-Producer": producer, "X-HQ-Timestamp": ts,
        "X-HQ-Signature-256": sign(secret, ts, body)})
    try:
        with opener(req, timeout=30) as r:
            return r.status
    except urllib.error.HTTPError as e:
        return e.code
    except urllib.error.URLError:
        return 0


def when(text) -> datetime.datetime | None:
    try:
        return datetime.datetime.fromisoformat(str(text).replace("Z", "+00:00"))
    except ValueError:
        return None


def outcome(e: dict) -> tuple[str, str]:
    """(stage, why) from the verdict and the later jobs' results."""
    v = e["verdict"]
    decision = v.get("decision", "refuse")
    if decision in ("refuse", "recovered"):
        return decision, v.get("reason", "")
    if decision != "rollback":
        return v.get("stage") or "escalated", v.get("reason", "")
    passes = int(e.get("passes") or 0)
    if passes == PROBES:
        return "transient", f"all {PROBES} re-probes passed"
    if passes:
        return "escalated", f"flapping: {passes} of {PROBES} re-probes passed; no automatic revert"
    if e.get("revert_status") == "merged" and e.get("revert_pr"):
        return "revert_opened", (f"revert PR #{e.get('revert_pr')} merged once every required check passed; its "
                                 "deploy's smoke check verifies the recovery")
    if e.get("revert_status") == "refused":
        return "refuse", e.get("revert_reason") or "the revert was refused"
    return "escalated", e.get("revert_reason") or (
        "the revert job did not run or did not finish: a crash, a timeout, or GitHub-hosted runners stopped "
        "(an exhausted Actions allowance stops them without a message)")


def fact_of(repo: str, e: dict, stage: str, why: str, changes, vulns, entries) -> dict:
    """The deploy.rollback fact (glencoe-hq-bot's contract): every field present, null when unknown, within its
    limits; what does not fit is counted in the reason."""
    v = e["verdict"]
    get = lambda k: e.get(k) or v.get(k) or None  # noqa: E731 - the job's value first, then the assessment's
    timeline = {k: get(k) for k in ("failed_deploy_at", "detected_at", "revert_opened_at", "merged_at", "deployed_at",
                                    "recovered_at")}
    seconds = seconds_between(timeline["failed_deploy_at"], timeline["recovered_at"]) if stage == "recovered" else None
    f = {"event": "deploy.rollback", "repository": repo, "stage": stage, "reason": why, "run_url": e["run_url"],
         "commit": v.get("sha"), "restored_commit": v.get("parent"), "failed_version": v.get("failed_version"),
         "previous_version": v.get("previous_version"), "revert_pr": get("revert_url"),
         "revert_merge_commit": get("revert_merge_commit"), "auto_merge": get("auto_merge"),
         "timeline": timeline, "recovery_seconds": seconds, "dependency_changes": list(changes),
         "quarantine": list(entries), "restored_vulnerabilities": list(vulns)}
    # HQ takes a revert PR and its auto-merge state together, or neither.
    f["auto_merge"] = None if f["revert_pr"] is None else (f["auto_merge"] or "not_armed")
    left = []
    cut_ids = sum(max(0, len(x["ids"]) - ADVISORY_MAX) for x in f["restored_vulnerabilities"])
    if cut_ids:
        f["restored_vulnerabilities"] = [{**x, "ids": x["ids"][:ADVISORY_MAX]} for x in f["restored_vulnerabilities"]]
        left.append(f"{cut_ids} more advisory IDs not listed")
    for key, limit in LIST_MAX.items():
        if len(f[key]) > limit:
            left.append(f"{len(f[key]) - limit} more {key.replace('_', ' ')} not listed")
            f[key] = f[key][:limit]
    while len(json.dumps(f)) > FACT_MAX - 200 and f["dependency_changes"]:
        cut = max(1, len(f["dependency_changes"]) // 2)
        left.append(f"{cut} more dependency changes not listed (size)")
        f["dependency_changes"] = f["dependency_changes"][:-cut]
    reason = (str(why).strip() or "no reason recorded") + (f" ({'; '.join(left)})" if left else "")
    f["reason"] = reason if len(reason) <= REASON_MAX else reason[:REASON_MAX - 1] + "…"
    return f


HEADLINES = {
    "revert_opened": "Recovering: the revert merged after every required check; its deploy is being verified",
    "recovered": "Recovered: the revert deployed and passed its smoke check",
    "escalated": "A person must act: automatic recovery stopped",
    "recovery_failed": "A person must act: the automatic revert deployed and failed too",
}


def issue_text(repo: str, f: dict, stage: str, why: str, merge: bool) -> list[str]:
    t = f["timeline"]
    lines = [f"**{HEADLINES[stage]}.** {why}", "", f"- run: {f['run_url']}",
             f"- failed commit: `{f['commit']}` (Workers version `{f['failed_version']}`)",
             f"- restored tree: `{f['restored_commit']}` (Workers version `{f['previous_version']}`; a fresh build "
             "of the reverted tree, not the previously deployed artifact)",
             f"- revert PR: {f['revert_pr'] or 'none'}; auto-merge: {f['auto_merge'] or 'n/a'}",
             "- timeline: " + ", ".join(f"{k} {t[k] or 'n/a'}" for k in t)]
    if f["recovery_seconds"] is not None:
        lines.append(f"- **recovery time: {duration(f['recovery_seconds'])}** (failed deploy to smoke PASS)")
    if stage == "escalated" and f["auto_merge"] == "armed":
        lines += ["", "Auto-merge is still armed: the revert may still merge after this and recover by itself. "
                  "Its merge runs this flow again, which records the recovery or the failure. Close the PR to stop it."]
    if stage == "escalated" and f["commit"] and not f["revert_pr"]:
        lines += ["", "**Urgent:** production still serves the failed change. Revert it from your clone, then merge "
                  "the PR through the normal queue:", "", "```sh", owner_command(repo, f["commit"], merge), "```"]
    if f["dependency_changes"]:
        lines += ["", "Lockfile changes in the failed commit:", ""] + [
            f"- `{c['path']}` {c['from']} -> {c['to']}{' (direct)' if c['direct'] else ''}"
            for c in f["dependency_changes"][:50]]
    if f["restored_vulnerabilities"]:
        lines += ["", f"**The revert reintroduces {len(f['restored_vulnerabilities'])} vulnerable package(s):**", ""] + [
            f"- {x['name']}@{x['version']}: {', '.join(x['ids'])}" for x in f["restored_vulnerabilities"][:50]]
    return lines


def quarantine_text(repo: str, sha: str, entries: list[dict], changes: list[dict], run_url: str) -> str:
    transitive = sorted({f"{c['name']}@{c['to']}" for c in changes if not c["direct"] and c["to"]})
    lines = [quarantine_marker(sha), f"**Dependency quarantine** after the failed deploy of `{sha}` ({run_url}).", "",
             "Recorded; enforced once the Renovate reader lands (glencoe-tech/renovate#58). From then, Renovate "
             f"reads open `{QUARANTINE_LABEL}` issues that github-actions[bot] opened in {repo} and offers none of "
             f"these versions to {repo} (this repository only) until each entry expires. Close this issue to lift it "
             "early.", "", "```json quarantine", json.dumps({"entries": entries}, indent=2), "```"]
    if transitive:
        lines += ["", "Not enforced: transitive versions the failed commit installed. Renovate does not update them "
                  "directly, so a package rule cannot hold them; lockfile maintenance can bring them back: "
                  + ", ".join(transitive[:50])]
    return "\n".join(lines)


def quarantine_issue(gh, repo: str, sha: str, entries, changes, run_url: str, issues: list) -> str | None:
    """Opens the one quarantine issue for `sha`. Returns a problem, or None."""
    if not entries or any(quarantine_marker(sha) in str(i.get("body")) for i in issues):
        return None
    try:  # GitHub drops an unknown label from a new issue, so make sure it exists; 422 means it does
        gh("POST", f"repos/{repo}/labels", {"name": QUARANTINE_LABEL, "color": "B60205",
                                           "description": "Versions Renovate must not offer (workers-rollback)"})
    except RuntimeError as e:
        if "HTTP 422" not in str(e):
            raise
    made = gh("POST", f"repos/{repo}/issues", {
        "title": f"[dependency quarantine] {', '.join(e['packageName'] + '@' + e['versions'][0] for e in entries)}"[:250],
        "body": quarantine_text(repo, sha, entries, changes, run_url), "labels": [QUARANTINE_LABEL]}) or {}
    if QUARANTINE_LABEL not in [str(label.get("name")) for label in made.get("labels") or []]:
        return f"the quarantine issue {made.get('html_url')} has no {QUARANTINE_LABEL} label: Renovate will not read it"
    return None


def confirm_recovery(gh, repo: str, v: dict, app_id: str) -> str | None:
    """At recovery, the merged PR must still be the App's pure revert. Returns a problem, or None."""
    if not app_id:
        return "the recovery App's ID is not provisioned: the merged revert's author cannot be checked"
    try:
        pure_revert(gh, repo, v["revert_pr"], v["sha"], tree_of(gh, repo, v["parent"]), app_id)
    except Stop as s:
        return s.reason
    return None


def deliver(hq_key: str, f: dict, now, producer: str, out) -> int | None:
    """The HQ fact, first and on its own: a failure here never stops the issue."""
    if not hq_key:
        out("::warning::no HQ signing key: no HQ fact sent; the issue is the record")
        return None
    if not SHA.fullmatch(str(f["commit"])):
        out("::warning::no failed commit known: HQ takes no fact without one; the issue is the record")
        return None
    try:
        sent = send_fact(hq_key, f, now, producer)
    except Exception as e:  # noqa: BLE001 - the issue must still be written
        out(f"::error::HQ fact not sent: {e}")
        return 0
    out(f"HQ fact: {sent}")
    return sent


def record(gh, raw, post, repo: str, e: dict, now: datetime.datetime, hq_key: str, producer: str, app_id: str = "",
           out=print) -> int:
    stage, why = outcome(e)
    v = e["verdict"]
    out(f"{stage}: {why}")
    if stage == "refuse":
        return 0
    problems = []
    if stage == "recovered":
        problem = confirm_recovery(gh, repo, v, app_id)
        if problem:
            stage, why = "escalated", f"the site passes again, but {problem}"
    changes, entries = [], []
    vulns = list(e.get("reintroduced") or [])
    confirmed = stage != "transient" and not int(e.get("passes") or 0)
    if confirmed and v.get("sha") and v.get("parent"):
        try:
            failed_lock = raw(v["sha"])
            changes = dep_changes(raw(v["parent"]), failed_lock)
            # Quarantine only what a merged revert took out: an escalation reverted nothing.
            if e.get("revert_merge_commit") or v.get("revert_merge_commit"):
                entries = quarantine(changes, e["run_url"], now.date())
            if stage == "recovered":
                vulns = reintroduced(post, raw(v["revert_merge_commit"]), failed_lock)
        except (RuntimeError, ValueError) as err:
            problems.append(f"lockfile or OSV check failed: {err}")
            if stage == "recovered":
                took = seconds_between(v.get("failed_deploy_at"), v.get("recovered_at"))
                stage, why = "escalated", (f"recovered in {duration(took)}, but what the revert reintroduced is "
                                           f"unknown (the vulnerability check could not run: {err}); not healthy")
    f = fact_of(repo, e, stage, why, changes, vulns, entries)
    out(json.dumps(f, indent=2, sort_keys=True))
    sent = deliver(hq_key, f, now, producer, out)
    sha = str(v.get("sha") or "")
    try:
        issues = bot_issues(gh, repo)
        if stage == "transient":
            if any(transient_marker(sha) in str(i.get("body")) for i in issues):
                out(f"transient failure of {sha} already recorded")
            else:
                made = gh("POST", f"repos/{repo}/issues", {
                    "title": f"[low priority] {repo.split('/')[1]} {sha[:12]}: transient post-deploy smoke failure"[:250],
                    "body": "\n".join([transient_marker(sha), f"**Low priority, no action taken**: {why}.", "",
                                       f"- run: {e['run_url']}",
                                       f"- commit: `{sha}` (Workers version `{v.get('failed_version')}`)", "",
                                       "Nothing was reverted. Repeated transient failures point at a flaky check or "
                                       "an unstable dependency: look if this recurs."])}) or {}
                out(f"issue: {made.get('html_url')}")
            return 0
        existing = next((i for i in issues if sha and marker(sha) in str(i.get("body"))), None)
        text = "\n".join(issue_text(repo, f, stage, f["reason"], bool(v.get("merge"))))
        if existing:
            gh("POST", f"repos/{repo}/issues/{existing['number']}/comments", {"body": text})
            if stage == "recovered":
                gh("PATCH", f"repos/{repo}/issues/{existing['number']}", {"state": "closed"})
            out(f"issue: {existing.get('html_url')} (updated)")
        else:
            made = gh("POST", f"repos/{repo}/issues", {
                "title": f"[{stage.replace('_', ' ')}] {repo.split('/')[1]} {sha[:12]}: {why}"[:250],
                "body": "\n".join([marker(sha), text])}) or {}
            out(f"issue: {made.get('html_url')}")
        problem = quarantine_issue(gh, repo, sha, f["quarantine"], changes, e["run_url"], issues)
        if problem:
            problems.append(problem)
    except RuntimeError as err:
        problems.append(f"the issue could not be written: {err}")
    for p in problems:
        out(f"::error::{p}")
    if vulns:
        out(f"::error::the revert reintroduces {len(vulns)} vulnerable package(s)")
    # Green only when automation has finished its part cleanly and HQ has the fact.
    return 0 if stage in ("revert_opened", "recovered") and sent == 200 and not vulns and not problems else 1


def output(values: dict, env) -> None:
    path = env.get("GITHUB_OUTPUT")
    if path:
        with open(path, "a", encoding="utf-8") as f:
            for k, val in values.items():
                f.write(f"{k}={val if isinstance(val, str) else json.dumps(val, sort_keys=True)}\n")


def need(env, name: str) -> str:
    value = env.get(name)
    if not value:
        raise SystemExit(f"{name} is required")
    return value


FALLBACK = ("the rollback run did not complete (the wait timed out, or a job crashed or did not start): the deploy's "
            "health is unknown")
NOT_PROVISIONED = ("revert identity not provisioned: RECOVERY_APP_ID, RECOVERY_APP_CLIENT_ID or RECOVERY_APP_KEY is "
                   "missing from the environment")


def main(argv, env=os.environ, make_gh=github, post=None, now=None, out=print, sleep=time.sleep) -> int:
    fixed = now
    now = now or datetime.datetime.now(datetime.timezone.utc)
    cmd = argv[0] if argv else ""
    repo = need(env, "REPO")
    if not re.fullmatch(r"[\w.-]+/[\w.-]+", repo):
        raise SystemExit("REPO must be owner/name")
    gh = make_gh(need(env, "GH_TOKEN"))
    if cmd == "wait":
        run_id = env.get("RUN_ID") or ""
        if run_id:  # an operator named the run: the assessment re-checks everything about it
            if not re.fullmatch(r"[0-9]{1,20}", run_id):
                raise SystemExit("RUN_ID must be a run ID")
            found = {"run_id": run_id, "conclusion": "dispatched"}
        else:
            sha = need(env, "SHA")
            if not SHA.fullmatch(sha):
                raise SystemExit("SHA must be a commit SHA")
            try:
                found = wait(gh, repo, need(env, "SMOKE_WORKFLOW"), sha, sleep)
            except Stop as s:
                out(f"::error::{s.reason}")
                return 1
        out(f"smoke run {found['run_id']}: {found['conclusion']}")
        output(found, env)
        return 0
    if cmd == "assess":
        run_id = need(env, "RUN_ID")
        if not re.fullmatch(r"[0-9]{1,20}", run_id):
            raise SystemExit("RUN_ID must be a run ID")
        cfg = {"workflow": need(env, "SMOKE_WORKFLOW"), "job": need(env, "SMOKE_JOB"), "step": need(env, "SMOKE_STEP"),
               "check": need(env, "BUILD_CHECK")}
        v = assess(gh, repo, int(run_id), cfg)
        out(json.dumps(v, sort_keys=True))
        output({"decision": v["decision"], "verdict": v}, env)
        return 0
    run_url = need(env, "RUN_URL")
    lockfile = env.get("LOCKFILE") or "package-lock.json"

    def raw(ref):
        text = contents(gh, repo, lockfile, ref)
        return '{"packages": {}}' if text is None else text

    if cmd == "revert":
        v = json.loads(need(env, "VERDICT"))
        app_id, token = env.get("APP_ID") or "", env.get("APP_TOKEN") or ""
        if not (app_id and token):
            out(f"::error::{NOT_PROVISIONED}")
            output({"status": "escalated", "reason": NOT_PROVISIONED}, env)
            return 0
        def on_armed(armed):  # HQ hears of the armed revert now, not only once it merges or stalls
            f = fact_of(repo, {"verdict": v, "run_url": run_url, **armed}, "revert_opened",
                        f"revert PR #{armed['revert_pr']} is armed: it merges once every required check passes, and "
                        "this run watches it", [], [], [])
            deliver(env.get("HQ_SIGNING_KEY", ""), f, fixed or datetime.datetime.now(datetime.timezone.utc),
                    env.get("HQ_PRODUCER") or repo.split("/")[1], out)

        try:
            r = revert(gh, make_gh(token), repo, v, app_id, run_url, post or osv_post(), raw, now, sleep, on_armed)
        except Stop as s:
            out(f"{s.decision}: {s.reason}")
            output({"status": "refused" if s.decision == "refuse" else "escalated", "reason": s.reason,
                    "details": s.extra}, env)
            return 0
        out(f"revert PR #{r['revert_pr']} merged at {r['merged_at']}")
        output({"status": "merged", "reason": "", "details": r}, env)
        return 0
    if cmd == "record":
        v = json.loads(env.get("VERDICT") or "null") or {
            "decision": "escalate", "reason": FALLBACK,
            **({"sha": env["SHA"]} if SHA.fullmatch(env.get("SHA") or "") else {})}
        details = json.loads(env.get("REVERT_DETAILS") or "{}")
        e = {"verdict": v, "run_url": run_url, "passes": env.get("PASSES"), "revert_status": env.get("REVERT_STATUS"),
             "revert_reason": env.get("REVERT_REASON"), **(details if isinstance(details, dict) else {})}
        return record(gh, raw, post or osv_post(), repo, e, now, env.get("HQ_SIGNING_KEY", ""),
                      env.get("HQ_PRODUCER") or repo.split("/")[1], env.get("APP_ID", ""), out)
    raise SystemExit(f"unknown command {cmd!r}")


if __name__ == "__main__":  # pragma: no cover
    sys.exit(main(sys.argv[1:]))
