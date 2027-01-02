#!/usr/bin/env -S python3 -I
"""Automated native rollback of a Workers Builds site after a failed post-deploy smoke check.

Run only by .github/workflows/workers-rollback.yml and workers-rollback-record.yml in this repository, from the
commit those workflows were called at (`job.workflow_sha`), never from the site's repository: the commit that failed
is not trusted to decide or perform its own rollback. README.md in this folder has the design.

  wait     GitHub reads only, credential-free lane: the smoke run of the pushed commit, once it has completed
  assess   GitHub reads only: is this a confirmed FAIL of main's head, with a verified previous version to restore?
  restore  with the Worker-scoped Cloudflare token: re-check, then deploy the previous version at 100%, never `force`
  record   one issue for the owner (the reconciling revert as one command, quarantine entries), an OSV check of the
           restored lockfile, the HQ fact when a signing key is present. Exits 1 whenever a person must act.

Every input is a value read back from the API; the caller names only the smoke run.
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
import urllib.error
import urllib.parse
import urllib.request

SHA = re.compile(r"[0-9a-f]{40}")
UUID = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}")
# The line post-deploy-smoke annotates on its smoke job: the commit, the Workers version it checked, and the verdict.
NOTICE = re.compile(r"sha=([0-9a-f]{40}) version=(\S*) verdict=(PASS|FAIL)")
NOTICE_TITLE = "post-deploy-smoke"
COOLDOWN = datetime.timedelta(hours=6)
PROBES = 3
QUARANTINE_DAYS = 30
OSV_BATCH = 1000  # OSV's querybatch limit
WAIT_POLLS, WAIT_PAUSE = 100, 30  # 50 minutes: the smoke job's own timeout is 35
HQ_URL = "https://hq-events.glencoetech.com/notify"
CF = "https://api.cloudflare.com/client/v4"
GH = "https://api.github.com"


class Stop(Exception):
    """Stop acting: `decision` is refuse (nothing to do) or escalate (a person must look)."""

    def __init__(self, decision: str, reason: str):
        super().__init__(reason)
        self.decision, self.reason = decision, reason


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


def cloudflare(token: str, account: str, worker: str, opener=urllib.request.urlopen):
    call = client(f"{CF}/accounts/{account}/workers/scripts/{worker}/", token, opener)

    def unwrap(method, path, body=None):
        answer = call(method, path, body) or {}
        if not answer.get("success"):
            raise RuntimeError(f"{method} {path}: {answer.get('errors')}")
        return answer.get("result")

    return unwrap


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


def wait(gh, repo: str, workflow: str, sha: str, sleep=time.sleep) -> dict:
    """The newest push run of the smoke workflow on `sha`, once completed. Raises Stop when none completes in time."""
    name = workflow.rsplit("/", 1)[-1]
    for i in range(WAIT_POLLS):
        runs = (gh("GET", f"repos/{repo}/actions/workflows/{name}/runs?head_sha={sha}&event=push&per_page=20")
                or {}).get("workflow_runs") or []
        runs = sorted((r for r in runs if r.get("head_branch") == "main"), key=lambda r: r.get("id") or 0)
        if runs and runs[-1].get("status") == "completed":
            return {"run_id": str(runs[-1]["id"]), "conclusion": str(runs[-1].get("conclusion"))}
        if i + 1 < WAIT_POLLS:
            sleep(WAIT_PAUSE)
    raise Stop("escalate", f"no completed {name} run for {sha} after {WAIT_POLLS * WAIT_PAUSE // 60} minutes")


BUILD_APP = "cloudflare-workers-and-pages"
VERSION_LINE = re.compile(r"^Version ID: *([0-9a-f-]{36})\s*$", re.M)


def build_version(gh, repo: str, sha: str, check: str) -> str | None:
    """The Workers version Cloudflare's own check run reports for `sha`'s latest successful build, else None.

    Written by the Workers Builds app, never by a job of the site's, so no code in the failed commit can set it.
    """
    runs = (gh("GET", f"repos/{repo}/commits/{sha}/check-runs?check_name={urllib.parse.quote(check)}&per_page=100")
            or {}).get("check_runs") or []
    runs = sorted((r for r in runs if (r.get("app") or {}).get("slug") == BUILD_APP and r.get("name") == check),
                  key=lambda r: (str(r.get("started_at")), r.get("id") or 0))
    if not runs or runs[-1].get("conclusion") != "success":
        return None
    m = VERSION_LINE.search(str((runs[-1].get("output") or {}).get("summary")))
    return m.group(1) if m and UUID.fullmatch(m.group(1)) else None


def marker(sha: str) -> str:
    return f"<!-- workers-rollback:{sha} -->"


def transient_marker(sha: str) -> str:
    """A different marker: a transient record must not count as this commit's one automatic rollback."""
    return f"<!-- workers-rollback-transient:{sha} -->"


