"""Every refusal and escalation is shown to fire, not only the happy path:
python3 -m unittest discover -s workers-rollback/tests"""
from __future__ import annotations

import base64
import datetime
import fnmatch
import io
import json
import os
import re
import subprocess
import sys
import tempfile
import unittest
import urllib.error
from unittest import mock

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
import hq_contract  # noqa: E402
import rollback as rb  # noqa: E402

REPO = "glencoe-tech/site"
SHA, PARENT, OTHER = "a" * 40, "b" * 40, "c" * 40
MERGED, REVERT_HEAD, PARENT_TREE = "d" * 40, "e" * 40, "f" * 40
V_FAIL, V_PREV = "11111111-1111-1111-1111-111111111111", "22222222-2222-2222-2222-222222222222"
V_OOB, V_NEW = "33333333-3333-3333-3333-333333333333", "44444444-4444-4444-4444-444444444444"
NOW = datetime.datetime(2027, 1, 2, 12, 0, tzinfo=datetime.timezone.utc)
CFG = {"workflow": ".github/workflows/post-deploy-smoke.yml", "job": "smoke site", "step": "Smoke check",
       "check": "Workers Builds: site"}
RUN_URL = "https://github.com/glencoe-tech/site/actions/runs/1"
APP_ID = "42"
BRANCH = f"revert/{SHA[:12]}"
ISSUES = f"repos/{REPO}/issues?state=all&creator=github-actions%5Bbot%5D&per_page=100&page=1"


def _no_network(*a, **k):  # pragma: no cover - only runs if a default escaped a test
    raise AssertionError("a test reached the network")


def setUpModule():
    global _guard
    _guard = mock.patch("urllib.request.urlopen", _no_network)
    _guard.start()


def tearDownModule():
    _guard.stop()


class Fake:
    """An API: (method, path) -> answer (callable, exception or value). Records calls."""

    def __init__(self, routes):
        self.routes, self.calls = routes, []

    def __call__(self, method, path, body=None):
        self.calls.append((method, path, body))
        key = path if method == "GET" else f"{method} {path}"
        if key not in self.routes:
            raise AssertionError(f"unexpected {key}")
        answer = self.routes[key]
        if isinstance(answer, Exception):
            raise answer
        return answer() if callable(answer) else answer

    def posted(self, key):
        return [c[2] for c in self.calls if f"{c[0]} {c[1]}" == key]


def jobs(conclusion, job_id, at="t-step"):
    return {"jobs": [{"id": job_id, "name": "smoke site", "completed_at": "t-job",
                      "steps": [{"name": "Smoke check", "conclusion": conclusion, "completed_at": at}]}]}


def notes(sha, version, verdict):
    return [{"title": "other", "message": "x"}, {"title": "post-deploy-smoke", "message": "unrelated"},
            {"title": "post-deploy-smoke", "message": f"sha={sha} version={version} verdict={verdict}"}]


def builds(*items):
    """Check runs on a commit: (app slug, name, conclusion, summary, started_at, completed_at)."""
    return {"check_runs": [{"id": n, "app": {"slug": a}, "name": name, "conclusion": c, "started_at": t,
                            "completed_at": done, "output": {"summary": summary}}
                           for n, (a, name, c, summary, t, done) in enumerate(items)]}


def build(version, conclusion="success", t="2027-01-02T10:00:00Z", done="2027-01-02T10:02:00Z"):
    return (rb.BUILD_APP, CFG["check"], conclusion, f"Deployed.\nVersion ID: {version}\nBuild ID: x", t, done)


def checks_path(sha):
    return f"repos/{REPO}/commits/{sha}/check-runs?check_name=Workers%20Builds%3A%20site&per_page=100"


def runs_path(sha):
    return f"repos/{REPO}/actions/workflows/post-deploy-smoke.yml/runs?head_sha={sha}&event=push&per_page=20"


def gh(**over):
    """GitHub as it is after a failed deploy of main's head SHA, whose parent PARENT deployed and passed."""
    routes = {
        f"repos/{REPO}/actions/runs/7": {"path": CFG["workflow"], "event": "push", "head_branch": "main",
                                         "status": "completed", "head_sha": SHA, "repository": {"full_name": REPO}},
        f"repos/{REPO}/actions/runs/7/jobs?per_page=100": jobs("failure", 70, "2027-01-02T10:07:00Z"),
        f"repos/{REPO}/check-runs/70/annotations?per_page=100": notes(SHA, V_FAIL, "FAIL"),
        f"repos/{REPO}/commits/{SHA}/pulls": [{"number": 3, "body": "a feature", "merged_at": "t", "base": {"ref": "main"},
                                               "head": {"ref": "feature"}}],
        f"repos/{REPO}/commits/main": {"sha": SHA},
        f"repos/{REPO}/commits/{SHA}": {"parents": [{"sha": PARENT}, {"sha": OTHER}]},
        ISSUES: [{"number": 1, "body": "x"}],
        runs_path(PARENT): {"workflow_runs": [{"id": 8, "head_branch": "main"}, {"id": 9, "head_branch": "main"},
                                              {"id": 10, "head_branch": "elsewhere"}]},
        f"repos/{REPO}/actions/runs/8/jobs?per_page=100": jobs("skipped", 80),
        f"repos/{REPO}/check-runs/80/annotations?per_page=100": [],
        f"repos/{REPO}/actions/runs/9/jobs?per_page=100": jobs("success", 90),
        f"repos/{REPO}/check-runs/90/annotations?per_page=100": notes(PARENT, V_PREV, "PASS"),
        # Cloudflare's own check runs: another app's run and an earlier failed build are ignored.
        checks_path(SHA): builds(build(V_FAIL, "failure", "2027-01-02T09:00:00Z"), build(V_FAIL),
                                 ("other-app", CFG["check"], "success", f"Version ID: {V_OOB}", "2027-01-02T11:00:00Z",
                                  "t")),
        checks_path(PARENT): builds(build(V_PREV, t="2027-01-01T10:00:00Z")),
        f"repos/{REPO}/compare/{PARENT}...{SHA}": {"files": [{"filename": "public/_redirects"},
                                                             {"filename": ".github/dependabot.yml"}]},
    }
    routes.update(over)
    return Fake(routes)


class Assess(unittest.TestCase):
    def test_a_confirmed_fail_with_a_verified_parent_is_a_revert_with_cloudflares_versions(self):
        self.assertEqual(rb.assess(gh(), REPO, 7, CFG), {
            "decision": "rollback", "reason": "confirmed smoke FAIL of main's head", "smoke_run": 7, "sha": SHA,
            "parent": PARENT, "merge": True, "failed_version": V_FAIL, "previous_version": V_PREV,
            "failed_deploy_at": "2027-01-02T10:02:00Z", "detected_at": "2027-01-02T10:07:00Z"})

    def test_refusals_and_escalations(self):
        run = f"repos/{REPO}/actions/runs/7"
        base = gh().routes[run]
        notes70 = f"repos/{REPO}/check-runs/70/annotations?per_page=100"
        notes90 = f"repos/{REPO}/check-runs/90/annotations?per_page=100"
        compare = f"repos/{REPO}/compare/{PARENT}...{SHA}"
        cases = [
            ({run: dict(base, path=".github/workflows/x.yml")}, "refuse", "not a completed push run"),
            ({run: dict(base, event="workflow_dispatch")}, "refuse", "not a completed push run"),
            ({run: dict(base, status="in_progress")}, "refuse", "not a completed push run"),
            ({run: dict(base, repository={"full_name": "x/y"})}, "refuse", "not a completed push run"),
            ({f"{run}/jobs?per_page=100": jobs("success", 70)}, "refuse", "did not fail (success"),
            ({f"{run}/jobs?per_page=100": {}}, "refuse", "did not fail (None"),
            ({notes70: []}, "refuse", "verdict None"),
            ({notes70: notes(OTHER, V_FAIL, "FAIL")}, "escalate", "not the run's commit"),
            ({f"repos/{REPO}/commits/main": {"sha": OTHER}}, "refuse", "stale: main is now"),
            ({f"repos/{REPO}/commits/{SHA}": {}}, "escalate", "no first parent"),
            ({ISSUES: [{"number": 4, "body": rb.marker(SHA)}]}, "refuse", "already handled (issue #4)"),
            ({runs_path(PARENT): {}}, "escalate", "no verified deploy"),
            # The versions are Cloudflare's, never the annotations': a disagreeing annotation stops everything.
            ({notes70: notes(SHA, V_OOB, "FAIL")}, "escalate", f"annotated version {V_OOB}; Cloudflare built {V_FAIL}"),
            ({notes90: notes(PARENT, V_OOB, "PASS")}, "escalate", f"annotated version {V_OOB}; Cloudflare built {V_PREV}"),
            ({checks_path(SHA): builds(build(V_FAIL), build(V_OOB, "failure", "2027-01-02T11:00:00Z"))}, "escalate",
             f"no successful Workers Build version for {SHA}"),
            ({checks_path(SHA): {}}, "escalate", f"no successful Workers Build version for {SHA}"),
            ({checks_path(PARENT): builds((rb.BUILD_APP, CFG["check"], "success", "no version here", "t", "t"))},
             "escalate", f"no successful Workers Build version for {PARENT}"),
            ({checks_path(PARENT): builds(build(V_FAIL)), notes90: notes(PARENT, "none", "PASS")}, "escalate",
             "same version"),
            # The recovery App has no workflows permission: it could not push such a revert.
            ({compare: {"files": [{"filename": ".github/workflows/ci.yml"}, {"filename": "src/a.ts"}]}}, "escalate",
             "changes workflow files (.github/workflows/ci.yml)"),
            ({compare: {"files": [{"filename": f"f{i}"} for i in range(rb.COMPARE_FILES_CAP)]}}, "escalate",
             "too many to prove none is a workflow"),
        ]
        for over, decision, reason in cases:
            with self.subTest(reason=reason):
                fake = gh(**over)
                v = rb.assess(fake, REPO, 7, CFG)
                self.assertEqual(v["decision"], decision)
                self.assertIn(reason, v["reason"])
                if decision == "escalate":
                    self.assertEqual(v["sha"], SHA)

    def test_a_revert_that_cannot_undo_state_or_touches_workflows_escalates(self):
        compare = f"repos/{REPO}/compare/{PARENT}...{SHA}"
        wr = "wrangler.jsonc"
        base = '{\n  // comment with "quotes" and // slashes\n  "name": "site", /* block */ "assets": {"x": 1},\n}'
        bound = '{"name": "site", "assets": {"x": 2}, "env": {"preview": {"kv_namespaces": [{"binding": "K"}]}},}'
        def at(ref, text):
            return {f"repos/{REPO}/contents/{wr}?ref={ref}": {"content": base64.b64encode(text.encode()).decode()}}
        cases = [
            ({compare: {"files": [{"filename": "ci/x.yml", "previous_filename": ".github/workflows/x.yml"}]}},
             "changes workflow files (.github/workflows/x.yml)"),
            ({compare: {"files": [{"filename": "migrations/0002_add.sql"}]}}, "changes migrations (migrations/0002_add.sql)"),
            ({compare: {"files": [{"filename": "db/migrations/1.sql"}]}}, "changes migrations"),
            ({compare: {"files": [{"filename": wr}]}, **at(PARENT, base), **at(SHA, bound)},
             f"changes Durable Object migrations or data bindings in {wr}"),
            ({compare: {"files": [{"filename": "wrangler.toml"}]},
              f"repos/{REPO}/contents/wrangler.toml?ref={PARENT}": RuntimeError("GET c: HTTP 404"),
              f"repos/{REPO}/contents/wrangler.toml?ref={SHA}": {"content": base64.b64encode(
                  b'[[d1_databases]]\nbinding = "DB"\n').decode()}}, "data bindings in wrangler.toml"),
            ({compare: {"files": [{"filename": wr}]}, **at(PARENT, base), **at(SHA, "{/* open")},
             f"cannot read {wr} to check its bindings: unterminated comment"),
            ({compare: {"files": [{"filename": wr}]}, **at(PARENT, base), **at(SHA, "[1]")}, "not an object"),
            ({compare: {"files": [{"filename": wr}]}, **at(PARENT, base),
              f"repos/{REPO}/contents/{wr}?ref={SHA}": RuntimeError("GET c: HTTP 500")}, "HTTP 500"),
        ]
        for over, reason in cases:
            with self.subTest(reason=reason):
                v = rb.assess(gh(**over), REPO, 7, CFG)
                self.assertEqual(v["decision"], "escalate")
                self.assertIn(reason, v["reason"])
        # A Wrangler change outside the stateful keys (the demo's not_found_handling) is still reverted.
        same = gh(**{compare: {"files": [{"filename": wr}]}, **at(PARENT, base),
                     **at(SHA, base.replace('"x": 1', '"x": 3'))})
        self.assertEqual(rb.assess(same, REPO, 7, CFG)["decision"], "rollback")

    def test_annotations_without_a_version_still_use_cloudflares_versions(self):
        fake = gh(**{f"repos/{REPO}/check-runs/70/annotations?per_page=100": notes(SHA, "none", "FAIL")})
        v = rb.assess(fake, REPO, 7, CFG)
        self.assertEqual((v["decision"], v["failed_version"], v["previous_version"]), ("rollback", V_FAIL, V_PREV))

    def test_a_single_parent_commit_is_not_a_merge(self):
        fake = gh(**{f"repos/{REPO}/commits/{SHA}": {"parents": [{"sha": PARENT}]},
                     f"repos/{REPO}/compare/{PARENT}...{SHA}": {}})
        self.assertFalse(rb.assess(fake, REPO, 7, CFG)["merge"])


