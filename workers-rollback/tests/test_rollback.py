"""Every refusal and escalation is shown to fire, not only the happy path:
python3 -m unittest discover -s workers-rollback/tests"""
from __future__ import annotations

import base64
import datetime
import io
import json
import os
import subprocess
import sys
import tempfile
import unittest
import urllib.error
from unittest import mock

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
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
ISSUES = f"repos/{REPO}/issues?state=all&creator=github-actions%5Bbot%5D&per_page=100"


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

    def test_no_verdict_and_missing_history_are_handled(self):
        v = rb.assess(recovery_gh(step="skipped"), REPO, 17, CFG)
        self.assertEqual(v["decision"], "refuse")
        bare = recovery_gh(**{f"repos/{REPO}/commits/{SHA}": {}, checks_path(SHA): {}, checks_path(MERGED): {},
                              runs_path(SHA): {}, f"repos/{REPO}/pulls/5": revert_pr(merged_by={"type": "User"})})
        v = rb.assess(bare, REPO, 17, CFG)
        self.assertEqual((v["decision"], v["parent"], v["failed_deploy_at"], v["detected_at"], v["deployed_at"],
                          v["auto_merge"]), ("recovered", None, None, None, None, "not_armed"))


def revert_gh(**over):
    routes = {
        f"repos/{REPO}/commits/main": {"sha": SHA},
        f"repos/{REPO}/git/ref/heads/{BRANCH}": RuntimeError(f"GET repos/{REPO}/git/ref/heads/{BRANCH}: HTTP 404"),
        f"repos/{REPO}/git/commits/{PARENT}": {"tree": {"sha": PARENT_TREE}},
        f"repos/{REPO}/git/commits/{SHA}": {"message": "Bump react\n\nbody"},
        f"repos/{REPO}/pulls/5": revert_pr(),
        f"repos/{REPO}/pulls/5/commits?per_page=3": [{"sha": REVERT_HEAD}],
        f"repos/{REPO}/git/commits/{REVERT_HEAD}": {"parents": [{"sha": SHA}], "tree": {"sha": PARENT_TREE}},
        f"repos/{REPO}/issues/5": {"performed_via_github_app": {"id": 42}},
        f"repos/{REPO}/rules/branches/main": [{"type": "deletion"}, {"type": "pull_request"}],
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


class Revert(unittest.TestCase):
    def test_opens_the_pure_revert_proves_it_from_git_then_arms_auto_merge(self):
        app = app_fake()
        self.assertEqual(rb.revert(revert_gh(), app, REPO, V, APP_ID, RUN_URL), {
            "revert_pr": 5, "revert_url": "https://github.com/glencoe-tech/site/pull/5",
            "revert_opened_at": "2027-01-02T10:16:00Z", "revert_head": REVERT_HEAD, "auto_merge": "armed"})
        (commit,) = app.posted(f"POST repos/{REPO}/git/commits")
        self.assertEqual((commit["tree"], commit["parents"]), (PARENT_TREE, [SHA]))
        self.assertTrue(commit["message"].startswith('Revert "Bump react"\n\nThis reverts commit ' + SHA))
        (ref,) = app.posted(f"POST repos/{REPO}/git/refs")
        self.assertEqual(ref, {"ref": f"refs/heads/{BRANCH}", "sha": REVERT_HEAD})
        (pr,) = app.posted(f"POST repos/{REPO}/pulls")
        self.assertEqual((pr["head"], pr["base"]), (BRANCH, "main"))
        self.assertIn(rb.revert_marker(SHA), pr["body"])
        (arm,) = app.posted("POST graphql")
        self.assertEqual(arm["variables"], {"id": "PR_5", "head": REVERT_HEAD})
        self.assertIn("expectedHeadOid: $head", arm["query"])

    def test_refusals_and_escalations(self):
        ref = f"repos/{REPO}/git/ref/heads/{BRANCH}"
        cases = [
            (revert_gh(**{f"repos/{REPO}/commits/main": {"sha": OTHER}}), app_fake(), "refuse", "main is now"),
            (revert_gh(**{ref: {"ref": "x"}}), app_fake(), "escalate", "already exists"),
            (revert_gh(**{ref: RuntimeError("GET x: HTTP 502")}), app_fake(), "escalate", "cannot check"),
            (revert_gh(), app_fake(**{f"POST repos/{REPO}/pulls": RuntimeError("POST pulls: HTTP 422")}), "escalate",
             "could not be opened: POST pulls: HTTP 422"),
            (revert_gh(**{f"repos/{REPO}/rules/branches/main": [{"type": "deletion"}]}), app_fake(), "escalate",
             "no pull-request rule (glencoe-infra#692 not applied): auto-merge not armed"),
            (revert_gh(), app_fake(**{"POST graphql": {"errors": [{"message": "auto-merge is not allowed"}]}}),
             "escalate", "could not be armed on PR #5: GraphQL: auto-merge is not allowed"),
        ]
        for g, app, decision, reason in cases:
            with self.subTest(reason=reason), self.assertRaises(rb.Stop) as caught:
                rb.revert(g, app, REPO, V, APP_ID, RUN_URL)
            self.assertEqual(caught.exception.decision, decision)
            self.assertIn(reason, caught.exception.reason)
        self.assertEqual(caught.exception.extra["auto_merge"], "not_armed")
        self.assertEqual(caught.exception.extra["revert_pr"], 5)

    def test_anything_but_the_apps_exact_pure_revert_is_not_armed(self):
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
            with self.subTest(reason=reason), self.assertRaises(rb.Stop) as caught:
                app = app_fake()
                rb.revert(revert_gh(**over), app, REPO, V, APP_ID, RUN_URL)
            self.assertIn(reason, caught.exception.reason)
            self.assertIn("auto-merge not armed", caught.exception.reason)
            self.assertEqual(app.posted("POST graphql"), [])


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

    def run_owner(self, sha, merge, clone):
        command = rb.owner_command(REPO, sha, merge)
        self.assertTrue(command.endswith(f"gh pr create -R {REPO} --base main --head revert/{sha[:12]} --fill"))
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
                         git(self.origin, "rev-parse", f"refs/heads/revert/{failed[:12]}^{{tree}}"))
        self.assertEqual(git(self.origin, "rev-parse", f"refs/heads/revert/{failed[:12]}"), head)
        self.assertEqual(git(self.origin, "rev-parse", f"refs/heads/revert/{failed[:12]}^"), failed)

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


