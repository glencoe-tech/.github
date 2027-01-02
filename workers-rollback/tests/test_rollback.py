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
V_FAIL, V_PREV = "11111111-1111-1111-1111-111111111111", "22222222-2222-2222-2222-222222222222"
NOW = datetime.datetime(2027, 1, 2, 12, 0, tzinfo=datetime.timezone.utc)
V_OOB = "33333333-3333-3333-3333-333333333333"
CFG = {"workflow": ".github/workflows/post-deploy-smoke.yml", "job": "smoke site", "step": "Smoke check",
       "check": "Workers Builds: site"}
RUN_URL = "https://github.com/glencoe-tech/site/actions/runs/1"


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


def jobs(conclusion, job_id):
    return {"jobs": [{"id": job_id, "name": "smoke site", "completed_at": "t-job",
                      "steps": [{"name": "Smoke check", "conclusion": conclusion, "completed_at": "t-step"}]}]}


def notes(sha, version, verdict):
    return [{"title": "other", "message": "x"}, {"title": "post-deploy-smoke", "message": "unrelated"},
            {"title": "post-deploy-smoke", "message": f"sha={sha} version={version} verdict={verdict}"}]


def builds(*items):
    """Check runs on a commit: (app slug, name, conclusion, summary, started_at)."""
    return {"check_runs": [{"id": n, "app": {"slug": a}, "name": name, "conclusion": c, "started_at": t,
                            "output": {"summary": summary}} for n, (a, name, c, summary, t) in enumerate(items)]}


def build(version, conclusion="success", t="2027-01-02T10:00:00Z"):
    return (rb.BUILD_APP, CFG["check"], conclusion, f"Deployed.\nVersion ID: {version}\nBuild ID: x", t)


def checks_path(sha):
    return f"repos/{REPO}/commits/{sha}/check-runs?check_name=Workers%20Builds%3A%20site&per_page=100"


def gh(**over):
    routes = {
        f"repos/{REPO}/actions/runs/7": {"path": CFG["workflow"], "event": "push", "head_branch": "main",
                                         "status": "completed", "head_sha": SHA, "repository": {"full_name": REPO}},
        f"repos/{REPO}/actions/runs/7/jobs?per_page=100": jobs("failure", 70),
        f"repos/{REPO}/check-runs/70/annotations?per_page=100": notes(SHA, V_FAIL, "FAIL"),
        f"repos/{REPO}/commits/main": {"sha": SHA},
        f"repos/{REPO}/commits/{SHA}": {"parents": [{"sha": PARENT}, {"sha": OTHER}]},
        f"repos/{REPO}/issues?state=all&creator=github-actions%5Bbot%5D&per_page=100": [{"number": 1, "body": "x"}],
        f"repos/{REPO}/actions/workflows/post-deploy-smoke.yml/runs?head_sha={PARENT}&event=push&per_page=20":
            {"workflow_runs": [{"id": 8}, {"id": 9}]},
        f"repos/{REPO}/actions/runs/8/jobs?per_page=100": jobs("skipped", 80),
        f"repos/{REPO}/check-runs/80/annotations?per_page=100": [],
        f"repos/{REPO}/actions/runs/9/jobs?per_page=100": jobs("success", 90),
        f"repos/{REPO}/check-runs/90/annotations?per_page=100": notes(PARENT, V_PREV, "PASS"),
        # Cloudflare's own check runs: another app's run and an earlier failed build are ignored.
        checks_path(SHA): builds(build(V_FAIL, "failure", "2027-01-02T09:00:00Z"), build(V_FAIL),
                                 ("other-app", CFG["check"], "success", f"Version ID: {V_OOB}", "2027-01-02T11:00:00Z")),
        checks_path(PARENT): builds(build(V_PREV)),
    }
    routes.update({k.replace("__", "/"): v for k, v in over.items()})
    return Fake(routes)


def key(path):
    return path.replace("/", "__")