def revert_pr(**over):
    return dict({"number": 5, "html_url": "https://github.com/glencoe-tech/site/pull/5", "created_at": "2027-01-02T10:16:00Z",
                 "merged_at": "2027-01-02T10:30:00Z", "base": {"ref": "main"}, "head": {"ref": BRANCH, "sha": REVERT_HEAD},
                 "body": f"{rb.revert_marker(SHA)}\nAutomatic revert"}, **over)


def recovery_gh(verdict="PASS", step="success", **over):
    """GitHub after the automatic revert of SHA merged as MERGED and deployed."""
    routes = gh().routes
    routes.update({
        f"repos/{REPO}/actions/runs/17": {"path": CFG["workflow"], "event": "push", "head_branch": "main",
                                          "status": "completed", "head_sha": MERGED, "repository": {"full_name": REPO}},
        f"repos/{REPO}/actions/runs/17/jobs?per_page=100": jobs(step, 170, "2027-01-02T10:41:30Z"),
        f"repos/{REPO}/check-runs/170/annotations?per_page=100": notes(MERGED, V_NEW, verdict),
        f"repos/{REPO}/commits/{MERGED}/pulls": [
            revert_pr(merged_at=None, number=1), revert_pr(base={"ref": "dev"}, number=2),
            revert_pr(head={"ref": "revert/other", "sha": "x"}, number=3), revert_pr(body="no marker", number=4),
            revert_pr()],
        checks_path(MERGED): builds(build(V_NEW, t="2027-01-02T10:31:00Z", done="2027-01-02T10:33:00Z")),
        runs_path(SHA): {"workflow_runs": [{"id": 7, "head_branch": "main"}]},
        f"repos/{REPO}/pulls/5": revert_pr(merged_by={"login": "glencoe-web-recovery[bot]", "type": "Bot"}),
    })
    routes.update(over)
    return Fake(routes)


class AssessRecovery(unittest.TestCase):
    def test_the_smoke_pass_of_a_merged_automatic_revert_is_the_recovery(self):
        v = rb.assess(recovery_gh(), REPO, 17, CFG)
        self.assertEqual(v["decision"], "recovered")
        self.assertEqual(v["auto_merge"], "armed")
        self.assertEqual({k: v[k] for k in ("sha", "parent", "failed_version", "previous_version", "revert_pr",
                                            "revert_head", "revert_merge_commit", "failed_deploy_at", "detected_at",
                                            "revert_opened_at", "merged_at", "deployed_at", "recovered_at")}, {
            "sha": SHA, "parent": PARENT, "failed_version": V_FAIL, "previous_version": V_NEW, "revert_pr": 5,
            "revert_head": REVERT_HEAD, "revert_merge_commit": MERGED, "failed_deploy_at": "2027-01-02T10:02:00Z",
            "detected_at": "2027-01-02T10:07:00Z", "revert_opened_at": "2027-01-02T10:16:00Z",
            "merged_at": "2027-01-02T10:30:00Z", "deployed_at": "2027-01-02T10:33:00Z",
            "recovered_at": "2027-01-02T10:41:30Z"})

    def test_a_failing_revert_escalates_and_is_never_reverted_itself(self):
        v = rb.assess(recovery_gh("FAIL", "failure"), REPO, 17, CFG)
        self.assertEqual((v["decision"], v["stage"]), ("escalate", "recovery_failed"))
        self.assertIn("no automatic revert of a revert", v["reason"])

    def test_no_verdict_on_the_revert_is_an_escalation_with_the_time_so_far_never_nothing(self):
        v = rb.assess(recovery_gh(step="skipped"), REPO, 17, CFG)
        self.assertEqual((v["decision"], v["stage"], v["revert_pr"], v["auto_merge"]), ("escalate", "escalated", 5, "armed"))
        self.assertIn("recovery unverified", v["reason"])
        self.assertIn("failed deploy to the revert's deploy: 31 min 0 s", v["reason"])
        bare = recovery_gh(step="skipped", **{checks_path(SHA): {}})
        self.assertIn("deploy: unknown", rb.assess(bare, REPO, 17, CFG)["reason"])

    def test_missing_history_is_handled(self):
        bare = recovery_gh(**{f"repos/{REPO}/commits/{SHA}": {}, checks_path(SHA): {}, checks_path(MERGED): {},
                              runs_path(SHA): {}, f"repos/{REPO}/pulls/5": revert_pr(merged_by={"type": "User"})})
        v = rb.assess(bare, REPO, 17, CFG)
        self.assertEqual((v["decision"], v["parent"], v["failed_deploy_at"], v["detected_at"], v["deployed_at"],
                          v["auto_merge"]), ("recovered", None, None, None, None, "not_armed"))


def lock(entries, direct=(), dev=()):
    packages = {"": {"dependencies": {d: "^1" for d in direct}, "devDependencies": {d: "^1" for d in dev}}}
    packages.update({p: {"version": v} for p, v in entries.items()})
    packages["node_modules/linked"] = {"link": True, "version": "9"}
    packages["node_modules/noversion"] = {}
    return json.dumps({"packages": packages})


class Dependencies(unittest.TestCase):
    def test_lock_entries_keep_every_nested_copy(self):
        text = lock({"node_modules/ws": "8.18.0", "node_modules/miniflare/node_modules/ws": "8.17.0"})
        self.assertEqual(rb.lock_entries(text), {"node_modules/ws": ("ws", "8.18.0"),
                                                 "node_modules/miniflare/node_modules/ws": ("ws", "8.17.0")})
        self.assertEqual(rb.lock_entries("{}"), {})

    def test_dep_changes_by_path_and_direct_only_for_hoisted_root_dependencies(self):
        before = lock({"node_modules/react": "18.3.1", "node_modules/gone": "1.0.0",
                       "node_modules/x/node_modules/react": "17.0.0"}, direct=["react"])
        after = lock({"node_modules/react": "18.3.2", "node_modules/added": "2.0.0",
                      "node_modules/x/node_modules/react": "17.0.1"}, direct=["react"], dev=["added"])
        self.assertEqual(rb.dep_changes(before, after), [
            {"path": "node_modules/added", "name": "added", "from": None, "to": "2.0.0", "direct": True},
            {"path": "node_modules/gone", "name": "gone", "from": "1.0.0", "to": None, "direct": False},
            {"path": "node_modules/react", "name": "react", "from": "18.3.1", "to": "18.3.2", "direct": True},
            {"path": "node_modules/x/node_modules/react", "name": "react", "from": "17.0.0", "to": "17.0.1",
             "direct": False}])
        self.assertEqual(rb.dep_changes("{}", "{}"), [])

    def test_quarantine_entries_for_direct_upgrades_only(self):
        changes = [{"name": "react", "to": "18.3.2", "direct": True}, {"name": "t", "to": "2", "direct": False},
                   {"name": "gone", "to": None, "direct": True}]
        (entry,) = rb.quarantine(changes, "https://e", datetime.date(2027, 1, 2))
        self.assertEqual(entry["packageName"], "react")
        self.assertEqual((entry["versions"], entry["added"], entry["expires"]), (["18.3.2"], "2027-01-02", "2027-02-01"))
        self.assertEqual(sorted(entry), sorted(["datasource", "packageName", "versions", "reason", "evidence", "addedBy",
                                                "added", "expires"]))

    def test_only_what_the_revert_brings_back_is_reported(self):
        restored = lock({"node_modules/ws": "8.16.0", "node_modules/a": "1.0.0"})
        failed = lock({"node_modules/ws": "8.17.0", "node_modules/a": "1.0.0"})
        post = osv_fake({("ws", "8.16.0"), ("a", "1.0.0")})
        self.assertEqual(rb.reintroduced(post, restored, failed), [{"name": "ws", "version": "8.16.0", "ids": ["GHSA-x"]}])
        self.assertEqual(post.asked, [[("ws", "8.16.0")]])
        self.assertEqual(rb.reintroduced(osv_fake(), failed, failed), [])

    def test_osv_checks_every_copy_in_batches_and_never_passes_an_outage(self):
        sent = []

        def post(body):
            sent.append(body)
            return {"results": [{"vulns": [{"id": "GHSA-2"}, {"id": "GHSA-1"}]} if q["version"] == "8.17.0" else {}
                                for q in body["queries"]]}
        pairs = {("ws", "8.18.0"), ("ws", "8.17.0")} | {(f"p{i}", "1.0.0") for i in range(rb.OSV_BATCH)}
        self.assertEqual(rb.osv(post, pairs), [{"name": "ws", "version": "8.17.0", "ids": ["GHSA-1", "GHSA-2"]}])
        self.assertEqual([len(b["queries"]) for b in sent], [rb.OSV_BATCH, 2])
        with self.assertRaisesRegex(RuntimeError, "OSV answered 0 results for 1"):
            rb.osv(lambda body: {}, {("a", "1")})