def verdict(**over):
    return dict({"decision": "rollback", "reason": "r", "sha": SHA, "parent": PARENT, "merge": True,
                 "failed_version": V_FAIL, "previous_version": V_PREV, "failed_deploy_at": "2027-01-02T10:02:00Z",
                 "detected_at": "2027-01-02T10:07:00Z"}, **over)


def recovered(**over):
    return verdict(decision="recovered", reason="the revert deployed and passed", revert_pr=5,
                   revert_url="https://github.com/glencoe-tech/site/pull/5", revert_head=REVERT_HEAD,
                   revert_opened_at="2027-01-02T10:16:00Z", merged_at="2027-01-02T10:30:00Z",
                   revert_merge_commit=MERGED, deployed_at="2027-01-02T10:33:00Z",
                   recovered_at="2027-01-02T10:41:30Z", previous_version=V_NEW, auto_merge="armed", **over)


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
            ({"verdict": verdict(), "passes": "0", "revert_status": "armed", "revert_pr": 5},
             ("revert_opened", "revert PR #5 opened and set to merge once every required check passes")),
            ({"verdict": verdict(), "passes": "0", "revert_status": "armed"}, ("escalated", "the revert job did not run")),
            ({"verdict": verdict(), "passes": "0", "revert_status": "refused", "revert_reason": "x"}, ("refuse", "x")),
            ({"verdict": verdict(), "passes": "0", "revert_status": "refused"}, ("refuse", "the revert was refused")),
            ({"verdict": verdict(), "passes": "0", "revert_status": "escalated", "revert_reason": rb.NOT_PROVISIONED},
             ("escalated", rb.NOT_PROVISIONED)),
            ({"verdict": verdict(), "passes": "0"}, ("escalated", "the revert job did not run")),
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
        self.assertEqual(sorted(f), sorted([
            "event", "repository", "stage", "reason", "run_url", "commit", "restored_commit", "failed_version",
            "previous_version", "revert_pr", "revert_merge_commit", "auto_merge", "timeline", "recovery_seconds",
            "dependency_changes", "quarantine", "restored_vulnerabilities"]))