def assess(gh, repo: str, run_id: int, cfg: dict) -> dict:
    """Decide from GitHub alone. Returns a verdict whose `decision` is rollback, refuse or escalate."""
    try:
        return _assess(gh, repo, run_id, cfg)
    except Stop as s:
        return {"decision": s.decision, "reason": s.reason, "smoke_run": run_id}


def _assess(gh, repo, run_id, cfg):
    run = gh("GET", f"repos/{repo}/actions/runs/{run_id}") or {}
    if (run.get("path") != cfg["workflow"] or run.get("event") != "push" or run.get("head_branch") != "main"
            or (run.get("repository") or {}).get("full_name") != repo or run.get("status") != "completed"):
        raise Stop("refuse", f"run {run_id} is not a completed push run of {cfg['workflow']} on main")
    sha = str(run.get("head_sha"))
    seen = smoke(gh, repo, run_id, cfg["job"], cfg["step"])
    if seen["step"] != "failure" or seen["verdict"] != "FAIL":
        raise Stop("refuse", f"the smoke step did not fail ({seen['step']}, verdict {seen['verdict']}): no regression")
    if seen["sha"] != sha:
        raise Stop("escalate", f"the smoke run annotated {seen['sha']}, not the run's commit {sha}")
    head = (gh("GET", f"repos/{repo}/commits/main") or {}).get("sha")
    if head != sha:
        raise Stop("refuse", f"stale: main is now {head}; its own check decides")
    parents = [p.get("sha") for p in (gh("GET", f"repos/{repo}/commits/{sha}") or {}).get("parents") or []]
    if not parents or not SHA.fullmatch(str(parents[0])):
        raise Stop("escalate", f"{sha} has no first parent to restore")
    parent = parents[0]
    issues = gh("GET", f"repos/{repo}/issues?state=all&creator=github-actions%5Bbot%5D&per_page=100") or []
    done = next((i for i in issues if marker(sha) in str(i.get("body"))), None)
    if done:
        raise Stop("refuse", f"{sha} was already handled (issue #{done.get('number')}): one automatic rollback per commit")
    name = cfg["workflow"].rsplit("/", 1)[-1]
    runs = (gh("GET", f"repos/{repo}/actions/workflows/{name}/runs?head_sha={parent}&event=push&per_page=20")
            or {}).get("workflow_runs") or []
    verified = next((ok for ok in (smoke(gh, repo, r.get("id"), cfg["job"], cfg["step"]) for r in runs)
                     if ok["step"] == "success" and ok["verdict"] == "PASS" and ok["sha"] == parent), None)
    if verified is None:
        raise Stop("escalate", f"the previous commit {parent} has no verified deploy")
    # Both versions come from Cloudflare's check runs, not from the annotations, which the smoke job's code can write.
    failed, previous = build_version(gh, repo, sha, cfg["check"]), build_version(gh, repo, parent, cfg["check"])
    if not failed or not previous:
        raise Stop("escalate", f"no successful Workers Build version for {sha if not failed else parent}")
    for note, built, commit in ((seen["version"], failed, sha), (verified["version"], previous, parent)):
        if note and note != built:
            raise Stop("escalate", f"the smoke check of {commit} annotated version {note}; Cloudflare built {built}")
    if previous == failed:
        raise Stop("escalate", f"the failed and the verified commit have the same version {previous}")
    return {"decision": "rollback", "reason": "confirmed smoke FAIL of main's head", "smoke_run": run_id, "sha": sha,
            "parent": parent, "merge": len(parents) > 1, "failed_version": failed,
            "previous_version": previous, "failed_at": seen["at"]}


