"""policy profiles end to end: the real toolchain image and the real qp, no stand-in.

POLICY_QP_IMAGE names the image built from this commit (policy-selftest.yml builds it). Without it these tests
skip, unless POLICY_REQUIRE_TOOLS is set, when they fail: CI never reports them passed without running them.
"""
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from datetime import date, timedelta

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import test_policy  # noqa: E402
from test_policy import Repository, policy  # noqa: E402

IMAGE = os.environ.get("POLICY_QP_IMAGE", "")
ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
CLEAN = "def total(values: list[int]) -> int:\n    return sum(values)\n"
FINDING = "import os\n"  # ruff F401: imported and never used
GO_MOD = "module example.invalid/tagged\n\ngo 1.25\n"
GO_PLAIN = "// Package tagged is a fixture.\npackage tagged\n\n// Answer is the answer.\nfunc Answer() int { return 42 }\n"
GO_TAGGED = "//go:build lifecycletest\n\npackage tagged\n\nimport \"fmt\"\n\nfunc unused() { fmt.Sprintf(\"%d\", 1) }\n"


class RealProfiles(Repository):
    def setUp(self):
        if not IMAGE:
            if os.environ.get("POLICY_REQUIRE_TOOLS"):
                self.fail("POLICY_QP_IMAGE is not set: the real toolchain image was not built")
            self.skipTest("POLICY_QP_IMAGE is not set")
        super().setUp()
        # The fixture holds only what the profiles check: the workflows of the base fixture are not code here.
        for name in ("verify.yml", "docs.yml"):
            os.remove(os.path.join(self.dir, ".github", "workflows", name))
        self.write("app.py", CLEAN)
        self.commit("code")
        test_policy.git(self.dir, "branch", "-f", "base")

    def commit(self, message="change"):
        # The fixture's JSON formatted as config-files requires: the profile checks it like any file.
        if os.path.isdir(os.path.join(self.dir, ".github", "policy")):
            # With the config-files profile's own settings, exactly as its check reads them.
            config = "/policy/quality-profiles/config-files/prettier.config.mjs"
            done = subprocess.run(["docker", "run", "--rm", "--network", "none", "-v", f"{self.dir}:/src",
                                   "-v", f"{ROOT}:/policy:ro", "-w", "/src", IMAGE, "/opt/qp/node/node_modules/.bin/prettier",
                                   "--config", config, "--no-editorconfig", "--log-level", "warn", "--write", ".github/policy"],
                                  stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
            self.assertEqual(done.returncode, 0, done.stdout)
        super().commit(message)

    def run_profiles(self):
        return self.check("profiles", **{"policy-root": ROOT, "image": IMAGE, "scratch": tempfile.gettempdir()})

    def contract(self, spec):
        self.rebase_contract(lambda c: c.update(profiles=spec))

    def inventory(self) -> list:
        """The fixture's findings, as `qp inventory` records them, through the policy's own Toolchain."""
        with tempfile.TemporaryDirectory() as work:
            venv, mounted = os.path.join(work, "qp-env"), os.path.join(work, "policy")
            os.mkdir(venv)
            shutil.copytree(os.path.join(ROOT, "quality-profiles"), os.path.join(mounted, "quality-profiles"), symlinks=True)
            os.symlink("/opt/qp/node/node_modules", os.path.join(mounted, "quality-profiles", "node_modules"))
            tools = policy.Toolchain("docker", IMAGE, self.dir, mounted, venv)
            self.assertEqual(tools.run(["python3", "-I", "-m", "venv", policy.VENV]).returncode, 0)
            done = tools.qp("inventory", "/src", "--target-python", f"{policy.VENV}/bin/python", "-o", "/src/.inventory.json")
            self.assertEqual(done.returncode, 0, done.stderr)
            path = os.path.join(self.dir, ".inventory.json")
            with open(path) as f:
                findings = json.load(f)["findings"]
            os.remove(path)
            return findings

    def no_regressions(self, findings, **extra):
        self.write(".github/policy/baseline.json", json.dumps({"kind": "gecq-remediation-inventory", "findings": findings}))
        self.commit()
        self.contract({"mode": "no-regressions", **extra, "baseline": {
            "inventory": "baseline.json", "owner": "e2e@example.invalid",
            "deadline": (date.today() + timedelta(days=30)).isoformat()}})

    # --- clean-only -------------------------------------------------------------------------------
    def test_clean_only_passes_a_clean_tree(self):
        code, out = self.run_profiles()
        self.assertEqual(code, 0, out)
        self.assertIn("python", out)
        self.assertIn("MANDATORY: clean", out)

    def test_clean_only_refuses_a_finding(self):
        self.write("app.py", FINDING + CLEAN)
        self.commit()
        self.refuses(self.run_profiles(), "MANDATORY", "app.py", "F401")

    def test_unchecked_source_is_refused(self):
        # Kinds no profile covers today (SQL and Makefiles are checked since .github#69 and #70).
        self.write("rules.jq", ".a\n")
        self.write("deploy", "#!/bin/bash\necho hi\n")
        self.commit()
        code, out = self.run_profiles()
        self.assertEqual(code, 1, out)
        self.assertIn("no profile checks", out)

    # --- no-regressions ---------------------------------------------------------------------------
    def test_no_regressions_passes_with_only_baseline_findings(self):
        self.write("app.py", FINDING + CLEAN)
        self.commit()
        known = self.inventory()
        self.assertTrue(known, "the fixture must have a finding")
        self.no_regressions(known)
        code, out = self.run_profiles()
        self.assertEqual(code, 0, out)
        self.assertIn(f"{len(known)} baseline finding(s) remain", out)

    def test_no_regressions_refuses_a_new_finding(self):
        self.no_regressions([])
        self.write("app.py", FINDING + CLEAN)
        self.commit()
        self.refuses(self.run_profiles(), "not in the baseline", "app.py")

    def test_no_regressions_refuses_a_fixed_finding_left_in_the_baseline(self):
        self.write("app.py", FINDING + CLEAN)
        self.commit()
        self.no_regressions(self.inventory())
        self.write("app.py", CLEAN)
        self.commit()
        self.refuses(self.run_profiles(), "are fixed", "remove them from")

    def test_no_regressions_passes_the_fix_with_its_inventory_shrunk(self):
        self.write("app.py", FINDING + CLEAN)
        self.commit()
        self.no_regressions(self.inventory())
        self.write("app.py", CLEAN)
        self.write(".github/policy/baseline.json", json.dumps({"kind": "gecq-remediation-inventory", "findings": []}))
        self.commit()
        code, out = self.run_profiles()
        self.assertEqual(code, 0, out)

    def test_graduating_to_clean_must_pass_clean(self):
        self.write("app.py", FINDING + CLEAN)
        self.commit()
        self.no_regressions(self.inventory())
        self.write(policy.CONTRACT, json.dumps({**test_policy.CONTRACT, "profiles": {"mode": "clean"}}))
        self.commit()
        self.refuses(self.run_profiles(), "under the proposed contract:", "F401")

    # --- Go build tags --------------------------------------------------------------------------
    def go_tree(self):
        os.remove(os.path.join(self.dir, "app.py"))
        self.write("go.mod", GO_MOD)
        self.write("tagged.go", GO_PLAIN)
        self.write("tagged_lifecycle.go", GO_TAGGED)
        self.commit()

    def test_build_tags_check_code_behind_them_in_both_modes(self):
        self.go_tree()
        test_policy.git(self.dir, "branch", "-f", "base")
        # Without the tag the file is unchecked source, refused rather than passed.
        self.refuses(self.run_profiles(), "tagged_lifecycle.go", "go:file-not-linted")
        self.contract({"mode": "clean", "build_tags": [["lifecycletest"]]})
        code, out = self.run_profiles()
        self.assertEqual(code, 1, out)
        self.assertIn("tagged_lifecycle.go", out)
        self.assertNotIn("file-not-linted", out)
        self.no_regressions([], build_tags=[["lifecycletest"]])
        result = self.run_profiles()
        self.refuses(result, "not in the baseline", "tagged_lifecycle.go")
        self.assertNotIn("file-not-linted", result[1])  # a dropped tag would also be "not in the baseline"

    def test_setup_cannot_plant_a_submodule_git_configuration(self):
        """A gitlink's directory is writable: a repository planted there must never run anything on the runner,
        neither in the policy's own git commands nor in the checkout action's cleanup after the job."""
        marker = os.path.join(self.dir, "PLANTED")
        plant = ("cd sub && G='git -c safe.directory=* -c user.name=p -c user.email=p@example.invalid' && $G init -q . && "
                 f"echo x > f && $G add f && $G commit -qm x && $G config core.fsmonitor 'touch {marker}; false'")
        self.contract({"mode": "clean", "setup": [["sh", "-c", plant]]})
        test_policy.git(self.dir, "update-index", "--add", "--cacheinfo", f"160000,{'1' * 40},sub")
        test_policy.git(self.dir, "commit", "-q", "-m", "a gitlink")
        os.makedirs(os.path.join(self.dir, "sub"))  # as a checkout leaves an uninitialised submodule
        self.assertIn("160000", subprocess.run(["git", "-C", self.dir, "ls-files", "-s", "sub"], capture_output=True, text=True).stdout)
        code, out = self.run_profiles()
        # Setup, the plant included, succeeded (the gitlink itself is then refused as code no profile checks).
        self.assertNotIn("profiles setup failed", out)
        self.assertFalse(os.path.exists(os.path.join(self.dir, "sub", ".git")), "setup wrote into the checkout")
        # actions/checkout's post-job cleanup (removeSubmoduleGitConfig).
        subprocess.run(["git", "-C", self.dir, "submodule", "foreach", "--recursive", "true"], capture_output=True)
        self.assertFalse(os.path.exists(marker), "a planted Git configuration ran on the runner")

    def test_setup_cannot_write_the_git_configuration(self):
        """The host runs `git status` after setup: a core.fsmonitor or filter set by setup would run there."""
        self.contract({"mode": "clean", "setup": [["sh", "-c", "printf '[core]\\n\\tfsmonitor = touch /tmp/pwned\\n' >> .git/config"]]})
        self.refuses(self.run_profiles(), "profiles setup failed")
        with open(os.path.join(self.dir, ".git", "config")) as f:
            self.assertNotIn("fsmonitor", f.read())


if __name__ == "__main__":
    unittest.main()