def seq(*answers):
    """Successive answers, the last one repeated; an exception is raised."""
    left = list(answers)

    def answer():
        a = left.pop(0) if len(left) > 1 else left[0]
        if isinstance(a, Exception):
            raise a
        return a
    return answer


OPEN_PR = dict(revert_pr(), merged=False, merged_at=None, state="open", auto_merge={"merge_method": "squash"},
               node_id="PR_5")
MERGED_PR = dict(revert_pr(), merged=True, state="closed", merge_commit_sha=MERGED, node_id="PR_5")
PULLS = f"repos/{REPO}/pulls?state=all&sort=created&direction=desc&per_page=50"
RULES_MAIN = f"repos/{REPO}/rules/branches/main"
RULES_BRANCH = f"repos/{REPO}/rules/branches/revert%2F{SHA[:12]}"
HEAD_CHECKS = f"repos/{REPO}/commits/{REVERT_HEAD}/check-runs?per_page=100"
HEAD_STATUS = f"repos/{REPO}/commits/{REVERT_HEAD}/status"


def revert_gh(**over):
    routes = {
        f"repos/{REPO}/commits/main": {"sha": SHA},
        PULLS: [revert_pr(number=2, created_at="2027-01-02T05:00:00Z"), revert_pr(number=3, head={"ref": "feature"}),
                revert_pr(number=4, body="not automatic")],
        f"repos/{REPO}/git/ref/heads/{BRANCH}": RuntimeError(f"GET repos/{REPO}/git/ref/heads/{BRANCH}: HTTP 404"),
        f"repos/{REPO}/git/commits/{PARENT}": {"tree": {"sha": PARENT_TREE}},
        f"repos/{REPO}/git/commits/{SHA}": {"message": "Bump react\n\nbody"},
        f"repos/{REPO}/pulls/5": seq(OPEN_PR, OPEN_PR, MERGED_PR),
        f"repos/{REPO}/pulls/5/commits?per_page=3": [{"sha": REVERT_HEAD}],
        f"repos/{REPO}/git/commits/{REVERT_HEAD}": {"parents": [{"sha": SHA}], "tree": {"sha": PARENT_TREE}},
        f"repos/{REPO}/issues/5": {"performed_via_github_app": {"id": 42}},
        RULES_MAIN: [{"type": "deletion"}, {"type": "pull_request"}, {"type": "required_status_checks", "parameters": {
            "required_status_checks": [{"context": "policy"}, {"context": "verify"}, {"context": "ci/legacy"}]}}],
        RULES_BRANCH: [{"type": "creation"}, {"type": "update"}],
        HEAD_CHECKS: {"check_runs": [{"id": 2, "name": "policy", "status": "completed", "conclusion": "success"},
                                     {"id": 1, "name": "policy", "status": "completed", "conclusion": "failure"},
                                     {"id": 3, "name": "verify", "status": "in_progress", "conclusion": None}]},
        HEAD_STATUS: {"statuses": [{"context": "preview", "state": "success"}]},
    }
    routes.update(over)
    return Fake(routes)


def app_fake(**over):
    routes = {f"POST repos/{REPO}/git/commits": {"sha": REVERT_HEAD}, f"POST repos/{REPO}/git/refs": {},
              f"POST repos/{REPO}/pulls": revert_pr(node_id="PR_5"),
              "POST graphql": {"data": {"enablePullRequestAutoMerge": {"pullRequest": {"number": 5}}}}}
    routes.update(over)
    return Fake(routes)


V = {"sha": SHA, "parent": PARENT, "failed_version": V_FAIL, "previous_version": V_PREV}


def osv_fake(vulnerable=(), fail=False):
    """OSV: the (name, version) pairs in `vulnerable` have one advisory each."""
    asked = []

    def post(body):
        if fail:
            raise RuntimeError("OSV querybatch failed: down")
        asked.append(sorted((q["package"]["name"], q["version"]) for q in body["queries"]))
        return {"results": [{"vulns": [{"id": "GHSA-x"}]} if (q["package"]["name"], q["version"]) in vulnerable
                            else {} for q in body["queries"]]}
    post.asked = asked
    return post


# The revert restores react 18.3.1 and ws 8.16.0 (the failed commit had 18.3.2 and 8.17.0).
PARENT_LOCK = lock({"node_modules/react": "18.3.1", "node_modules/x/node_modules/ws": "8.16.0"}, direct=["react"])
FAILED_LOCK = lock({"node_modules/react": "18.3.2", "node_modules/x/node_modules/ws": "8.17.0"}, direct=["react"])
LOCKS = {PARENT: PARENT_LOCK, SHA: FAILED_LOCK}


