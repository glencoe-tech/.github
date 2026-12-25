"""policy profiles (policy-v3), against real Git repositories and a recording stand-in for docker.

The stand-in plays the toolchain image: it answers qp's census, run and ratchet from a behaviour file and
records every docker invocation, with the environment the docker client received, so each test can prove
what reached the container. test_profiles_real.py runs the same paths with the real image and qp.
"""
import json
import os
import shutil
import stat
import sys
import tempfile
import unittest
from unittest import mock
from datetime import date, timedelta

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import test_policy  # noqa: E402
from test_policy import Repository  # noqa: E402

FAKE = r'''#!PYTHON
import json, os, subprocess, sys
here = os.path.dirname(os.path.abspath(__file__))
argv = sys.argv[1:]
with open(os.path.join(here, "calls.jsonl"), "a") as f:
    f.write(json.dumps({"argv": argv, "env": sorted(os.environ)}) + "\n")
b = json.load(open(os.path.join(here, "behaviour.json")))
command = argv[argv.index("IMAGE") + 1:]
src = next(v.split(":")[0] for v in argv if v.endswith(":/src"))
def answer(rc, value=None):
    if value is not None:
        print(json.dumps(value))
    sys.exit(rc)
if command[:4] == ["python3", "-I", "-m", "venv"]:
    answer(b.get("venv", 0))
if command[:3] == ["python3", "-I", "-S"]:
    qp = command[4:]
    if qp[:2] == ["census", "--unchecked"]:
        answer(*b.get("unchecked", [0, []]))
    if qp[0] == "census":
        answer(0 if b["census"] else 2, b["census"])
    if qp[0] == "run":
        answer(*b["run"].get(qp[1], [0, []]))
    if qp[0] == "ratchet":
        held = next(v.split(":")[0] for v in argv if v.endswith(":/baseline:ro"))
        open(os.path.join(here, "ratchet-baseline.json"), "w").write(open(os.path.join(held, "baseline.json")).read())
        answer(*b["ratchet"])
if command[0] == "modify-tracked":
    open(os.path.join(src, "code.py"), "a").write("# changed\n")
    answer(0)
answer(b.get("setup", 0))
'''

VERSIONS = {"python": "3.0.0", "go": "3.0.0", "typescript": "1.2.0", "shell": "0.3.0", "opentofu": "0.2.0"}