def live(deployments: list, index: int = 0) -> str | None:
    """The version serving 100% in the deployment at `index` (0 is the latest), else None (a split, or none)."""
    versions = (deployments[index].get("versions") or []) if len(deployments) > index else []
    return str(versions[0].get("version_id")) if len(versions) == 1 and versions[0].get("percentage") == 100 else None


def read_deployments(cf) -> list:
    return (cf("GET", "deployments") or {}).get("deployments") or []


def when(text: str) -> datetime.datetime:
    return datetime.datetime.fromisoformat(str(text).replace("Z", "+00:00"))


def restore(gh, cf, repo: str, v: dict, now: datetime.datetime, run_url: str) -> dict:
    """Deploy the previous verified version, after proving at action time that nothing newer is live or on main."""
    head = (gh("GET", f"repos/{repo}/commits/main") or {}).get("sha")
    if head != v["sha"]:
        raise Stop("refuse", f"stale at action time: main is now {head}")
    try:
        deployments = read_deployments(cf)
    except RuntimeError as e:
        raise Stop("escalate", f"cannot read the deployment history ({e}); nothing was changed") from None
    for d in deployments:
        message = str((d.get("annotations") or {}).get("workers/message", ""))
        if message.startswith(f"auto-rollback of {v['sha'][:12]}"):
            raise Stop("refuse", f"{v['sha']} was already rolled back (deployment {d.get('id')})")
        if message.startswith("auto-rollback of ") and now - when(d.get("created_on")) < COOLDOWN:
            raise Stop("escalate", f"cooldown: deployment {d.get('id')} was an automatic rollback under 6 h ago")
    current = live(deployments)
    if current != v["failed_version"]:
        raise Stop("refuse", f"stale at action time: live is {current or 'a split deployment'}, not {v['failed_version']}")
    # The restore target must be exactly what served before the failed deploy: anything in between (an out-of-band
    # deploy, a gradual rollout) means the history is not what the build checks say, and a person decides.
    before = live(deployments, 1)
    if before != v["previous_version"]:
        raise Stop("escalate", f"the deployment before {current} served {before or 'a split or nothing'}, not the "
                               f"verified {v['previous_version']}; nothing was changed")
    # Never `force`: Cloudflare then refuses to roll back past a secret change, and a person decides.
    try:
        cf("POST", "deployments", {"strategy": "percentage",
                                   "versions": [{"version_id": v["previous_version"], "percentage": 100}],
                                   "annotations": {"workers/message": f"auto-rollback of {v['sha'][:12]} to "
                                                                      f"{v['parent'][:12]} ({run_url})"[:1000]}})
    except RuntimeError as e:
        posted = f"the rollback deployment failed ({e})"
    else:
        posted = ""
    try:
        after = read_deployments(cf)
    except RuntimeError as e:
        raise Stop("escalate", f"{posted or 'the rollback deployment was accepted'}, and reading the result back failed "
                               f"({e}): the live version is unknown") from None
    if live(after) != v["previous_version"]:
        raise Stop("escalate", f"{posted or 'the rollback did not take'}: live is {live(after) or 'a split'}")
    if posted:
        raise Stop("escalate", f"{posted}, yet live is now the restored {live(after)}: check the deployment history")
    return {"deployment": str(after[0].get("id")), "restored_at": now.strftime("%Y-%m-%dT%H:%M:%SZ")}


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
    """glencoe-tech/renovate#56 quarantine.json entries for each direct dependency the failed commit upgraded."""
    expires = (today + datetime.timedelta(days=QUARANTINE_DAYS)).isoformat()
    return [{"datasource": "npm", "packageName": c["name"], "versions": [c["to"]],
             "reason": "the site failed its post-deploy smoke check after this upgrade and was rolled back",
             "evidence": evidence, "addedBy": "github-actions[bot]", "added": today.isoformat(), "expires": expires}
            for c in changes if c["direct"] and c["to"]]


def osv(post, pairs: set[tuple[str, str]]) -> list[dict]:
    """OSV findings for every (name, version) installed by the restored lockfile. An outage raises, never passes."""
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
    """One command, run from the owner's clone, that opens the PR reconciling main with the restored version."""
    short = sha[:12]
    mainline = "-m 1 " if merge else ""
    return (f"git fetch origin main && git switch -c revert/{short} origin/main && "
            f"git revert --no-edit {mainline}{sha} && git push -u origin revert/{short} && "
            f"gh pr create -R {repo} --base main --head revert/{short} --fill")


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