class Record(unittest.TestCase):
    def setUp(self):
        self.lines, self.posts = [], []
        self.gh = revert_gh(**{f"POST repos/{REPO}/issues": {"html_url": "https://github.com/i/9"}, ISSUES: [],
                               f"POST repos/{REPO}/issues/3/comments": {}, f"PATCH repos/{REPO}/issues/3": {}})

    def go(self, e, key="", vulnerable=False, status=200, app_id=APP_ID):
        def post(body):
            self.posts.append(body)
            return {"results": [{"vulns": [{"id": "GHSA-x"}]} if vulnerable and q["package"]["name"] == "ws" else {}
                                for q in body["queries"]]}
        e = dict({"run_url": RUN_URL}, **e)
        locks = {PARENT: BEFORE, SHA: AFTER, MERGED: BEFORE}
        with mock.patch.object(rb, "send_fact", return_value=status) as sent:
            code = rb.record(self.gh, locks.__getitem__, post, REPO, e, NOW, key, "site", app_id, self.lines.append)
        self.sent = sent
        return code

    def issue(self):
        (body,) = self.gh.posted(f"POST repos/{REPO}/issues")
        return body

    def test_a_verified_recovery_updates_and_closes_the_issue_and_reports_the_recovery_time(self):
        self.gh.routes[ISSUES] = [{"number": 3, "body": rb.marker(SHA), "html_url": "https://github.com/i/3"}]
        self.assertEqual(self.go({"verdict": recovered()}, key="k"), 0)
        (comment,) = self.gh.posted(f"POST repos/{REPO}/issues/3/comments")
        self.assertIn("**Recovered: the revert deployed and passed its smoke check.**", comment["body"])
        self.assertIn("**recovery time: 39 min 30 s**", comment["body"])
        self.assertIn('"packageName": "react"', comment["body"])
        self.assertEqual(self.gh.posted(f"PATCH repos/{REPO}/issues/3"), [{"state": "closed"}])
        fact = self.sent.call_args.args[1]
        self.assertEqual((fact["stage"], fact["recovery_seconds"], fact["revert_merge_commit"], fact["quarantine"][0]["packageName"]),
                         ("recovered", 2370, MERGED, "react"))
        self.assertEqual({q["package"]["name"] for q in self.posts[0]["queries"]}, {"react", "ws"})

    def test_a_later_stage_comments_on_the_commits_issue_without_closing_it(self):
        self.gh.routes[ISSUES] = [{"number": 3, "body": rb.marker(SHA), "html_url": "https://github.com/i/3"}]
        self.assertEqual(self.go({"verdict": {"decision": "escalate", "stage": "recovery_failed", "sha": SHA,
                                              "parent": PARENT, "reason": "revert failed"}}, key="k"), 1)
        self.assertEqual(len(self.gh.posted(f"POST repos/{REPO}/issues/3/comments")), 1)
        self.assertEqual(self.gh.posted(f"PATCH repos/{REPO}/issues/3"), [])

    def test_a_recovery_that_cannot_be_proved_the_apps_pure_revert_is_escalated(self):
        self.assertEqual(self.go({"verdict": recovered()}, key="k", app_id=""), 1)
        self.assertIn("RECOVERY", self.issue()["body"].upper())
        self.assertIn("the recovery App's ID is not provisioned", self.issue()["body"])
        self.gh.calls.clear()
        self.gh.routes[f"repos/{REPO}/issues/5"] = {"performed_via_github_app": {"id": 7}}
        self.assertEqual(self.go({"verdict": recovered()}, key="k"), 1)
        self.assertIn("opened by App 7", self.issue()["body"])
        self.assertEqual(self.posts, [])

    def test_a_vulnerable_recovery_or_a_missing_hq_fact_is_red(self):
        self.assertEqual(self.go({"verdict": recovered()}, key="k", vulnerable=True), 1)
        self.assertIn("::error::the recovered lockfile has 1 vulnerable package(s)", self.lines)
        self.gh.calls.clear()
        self.assertEqual(self.go({"verdict": recovered()}), 1)
        self.assertIn("::warning::no HQ signing key: no HQ fact sent; the issue is the record", self.lines)

    def test_an_armed_revert_is_recorded_green_and_the_fact_names_the_pr(self):
        e = {"verdict": verdict(), "passes": "0", "revert_status": "armed", "revert_pr": 5, "auto_merge": "armed",
             "revert_url": "https://github.com/glencoe-tech/site/pull/5", "revert_opened_at": "2027-01-02T10:16:00Z"}
        self.assertEqual(self.go(e, key="k"), 0)
        body = self.issue()["body"]
        self.assertTrue(body.startswith(rb.marker(SHA)))
        self.assertIn("Recovering", body)
        self.assertNotIn("git revert", body)
        fact = self.sent.call_args.args[1]
        self.assertEqual((fact["stage"], fact["revert_pr"], fact["auto_merge"], fact["timeline"]["revert_opened_at"]),
                         ("revert_opened", "https://github.com/glencoe-tech/site/pull/5", "armed", "2027-01-02T10:16:00Z"))
        self.assertEqual(self.go(e, key="k", status=401), 1)

    def test_an_unprovisioned_identity_escalates_with_the_owners_command(self):
        e = {"verdict": verdict(), "passes": "0", "revert_status": "escalated", "revert_reason": rb.NOT_PROVISIONED}
        self.assertEqual(self.go(e, key="k"), 1)
        body = self.issue()["body"]
        self.assertIn("revert identity not provisioned", body)
        self.assertIn(rb.owner_command(REPO, SHA, True), body)
        self.assertEqual(self.sent.call_args.args[1]["stage"], "escalated")

    def test_an_opened_but_unarmed_revert_escalates_without_the_owners_command(self):
        e = {"verdict": verdict(), "passes": "0", "revert_status": "escalated", "revert_pr": 5, "auto_merge": "not_armed",
             "revert_url": "u5", "revert_reason": "main has no pull-request rule"}
        self.assertEqual(self.go(e, key="k"), 1)
        self.assertNotIn("git revert", self.issue()["body"])
        self.assertIn("revert PR: u5; auto-merge: not_armed", self.issue()["body"])

    def test_a_failed_revert_and_an_escalation_without_a_commit(self):
        self.assertEqual(self.go({"verdict": {"decision": "escalate", "stage": "recovery_failed", "sha": SHA,
                                              "parent": PARENT, "reason": "revert failed"}}, key="k"), 1)
        self.assertIn("the automatic revert deployed and failed too", self.issue()["body"])
        self.gh.calls.clear()
        self.assertEqual(self.go({"verdict": {"decision": "escalate", "reason": "no parent"}}), 1)
        self.assertIn("automatic recovery stopped.** no parent", self.issue()["body"])

    def test_refusals_open_nothing(self):
        self.assertEqual(self.go({"verdict": {"decision": "refuse", "reason": "stale"}}), 0)
        self.assertEqual(self.gh.calls, [])

    def test_a_transient_failure_gets_one_low_priority_issue_that_does_not_use_up_the_recovery(self):
        self.gh.routes[ISSUES] = [{"body": rb.marker(OTHER)}]
        self.assertEqual(self.go({"verdict": verdict(), "passes": "3"}, key="k"), 0)
        issue = self.issue()
        self.assertTrue(issue["title"].startswith(f"[low priority] site {SHA[:12]}: transient"))
        self.assertIn(rb.transient_marker(SHA), issue["body"])
        self.assertNotIn(rb.marker(SHA), issue["body"])
        self.gh.routes[ISSUES] = [{"body": rb.transient_marker(SHA)}]
        self.gh.calls.clear()
        self.assertEqual(self.go({"verdict": verdict(), "passes": "3"}), 0)
        self.assertEqual([c[0] for c in self.gh.calls], ["GET"])
        self.assertIn(f"transient failure of {SHA} already recorded", self.lines)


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

    def test_revert_escalates_when_the_identity_is_missing_and_reports_each_result(self):
        env = self.env(VERDICT=json.dumps(V))
        self.assertEqual(rb.main(["revert"], env, make_gh=lambda t: revert_gh(), out=self.lines.append), 0)
        self.assertEqual(self.outputs(), {"status": "escalated", "reason": rb.NOT_PROVISIONED})
        os.remove(self.out_file)
        app = app_fake()
        makers = {"t": revert_gh(), "app-token": app}
        env.update(APP_ID=APP_ID, APP_TOKEN="app-token")
        self.assertEqual(rb.main(["revert"], env, make_gh=makers.__getitem__, out=self.lines.append), 0)
        out = self.outputs()
        self.assertEqual((out["status"], json.loads(out["details"])["revert_pr"]), ("armed", 5))
        os.remove(self.out_file)
        makers["t"] = revert_gh(**{f"repos/{REPO}/commits/main": {"sha": OTHER}})
        rb.main(["revert"], env, make_gh=makers.__getitem__, out=self.lines.append)
        self.assertEqual(self.outputs()["status"], "refused")
        os.remove(self.out_file)
        makers["t"] = revert_gh(**{f"repos/{REPO}/rules/branches/main": []})
        rb.main(["revert"], env, make_gh=makers.__getitem__, out=self.lines.append)
        out = self.outputs()
        self.assertEqual((out["status"], json.loads(out["details"])["auto_merge"]), ("escalated", "not_armed"))

    def test_record_reads_the_lockfiles_through_the_contents_api(self):
        routes = revert_gh().routes
        routes.update({f"repos/{REPO}/contents/package-lock.json?ref={ref}": {"content": base64.b64encode(t.encode()).decode()}
                       for ref, t in ((PARENT, BEFORE), (SHA, AFTER))})
        routes.update({ISSUES: [], f"POST repos/{REPO}/issues": {"html_url": "u"}})
        api = Fake(routes)
        details = {"revert_pr": 5, "revert_url": "u5", "revert_opened_at": "t", "auto_merge": "armed"}
        env = self.env(VERDICT=json.dumps(verdict()), PASSES="0", REVERT_STATUS="armed", REVERT_DETAILS=json.dumps(details),
                       HQ_SIGNING_KEY="k", APP_ID=APP_ID)
        with mock.patch.object(rb, "send_fact", return_value=200) as sent:
            code = rb.main(["record"], env, make_gh=lambda t: api, post=lambda b: {"results": []}, now=NOW,
                           out=self.lines.append)
        self.assertEqual(code, 0)
        self.assertEqual((sent.call_args.args[1]["revert_pr"], sent.call_args.args[3]), ("u5", "site"))
        env["REVERT_DETAILS"] = "[]"
        with mock.patch.object(rb, "send_fact", return_value=200):
            self.assertEqual(rb.main(["record"], env, make_gh=lambda t: api, post=lambda b: {}, now=NOW,
                                     out=self.lines.append), 1)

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