class Assess(unittest.TestCase):
    def test_a_confirmed_fail_with_a_verified_parent_is_a_rollback_to_the_version_that_passed(self):
        self.assertEqual(rb.assess(gh(), REPO, 7, CFG), {
            "decision": "rollback", "reason": "confirmed smoke FAIL of main's head", "smoke_run": 7, "sha": SHA,
            "parent": PARENT, "merge": True, "failed_version": V_FAIL, "previous_version": V_PREV,
            "failed_at": "t-step"})

    def test_refusals_and_escalations(self):
        run = f"repos/{REPO}/actions/runs/7"
        base = gh().routes[run]
        cases = [
            ({run: dict(base, path=".github/workflows/x.yml")}, "refuse", "not a completed push run"),
            ({run: dict(base, event="workflow_dispatch")}, "refuse", "not a completed push run"),
            ({run: dict(base, status="in_progress")}, "refuse", "not a completed push run"),
            ({run: dict(base, repository={"full_name": "x/y"})}, "refuse", "not a completed push run"),
            ({f"{run}/jobs?per_page=100": jobs("success", 70)}, "refuse", "did not fail (success"),
            ({f"{run}/jobs?per_page=100": {}}, "refuse", "did not fail (None"),
            ({f"repos/{REPO}/check-runs/70/annotations?per_page=100": []}, "refuse", "verdict None"),
            ({f"repos/{REPO}/check-runs/70/annotations?per_page=100": notes(OTHER, V_FAIL, "FAIL")}, "escalate",
             "not the run's commit"),
            ({f"repos/{REPO}/commits/main": {"sha": OTHER}}, "refuse", "stale: main is now"),
            ({f"repos/{REPO}/commits/{SHA}": {}}, "escalate", "no first parent"),
            ({f"repos/{REPO}/issues?state=all&creator=github-actions%5Bbot%5D&per_page=100":
              [{"number": 4, "body": rb.marker(SHA)}]}, "refuse", "already handled (issue #4)"),
            ({f"repos/{REPO}/actions/workflows/post-deploy-smoke.yml/runs?head_sha={PARENT}&event=push&per_page=20":
              {}}, "escalate", "no verified deploy"),
            # The versions are Cloudflare's, never the annotations': a disagreeing annotation stops everything.
            ({f"repos/{REPO}/check-runs/70/annotations?per_page=100": notes(SHA, V_OOB, "FAIL")}, "escalate",
             f"annotated version {V_OOB}; Cloudflare built {V_FAIL}"),
            ({f"repos/{REPO}/check-runs/90/annotations?per_page=100": notes(PARENT, V_OOB, "PASS")}, "escalate",
             f"annotated version {V_OOB}; Cloudflare built {V_PREV}"),
            ({checks_path(SHA): builds(build(V_FAIL), build(V_OOB, "failure", "2027-01-02T11:00:00Z"))}, "escalate",
             f"no successful Workers Build version for {SHA}"),
            ({checks_path(SHA): {}}, "escalate", f"no successful Workers Build version for {SHA}"),
            ({checks_path(PARENT): builds((rb.BUILD_APP, CFG["check"], "success", "no version here", "t"))},
             "escalate", f"no successful Workers Build version for {PARENT}"),
            ({checks_path(PARENT): builds(build(V_FAIL)),
              f"repos/{REPO}/check-runs/90/annotations?per_page=100": notes(PARENT, "none", "PASS")}, "escalate",
             "same version"),
        ]
        for over, decision, reason in cases:
            with self.subTest(reason=reason):
                fake = gh()
                fake.routes.update(over)
                v = rb.assess(fake, REPO, 7, CFG)
                self.assertEqual(v["decision"], decision)
                self.assertIn(reason, v["reason"])

    def test_annotations_without_a_version_still_use_cloudflares_versions(self):
        fake = gh()
        fake.routes[f"repos/{REPO}/check-runs/70/annotations?per_page=100"] = notes(SHA, "none", "FAIL")
        v = rb.assess(fake, REPO, 7, CFG)
        self.assertEqual((v["decision"], v["failed_version"], v["previous_version"]), ("rollback", V_FAIL, V_PREV))

    def test_a_single_parent_commit_is_not_a_merge(self):
        fake = gh()
        fake.routes[f"repos/{REPO}/commits/{SHA}"] = {"parents": [{"sha": PARENT}]}
        self.assertFalse(rb.assess(fake, REPO, 7, CFG)["merge"])