def outcome(e: dict) -> tuple[str, str]:
    """(status, why) from the verdict and the later jobs' results. Status is one of the STATUSES below."""
    v = e["verdict"]
    if v.get("decision") != "rollback":
        return v.get("decision", "refuse"), v.get("reason", "")
    passes = int(e.get("passes") or 0)
    if passes == PROBES:
        return "transient", f"all {PROBES} re-probes passed"
    if passes:
        return "escalate", f"flapping: {passes} of {PROBES} re-probes passed; no automatic rollback"
    if e.get("restore_status") != "restored":
        return ("refuse" if e.get("restore_status") == "refused" else "escalate"), \
            f"restore {e.get('restore_status') or 'did not run'}: {e.get('restore_reason') or 'see the run'}"
    if e.get("verify") != "PASS":
        return "escalate", f"restored, but the smoke check of the restored commit says {e.get('verify') or 'nothing'}"
    return "restored", "restored and verified"


def issue_body(repo: str, e: dict, status: str, why: str, changes, vulns, entries) -> str:
    v = e["verdict"]
    sha = v.get("sha", "")
    lines = [marker(sha), f"**{status.upper()}**: {why}", "", f"- run: {e['run_url']}",
             f"- failed commit: `{sha}` (Workers version `{v.get('failed_version')}`)",
             f"- restored commit: `{v.get('parent')}` (Workers version `{v.get('previous_version')}`)",
             f"- rollback deployment: `{e.get('deployment') or 'none'}`; failed {v.get('failed_at')}, restored "
             f"{e.get('restored_at') or 'n/a'}, verified {e.get('recovered_at') or 'n/a'}",
             f"- re-probes passed: {e.get('passes') or 0} of {PROBES}; verification: {e.get('verify') or 'not run'}"]
    if status == "restored":
        lines += ["", "**Urgent: reconcile main.** Production serves the restored version, but `main` still holds the "
                  "failed change: the next merge to `main` deploys it again. Run this from your clone, then merge the PR "
                  "through the normal queue:", "", "```sh", owner_command(repo, sha, bool(v.get("merge"))), "```",
                  "", "The revert is rebuilt from source by Workers Builds: not the same artifact as the restored version, "
                  "so its own post-deploy check verifies it. No second automatic rollback of this commit will run."]
    if changes:
        lines += ["", "Lockfile changes in the failed commit:", ""] + [
            f"- `{c['path']}` {c['from']} -> {c['to']}{' (direct)' if c['direct'] else ''}" for c in changes[:50]]
    if vulns:
        lines += ["", f"**The restored lockfile has {len(vulns)} vulnerable package(s):**", ""] + [
            f"- {x['name']}@{x['version']}: {', '.join(x['ids'])}" for x in vulns[:50]]
    if entries:
        lines += ["", "Quarantine entries for glencoe-tech/renovate `quarantine.json` (renovate#56), for your PR there:",
                  "", "```json", json.dumps(entries, indent=2), "```"]
    return "\n".join(lines)


def record_transient(gh, repo: str, e: dict, why: str, out) -> int:
    """A low-priority issue, once per commit: the site failed its check, then passed all re-probes untouched."""
    v = e["verdict"]
    sha = str(v.get("sha", ""))
    issues = gh("GET", f"repos/{repo}/issues?state=all&creator=github-actions%5Bbot%5D&per_page=100") or []
    if any(transient_marker(sha) in str(i.get("body")) for i in issues):
        out(f"transient failure of {sha} already recorded")
        return 0
    issue = gh("POST", f"repos/{repo}/issues", {
        "title": f"[low priority] {repo.split('/')[1]} {sha[:12]}: transient post-deploy smoke failure"[:250],
        "body": "\n".join([transient_marker(sha), f"**Low priority, no action taken**: {why}.", "",
                           f"- run: {e['run_url']}", f"- commit: `{sha}` (Workers version `{v.get('failed_version')}`)",
                           "", "Nothing was rolled back. Repeated transient failures point at a flaky check or an "
                           "unstable dependency: look if this recurs."])})
    out(f"issue: {issue.get('html_url')}")
    return 0