class Profiles(Repository):
    def setUp(self):
        super().setUp()
        self.write("code.py", "print(1)\n")
        self.commit("code")
        test_policy.git(self.dir, "branch", "-f", "base")
        self.fake = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.fake)
        self.docker = os.path.join(self.fake, "docker")
        with open(self.docker, "w") as f:
            f.write(FAKE.replace("PYTHON", sys.executable))
        os.chmod(self.docker, stat.S_IRWXU)
        self.root = os.path.join(self.fake, "policy-root")
        for name, version in VERSIONS.items():
            os.makedirs(os.path.join(self.root, "quality-profiles", name))
            with open(os.path.join(self.root, "quality-profiles", name, "profile.json"), "w") as f:
                json.dump({"name": name, "version": version}, f)
        self.behave(census=["python"], run={})

    def behave(self, **b):
        with open(os.path.join(self.fake, "behaviour.json"), "w") as f:
            json.dump(b, f)

    def run_profiles(self):
        return self.check("profiles", **{"policy-root": self.root, "image": "IMAGE", "docker": self.docker})

    def calls(self):
        with open(os.path.join(self.fake, "calls.jsonl")) as f:
            return [json.loads(line) for line in f]

    def qp_calls(self):
        return [c["argv"] for c in self.calls() if "-S" in c["argv"]]

    def qp(self, command, profile=None):
        """The qp arguments of the first call of `command` (for `run`, of that profile)."""
        for argv in self.qp_calls():
            args = argv[argv.index("/policy/quality-profiles/qp.py") + 1:]
            if args[0] == command and (profile is None or args[1] == profile):
                return args
        self.fail(f"no qp {command} {profile or ''} call")

    def profiles_contract(self, spec):
        self.rebase_contract(lambda c: c.update(profiles=spec))

    # --- clean-only -------------------------------------------------------------------------------
    def test_clean_tree_passes_and_every_check_is_offline(self):
        code, out = self.run_profiles()
        self.assertEqual(code, 0, out)
        self.assertIn("python 3.0.0 MANDATORY: clean", out)
        for argv in self.qp_calls():
            self.assertIn("--network", argv)
            self.assertEqual(argv[argv.index("--network") + 1], "none")
            self.assertIn("/policy/quality-profiles/qp.py", argv)
            self.assertTrue(any(v.endswith(":/policy:ro") for v in argv), argv)
            self.assertTrue(any(v.endswith("/.git:/src/.git:ro") for v in argv), argv)
            self.assertFalse({"-e", "--env", "--env-file", "--privileged"} & set(argv))
        run = self.qp("run", "python")
        self.assertEqual(run[run.index("--target-python") + 1], "/qp-env/bin/python")

    def test_no_contract_profiles_means_clean_only(self):
        self.behave(census=["python"], run={"python": [1, [{"path": "code.py", "line": 1, "rule": "E1"}]]})
        self.refuses(self.run_profiles(), "python 3.0.0 MANDATORY: 1 finding(s)", "code.py:1 E1")

    def test_mandatory_profile_that_cannot_run_refuses(self):
        self.behave(census=["python"], run={"python": [2, None]})
        self.refuses(self.run_profiles(), "could not check (exit 2)")

    def test_advisory_profile_reports_but_is_never_a_pass_claim(self):
        self.behave(census=["python", "shell"], run={"shell": [1, [{"path": "x.sh", "rule": "SC1"}]]})
        code, out = self.run_profiles()
        self.assertEqual(code, 0, out)
        self.assertIn("shell 0.3.0 ADVISORY, not enforced: 1 finding(s)", out)
        self.assertNotIn("shell 0.3.0 MANDATORY", out)

    def test_empty_census_refuses(self):
        self.behave(census=[], run={})
        self.refuses(self.run_profiles(), "no quality profile applies")

    def test_unchecked_source_refuses(self):
        self.behave(census=["python"], unchecked=[1, [{"path": "lib/x.rb", "kind": "ruby"}, {"path": "y.rs", "kind": "rust"}]], run={})
        self.behave(census=["python"], unchecked=[1, [{"path": "lib/x.rb", "kind": "ruby"}, {"path": "y.rs", "kind": "rust"}]],
                    run={"python": [1, [{"path": "code.py", "line": 1, "rule": "E1"}]]})
        self.refuses(self.run_profiles(), "2 source file(s) no profile checks", "lib/x.rb (ruby)", "python 3.0.0 MANDATORY: 1 finding(s)")
        for broken in ([1, []], [1, ["x.rb"]], [0, [{"path": "x.rb"}]]):
            with self.subTest(broken=broken):
                self.behave(census=["python"], unchecked=broken, run={})
                self.assertEqual(self.run_profiles()[0], 2)

    def test_unchecked_listing_that_cannot_run_is_never_a_pass(self):
        self.behave(census=["python"], unchecked=[2, None], run={})
        self.assertEqual(self.run_profiles()[0], 2)

    def test_go_build_tags_come_from_the_base_contract(self):
        self.profiles_contract({"mode": "clean", "build_tags": [["lifecycletest"], ["a", "b"]]})
        self.behave(census=["go", "python"], run={})
        self.assertEqual(self.run_profiles()[0], 0)
        go = self.qp("run", "go")
        self.assertEqual([v for v in go if v.startswith("--build-tags")], ["--build-tags=lifecycletest", "--build-tags=a,b"])
        py = self.qp("run", "python")
        self.assertNotIn("--build-tags", py)

    def test_a_pull_request_cannot_add_build_tags_or_profiles_settings(self):
        self.write(".github/policy/contract.json", json.dumps({**test_policy.CONTRACT, "profiles": {"mode": "clean", "build_tags": [["x"]]}}))
        self.write("code.py", "print(2)\n")
        self.commit()
        self.refuses(self.run_profiles(), "changes together with")

    # --- the repository's dependencies ------------------------------------------------------------
    def test_setup_runs_with_network_and_the_python_env(self):
        self.profiles_contract({"mode": "clean", "setup": [["{python_env}/bin/pip", "install", "-r", "requirements.lock"]]})
        self.assertEqual(self.run_profiles()[0], 0)
        setup = next(c["argv"] for c in self.calls() if "/qp-env/bin/pip" in c["argv"])
        self.assertNotIn("--network", setup)
        venv = next(c["argv"] for c in self.calls() if "venv" in c["argv"])
        self.assertIn("/qp-env", venv)

    def test_failing_setup_refuses(self):
        self.profiles_contract({"mode": "clean", "setup": [["install"]]})
        self.behave(census=["python"], run={}, setup=1)
        self.refuses(self.run_profiles(), "profiles setup failed: install")

    def test_setup_may_not_change_tracked_files(self):
        self.profiles_contract({"mode": "clean", "setup": [["modify-tracked"]]})
        self.refuses(self.run_profiles(), "setup changed tracked files")

    def test_no_variable_of_the_job_reaches_docker_or_the_container(self):
        hostile = {"PYTHONEXECUTABLE": "/qp-env/bin/python", "MYPYPATH": "/src", "GITHUB_ENV": "/tmp/x",
                   "GITHUB_PATH": "/tmp/y", "GITHUB_TOKEN": "t", "PYTHONPATH": "/src"}
        for k, v in hostile.items():
            os.environ[k] = v
            self.addCleanup(os.environ.pop, k)
        self.profiles_contract({"mode": "clean", "setup": [["install"]]})
        self.assertEqual(self.run_profiles()[0], 0)
        allowed = {"PATH", "HOME", "DOCKER_HOST", "DOCKER_CONTEXT", "DOCKER_CONFIG"}
        for c in self.calls():
            leaked = set(c["env"]) - allowed - {"LC_CTYPE", "__CF_USER_TEXT_ENCODING", "PWD", "SHLVL", "_"}
            self.assertFalse(leaked, c["env"])
            self.assertFalse({"-e", "--env", "--env-file"} & set(c["argv"]))

    def test_the_runners_git_filters_stay_out_of_the_clone(self):
        """The checkout leaves LFS files as pointers; a runner-wide LFS filter must not fail (or fetch) them."""
        self.write(".gitattributes", "*.bin filter=lfs diff=lfs merge=lfs -text\n")
        self.write("big.bin", "version https://git-lfs.github.com/spec/v1\noid sha256:" + "0" * 64 + "\nsize 1\n")
        self.commit()
        runner = os.path.join(self.fake, "runner-gitconfig")
        with open(runner, "w") as f:
            f.write("[filter \"lfs\"]\n\tsmudge = false\n\tclean = false\n\trequired = true\n")
        with mock.patch.dict(os.environ, {"GIT_CONFIG_GLOBAL": runner}):
            code, out = self.run_profiles()
        self.assertEqual(code, 0, out)

    # --- no-regressions (transitional) ------------------------------------------------------------
    def regressions(self, findings, deadline=None, owner="owner@example.invalid"):
        self.write(".github/policy/baseline.json", json.dumps({"kind": "gecq-remediation-inventory", "findings": findings}))
        self.commit()
        test_policy.git(self.dir, "branch", "-f", "base")
        self.profiles_contract({"mode": "no-regressions", "baseline": {
            "inventory": "baseline.json", "owner": owner, "deadline": (deadline or date.today() + timedelta(days=30)).isoformat()}})

    @staticmethod
    def verdict(result="PASS", new=(), resolved=(), remaining=0):
        """qp ratchet's real verdict shape: remaining is a count, resolved a list of fingerprints."""
        return {"result": result, "new": list(new), "resolved": list(resolved), "remaining": remaining,
                "excepted": 0, "exceptions_used": [], "expired_exceptions_in_use": []}

    def test_no_regressions_passes_on_a_pass_verdict_and_passes_no_exceptions(self):
        self.regressions([{"fingerprint": "f1", "rule": "E1", "path": "code.py"}])
        self.behave(census=["python"], run={}, ratchet=[0, self.verdict(remaining=1)])
        code, out = self.run_profiles()
        self.assertEqual(code, 0, out)
        self.assertIn("1 baseline finding(s) remain", out)
        ratchet = self.qp("ratchet")
        self.assertIn("/baseline/baseline.json", ratchet)
        self.assertNotIn("--exceptions", ratchet)
        self.assertNotIn("--write", ratchet)

    def test_a_verdict_of_another_shape_cannot_be_checked(self):
        self.regressions([{"fingerprint": "f1", "rule": "E1", "path": "code.py"}])
        for bad in ({"result": "PASS", "new": [], "resolved": [], "remaining": ["f1"]},
                    {"result": "PASS", "new": [], "remaining": 1},
                    {"result": "PASS", "new": [], "resolved": [], "remaining": True},
                    ["PASS"]):
            self.behave(census=["python"], run={}, ratchet=[0, bad])
            code, out = self.run_profiles()
            self.assertEqual(code, 2, (bad, out))

    def test_no_regressions_refuses_new_findings(self):
        self.regressions([])
        self.behave(census=["python"], run={}, ratchet=[1, self.verdict("FAIL", new=[{"path": "code.py", "rule": "E2"}])])
        self.refuses(self.run_profiles(), "1 finding(s) not in the baseline", "code.py: E2")

    def test_an_advisory_profiles_new_findings_are_shown_never_enforced(self):
        """CTO 2026-12-14 (B): a 0.x profile is advisory in no-regressions mode too; a 1.0.0+ one is not."""
        self.regressions([])
        advisory = {"path": "a.sh", "rule": "shellcheck:SC2086", "profile": "shell"}  # shell is 0.x here
        self.behave(census=["shell", "python"], run={}, ratchet=[1, self.verdict("FAIL", new=[advisory])])
        code, out = self.run_profiles()
        self.assertEqual(code, 0, out)
        self.assertIn("from 0.x profiles (shell), not enforced", out)
        mandatory = {"path": "code.py", "rule": "ruff:F401", "profile": "python"}
        self.behave(census=["shell", "python"], run={}, ratchet=[1, self.verdict("FAIL", new=[advisory, mandatory])])
        self.refuses(self.run_profiles(), "1 finding(s) not in the baseline", "code.py: ruff:F401")

    def test_pass_with_exceptions_is_not_a_pass(self):
        self.regressions([])
        self.behave(census=["python"], run={}, ratchet=[0, self.verdict("PASS WITH EXCEPTIONS")])
        self.assertEqual(self.run_profiles()[0], 1)

    def test_a_security_finding_is_never_baseline_debt(self):
        """CTO, 2026-12-23: no grandfathering of blocking security findings. A baseline holding one is refused even
        when the ratchet passes; ordinary debt beside it is not."""
        for rule in ("ruff:S608", "golangci-lint:gosec", "gecq:suppression-nosec", "gecq:suppression-gosec-disable",
                     "eslint:no-eval", "eslint:@typescript-eslint/no-implied-eval", "eslint:no-new-func"):
            with self.subTest(rule=rule):
                self.regressions([{"fingerprint": "f1", "rule": "ruff:E501", "path": "code.py"},
                                  {"fingerprint": "f2", "rule": rule, "path": "code.py"}])
                self.behave(census=["python"], run={}, ratchet=[0, self.verdict(remaining=2)])
                self.refuses(self.run_profiles(), "1 security finding(s) in .github/policy/baseline.json",
                             f"code.py: {rule}", "never baseline debt")
        # Rules that only look alike stay ordinary debt.
        self.regressions([{"fingerprint": "f1", "rule": "ruff:SIM108", "path": "code.py"},
                          {"fingerprint": "f2", "rule": "eslint:no-evaluate", "path": "code.py"}])
        self.behave(census=["python"], run={}, ratchet=[0, self.verdict(remaining=2)])
        code, out = self.run_profiles()
        self.assertEqual(code, 0, out)

    def test_fixed_findings_must_leave_the_baseline_in_the_same_pull_request(self):
        self.regressions([{"fingerprint": "f1", "rule": "E1", "path": "a"}, {"fingerprint": "f2", "rule": "E1", "path": "b"}])
        self.behave(census=["python"], run={}, ratchet=[0, self.verdict(resolved=["f2"], remaining=1)])
        self.refuses(self.run_profiles(), "1 baseline finding(s) are fixed", "remove them from", "f2")

    def test_the_ratchet_reads_the_pull_requests_own_baseline(self):
        self.regressions([{"fingerprint": "f1", "rule": "E1", "path": "a"}, {"fingerprint": "f2", "rule": "E1", "path": "b"}])
        # The fix and the shrunk inventory arrive together: allowed, and the shrunk one is what qp compares with.
        self.write("code.py", "print(3)\n")
        self.write(".github/policy/baseline.json", json.dumps({"findings": [{"fingerprint": "f1", "rule": "E1", "path": "a"}]}))
        self.commit()
        self.behave(census=["python"], run={}, ratchet=[0, self.verdict(remaining=1)])
        code, out = self.run_profiles()
        self.assertEqual(code, 0, out)
        with open(os.path.join(self.fake, "ratchet-baseline.json")) as f:
            self.assertEqual([x["fingerprint"] for x in json.load(f)["findings"]], ["f1"])

    def test_past_the_deadline_every_finding_blocks_and_the_way_out_stays_open(self):
        """After the deadline the repository is held to clean-only: the baseline no longer excuses anything,
        yet a pull request that leaves no finding, or that graduates the contract, still passes."""
        self.regressions([{"fingerprint": "f1", "rule": "E1", "path": "code.py"}], deadline=date.today() - timedelta(days=1))
        self.behave(census=["python"], run={"python": [1, [{"path": "code.py", "line": 1, "rule": "E1"}]]},
                    ratchet=[0, self.verdict(remaining=1)])
        self.refuses(self.run_profiles(), "Cleanup deadline passed", "python 3.0.0 MANDATORY: 1 finding(s)")
        self.assertFalse([a for a in self.qp_calls() if "ratchet" in a], "the baseline must no longer be consulted")
        # Moving the deadline does not help while findings remain: it is judged under the current contract first.
        moved = {**test_policy.CONTRACT, "profiles": {"mode": "no-regressions", "baseline": {
            "inventory": "baseline.json", "owner": "o", "deadline": "2099-01-01"}}}
        self.write(".github/policy/contract.json", json.dumps(moved))
        self.commit()
        self.refuses(self.run_profiles(), "python 3.0.0 MANDATORY: 1 finding(s)")
        # The cleanup itself passes, and so does the graduation that follows it.
        test_policy.git(self.dir, "reset", "-q", "--hard", "base")
        self.write("code.py", "print(4)\n")
        self.commit()
        self.behave(census=["python"], run={}, ratchet=[0, self.verdict()])
        code, out = self.run_profiles()
        self.assertEqual(code, 0, out)
        test_policy.git(self.dir, "branch", "-f", "base")
        self.write(".github/policy/contract.json", json.dumps({**test_policy.CONTRACT, "profiles": {"mode": "clean"}}))
        self.commit()
        code, out = self.run_profiles()
        self.assertEqual(code, 0, out)

    def test_baseline_may_only_shrink(self):
        self.regressions([{"fingerprint": "f1", "rule": "E1", "path": "a"}, {"fingerprint": "f2", "rule": "E1", "path": "b"}])
        self.behave(census=["python"], run={}, ratchet=[0, self.verdict(remaining=1)])
        self.write(".github/policy/baseline.json", json.dumps({"findings": [{"fingerprint": "f1", "rule": "E1", "path": "a"}]}))
        self.commit()
        self.assertEqual(self.run_profiles()[0], 0)
        self.write(".github/policy/baseline.json", json.dumps({"findings": [{"fingerprint": "f9", "rule": "E1", "path": "a"}]}))
        self.commit()
        self.refuses(self.run_profiles(), "may only shrink")

    def test_build_tags_reach_the_ratchet_too(self):
        self.profiles_contract({"mode": "no-regressions", "build_tags": [["lifecycletest"]], "baseline": {
            "inventory": "baseline.json", "owner": "o", "deadline": (date.today() + timedelta(days=30)).isoformat()}})
        self.write(".github/policy/baseline.json", json.dumps({"findings": []}))
        self.commit()
        test_policy.git(self.dir, "branch", "-f", "base")
        self.behave(census=["go"], run={}, ratchet=[0, self.verdict()])
        self.assertEqual(self.run_profiles()[0], 0)
        self.assertIn("--build-tags=lifecycletest", self.qp("ratchet"))

    def test_a_contract_change_must_also_pass_under_what_it_proposes(self):
        self.regressions([{"fingerprint": "f1", "rule": "E1", "path": "code.py"}])
        graduate = {**test_policy.CONTRACT, "profiles": {"mode": "clean"}}
        self.write(".github/policy/contract.json", json.dumps(graduate))
        self.commit()
        # Passes under the current no-regressions contract, but the proposed clean-only one still finds f1.
        self.behave(census=["python"], run={"python": [1, [{"path": "code.py", "rule": "E1"}]]}, ratchet=[0, self.verdict(remaining=1)])
        self.refuses(self.run_profiles(), "under the proposed contract:", "code.py")
        self.behave(census=["python"], run={}, ratchet=[0, self.verdict()])
        code, out = self.run_profiles()
        self.assertEqual(code, 0, out)

    def test_clean_repository_cannot_return_to_no_regressions(self):
        c = {**test_policy.CONTRACT, "profiles": {"mode": "no-regressions", "baseline": {
            "inventory": "baseline.json", "owner": "o", "deadline": "2099-01-01"}}}
        self.write(".github/policy/baseline.json", json.dumps({"findings": []}))
        self.write(".github/policy/contract.json", json.dumps(c))
        self.commit()
        self.refuses(self.run_profiles(), "cannot go back to no-regressions")

    # --- the contract ---------------------------------------------------------------------------
    def test_invalid_profiles_contracts_cannot_be_checked(self):
        for spec in ({"mode": "lenient"}, {"mode": "no-regressions"}, {"mode": "clean", "build_tags": [["bad tag"]]},
                     {"mode": "clean", "baseline": {}}, {"mode": "clean", "exceptions": []},
                     {"mode": "no-regressions", "baseline": {"inventory": "../x.json", "owner": "o", "deadline": "2099-01-01"}},
                     {"mode": "no-regressions", "baseline": {"inventory": "b.json", "owner": " ", "deadline": "2099-01-01"}},
                     {"mode": "no-regressions", "baseline": {"inventory": "b.json", "owner": "o", "deadline": "soon"}}):
            with self.subTest(spec=spec):
                self.profiles_contract(spec)
                self.assertEqual(self.run_profiles()[0], 2)


if __name__ == "__main__":
    unittest.main()