def deployments(*items):
    return {"deployments": [{"id": i, "created_on": c, "annotations": {"workers/message": m} if m else None,
                             "versions": [{"version_id": v, "percentage": p}]} for i, v, p, m, c in items]}


V = {"sha": SHA, "parent": PARENT, "failed_version": V_FAIL, "previous_version": V_PREV}


LIVE = ("d1", V_FAIL, 100, None, "2027-01-02T11:00:00Z")
PREV = ("d0", V_PREV, 100, None, "2026-12-20T00:00:00Z")
RESTORED = deployments(("d2", V_PREV, 100, "auto", "2027-01-02T12:00:00Z"), LIVE, PREV)


def seq(*items):
    """Answers in order; an exception is raised."""
    it = iter(items)

    def answer():
        item = next(it)
        if isinstance(item, Exception):
            raise item
        return item
    return answer


def cf_fake(before, after=None, post=None):
    """Cloudflare's deployments: `before` on the first read, `after` (the restored version by default) on the second."""
    return Fake({"deployments": seq(before, RESTORED if after is None else after),
                 "POST deployments": post if post is not None else {}})


class Restore(unittest.TestCase):
    cf = staticmethod(cf_fake)

    def test_restores_the_previous_version_without_force_after_checking_main_and_what_is_live(self):
        cf = self.cf(deployments(("d1", V_FAIL, 100, "Workers Builds", "2027-01-02T11:00:00Z"),
                                 ("d0", V_PREV, 100, "auto-rollback of 0123456789ab to x", "2026-12-01T00:00:00Z"),
                                 ("dz", V_OOB, 100, None, "2026-11-01T00:00:00Z")))
        self.assertEqual(rb.restore(gh(), cf, REPO, V, NOW, RUN_URL),
                         {"deployment": "d2", "restored_at": "2027-01-02T12:00:00Z"})
        (post,) = [c for c in cf.calls if c[0] == "POST"]
        self.assertEqual(post[1], "deployments")
        self.assertEqual(post[2]["versions"], [{"version_id": V_PREV, "percentage": 100}])
        self.assertEqual(post[2]["strategy"], "percentage")
        self.assertTrue(post[2]["annotations"]["workers/message"].startswith(f"auto-rollback of {SHA[:12]} to "))

    def test_refusals_and_escalations_at_action_time(self):
        live = LIVE
        down = RuntimeError("GET deployments: HTTP 503")
        failed_post = RuntimeError("POST deployments: HTTP 500")
        cases = [
            (gh(**{key(f"repos/{REPO}/commits/main"): {"sha": OTHER}}), self.cf(deployments(live)), "refuse", "main is now"),
            (gh(), self.cf(deployments(live, ("d0", V_PREV, 100, f"auto-rollback of {SHA[:12]} to b", "2027-01-01T00:00:00Z"))),
             "refuse", "already rolled back"),
            (gh(), self.cf(deployments(live, ("d0", V_PREV, 100, "auto-rollback of 0123456789ab to b", "2027-01-02T09:00:00Z"))),
             "escalate", "cooldown"),
            (gh(), self.cf(deployments(("d1", V_PREV, 100, None, "2027-01-02T11:00:00Z"))), "refuse", f"live is {V_PREV}"),
            (gh(), self.cf(deployments(("d1", V_FAIL, 50, None, "2027-01-02T11:00:00Z"))), "refuse", "split deployment"),
            (gh(), self.cf({}), "refuse", "split deployment"),
            (gh(), self.cf(deployments(live, PREV), deployments(live, PREV)), "escalate", "did not take"),
            # The target must be exactly the 100% deployment immediately before the failed one.
            (gh(), self.cf(deployments(live, ("dx", V_OOB, 100, "wrangler", "2027-01-01T00:00:00Z"), PREV)),
             "escalate", f"served {V_OOB}, not the verified {V_PREV}"),
            (gh(), self.cf(deployments(live, ("dx", V_PREV, 90, None, "2027-01-01T00:00:00Z"))), "escalate",
             "served a split or nothing"),
            (gh(), self.cf(deployments(live)), "escalate", "served a split or nothing"),
            # Cloudflare errors report the state actually found.
            (gh(), self.cf(down), "escalate", "cannot read the deployment history (GET deployments: HTTP 503)"),
            (gh(), self.cf(deployments(live, PREV), deployments(live, PREV), post=failed_post), "escalate",
             f"the rollback deployment failed (POST deployments: HTTP 500): live is {V_FAIL}"),
            (gh(), self.cf(deployments(live, PREV), RESTORED, post=failed_post), "escalate",
             f"yet live is now the restored {V_PREV}"),
            (gh(), self.cf(deployments(live, PREV), down), "escalate",
             "the rollback deployment was accepted, and reading the result back failed (GET deployments: HTTP 503): "
             "the live version is unknown"),
            (gh(), self.cf(deployments(live, PREV), down, post=failed_post), "escalate",
             "the rollback deployment failed (POST deployments: HTTP 500), and reading the result back failed"),
        ]
        for g, cf, decision, reason in cases:
            with self.subTest(reason=reason), self.assertRaises(rb.Stop) as caught:
                rb.restore(g, cf, REPO, V, NOW, RUN_URL)
            self.assertEqual(caught.exception.decision, decision)
            self.assertIn(reason, caught.exception.reason)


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

    def test_cloudflare_unwraps_results_and_raises_on_failure(self):
        ok = rb.cloudflare("C", "acct", "w", lambda r, timeout: Response(b'{"success": true, "result": {"a": 1}}'))
        self.assertEqual(ok("GET", "deployments"), {"a": 1})
        bad = rb.cloudflare("C", "acct", "w", lambda r, timeout: Response(b'{"success": false, "errors": [1]}'))
        with self.assertRaisesRegex(RuntimeError, r"\[1\]"):
            bad("GET", "deployments")
        with self.assertRaisesRegex(RuntimeError, "None"):
            rb.cloudflare("C", "a", "w", lambda r, timeout: Response(b"null"))("GET", "x")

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