def record(gh, raw, post, repo: str, e: dict, now: datetime.datetime, hq_key: str, producer: str, out=print) -> int:
    status, why = outcome(e)
    v = e["verdict"]
    out(f"{status}: {why}")
    if status == "refuse":
        return 0
    if status == "transient":
        return record_transient(gh, repo, e, why, out)
    changes, vulns, entries = [], [], []
    if v.get("sha") and v.get("parent"):
        before, after = raw(v["parent"]), raw(v["sha"])
        changes = dep_changes(before, after)
        if status == "restored":
            vulns = osv(post, set(lock_entries(before).values()))
        entries = quarantine(changes, e["run_url"], now.date())
    fact = {"event": "deploy.rollback", "repository": repo, "status": status, "reason": why, "run_url": e["run_url"],
            "commit": v.get("sha"), "restored_commit": v.get("parent"), "failed_version": v.get("failed_version"),
            "restored_version": v.get("previous_version"), "rollback_deployment": e.get("deployment"),
            "failed_at": v.get("failed_at"), "restored_at": e.get("restored_at"), "recovered_at": e.get("recovered_at"),
            "reprobes_passed": e.get("passes"), "verification": e.get("verify"), "dependency_changes": changes,
            "restored_vulnerabilities": vulns, "quarantine": entries}
    out(json.dumps(fact, indent=2, sort_keys=True))
    issue = gh("POST", f"repos/{repo}/issues", {
        "title": f"[rollback {status}] {repo.split('/')[1]} {str(v.get('sha', ''))[:12]}: {why}"[:250],
        "body": issue_body(repo, e, status, why, changes, vulns, entries)})
    out(f"issue: {issue.get('html_url')}")
    sent = send_fact(hq_key, fact, now, producer) if hq_key else None
    out(f"HQ fact: {sent}" if hq_key else "::warning::no HQ signing key: no HQ fact sent; the issue is the record")
    if vulns:
        out(f"::error::the restored lockfile has {len(vulns)} vulnerable package(s)")
    # Green only when production is restored, verified, clean and HQ has the fact; otherwise a person must act.
    return 0 if status == "restored" and sent == 200 and not vulns else 1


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


def main(argv, env=os.environ, make_gh=github, make_cf=cloudflare, post=None, now=None, out=print,
         sleep=time.sleep) -> int:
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
        output({"decision": v["decision"], "verdict": v, "sha": v.get("sha", ""), "parent": v.get("parent", "")}, env)
        return 0
    v = json.loads(need(env, "VERDICT"))
    run_url = need(env, "RUN_URL")
    if cmd == "restore":
        cf = make_cf(need(env, "CF_TOKEN"), need(env, "CF_ACCOUNT"), need(env, "WORKER"))
        try:
            r = restore(gh, cf, repo, v, now, run_url)
        except Stop as s:
            out(f"{s.decision}: {s.reason}")
            output({"status": "refused" if s.decision == "refuse" else "escalated", "reason": s.reason}, env)
            return 0
        out(f"restored: deployment {r['deployment']}")
        output({"status": "restored", "reason": "", **r}, env)
        return 0
    if cmd == "record":
        lockfile = env.get("LOCKFILE") or "package-lock.json"

        def raw(ref):
            answer = gh("GET", f"repos/{repo}/contents/{lockfile}?ref={ref}") or {}
            return base64.b64decode(answer.get("content") or "").decode("utf-8")

        e = {"verdict": v, "run_url": run_url, "passes": env.get("PASSES"), "restore_status": env.get("RESTORE_STATUS"),
             "restore_reason": env.get("RESTORE_REASON"), "deployment": env.get("DEPLOYMENT"),
             "restored_at": env.get("RESTORED_AT"), "verify": env.get("VERIFY")}
        e["recovered_at"] = now.strftime("%Y-%m-%dT%H:%M:%SZ") if e["verify"] == "PASS" else None
        return record(gh, raw, post or osv_post(), repo, e, now, env.get("HQ_SIGNING_KEY", ""),
                      env.get("HQ_PRODUCER") or repo.split("/")[1], out)
    raise SystemExit(f"unknown command {cmd!r}")


if __name__ == "__main__":  # pragma: no cover
    sys.exit(main(sys.argv[1:]))