class Revert(unittest.TestCase):
    def go(self, g=None, app=None, post=None, pauses=None):
        self.app = app or app_fake()
        return rb.revert(g or revert_gh(), self.app, REPO, V, APP_ID, RUN_URL, post or osv_fake(), LOCKS.__getitem__,
                         NOW, (pauses if pauses is not None else []).append)

    def stop(self, g=None, app=None, post=None):
        with self.assertRaises(rb.Stop) as caught:
            self.go(g, app, post)
        return caught.exception

    def test_opens_the_pure_revert_proves_it_arms_it_and_watches_it_merge(self):
        pauses, post = [], osv_fake()
        r = self.go(post=post, pauses=pauses)
        self.assertEqual(r, {"revert_pr": 5, "revert_url": "https://github.com/glencoe-tech/site/pull/5",
                             "revert_opened_at": "2027-01-02T10:16:00Z", "reintroduced": [],
                             "revert_head": REVERT_HEAD, "auto_merge": "armed",
                             "merged_at": "2027-01-02T10:30:00Z", "revert_merge_commit": MERGED})
        self.assertEqual(pauses, [rb.WATCH_PAUSE])
        # Only what the revert brings back is checked: the versions the failed commit did not have.
        self.assertEqual(post.asked, [[("react", "18.3.1"), ("ws", "8.16.0")]])
        (commit,) = self.app.posted(f"POST repos/{REPO}/git/commits")
        self.assertEqual((commit["tree"], commit["parents"]), (PARENT_TREE, [SHA]))
        self.assertTrue(commit["message"].startswith('Revert "Bump react"\n\nThis reverts commit ' + SHA))
        self.assertEqual(self.app.posted(f"POST repos/{REPO}/git/refs"), [{"ref": f"refs/heads/{BRANCH}", "sha": REVERT_HEAD}])
        (pr,) = self.app.posted(f"POST repos/{REPO}/pulls")
        self.assertEqual((pr["head"], pr["base"]), (BRANCH, "main"))
        self.assertIn(rb.revert_marker(SHA), pr["body"])
        (arm,) = self.app.posted("POST graphql")
        self.assertEqual(arm["variables"], {"id": "PR_5", "head": REVERT_HEAD})
        self.assertIn("expectedHeadOid: $head", arm["query"])

    def test_refusals_and_escalations_before_anything_is_opened(self):
        ref = f"repos/{REPO}/git/ref/heads/{BRANCH}"
        cases = [
            (revert_gh(**{f"repos/{REPO}/commits/main": {"sha": OTHER}}), "refuse", "main is now"),
            (revert_gh(**{PULLS: [revert_pr(created_at="2027-01-02T07:00:00Z")]}), "escalate",
             "an automatic revert already ran at 2027-01-02T07:00:00Z (PR #5): at most one per 6 hours"),
            (revert_gh(**{ref: {"ref": "x"}}), "escalate", "already exists"),
            (revert_gh(**{ref: RuntimeError("GET x: HTTP 502")}), "escalate", "cannot check"),
        ]
        for g, decision, reason in cases:
            with self.subTest(reason=reason):
                s = self.stop(g)
                self.assertEqual(s.decision, decision)
                self.assertIn(reason, s.reason)
                self.assertEqual(self.app.calls, [])

    def test_an_opened_revert_that_cannot_be_armed_is_escalated_with_its_pr_and_not_armed(self):
        cases = [
            ({}, {f"POST repos/{REPO}/pulls": RuntimeError("POST pulls: HTTP 422")}, None,
             "could not be opened: POST pulls: HTTP 422"),
            ({RULES_MAIN: [{"type": "deletion"}]}, {}, None,
             "main has no pull-request rule (glencoe-infra#692 not applied): auto-merge not armed"),
            ({RULES_BRANCH: [{"type": "creation"}]}, {}, None, f"no ruleset restricts updates to {BRANCH}"),
            ({}, {"POST graphql": {"errors": [{"message": "auto-merge is not allowed"}]}}, None,
             "could not be armed on PR #5: GraphQL: auto-merge is not allowed"),
            # B1: what the policy's vulnerability gate would refuse is known before the PR exists; never armed.
            ({}, {}, osv_fake({("ws", "8.16.0")}),
             "the revert reintroduces 1 vulnerable package(s) (ws@8.16.0): the policy's vulnerability gate"),
            ({}, {}, osv_fake(fail=True), "the vulnerability check of the revert could not run"),
        ]
        for over, app_over, post, reason in cases:
            with self.subTest(reason=reason):
                s = self.stop(revert_gh(**over), app_fake(**app_over), post)
                self.assertEqual(s.decision, "escalate")
                self.assertIn(reason, s.reason)
                self.assertEqual(self.app.posted("POST graphql")[1:], [])
                if "opened" not in reason:
                    self.assertEqual((s.extra["revert_pr"], s.extra["auto_merge"]), (5, "not_armed"))
        self.assertEqual(self.stop(revert_gh(), app_fake(), osv_fake({("ws", "8.16.0")})).extra["reintroduced"],
                         [{"name": "ws", "version": "8.16.0", "ids": ["GHSA-x"]}])

    def test_anything_but_the_apps_exact_pure_revert_is_not_armed_and_says_so_to_hq(self):
        pulls, commits = f"repos/{REPO}/pulls/5", f"repos/{REPO}/pulls/5/commits?per_page=3"
        head = f"repos/{REPO}/git/commits/{REVERT_HEAD}"
        cases = [
            ({pulls: revert_pr(base={"ref": "dev"})}, "its branches are not revert/<commit> into main"),
            ({pulls: revert_pr(head={"ref": "revert/zzz", "sha": REVERT_HEAD})}, "its branches are not"),
            ({commits: [{"sha": REVERT_HEAD}, {"sha": OTHER}]}, "it has 2 commits, not exactly one"),
            ({head: {"parents": [{"sha": OTHER}], "tree": {"sha": PARENT_TREE}}}, f"its commit's parent is not {SHA}"),
            ({head: {"parents": [{"sha": SHA}, {"sha": OTHER}], "tree": {"sha": PARENT_TREE}}}, "parent is not"),
            ({head: {"parents": [{"sha": SHA}], "tree": {"sha": OTHER}}}, "its tree is not"),
            ({f"repos/{REPO}/issues/5": {"performed_via_github_app": {"id": 7}}}, "opened by App 7, not the recovery App 42"),
            ({f"repos/{REPO}/issues/5": {}}, "opened by App None"),
        ]
        for over, reason in cases:
            with self.subTest(reason=reason):
                s = self.stop(revert_gh(**over))
                self.assertIn(reason, s.reason)
                self.assertIn("auto-merge not armed", s.reason)
                self.assertEqual(self.app.posted("POST graphql"), [])
                # B2: HQ takes a revert PR only with its auto-merge state.
                self.assertEqual((s.extra["revert_pr"], s.extra["auto_merge"]), (5, "not_armed"))

    def test_the_watchdog_escalates_every_way_an_armed_revert_can_stall(self):
        pr5 = f"repos/{REPO}/pulls/5"
        cases = [
            ({pr5: seq(OPEN_PR, OPEN_PR)}, {}, "has not merged within 2 minutes; auto-merge is still armed, so it may "
             "still merge and recover by itself", "armed"),
            ({pr5: seq(OPEN_PR, dict(OPEN_PR, state="closed"))}, {}, "was closed without merging", "armed"),
            ({pr5: seq(OPEN_PR, dict(OPEN_PR, auto_merge=None))}, {}, "auto-merge was turned off", "not_armed"),
            ({HEAD_CHECKS: {"check_runs": [{"id": 9, "name": "policy", "status": "completed", "conclusion": "failure"}]},
              HEAD_STATUS: {"statuses": [{"context": "ci/legacy", "state": "error"}]}}, {},
             "will not merge by itself: required ci/legacy, policy failed", "armed"),
            # N2: an unreadable PR escalates with the armed PR, after WATCH_RETRIES transient errors, or at once.
            ({pr5: seq(OPEN_PR, *[RuntimeError("GET pulls/5: HTTP 502")] * 3)}, {},
             "could not be watched (GET pulls/5: HTTP 502); auto-merge is still armed, so it may still merge", "armed"),
            ({pr5: seq(OPEN_PR, RuntimeError("GET pulls/5: HTTP 404"))}, {}, "could not be watched (GET pulls/5: HTTP 404)",
             "armed"),
            # M6: a push after the proof disarms auto-merge before anything else.
            ({pr5: seq(OPEN_PR, dict(OPEN_PR, head={"ref": BRANCH, "sha": OTHER}))},
             {"POST graphql": seq({"data": {}}, {"data": {}})}, f"pushed to after it was proven (now {OTHER}): "
             "auto-merge disarmed", "not_armed"),
            ({pr5: seq(OPEN_PR, dict(OPEN_PR, head={"ref": BRANCH, "sha": OTHER}))},
             {"POST graphql": seq({"data": {}}, {"errors": [{"message": "no"}]})}, "auto-merge could NOT be disarmed",
             "armed"),
            ({pr5: seq(OPEN_PR, dict(MERGED_PR, head={"ref": BRANCH, "sha": OTHER}))}, {},
             f"merged at {OTHER}, not the proven {REVERT_HEAD}", "armed"),
        ]
        for over, app_over, reason, state in cases:
            with self.subTest(reason=reason), mock.patch.object(rb, "WATCH_POLLS", 4):
                s = self.stop(revert_gh(**over), app_fake(**app_over))
                self.assertEqual(s.decision, "escalate")
                self.assertIn(reason, s.reason)
                self.assertEqual((s.extra["revert_pr"], s.extra["auto_merge"], s.extra["revert_head"]),
                                 (5, state, REVERT_HEAD))
                if "disarm" in reason:
                    self.assertIn("disablePullRequestAutoMerge", self.app.posted("POST graphql")[-1]["query"])

    def test_transient_errors_are_retried_and_only_required_checks_count(self):
        # N2: up to WATCH_RETRIES - 1 transient errors in a row are retried.
        blips = [RuntimeError("GET pulls/5: HTTP 503"), RuntimeError("GET pulls/5: unreachable (reset)")]
        pauses = []
        r = self.go(revert_gh(**{f"repos/{REPO}/pulls/5": seq(OPEN_PR, *blips, OPEN_PR, RuntimeError("HTTP 429"),
                                                                MERGED_PR)}), pauses=pauses)
        self.assertEqual((r["revert_merge_commit"], len(pauses)), (MERGED, 4))
        # N6: a failing check main does not require, and a cancelled (superseded) run, never stop the watch.
        checks = {"check_runs": [{"id": 1, "name": "preview", "status": "completed", "conclusion": "failure"},
                                 {"id": 2, "name": "policy", "status": "completed", "conclusion": "cancelled"},
                                 {"id": 3, "name": "verify", "status": "completed", "conclusion": "stale"}]}
        status = {"statuses": [{"context": "lint", "state": "failure"}]}
        self.assertEqual(self.go(revert_gh(**{HEAD_CHECKS: checks, HEAD_STATUS: status}))["revert_merge_commit"], MERGED)
        self.assertEqual(rb.required_checks(Fake({RULES_MAIN: None}), REPO), set())
        self.assertEqual(rb.required_checks(Fake({RULES_MAIN: [{"type": "required_status_checks"}]}), REPO), set())

    def test_with_no_required_status_check_every_failing_check_counts(self):
        # R1: glencoe-web's gate is a ruleset-required workflow, which is not a required status check.
        rules = {RULES_MAIN: [{"type": "pull_request"}, {"type": "workflows", "parameters": {"workflows": [
            {"path": ".github/workflows/policy.yml", "repository_id": 1}]}}]}
        superseded = {"check_runs": [{"id": 1, "name": "policy", "status": "completed", "conclusion": "failure"},
                                     {"id": 2, "name": "policy", "status": "completed", "conclusion": "cancelled"},
                                     {"id": 3, "name": "verify", "status": "completed", "conclusion": "stale"},
                                     {"id": 4, "name": "preview", "status": "in_progress", "conclusion": None}]}
        # A superseded failure, a cancelled or stale run and one still running never stop the watch.
        self.assertEqual(self.go(revert_gh(**rules, **{HEAD_CHECKS: superseded}))["revert_merge_commit"], MERGED)
        failing = {"check_runs": [{"id": 5, "name": "policy", "status": "completed", "conclusion": "failure"}]}
        for checks, status, named in ((failing, {"statuses": []}, "policy"),
                                      ({"check_runs": []}, {"statuses": [{"context": "lint", "state": "error"}]}, "lint")):
            with self.subTest(named=named), mock.patch.object(rb, "WATCH_POLLS", 4):
                s = self.stop(revert_gh(**rules, **{HEAD_CHECKS: checks, HEAD_STATUS: status}), app_fake())
                self.assertEqual(s.decision, "escalate")
                self.assertIn(f"will not merge by itself: check {named} failed", s.reason)
        self.assertEqual(rb.failing_checks(revert_gh(**{HEAD_CHECKS: failing}), REPO, REVERT_HEAD, set()), ["policy"])
        self.assertEqual(rb.failing_checks(revert_gh(**{HEAD_CHECKS: failing}), REPO, REVERT_HEAD, {"verify"}), [])

    def test_the_armed_revert_is_reported_before_it_is_watched(self):
        seen = []
        g = revert_gh()
        rb.revert(g, app_fake(), REPO, V, APP_ID, RUN_URL, osv_fake(), LOCKS.__getitem__, NOW, [].append,
                  lambda armed: seen.append((dict(armed), len(g.calls))))
        ((armed, calls_then),) = seen
        self.assertEqual((armed["auto_merge"], armed["revert_pr"], armed["revert_head"]), ("armed", 5, REVERT_HEAD))
        self.assertLess(calls_then, len(g.calls))  # before the watch polls the PR

    def test_auto_merge_off_once_is_not_yet_a_stall(self):
        pr5 = seq(OPEN_PR, dict(OPEN_PR, auto_merge=None), OPEN_PR, MERGED_PR)
        self.assertEqual(self.go(revert_gh(**{f"repos/{REPO}/pulls/5": pr5}))["revert_merge_commit"], MERGED)


class Response(io.BytesIO):
    status = 200

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False


class Clients(unittest.TestCase):
    def test_github_sends_json_with_the_token_and_raises_on_errors(self):
        seen = []

        def opener(req, timeout):
            seen.append(req)
            return Response(b'{"ok": 1}')
        self.assertEqual(rb.github("T", opener)("POST", "x", {"a": 1}), {"ok": 1})
        self.assertEqual((seen[0].full_url, seen[0].get_header("Authorization"), seen[0].data),
                         ("https://api.github.com/x", "Bearer T", b'{"a": 1}'))
        self.assertIsNone(rb.github("T", lambda r, timeout: Response(b""))("GET", "x"))
        for err, msg in ((urllib.error.HTTPError("u", 404, "x", {}, io.BytesIO()), "HTTP 404"),
                         (urllib.error.URLError("dns"), "unreachable")):
            with self.subTest(msg=msg), self.assertRaisesRegex(RuntimeError, msg):
                rb.github("T", mock.Mock(side_effect=err))("GET", "x")

    def test_graphql_returns_data_and_raises_on_errors(self):
        self.assertEqual(rb.graphql(Fake({"POST graphql": {"data": {"a": 1}}}), "q", {}), {"a": 1})
        self.assertEqual(rb.graphql(Fake({"POST graphql": None}), "q", {}), {})
        with self.assertRaisesRegex(RuntimeError, "GraphQL: no; nope"):
            rb.graphql(Fake({"POST graphql": {"errors": [{"message": "no"}, {"message": "nope"}]}}), "q", {})

    def test_osv_post_and_hq_fact(self):
        self.assertEqual(rb.osv_post(lambda r, timeout: Response(b'{"results": []}'))({}), {"results": []})
        with self.assertRaisesRegex(RuntimeError, "OSV querybatch failed"):
            rb.osv_post(mock.Mock(side_effect=urllib.error.URLError("x")))({})
        seen = []

        def opener(req, timeout):
            seen.append(req)
            return Response(b"")
        self.assertEqual(rb.send_fact("k", {"b": 1}, NOW, "site", opener), 200)
        ts = str(int(NOW.timestamp()))
        self.assertEqual(seen[0].get_header("X-hq-signature-256"), rb.sign("k", ts, '{"b": 1}'))
        self.assertEqual((seen[0].get_header("X-hq-producer"), seen[0].get_header("X-hq-timestamp")), ("site", ts))
        self.assertEqual(rb.send_fact("k", {}, NOW, "s", mock.Mock(side_effect=urllib.error.HTTPError("u", 401, "x", {}, None))), 401)
        self.assertEqual(rb.send_fact("k", {}, NOW, "s", mock.Mock(side_effect=urllib.error.URLError("x"))), 0)


def git(cwd, *args):
    return subprocess.run(["git", "-C", cwd, *args], check=True, capture_output=True, text=True).stdout.strip()