class OwnerCommandOnRealGit(unittest.TestCase):
    """The owner's command, run for real (up to `gh pr create`) against a bare origin: it reverts exactly the failed
    commit, and the branch's tree is exactly the restored commit's tree, for a merge and for a plain commit."""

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

    def test_a_failed_merge_commit_is_reverted_to_its_first_parent_tree(self):
        self.commit("a.txt", "1")
        git(self.work, "switch", "-q", "-c", "feature")
        self.commit("b.txt", "bad")
        git(self.work, "switch", "-q", "main")
        self.commit("c.txt", "main moved before the merge")
        git(self.work, "merge", "-q", "--no-ff", "-m", "Merge feature", "feature")
        failed = git(self.work, "rev-parse", "HEAD")
        parent = git(self.work, "rev-parse", "HEAD^1")
        git(self.work, "push", "-q", "origin", "main")
        head = self.run_owner(failed, True, self.fresh_clone())
        self.assertEqual(git(self.work, "rev-parse", f"{parent}^{{tree}}"),
                         git(self.origin, "rev-parse", f"refs/heads/revert/{failed[:12]}^{{tree}}"))
        self.assertEqual(git(self.origin, "rev-parse", f"refs/heads/revert/{failed[:12]}"), head)
        self.assertEqual(git(self.origin, "rev-parse", f"refs/heads/revert/{failed[:12]}^"), failed)

    def test_a_plain_failed_commit_is_reverted_alone_even_after_main_moved(self):
        self.commit("a.txt", "1")
        failed = self.commit("a.txt", "bad")
        self.commit("d.txt", "a later, healthy change")
        git(self.work, "push", "-q", "origin", "main")
        clone = self.fresh_clone()
        self.run_owner(failed, False, clone)
        with open(os.path.join(clone, "a.txt"), encoding="utf-8") as f:
            self.assertEqual(f.read(), "1")
        self.assertTrue(os.path.exists(os.path.join(clone, "d.txt")))