class RealGit(unittest.TestCase):
    """Against real repositories: the owner's fallback command, and the commit `revert` builds through the API (the
    first parent's tree on the failed commit), which is exactly `git revert` of that commit."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        root = self.tmp.name
        self.origin, self.work = os.path.join(root, "origin.git"), os.path.join(root, "work")
        env = {"GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@e", "GIT_COMMITTER_NAME": "t",
               "GIT_COMMITTER_EMAIL": "t@e", "GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_NOSYSTEM": "1"}
        self.env = mock.patch.dict(os.environ, env)
        self.env.start()
        subprocess.run(["git", "init", "-q", "--bare", "-b", "main", self.origin], check=True)
        subprocess.run(["git", "clone", "-q", self.origin, self.work], check=True, capture_output=True)
        git(self.work, "switch", "-q", "-c", "main")

    def tearDown(self):
        self.env.stop()
        self.tmp.cleanup()

    def commit(self, name, text):
        with open(os.path.join(self.work, name), "w", encoding="utf-8") as f:
            f.write(text)
        git(self.work, "add", name)
        git(self.work, "commit", "-q", "-m", f"change {name}")
        return git(self.work, "rev-parse", "HEAD")

    def test_the_owners_branch_is_never_under_the_revert_ruleset(self):
        # N1: refs/heads/revert/** admits only the recovery App; break-glass must not depend on it.
        for merge in (True, False):
            command = rb.owner_command(REPO, SHA, merge)
            refs = set(re.findall(r"(?:-c|origin|--head) (\S+)", command)) - {"main"}
            self.assertEqual(refs, {f"manual-revert/{SHA[:12]}"})
            for ref in refs:
                self.assertFalse(fnmatch.fnmatchcase(f"refs/heads/{ref}", "refs/heads/revert/*"))
                self.assertFalse(f"refs/heads/{ref}".startswith("refs/heads/revert/"))

    def run_owner(self, sha, merge, clone):
        command = rb.owner_command(REPO, sha, merge)
        self.assertTrue(command.endswith(f"gh pr create -R {REPO} --base main --head manual-revert/{sha[:12]} --fill"))
        local = command.split(" && gh pr create")[0]
        subprocess.run(["bash", "-c", local], cwd=clone, check=True, capture_output=True)
        return git(clone, "rev-parse", "HEAD")

    def fresh_clone(self):
        clone = os.path.join(self.tmp.name, "owner")
        subprocess.run(["git", "clone", "-q", self.origin, clone], check=True, capture_output=True)
        return clone

    def merge_failure(self):
        self.commit("a.txt", "1")
        git(self.work, "switch", "-q", "-c", "feature")
        self.commit("b.txt", "bad")
        git(self.work, "switch", "-q", "main")
        self.commit("c.txt", "main moved before the merge")
        git(self.work, "merge", "-q", "--no-ff", "-m", "Merge feature", "feature")
        return git(self.work, "rev-parse", "HEAD"), git(self.work, "rev-parse", "HEAD^1")

    def test_the_owners_command_reverts_a_failed_merge_to_its_first_parent_tree(self):
        failed, parent = self.merge_failure()
        git(self.work, "push", "-q", "origin", "main")
        head = self.run_owner(failed, True, self.fresh_clone())
        self.assertEqual(git(self.work, "rev-parse", f"{parent}^{{tree}}"),
                         git(self.origin, "rev-parse", f"refs/heads/manual-revert/{failed[:12]}^{{tree}}"))
        self.assertEqual(git(self.origin, "rev-parse", f"refs/heads/manual-revert/{failed[:12]}"), head)
        self.assertEqual(git(self.origin, "rev-parse", f"refs/heads/manual-revert/{failed[:12]}^"), failed)

    def test_the_owners_command_reverts_a_plain_commit_alone_even_after_main_moved(self):
        self.commit("a.txt", "1")
        failed = self.commit("a.txt", "bad")
        self.commit("d.txt", "a later, healthy change")
        git(self.work, "push", "-q", "origin", "main")
        clone = self.fresh_clone()
        self.run_owner(failed, False, clone)
        with open(os.path.join(clone, "a.txt"), encoding="utf-8") as f:
            self.assertEqual(f.read(), "1")
        self.assertTrue(os.path.exists(os.path.join(clone, "d.txt")))

    def test_the_api_built_commit_is_exactly_git_revert_of_the_failed_commit(self):
        for merge in (True, False):
            with self.subTest(merge=merge):
                if merge:
                    failed, parent = self.merge_failure()
                else:
                    self.commit("e.txt", "1")
                    failed = self.commit("e.txt", "bad")
                    parent = git(self.work, "rev-parse", "HEAD^1")
                # What `revert` creates: tree = the failed commit's first parent's tree, parent = the failed commit.
                built = git(self.work, "commit-tree", f"{parent}^{{tree}}", "-p", failed, "-m", "Revert")
                git(self.work, "revert", "--no-edit", *(["-m", "1"] if merge else []), failed)
                self.assertEqual(git(self.work, "rev-parse", f"{built}^{{tree}}"),
                                 git(self.work, "rev-parse", "HEAD^{tree}"))
                self.assertEqual(git(self.work, "rev-parse", f"{built}^@"), failed)
                self.assertEqual(git(self.work, "diff", parent, built), "")


BEFORE = lock({"node_modules/react": "18.3.1", "node_modules/x/node_modules/ws": "8.17.0"}, direct=["react"])
AFTER = lock({"node_modules/react": "18.3.2", "node_modules/x/node_modules/ws": "8.17.0"}, direct=["react"])
RECOVERED = lock({"node_modules/react": "18.3.1", "node_modules/x/node_modules/ws": "8.16.0"}, direct=["react"])


def verdict(**over):
    return dict({"decision": "rollback", "reason": "r", "sha": SHA, "parent": PARENT, "merge": True,
                 "failed_version": V_FAIL, "previous_version": V_PREV, "failed_deploy_at": "2027-01-02T10:02:00Z",
                 "detected_at": "2027-01-02T10:07:00Z"}, **over)


def recovered(**over):
    return dict(verdict(decision="recovered", reason="the revert deployed and passed", revert_pr=5,
                        revert_url="https://github.com/glencoe-tech/site/pull/5", revert_head=REVERT_HEAD,
                        revert_opened_at="2027-01-02T10:16:00Z", merged_at="2027-01-02T10:30:00Z",
                        revert_merge_commit=MERGED, deployed_at="2027-01-02T10:33:00Z",
                        recovered_at="2027-01-02T10:41:30Z", previous_version=V_NEW, auto_merge="armed"), **over)


MERGED_DETAILS = {"revert_pr": 5, "revert_url": "https://github.com/glencoe-tech/site/pull/5",
                  "revert_opened_at": "2027-01-02T10:16:00Z", "revert_head": REVERT_HEAD, "auto_merge": "armed",
                  "merged_at": "2027-01-02T10:30:00Z", "revert_merge_commit": MERGED, "reintroduced": []}


class Outcome(unittest.TestCase):
    def test_every_path(self):
        cases = [
            ({"verdict": {"decision": "refuse", "reason": "stale"}}, ("refuse", "stale")),
            ({"verdict": {}}, ("refuse", "")),
            ({"verdict": recovered()}, ("recovered", "the revert deployed and passed")),
            ({"verdict": {"decision": "escalate", "reason": "x"}}, ("escalated", "x")),
            ({"verdict": {"decision": "escalate", "stage": "recovery_failed", "reason": "y"}}, ("recovery_failed", "y")),
            ({"verdict": verdict(), "passes": "3"}, ("transient", "all 3 re-probes passed")),
            ({"verdict": verdict(), "passes": "1"}, ("escalated", "flapping: 1 of 3")),
            ({"verdict": verdict(), "passes": "0", "revert_status": "merged", "revert_pr": 5},
             ("revert_opened", "revert PR #5 merged once every required check passed")),
            ({"verdict": verdict(), "passes": "0", "revert_status": "merged"}, ("escalated", "did not finish")),
            ({"verdict": verdict(), "passes": "0", "revert_status": "refused", "revert_reason": "x"}, ("refuse", "x")),
            ({"verdict": verdict(), "passes": "0", "revert_status": "refused"}, ("refuse", "the revert was refused")),
            ({"verdict": verdict(), "passes": "0", "revert_status": "escalated", "revert_reason": rb.NOT_PROVISIONED},
             ("escalated", rb.NOT_PROVISIONED)),
            # M11: a job that never started (an exhausted allowance) is named, never silent.
            ({"verdict": verdict(), "passes": "0"}, ("escalated", "an exhausted Actions allowance")),
        ]
        for e, expected in cases:
            with self.subTest(expected=expected):
                stage, why = rb.outcome(e)
                self.assertEqual(stage, expected[0])
                self.assertIn(expected[1], why)

    def test_the_recovery_time_is_failed_deploy_to_smoke_pass_and_only_at_recovery(self):
        e = {"verdict": recovered(), "run_url": RUN_URL}
        f = rb.fact_of(REPO, e, "recovered", "ok", [], [], [])
        self.assertEqual(f["recovery_seconds"], 39 * 60 + 30)
        self.assertEqual(rb.fact_of(REPO, e, "escalated", "x", [], [], [])["recovery_seconds"], None)
        bad = {"verdict": recovered(failed_deploy_at="not a time"), "run_url": RUN_URL}
        self.assertIsNone(rb.fact_of(REPO, bad, "recovered", "ok", [], [], [])["recovery_seconds"])
        self.assertEqual(sorted(f), sorted(hq_contract.KEYS))

    def test_the_fact_always_fits_hqs_limits(self):
        e = {"verdict": verdict(revert_url="https://github.com/glencoe-tech/site/pull/5"), "run_url": RUN_URL}
        change = {"path": "node_modules/" + "p" * 400, "name": "p", "from": "1", "to": "2", "direct": False}
        f = rb.fact_of(REPO, e, "escalated", "x" * 2000, [change] * 1500, [], [])
        self.assertEqual(len(f["reason"]), rb.REASON_MAX)
        self.assertLessEqual(len(json.dumps(f)), rb.FACT_MAX)
        self.assertEqual(f["auto_merge"], "not_armed")  # B2: a revert PR never goes without its state
        self.assertEqual(hq_contract.problems(f, REPO), [])
        g = rb.fact_of(REPO, e, "escalated", "why", [change] * 1001, [], [{}] * 101)
        self.assertIn("1 more dependency changes not listed", g["reason"])
        self.assertIn("1 more quarantine not listed", g["reason"])
        self.assertEqual(rb.fact_of(REPO, {"verdict": {}, "run_url": RUN_URL}, "escalated", " ", [], [], [])["reason"],
                         "no reason recorded")
        # N5: at most ADVISORY_MAX advisory IDs per package; the rest are counted.
        many = [{"name": "ws", "version": "8.16.0", "ids": [f"GHSA-{i}" for i in range(70)]},
                {"name": "a", "version": "1.0.0", "ids": ["GHSA-a"]}]
        h = rb.fact_of(REPO, e, "escalated", "why", [], many, [])
        self.assertEqual([len(x["ids"]) for x in h["restored_vulnerabilities"]], [50, 1])
        self.assertIn("20 more advisory IDs not listed", h["reason"])
        self.assertEqual(hq_contract.problems(h, REPO), [])
        self.assertEqual(len(many[0]["ids"]), 70)  # the input is not changed


class Record(unittest.TestCase):
    def setUp(self):
        self.lines, self.posts, self.facts = [], [], []
        self.gh = revert_gh(**{
            f"POST repos/{REPO}/issues": lambda: {"html_url": "https://github.com/i/9",
                                                  "labels": [{"name": rb.QUARANTINE_LABEL}]},
            ISSUES: [], f"POST repos/{REPO}/issues/3/comments": {}, f"PATCH repos/{REPO}/issues/3": {},
            f"POST repos/{REPO}/labels": RuntimeError("POST labels: HTTP 422"), f"repos/{REPO}/pulls/5": revert_pr()})

    def go(self, e, key="k", post=None, status=200, app_id=APP_ID, send=None):
        e = dict({"run_url": RUN_URL}, **e)
        locks = {PARENT: BEFORE, SHA: AFTER, MERGED: RECOVERED}

        def sent(secret, fact, now, producer):
            self.facts.append(fact)
            if isinstance(status, Exception):
                raise status
            return status
        with mock.patch.object(rb, "send_fact", side_effect=send or sent):
            return rb.record(self.gh, locks.__getitem__, post or osv_fake(), REPO, e, NOW, key, "site", app_id,
                             self.lines.append)

    def issues(self):
        return self.gh.posted(f"POST repos/{REPO}/issues")

    def test_a_verified_recovery_comments_closes_and_reports_the_time_and_only_reintroduced_vulnerabilities(self):
        self.gh.routes[ISSUES] = [{"number": 3, "body": rb.marker(SHA), "html_url": "https://github.com/i/3"},
                                  {"number": 4, "body": rb.quarantine_marker(SHA)}]
        post = osv_fake()
        self.assertEqual(self.go({"verdict": recovered()}, post=post), 0)
        (comment,) = self.gh.posted(f"POST repos/{REPO}/issues/3/comments")
        self.assertIn("**Recovered: the revert deployed and passed its smoke check.**", comment["body"])
        self.assertIn("**recovery time: 39 min 30 s**", comment["body"])
        self.assertIn("a fresh build of the reverted tree, not the previously deployed artifact", comment["body"])
        self.assertEqual(self.gh.posted(f"PATCH repos/{REPO}/issues/3"), [{"state": "closed"}])
        self.assertEqual(self.issues(), [])  # the quarantine issue already exists
        (fact,) = self.facts
        self.assertEqual((fact["stage"], fact["recovery_seconds"], fact["revert_merge_commit"]), ("recovered", 2370, MERGED))
        # M4: OSV sees only what the revert brought back relative to the failed commit.
        self.assertEqual(post.asked, [[("react", "18.3.1"), ("ws", "8.16.0")]])
        # M1: the HQ fact goes before the issue.
        first = next(i for i, c in enumerate(self.gh.calls) if c[0] == "POST")
        self.assertGreater(first, 0)
        self.assertEqual(self.lines.index("HQ fact: 200") < next(i for i, l in enumerate(self.lines) if "issue:" in l), True)

    def test_a_reintroduced_vulnerability_or_an_osv_outage_is_never_healthy(self):
        self.assertEqual(self.go({"verdict": recovered()}, post=osv_fake({("ws", "8.16.0")})), 1)
        self.assertIn("::error::the revert reintroduces 1 vulnerable package(s)", self.lines)
        self.assertEqual(self.facts[-1]["restored_vulnerabilities"][0]["name"], "ws")
        self.lines.clear()
        self.assertEqual(self.go({"verdict": recovered()}, post=osv_fake(fail=True)), 1)
        fact = self.facts[-1]
        self.assertEqual((fact["stage"], fact["recovery_seconds"]), ("escalated", None))
        self.assertIn("recovered in 39 min 30 s, but what the revert reintroduced is unknown", fact["reason"])
        self.assertIn("not healthy", fact["reason"])

    def test_a_recovery_that_cannot_be_proved_the_apps_pure_revert_is_escalated(self):
        self.assertEqual(self.go({"verdict": recovered()}, app_id=""), 1)
        self.assertIn("the recovery App's ID is not provisioned", self.facts[-1]["reason"])
        self.gh.routes[f"repos/{REPO}/issues/5"] = {"performed_via_github_app": {"id": 7}}
        self.assertEqual(self.go({"verdict": recovered()}), 1)
        self.assertIn("opened by App 7", self.facts[-1]["reason"])

    def test_the_issue_is_written_even_when_hq_fails_and_hq_gets_the_fact_when_the_issue_fails(self):
        self.assertEqual(self.go({"verdict": recovered()}, status=RuntimeError("boom")), 1)
        self.assertIn("::error::HQ fact not sent: boom", self.lines)
        self.assertEqual(len(self.gh.posted(f"POST repos/{REPO}/issues")), 2)  # the issue and the quarantine issue
        self.gh.routes[f"POST repos/{REPO}/issues"] = RuntimeError("POST issues: HTTP 502")
        self.facts.clear()
        self.assertEqual(self.go({"verdict": recovered()}), 1)
        self.assertEqual(len(self.facts), 1)
        self.assertIn("::error::the issue could not be written: POST issues: HTTP 502", self.lines)
        self.assertEqual(self.go({"verdict": recovered()}, key=""), 1)
        self.assertIn("::warning::no HQ signing key: no HQ fact sent; the issue is the record", self.lines)

    def test_a_merged_revert_is_green_and_opens_the_quarantine_issue_renovate_reads(self):
        e = {"verdict": verdict(), "passes": "0", "revert_status": "merged", **MERGED_DETAILS}
        self.assertEqual(self.go(e), 0)
        fact = self.facts[-1]
        self.assertEqual((fact["stage"], fact["revert_pr"], fact["auto_merge"], fact["revert_merge_commit"]),
                         ("revert_opened", "https://github.com/glencoe-tech/site/pull/5", "armed", MERGED))
        record_issue, held = self.issues()
        self.assertTrue(record_issue["body"].startswith(rb.marker(SHA)))
        self.assertNotIn("git revert", record_issue["body"])
        self.assertEqual(held["labels"], [rb.QUARANTINE_LABEL])
        self.assertIn(rb.quarantine_marker(SHA), held["body"])
        block = held["body"].split("```json quarantine\n", 1)[1].split("\n```", 1)[0]
        (entry,) = json.loads(block)["entries"]
        self.assertEqual((entry["packageName"], entry["versions"], entry["addedBy"]), ("react", ["18.3.2"], "github-actions[bot]"))
        self.assertEqual(held["title"], "[dependency quarantine] react@18.3.2")
        self.assertEqual(entry["expires"], (NOW.date() + datetime.timedelta(days=30)).isoformat())
        # N4: recorded now, enforced only once the Renovate reader lands, and then in this repository only.
        self.assertIn("Recorded; enforced once the Renovate reader lands (glencoe-tech/renovate#58)", held["body"])
        self.assertIn(f"these versions to {REPO} (this repository only)", held["body"])
        self.assertNotIn("any repository", held["body"])
        self.assertEqual(self.go(e, status=401), 1)

    def test_the_label_is_created_when_missing_and_an_issue_without_it_is_red(self):
        self.gh.routes[f"POST repos/{REPO}/labels"] = {"name": rb.QUARANTINE_LABEL}
        e = {"verdict": verdict(), "passes": "0", "revert_status": "merged", **MERGED_DETAILS}
        self.assertEqual(self.go(e), 0)
        self.assertEqual(self.gh.posted(f"POST repos/{REPO}/labels")[0]["name"], rb.QUARANTINE_LABEL)
        self.gh.routes[f"POST repos/{REPO}/labels"] = RuntimeError("POST labels: HTTP 403")
        self.assertEqual(self.go(e), 1)
        self.assertIn("::error::the issue could not be written: POST labels: HTTP 403", self.lines)

    def test_a_quarantine_issue_without_its_label_is_red(self):
        self.gh.routes[f"POST repos/{REPO}/issues"] = {"html_url": "u", "labels": []}
        e = {"verdict": verdict(), "passes": "0", "revert_status": "merged", **MERGED_DETAILS}
        self.assertEqual(self.go(e), 1)
        self.assertIn("::error::the quarantine issue u has no dependency-quarantine label: Renovate will not read it",
                      self.lines)

    def test_transitive_changes_are_listed_as_not_enforced(self):
        text = rb.quarantine_text(REPO, SHA, [], [{"name": "ws", "to": "8.17.0", "direct": False},
                                                  {"name": "gone", "to": None, "direct": False}], RUN_URL)
        self.assertIn("Not enforced: transitive versions the failed commit installed", text)
        self.assertIn("ws@8.17.0", text)
        self.assertNotIn("gone", text)

    def test_escalations_carry_the_revert_state_and_the_owners_command_only_without_a_pr(self):
        e = {"verdict": verdict(), "passes": "0", "revert_status": "escalated", "revert_reason": rb.NOT_PROVISIONED}
        self.assertEqual(self.go(e), 1)
        body = self.issues()[0]["body"]
        self.assertIn("revert identity not provisioned", body)
        self.assertIn(rb.owner_command(REPO, SHA, True), body)
        self.gh.calls.clear()
        e = {"verdict": verdict(), "passes": "0", "revert_status": "escalated", "revert_pr": 5, "auto_merge": "not_armed",
             "revert_url": "https://github.com/glencoe-tech/site/pull/5", "revert_reason": "the revert reintroduces",
             "reintroduced": [{"name": "ws", "version": "8.16.0", "ids": ["GHSA-x"]}]}
        self.assertEqual(self.go(e), 1)
        body = self.issues()[0]["body"]
        self.assertNotIn("git revert", body)
        self.assertIn("**The revert reintroduces 1 vulnerable package(s):**", body)
        self.assertEqual(self.facts[-1]["restored_vulnerabilities"][0]["version"], "8.16.0")
        self.assertNotIn("may still merge", body)
        # A watchdog stop with auto-merge still armed: the merge may still land and recover by itself.
        self.gh.calls.clear()
        stall = dict(MERGED_DETAILS, merged_at=None, revert_merge_commit=None)
        e = {"verdict": verdict(), "passes": "0", "revert_status": "escalated",
             "revert_reason": "revert PR #5 has not merged within 30 minutes", **stall}
        self.assertEqual(self.go(e), 1)
        self.assertIn("Auto-merge is still armed: the revert may still merge after this and recover by itself",
                      self.issues()[0]["body"])

    def test_only_a_merged_revert_opens_a_quarantine_issue(self):
        # Q2e: an escalation reverted nothing, so it quarantines nothing; the changes are still reported.
        stall = dict(MERGED_DETAILS, merged_at=None, revert_merge_commit=None)
        for e in ({"verdict": verdict(), "passes": "0", "revert_status": "escalated", "revert_reason": rb.NOT_PROVISIONED},
                  {"verdict": verdict(), "passes": "0", "revert_status": "escalated", "revert_reason": "stall", **stall},
                  {"verdict": verdict(), "passes": "0"}):
            with self.subTest(e=e.get("revert_reason")):
                self.gh.calls.clear()
                self.assertEqual(self.go(e), 1)
                self.assertEqual(len(self.issues()), 1)
                self.assertEqual(self.facts[-1]["quarantine"], [])
                self.assertEqual([c["name"] for c in self.facts[-1]["dependency_changes"] if c["direct"]], ["react"])
        # Merged: by the revert job's watch, or known from the assessment of the revert's own deploy.
        for e in ({"verdict": verdict(), "passes": "0", "revert_status": "merged", **MERGED_DETAILS},
                  {"verdict": {"decision": "escalate", "stage": "recovery_failed", "sha": SHA, "parent": PARENT,
                               "revert_merge_commit": MERGED, "reason": "the revert's deploy failed its smoke check"}}):
            with self.subTest(e=e.get("revert_status", "recovery_failed")):
                self.gh.calls.clear()
                self.go(e)
                self.assertEqual(len(self.issues()), 2)
                self.assertEqual([q["packageName"] for q in self.facts[-1]["quarantine"]], ["react"])

    def test_a_later_stage_comments_on_the_commits_issue_without_closing_it(self):
        self.gh.routes[ISSUES] = [{"number": 3, "body": rb.marker(SHA), "html_url": "https://github.com/i/3"}]
        self.assertEqual(self.go({"verdict": {"decision": "escalate", "stage": "recovery_failed", "sha": SHA,
                                              "parent": PARENT, "reason": "revert failed"}}), 1)
        self.assertEqual(len(self.gh.posted(f"POST repos/{REPO}/issues/3/comments")), 1)
        self.assertEqual(self.gh.posted(f"PATCH repos/{REPO}/issues/3"), [])

    def test_a_flapping_failure_quarantines_nothing(self):
        self.assertEqual(self.go({"verdict": verdict(), "passes": "1"}), 1)
        self.assertEqual(len(self.issues()), 1)
        self.assertEqual(self.facts[-1]["quarantine"], [])

    def test_an_escalation_without_a_commit_still_opens_the_issue_but_sends_no_fact(self):
        self.assertEqual(self.go({"verdict": {"decision": "escalate", "reason": rb.FALLBACK}}), 1)
        self.assertIn("automatic recovery stopped.** the rollback run did not complete", self.issues()[0]["body"])
        self.assertIn("::warning::no failed commit known: HQ takes no fact without one; the issue is the record",
                      self.lines)
        self.assertEqual(self.facts, [])

    def test_refusals_record_nothing(self):
        self.assertEqual(self.go({"verdict": {"decision": "refuse", "reason": "stale"}}), 0)
        self.assertEqual((self.gh.calls, self.facts), ([], []))

    def test_a_transient_failure_sends_its_fact_and_one_low_priority_issue(self):
        self.gh.routes[ISSUES] = [{"body": rb.marker(OTHER)}]
        self.assertEqual(self.go({"verdict": verdict(), "passes": "3"}), 0)
        (issue,) = self.issues()
        self.assertTrue(issue["title"].startswith(f"[low priority] site {SHA[:12]}: transient"))
        self.assertIn(rb.transient_marker(SHA), issue["body"])
        self.assertNotIn(rb.marker(SHA), issue["body"])
        self.assertEqual(self.facts[-1]["stage"], "transient")
        self.gh.routes[ISSUES] = [{"body": rb.transient_marker(SHA)}]
        self.gh.calls.clear()
        self.assertEqual(self.go({"verdict": verdict(), "passes": "3"}), 0)
        self.assertEqual([c[0] for c in self.gh.calls], ["GET"])
        self.assertIn(f"transient failure of {SHA} already recorded", self.lines)

    def test_issues_are_read_past_the_first_page(self):
        page1 = f"repos/{REPO}/issues?state=all&creator=github-actions%5Bbot%5D&per_page=100&page=1"
        page2 = page1[:-1] + "2"
        api = Fake({page1: [{"body": "x"}] * 100, page2: [{"body": rb.marker(SHA)}]})
        self.assertEqual(len(rb.bot_issues(api, REPO)), 101)
        full = Fake({page1[:-1] + str(n): [{"body": "x"}] * 100 for n in range(1, 11)})
        self.assertEqual(len(rb.bot_issues(full, REPO)), 1000)  # a bound, never an endless walk

    def test_an_unreadable_lockfile_is_reported_not_skipped(self):
        e = {"verdict": verdict(), "passes": "0", "revert_status": "merged", **MERGED_DETAILS, "run_url": RUN_URL}

        def raw(ref):
            raise RuntimeError("GET contents: HTTP 502")
        with mock.patch.object(rb, "send_fact", return_value=200):
            self.assertEqual(rb.record(self.gh, raw, osv_fake(), REPO, e, NOW, "k", "site", APP_ID, self.lines.append), 1)
        self.assertIn("::error::lockfile or OSV check failed: GET contents: HTTP 502", self.lines)


HQ_FACTS = os.path.join(os.path.dirname(__file__), "hq-facts.json")


def early_fact():
    """N3: the revert_opened fact main sends as soon as the revert is armed, before the watch."""
    sent = []
    routes = revert_gh().routes
    routes.update({f"repos/{REPO}/contents/package-lock.json?ref={ref}": {"content": base64.b64encode(t.encode()).decode()}
                   for ref, t in LOCKS.items()})
    makers = {"t": Fake(routes), "app-token": app_fake()}
    env = {"REPO": REPO, "GH_TOKEN": "t", "RUN_URL": RUN_URL, "VERDICT": json.dumps(verdict()), "APP_ID": APP_ID,
           "APP_TOKEN": "app-token", "HQ_SIGNING_KEY": "k"}
    polls_then = []

    def send(key, fact, now, producer):
        sent.append((key, fact, now, producer))
        polls_then.append(sum(1 for c in makers["t"].calls if c[1] == f"repos/{REPO}/pulls/5"))
        return 200

    with mock.patch.object(rb, "send_fact", side_effect=send):
        rb.main(["revert"], env, make_gh=makers.__getitem__, post=osv_fake(), now=NOW, out=[].append,
                sleep=lambda s: None)
    return sent, polls_then


class HqContract(unittest.TestCase):
    """B2: a fact from every producer path, checked against HQ's contract and kept in hq-facts.json, which
    glencoe-hq-bot's tests run through its real validator."""

    def paths(self):
        merged = {"passes": "0", "revert_status": "merged", **MERGED_DETAILS}
        unarmed = {"passes": "0", "revert_status": "escalated", "revert_pr": 5, "auto_merge": "not_armed",
                   "revert_url": "https://github.com/glencoe-tech/site/pull/5", "revert_reason": "x" * 1500}
        stall = dict(MERGED_DETAILS, merged_at=None, revert_merge_commit=None)
        pure = rb.Stop("escalate", "x")
        try:
            self_check = revert_gh(**{f"repos/{REPO}/issues/5": {}})
            rb.revert(self_check, app_fake(), REPO, V, APP_ID, RUN_URL, osv_fake(), LOCKS.__getitem__, NOW, [].append)
        except rb.Stop as s:
            pure = s
        return {
            "recovered": {"verdict": recovered()},
            "recovered, OSV down": ({"verdict": recovered()}, osv_fake(fail=True)),
            "recovered, reintroduced": ({"verdict": recovered()}, osv_fake({("ws", "8.16.0")})),
            "recovered, not the App's": ({"verdict": recovered()}, None, ""),
            "revert merged": {"verdict": verdict(), **merged},
            "not armed (no rule, vulnerable, guard)": {"verdict": verdict(), **unarmed},
            "not a pure revert": {"verdict": verdict(), "passes": "0", "revert_status": "escalated",
                                  "revert_reason": pure.reason, **pure.extra},
            "watchdog": {"verdict": verdict(), "passes": "0", "revert_status": "escalated",
                         "revert_reason": "revert PR #5 has not merged within 30 minutes", **stall},
            "not provisioned": {"verdict": verdict(), "passes": "0", "revert_status": "escalated",
                                "revert_reason": rb.NOT_PROVISIONED},
            "revert job did not run": {"verdict": verdict(), "passes": "0"},
            "flapping": {"verdict": verdict(), "passes": "2"},
            "transient": {"verdict": verdict(), "passes": "3"},
            "assess escalated": {"verdict": {"decision": "escalate", "sha": SHA, "parent": PARENT,
                                             "reason": "workflows"}},
            "recovery failed": {"verdict": dict(recovered(), decision="escalate", stage="recovery_failed",
                                                recovered_at=None, reason="failed")},
            "superseded": {"verdict": dict(recovered(), decision="escalate", stage="escalated", recovered_at=None,
                                           reason="recovery unverified")},
            "fallback": {"verdict": {"decision": "escalate", "reason": rb.FALLBACK, "sha": SHA}},
        }

    def test_every_producer_path_sends_a_fact_hq_accepts(self):
        facts = {}
        for name, case in self.paths().items():
            e, post, app_id = (case + (None,))[:3] if isinstance(case, tuple) else (case, None, None)
            r = Record(methodName="go")
            r.setUp()
            r.go(e, post=post, app_id=APP_ID if app_id is None else app_id)
            (fact,) = r.facts
            with self.subTest(path=name):
                self.assertEqual(hq_contract.problems(fact, REPO), [])
            facts[name] = fact
        ((key, armed, at, producer),), polls = early_fact()
        with self.subTest(path="armed (early)"):
            self.assertEqual(hq_contract.problems(armed, REPO), [])
        facts["armed (early)"] = armed
        stages = {f["stage"] for f in facts.values()}
        self.assertEqual(stages, set(hq_contract.STAGES))
        if os.environ.get("UPDATE_HQ_FACTS"):  # pragma: no cover - run by hand after a contract change
            with open(HQ_FACTS, "w", encoding="utf-8") as fh:
                json.dump({"repository": REPO, "facts": facts}, fh, indent=2, sort_keys=True)
                fh.write("\n")
        with open(HQ_FACTS, encoding="utf-8") as fh:
            self.assertEqual(json.load(fh), {"repository": REPO, "facts": facts},
                             "hq-facts.json is stale: UPDATE_HQ_FACTS=1 python3 -I -m unittest …, then copy it to "
                             "glencoe-hq-bot")

    def test_the_contract_mirror_refuses_what_hq_refuses(self):
        good = rb.fact_of(REPO, {"verdict": recovered(), "run_url": RUN_URL}, "recovered", "ok", [], [], [])
        self.assertEqual(hq_contract.problems(good, REPO), [])
        for change, expect in (({"auto_merge": None}, "come together"), ({"reason": ""}, "reason"),
                               ({"recovery_seconds": None}, "recovery time"), ({"stage": "nope"}, "stage"),
                               ({"commit": None}, "commit"), ({"revert_pr": "https://github.com/x/y/pull/5"}, "revert_pr")):
            with self.subTest(expect=expect):
                self.assertTrue(any(expect in p for p in hq_contract.problems(dict(good, **change), REPO)))
        self.assertEqual(hq_contract.problems({}, REPO)[0][:4], "keys")