def verdict(**over):
    return dict({"decision": "rollback", "reason": "r", "sha": SHA, "parent": PARENT, "merge": True,
                 "failed_version": V_FAIL, "previous_version": V_PREV, "failed_at": "t1"}, **over)


class Outcome(unittest.TestCase):
    def test_every_path(self):
        cases = [
            ({"verdict": {"decision": "refuse", "reason": "stale"}}, ("refuse", "stale")),
            ({"verdict": {}}, ("refuse", "")),
            ({"verdict": verdict(), "passes": "3"}, ("transient", "all 3 re-probes passed")),
            ({"verdict": verdict(), "passes": "1"}, ("escalate", "flapping: 1 of 3")),
            ({"verdict": verdict(), "passes": "0", "restore_status": "refused", "restore_reason": "x"},
             ("refuse", "restore refused: x")),
            ({"verdict": verdict(), "passes": "0"}, ("escalate", "restore did not run: see the run")),
            ({"verdict": verdict(), "passes": "0", "restore_status": "restored", "verify": "FAIL"},
             ("escalate", "restored, but the smoke check of the restored commit says FAIL")),
            ({"verdict": verdict(), "passes": "0", "restore_status": "restored"},
             ("escalate", "restored, but the smoke check of the restored commit says nothing")),
            ({"verdict": verdict(), "passes": "0", "restore_status": "restored", "verify": "PASS"},
             ("restored", "restored and verified")),
        ]
        for e, want in cases:
            with self.subTest(want=want):
                status, why = rb.outcome(e)
                self.assertEqual(status, want[0])
                self.assertIn(want[1], why)


BEFORE = lock({"node_modules/react": "18.3.1", "node_modules/x/node_modules/ws": "8.17.0"}, direct=["react"])
AFTER = lock({"node_modules/react": "18.3.2", "node_modules/x/node_modules/ws": "8.17.0"}, direct=["react"])


class Record(unittest.TestCase):
    def setUp(self):
        self.lines, self.posts = [], []
        self.gh = Fake({f"POST repos/{REPO}/issues": {"html_url": "https://github.com/i/1"}})

    def go(self, e, key="", vulnerable=False, status=200):
        def post(body):
            self.posts.append(body)
            return {"results": [{"vulns": [{"id": "GHSA-x"}]} if vulnerable and q["package"]["name"] == "ws" else {}
                                for q in body["queries"]]}
        e = dict({"run_url": RUN_URL}, **e)
        with mock.patch.object(rb, "send_fact", return_value=status) as sent:
            code = rb.record(self.gh, lambda ref: BEFORE if ref == PARENT else AFTER, post, REPO, e, NOW, key, "site",
                             self.lines.append)
        self.sent = sent
        return code

    def issue(self):
        (call,) = [c for c in self.gh.calls if c[0] == "POST"]
        return call[2]

    def test_a_verified_restore_opens_an_urgent_issue_with_the_one_command_and_sends_the_fact(self):
        e = {"verdict": verdict(), "passes": "0", "restore_status": "restored", "verify": "PASS", "deployment": "d2",
             "restored_at": "t2", "recovered_at": "t3"}
        self.assertEqual(self.go(e, key="k"), 0)
        body = self.issue()["body"]
        self.assertIn(rb.marker(SHA), body)
        self.assertIn("the next merge to `main` deploys it again", body)
        self.assertIn(rb.owner_command(REPO, SHA, True), body)
        self.assertIn('"packageName": "react"', body)
        self.assertIn("`node_modules/react` 18.3.1 -> 18.3.2 (direct)", body)
        self.assertTrue(self.issue()["title"].startswith(f"[rollback restored] site {SHA[:12]}"))
        fact = self.sent.call_args.args[1]
        self.assertEqual((fact["event"], fact["status"], fact["restored_version"], fact["recovered_at"]),
                         ("deploy.rollback", "restored", V_PREV, "t3"))
        self.assertEqual({q["package"]["name"] for q in self.posts[0]["queries"]}, {"react", "ws"})

    def test_without_an_hq_key_a_vulnerable_restore_or_an_hq_refusal_the_run_is_red(self):
        e = {"verdict": verdict(), "passes": "0", "restore_status": "restored", "verify": "PASS"}
        self.assertEqual(self.go(e), 1)
        self.assertIn("::warning::no HQ signing key: no HQ fact sent; the issue is the record", self.lines)
        self.assertEqual(self.go(e, key="k", vulnerable=True), 1)
        self.assertIn("**The restored lockfile has 1 vulnerable package(s):**", self.gh.calls[-1][2]["body"])
        self.assertIn("::error::the restored lockfile has 1 vulnerable package(s)", self.lines)
        self.assertEqual(self.go(e, key="k", status=401), 1)

    def test_escalations_are_recorded_red_and_without_the_revert_command(self):
        self.assertEqual(self.go({"verdict": verdict(), "passes": "2"}, key="k"), 1)
        body = self.issue()["body"]
        self.assertIn("**ESCALATE**: flapping: 2 of 3", body)
        self.assertNotIn("git revert", body)
        self.assertEqual(self.posts, [])  # no OSV check: nothing was restored

    def test_an_escalation_without_a_commit_still_opens_an_issue(self):
        self.assertEqual(self.go({"verdict": {"decision": "escalate", "reason": "no parent"}}), 1)
        self.assertIn("**ESCALATE**: no parent", self.issue()["body"])

    def test_refusals_open_nothing(self):
        self.assertEqual(self.go({"verdict": {"decision": "refuse", "reason": "stale"}}), 0)
        self.assertEqual(self.gh.calls, [])

    def test_a_transient_failure_gets_one_low_priority_issue_that_does_not_use_up_the_rollback(self):
        listed = f"repos/{REPO}/issues?state=all&creator=github-actions%5Bbot%5D&per_page=100"
        self.gh.routes[listed] = [{"body": rb.marker(OTHER)}]
        self.assertEqual(self.go({"verdict": verdict(), "passes": "3"}, key="k"), 0)
        issue = self.issue()
        self.assertTrue(issue["title"].startswith(f"[low priority] site {SHA[:12]}: transient"))
        self.assertIn(rb.transient_marker(SHA), issue["body"])
        self.assertNotIn(rb.marker(SHA), issue["body"])
        self.assertEqual(self.posts, [])
        self.gh.routes[listed] = [{"body": rb.transient_marker(SHA)}]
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
        path = f"repos/{REPO}/actions/workflows/post-deploy-smoke.yml/runs?head_sha={SHA}&event=push&per_page=20"
        answers = iter([{"workflow_runs": []},
                        {"workflow_runs": [{"id": 8, "head_branch": "main", "status": "in_progress"},
                                           {"id": 3, "head_branch": "main", "status": "completed"},
                                           {"id": 9, "head_branch": "other", "status": "completed"}]},
                        {"workflow_runs": [{"id": 8, "head_branch": "main", "status": "completed",
                                            "conclusion": "failure"}]}])
        api = Fake({path: lambda: next(answers)})
        pauses = []
        env = self.env(SHA=SHA, SMOKE_WORKFLOW=CFG["workflow"])
        self.assertEqual(rb.main(["wait"], env, make_gh=lambda t: api, out=self.lines.append, sleep=pauses.append), 0)
        self.assertEqual(self.outputs(), {"run_id": "8", "conclusion": "failure"})
        self.assertEqual(pauses, [rb.WAIT_PAUSE] * 2)

    def test_wait_is_red_when_no_smoke_run_completes(self):
        pauses = []
        with mock.patch.object(rb, "WAIT_POLLS", 3):
            path = f"repos/{REPO}/actions/workflows/post-deploy-smoke.yml/runs?head_sha={SHA}&event=push&per_page=20"
            code = rb.main(["wait"], self.env(SHA=SHA, SMOKE_WORKFLOW=CFG["workflow"]), make_gh=lambda t: Fake({path: {}}),
                           out=self.lines.append, sleep=pauses.append)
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
        self.assertEqual((out["decision"], out["sha"], out["parent"]), ("rollback", SHA, PARENT))
        self.assertEqual(json.loads(out["verdict"])["previous_version"], V_PREV)

    def test_restore_writes_restored_or_the_refusal(self):
        cf = cf_fake(deployments(LIVE, PREV))
        env = self.env(VERDICT=json.dumps(V), CF_TOKEN="c", CF_ACCOUNT="a", WORKER="w")
        self.assertEqual(rb.main(["restore"], env, make_gh=lambda t: gh(), make_cf=lambda *a: cf, now=NOW,
                                 out=self.lines.append), 0)
        self.assertEqual(self.outputs()["status"], "restored")
        os.remove(self.out_file)
        stale = Fake({"deployments": deployments(("d1", V_PREV, 100, None, "2027-01-02T11:00:00Z"))})
        self.assertEqual(rb.main(["restore"], env, make_gh=lambda t: gh(), make_cf=lambda *a: stale, now=NOW,
                                 out=self.lines.append), 0)
        self.assertEqual(self.outputs()["status"], "refused")
        os.remove(self.out_file)
        hot = Fake({"deployments": deployments(("d1", V_FAIL, 100, "auto-rollback of 0123456789ab", "2027-01-02T11:00:00Z"))})
        rb.main(["restore"], env, make_gh=lambda t: gh(), make_cf=lambda *a: hot, now=NOW, out=self.lines.append)
        self.assertEqual(self.outputs()["status"], "escalated")

    def test_record_reads_the_lockfiles_through_the_contents_api(self):
        api = Fake({f"repos/{REPO}/contents/package-lock.json?ref={PARENT}":
                    {"content": base64.b64encode(BEFORE.encode()).decode()},
                    f"repos/{REPO}/contents/package-lock.json?ref={SHA}":
                    {"content": base64.b64encode(AFTER.encode()).decode()},
                    f"POST repos/{REPO}/issues": {"html_url": "u"}})
        env = self.env(VERDICT=json.dumps(verdict()), PASSES="0", RESTORE_STATUS="restored", VERIFY="PASS",
                       HQ_SIGNING_KEY="k")
        with mock.patch.object(rb, "send_fact", return_value=200) as sent:
            code = rb.main(["record"], env, make_gh=lambda t: api, post=lambda b: {"results": [{}] * len(b["queries"])},
                           now=NOW, out=self.lines.append)
        self.assertEqual(code, 0)
        self.assertEqual(sent.call_args.args[1]["recovered_at"], "2027-01-02T12:00:00Z")
        self.assertEqual(sent.call_args.args[3], "site")
        env["VERIFY"] = "FAIL"
        with mock.patch.object(rb, "send_fact", return_value=200):
            self.assertEqual(rb.main(["record"], env, make_gh=lambda t: api, post=None, now=NOW,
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
            api = Fake({f"repos/{REPO}/contents/package-lock.json?ref={PARENT}": {},
                        f"repos/{REPO}/contents/package-lock.json?ref={SHA}": {}})
            self.assertEqual(rb.main(["record"], {**env, "VERDICT": json.dumps({"decision": "refuse"}), "RUN_URL": "u"},
                                     make_gh=lambda t: api, out=self.lines.append), 0)
        made.assert_called_once()
        self.assertEqual(rb.github("t").__name__, "call")