class Main(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.out_file = os.path.join(self.tmp.name, "out")
        self.lines = []

    def tearDown(self):
        self.tmp.cleanup()

    def env(self, **over):
        return dict({"REPO": REPO, "GH_TOKEN": "t", "GITHUB_OUTPUT": self.out_file, "RUN_URL": RUN_URL}, **over)

    def outputs(self):
        with open(self.out_file, encoding="utf-8") as f:
            return dict(line.split("=", 1) for line in f.read().splitlines())

    def test_wait_finds_the_pushed_commits_completed_smoke_run(self):
        answers = iter([{"workflow_runs": []},
                        {"workflow_runs": [{"id": 8, "head_branch": "main", "status": "in_progress"},
                                           {"id": 3, "head_branch": "main", "status": "completed"},
                                           {"id": 9, "head_branch": "other", "status": "completed"}]},
                        {"workflow_runs": [{"id": 8, "head_branch": "main", "status": "completed",
                                            "conclusion": "failure"}]}])
        api = Fake({runs_path(SHA): lambda: next(answers)})
        pauses = []
        env = self.env(SHA=SHA, SMOKE_WORKFLOW=CFG["workflow"])
        self.assertEqual(rb.main(["wait"], env, make_gh=lambda t: api, out=self.lines.append, sleep=pauses.append), 0)
        self.assertEqual(self.outputs(), {"run_id": "8", "conclusion": "failure"})
        self.assertEqual(pauses, [rb.WAIT_PAUSE] * 2)

    def test_wait_is_red_when_no_smoke_run_completes(self):
        pauses = []
        with mock.patch.object(rb, "WAIT_POLLS", 3):
            code = rb.main(["wait"], self.env(SHA=SHA, SMOKE_WORKFLOW=CFG["workflow"]),
                           make_gh=lambda t: Fake({runs_path(SHA): {}}), out=self.lines.append, sleep=pauses.append)
        self.assertEqual((code, len(pauses)), (1, 2))
        self.assertIn("no completed post-deploy-smoke.yml run", self.lines[-1])

    def test_wait_takes_an_operators_run_id_as_is(self):
        self.assertEqual(rb.main(["wait"], self.env(RUN_ID="42"), make_gh=lambda t: Fake({}), out=self.lines.append), 0)
        self.assertEqual(self.outputs(), {"run_id": "42", "conclusion": "dispatched"})
        for env, msg in (({"RUN_ID": "4x"}, "RUN_ID must be a run ID"), ({"SHA": "abc"}, "SHA must be a commit SHA")):
            with self.assertRaisesRegex(SystemExit, msg):
                rb.main(["wait"], self.env(**env), make_gh=lambda t: Fake({}), out=self.lines.append)

    def test_assess_writes_the_decision_and_verdict(self):
        env = self.env(RUN_ID="7", SMOKE_WORKFLOW=CFG["workflow"], SMOKE_JOB=CFG["job"], SMOKE_STEP=CFG["step"],
                       BUILD_CHECK=CFG["check"])
        self.assertEqual(rb.main(["assess"], env, make_gh=lambda t: gh(), out=self.lines.append), 0)
        out = self.outputs()
        self.assertEqual(out["decision"], "rollback")
        self.assertEqual(json.loads(out["verdict"])["previous_version"], V_PREV)

    def lockfiles(self, routes):
        routes.update({f"repos/{REPO}/contents/package-lock.json?ref={ref}": {"content": base64.b64encode(t.encode()).decode()}
                       for ref, t in ((PARENT, BEFORE), (SHA, AFTER))})
        return routes

    def test_the_armed_revert_reaches_hq_before_the_watch(self):
        ((key, f, at, producer),), polls = early_fact()
        self.assertEqual((key, at, producer, polls), ("k", NOW, "site", [1]))  # one PR read (the proof), no poll yet
        self.assertEqual((f["stage"], f["auto_merge"], f["revert_pr"], f["commit"]),
                         ("revert_opened", "armed", "https://github.com/glencoe-tech/site/pull/5", SHA))
        self.assertEqual((f["timeline"]["revert_opened_at"], f["timeline"]["merged_at"]), ("2027-01-02T10:16:00Z", None))
        self.assertIn("revert PR #5 is armed", f["reason"])
        # Without a key: a warning, the revert goes on.
        lines = []
        env = self.env(VERDICT=json.dumps(verdict()), APP_ID=APP_ID, APP_TOKEN="app-token")
        makers = {"t": Fake(self.lockfiles(revert_gh().routes)), "app-token": app_fake()}
        rb.main(["revert"], env, make_gh=makers.__getitem__, post=osv_fake(), now=NOW, out=lines.append,
                sleep=lambda s: None)
        self.assertIn("::warning::no HQ signing key: no HQ fact sent; the issue is the record", lines)
        self.assertEqual(self.outputs()["status"], "merged")
        # The real clock when main is not given one.
        stamps = []
        with mock.patch.object(rb, "send_fact", side_effect=lambda k, fact, now, p: stamps.append(now) or 200):
            makers = {"t": Fake(self.lockfiles(revert_gh(**{PULLS: []}).routes)), "app-token": app_fake()}
            rb.main(["revert"], dict(env, HQ_SIGNING_KEY="k"), make_gh=makers.__getitem__, post=osv_fake(),
                    out=lines.append, sleep=lambda s: None)
        self.assertEqual(len(stamps), 1)
        self.assertIsNotNone(stamps[0].tzinfo)

    def test_revert_reports_each_result(self):
        env = self.env(VERDICT=json.dumps(V))
        self.assertEqual(rb.main(["revert"], env, make_gh=lambda t: revert_gh(), out=self.lines.append), 0)
        self.assertEqual(self.outputs(), {"status": "escalated", "reason": rb.NOT_PROVISIONED})
        env.update(APP_ID=APP_ID, APP_TOKEN="app-token")
        for read, status in ((revert_gh(), "merged"), (revert_gh(**{f"repos/{REPO}/commits/main": {"sha": OTHER}}), "refused"),
                             (revert_gh(**{RULES_MAIN: []}), "escalated")):
            with self.subTest(status=status):
                os.remove(self.out_file)
                makers = {"t": Fake(self.lockfiles(read.routes)), "app-token": app_fake()}
                rb.main(["revert"], env, make_gh=makers.__getitem__, post=osv_fake(), now=NOW, out=self.lines.append,
                        sleep=lambda s: None)
                out = self.outputs()
                self.assertEqual(out["status"], status)
        self.assertEqual(json.loads(out["details"])["auto_merge"], "not_armed")

    def test_record_reads_the_lockfiles_through_the_contents_api_and_falls_back_when_the_run_broke(self):
        routes = self.lockfiles(revert_gh().routes)
        routes.update({ISSUES: [], f"POST repos/{REPO}/issues": {"html_url": "u", "labels": [{"name": rb.QUARANTINE_LABEL}]},
                       f"POST repos/{REPO}/labels": {}})
        api = Fake(routes)
        env = self.env(VERDICT=json.dumps(verdict()), PASSES="0", REVERT_STATUS="merged",
                       REVERT_DETAILS=json.dumps(MERGED_DETAILS), HQ_SIGNING_KEY="k", APP_ID=APP_ID)
        with mock.patch.object(rb, "send_fact", return_value=200) as sent:
            code = rb.main(["record"], env, make_gh=lambda t: api, post=osv_fake(), now=NOW, out=self.lines.append)
        self.assertEqual(code, 0)
        self.assertEqual((sent.call_args.args[1]["revert_pr"], sent.call_args.args[3]),
                         ("https://github.com/glencoe-tech/site/pull/5", "site"))
        # M1: no verdict at all (the wait timed out, a job crashed or never started) is recorded as unknown.
        env = self.env(VERDICT="", SHA=SHA, HQ_SIGNING_KEY="k")
        with mock.patch.object(rb, "send_fact", return_value=200) as sent:
            self.assertEqual(rb.main(["record"], env, make_gh=lambda t: api, post=osv_fake(), now=NOW,
                                     out=self.lines.append), 1)
        fact = sent.call_args.args[1]
        self.assertEqual((fact["stage"], fact["commit"], fact["reason"]), ("escalated", SHA, rb.FALLBACK))
        env = self.env(REVERT_DETAILS="[]", VERDICT=json.dumps({"decision": "refuse"}), SHA="bad")
        self.assertEqual(rb.main(["record"], env, make_gh=lambda t: api, post=osv_fake(), now=NOW,
                                 out=self.lines.append), 0)

    def test_a_missing_lockfile_is_an_empty_one(self):
        api = Fake({f"repos/{REPO}/contents/package-lock.json?ref={SHA}": RuntimeError("GET c: HTTP 404")})
        env = self.env(VERDICT=json.dumps(V), APP_ID=APP_ID, APP_TOKEN="a")
        with mock.patch.object(rb, "revert", side_effect=lambda *a: {"revert_pr": 5, "merged_at": a[7](SHA)}) as r:
            rb.main(["revert"], env, make_gh=lambda t: api, post=osv_fake(), out=self.lines.append)
        self.assertEqual(json.loads(self.outputs()["details"])["merged_at"], '{"packages": {}}')
        self.assertEqual(r.call_count, 1)

    def test_bad_input_is_refused(self):
        for argv, env, msg in ((["assess"], {}, "REPO is required"),
                               (["assess"], {"REPO": "bad"}, "owner/name"),
                               (["assess"], {"REPO": REPO, "GH_TOKEN": "t", "RUN_ID": "7;rm"}, "run ID"),
                               (["nope"], {"REPO": REPO, "GH_TOKEN": "t", "VERDICT": "{}", "RUN_URL": "u"}, "unknown")):
            with self.subTest(msg=msg), self.assertRaisesRegex(SystemExit, msg):
                rb.main(argv, env, make_gh=lambda t: gh())

    def test_no_output_file_is_fine_and_defaults_are_the_real_clients(self):
        env = {"REPO": REPO, "GH_TOKEN": "t", "RUN_ID": "7", "SMOKE_WORKFLOW": CFG["workflow"], "SMOKE_JOB": CFG["job"],
               "SMOKE_STEP": CFG["step"], "BUILD_CHECK": CFG["check"]}
        self.assertEqual(rb.main(["assess"], env, make_gh=lambda t: gh(), out=self.lines.append), 0)
        with mock.patch.object(rb, "osv_post", return_value="p") as made:
            self.assertEqual(rb.main(["record"], {**env, "VERDICT": json.dumps({"decision": "refuse"}), "RUN_URL": "u"},
                                     make_gh=lambda t: Fake({}), out=self.lines.append), 0)
        made.assert_called_once()
        self.assertEqual(rb.github("t").__name__, "call")
