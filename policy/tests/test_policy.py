"""Every rule is exercised failing as well as passing, against real Git repositories."""
import contextlib
import copy
import io
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))
import policy  # noqa: E402

SHA = "a" * 40
CONTRACT = {
    "version": 1,
    "gates": {"verify.yml": {"verify": ["npm ci --ignore-scripts", "npm run verify"]}},
    "privileged": {"verify.yml": {"release": {"environment": "production", "runs-on": "lane"}}},
    "runners": ["lane"],
    "quality": {"commands": [[sys.executable, "-c", "open('ran', 'w')"]]},
}
VERIFY = f"""\
name: verify
on:
  pull_request:
  push:
    branches: [main]
permissions:
  contents: read
jobs:
  verify:
    runs-on: lane
    steps:
      - uses: actions/checkout@{SHA} # v7
        with:
          persist-credentials: false
      - run: npm ci --ignore-scripts
      - run: npm run verify
  release:
    needs: verify
    if: github.ref == 'refs/heads/main' && github.event_name != 'pull_request'
    runs-on: lane
    environment: production
    steps:
      - uses: actions/checkout@{SHA} # v7
        with:
          persist-credentials: false
      - env:
          TOKEN: ${{{{ secrets.TOKEN }}}}
        run: ./deploy
"""


def git(directory, *args):
    env = {**os.environ, "GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_NOSYSTEM": "1"}
    subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@example.invalid", "-c", "init.defaultBranch=main",
                    "-c", "commit.gpgsign=false", "-C", directory, *args], check=True, capture_output=True, env=env)


class Repository(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.dir)
        git(self.dir, "init", "-q")
        self.write(policy.CONTRACT, json.dumps(CONTRACT))
        self.write(".github/workflows/verify.yml", VERIFY)
        self.commit("base")
        git(self.dir, "branch", "base")

    def write(self, path, text):
        full = os.path.join(self.dir, path)
        os.makedirs(os.path.dirname(full), exist_ok=True)
        with open(full, "w", encoding="utf-8") as f:
            f.write(text)

    def commit(self, message="change"):
        git(self.dir, "add", "-A")
        git(self.dir, "commit", "-q", "--allow-empty", "-m", message)

    def rebase_contract(self, change):
        c = copy.deepcopy(CONTRACT)
        change(c)
        self.write(policy.CONTRACT, json.dumps(c))
        self.commit()
        git(self.dir, "branch", "-f", "base")

    def check(self, name="workflows", **tools):
        out = io.StringIO()
        argv = [name, self.dir, "--base", "base"] + [x for k, v in tools.items() for x in (f"--{k}", v)]
        with contextlib.redirect_stdout(out):
            code = policy.main(argv)
        return code, out.getvalue()

    def edited(self, old, new, count=1):
        self.assertIn(old, VERIFY)
        self.write(".github/workflows/verify.yml", VERIFY.replace(old, new, count))
        self.commit()
        return self.check()

    def refuses(self, result, *texts):
        code, out = result
        self.assertEqual(code, 1, out)
        for t in texts:
            self.assertIn(t, out)


class WorkflowRules(Repository):
    def test_the_base_passes(self):
        self.assertEqual(self.check()[0], 0)

    def test_refused_edits(self):
        gate, rel = "  verify:\n", "  release:\n"
        cases = {
            "gate skipped": (gate, gate + "    if: false\n", "sets `if`"),
            "gate may fail": (gate, gate + "    continue-on-error: true\n", "sets `continue-on-error`"),
            "gate renamed": (gate, "  verify2:\n", "'verify' is missing"),
            "gate emptied": ("      - run: npm run verify\n", "", "does not run exactly 'npm run verify'"),
            "gate neutralised": ("npm run verify", "npm run verify || true", "does not run exactly"),
            "gate step conditional": ("- run: npm run verify", "- if: false\n        run: npm run verify", "does not run exactly"),
            "gate step shell": ("- run: npm run verify", "- shell: cat {0}\n        run: npm run verify", "does not run exactly"),
            "gate step may fail": ("- run: npm run verify", "- continue-on-error: true\n        run: npm run verify", "a step sets"),
            "gate path filter": ("  pull_request:\n", "  pull_request:\n    paths: [docs/**]\n", "filtered by ['paths']"),
            "gate branch filter": ("  pull_request:\n", "  pull_request:\n    branches: [x]\n", "filtered by ['branches']"),
            "gate types": ("  pull_request:\n", "  pull_request:\n    types: [labeled]\n", "leave out"),
            "gate not on PRs": ("  pull_request:\n", "", "does not run on pull_request"),
            "gate not on push": ("  push:\n    branches: [main]\n", "", "does not run on push"),
            "gate off main": ("branches: [main]", "branches: [x]", "push does not cover main"),
            "bad trigger": ("  push:\n", "  pull_request_target:\n  push:\n", "'pull_request_target' is not allowed"),
            "workflow_run": ("  push:\n", "  workflow_run:\n    workflows: [x]\n  push:\n", "'workflow_run' is not allowed"),
            "no permissions": ("permissions:\n  contents: read\n", "", "no top-level `permissions`"),
            "write permissions": ("contents: read", "contents: write", "grants write"),
            "write-all": ("permissions:\n  contents: read\n", "permissions: write-all\n", "grants write"),
            "oidc": ("contents: read", "id-token: write", "grants write"),
            "null permissions": ("permissions:\n  contents: read\n", "permissions:\n", "grants write"),
            "job write": (gate, gate + "    permissions:\n      contents: write\n", "grants write permissions"),
            "unpinned": (f"actions/checkout@{SHA}", "actions/checkout@v7", "not pinned"),
            "local action": (f"actions/checkout@{SHA}", "./action", "not pinned"),
            "docker action": (f"actions/checkout@{SHA}", "docker://alpine", "not pinned"),
            "secret in a gate": ("- run: npm run verify", "- env: {A: '${{ secrets.TOKEN }}'}\n        run: npm run verify", "reads secrets without"),
            "secret, upper case": ("- run: npm run verify", "- env: {A: '${{ toJSON(SECRETS) }}'}\n        run: npm run verify", "reads secrets without"),
            "secret in if": ("- run: npm ci", "- if: secrets.A != ''\n        run: npm ci", "reads secrets without"),
            "secret in top env": ("jobs:\n", "env: {A: '${{ secrets.A }}'}\njobs:\n", "outside a job"),
            "secrets inherit": (gate, "  other:\n    uses: o/r/.github/workflows/x.yml@" + SHA + "\n    secrets: inherit\n" + gate, "passes secrets"),
            "new environment job": (gate, "  x:\n    runs-on: lane\n    environment: production\n    steps: []\n" + gate, "does not declare"),
            "other environment": ("environment: production", "environment: staging", "environment is 'staging'"),
            "computed environment": ("environment: production", "environment: ${{ inputs.e }}", "environment is"),
            "environment dropped": ("    environment: production\n", "", "lost its environment"),
            "release runner": ("    runs-on: lane\n    environment", "    runs-on: other\n    environment", "the contract declares 'lane'"),
            "unknown runner": ("    runs-on: lane\n    steps", "    runs-on: shared\n    steps", "is not one of"),
            "runner list": ("    runs-on: lane\n    steps", "    runs-on: [self-hosted]\n    steps", "is not one of"),
            "computed runner": ("    runs-on: lane\n    steps", "    runs-on: ${{ inputs.r }}\n    steps", "is not one of"),
            "release off main": ("github.ref == 'refs/heads/main' && ", "", "one of them"),
            "release or": ("!= 'pull_request'", "!= 'pull_request' || true", "plain &&"),
            "release after failure": ("!= 'pull_request'", "!= 'pull_request' && always()", "after a failed gate"),
            "release without gate": ("    needs: verify\n", "", "does not need a gate"),
            "release container": (rel, rel + "    container: alpine\n", "sets `container`"),
            "release cache": ("- env:\n", f"- uses: actions/setup-node@{SHA}\n        with: {{cache: npm}}\n      - env:\n", "restores a cache"),
            "release cache action": ("- env:\n", f"- uses: actions/cache@{SHA}\n      - env:\n", "restores a cache"),
            "release cache subaction": ("- env:\n", f"- uses: actions/cache/restore@{SHA}\n      - env:\n", "restores a cache"),
            "release artifact": ("- env:\n", f"- uses: actions/download-artifact@{SHA}\n      - env:\n", "downloads an artifact"),
            "alias": ("permissions:\n", "x: &a {}\ny: *a\npermissions:\n", "anchor is not allowed"),
            "tag": ("name: verify", "name: !!str verify", "tag is not allowed"),
            "duplicate key": ("name: verify\n", "name: verify\nname: again\n", "duplicate key"),
            "not yaml": ("name: verify\n", "name: [\n", "unreadable"),
        }
        for name, (old, new, text) in cases.items():
            with self.subTest(name):
                self.refuses(self.edited(old, new), text)

    def test_allowed_edits(self):
        for name, (old, new) in {
            "action bump": (f"actions/checkout@{SHA}", "actions/checkout@" + "b" * 40),
            "extra gate step": ("- run: npm run verify", "- run: npm run lint\n      - run: npm run verify"),
            "the word secrets": ("- run: npm ci", "- name: scan secrets\n        run: npm ci"),
            "explicit types": ("  pull_request:\n", "  pull_request:\n    types: [opened, synchronize, reopened, edited]\n"),
            "quoted on": ("on:\n", "'on':\n"),
            "transitive need": ("  release:\n    needs: verify", "  mid:\n    needs: verify\n    runs-on: lane\n    steps: []\n  release:\n    needs: [mid]"),
        }.items():
            with self.subTest(name):
                code, out = self.edited(old, new)
                self.assertEqual(code, 0, out)

    def test_deleted_gate_workflow(self):
        git(self.dir, "rm", "-q", ".github/workflows/verify.yml")
        self.write(".github/workflows/other.yml", "on: push\npermissions: {}\njobs: {a: {runs-on: lane, steps: []}}\n")
        self.commit()
        self.refuses(self.check(), "verify.yml is missing")

    def test_no_workflows_at_all(self):
        git(self.dir, "rm", "-q", ".github/workflows/verify.yml")
        self.commit()
        self.assertEqual(self.check()[0], 2)

    def test_second_workflow_is_held_to_the_rules(self):
        self.write(".github/workflows/extra.yaml", "on: issue_comment\njobs: {a: {runs-on: lane, steps: []}}\n")
        self.commit()
        self.refuses(self.check(), "extra.yaml: trigger 'issue_comment'", "extra.yaml: no top-level")

    def test_symlinked_workflow(self):
        os.symlink("verify.yml", os.path.join(self.dir, ".github/workflows/copy.yml"))
        self.commit()
        self.refuses(self.check(), "is a symlink")


class Contract(Repository):
    def test_a_change_to_the_contract_is_refused_and_not_used(self):
        weak = copy.deepcopy(CONTRACT)
        weak["gates"]["verify.yml"]["verify"] = ["true"]
        self.write(policy.CONTRACT, json.dumps(weak))
        self.refuses(self.edited("npm run verify", "true"), "differs from base", "does not run exactly 'npm run verify'")

    def test_any_change_under_the_policy_directory(self):
        self.write(policy.POLICY_DIR + "/extra.mjs", "x")
        self.commit()
        self.refuses(self.check(), "differs from base")

    def test_deleting_the_contract(self):
        git(self.dir, "rm", "-rq", policy.POLICY_DIR)
        self.commit()
        self.refuses(self.check(), "differs from base")

    def test_no_contract_on_the_base(self):
        git(self.dir, "rm", "-rq", policy.POLICY_DIR)
        self.commit()
        git(self.dir, "branch", "-f", "base")
        for check in ("workflows", "quality"):
            self.assertEqual(self.check(check)[0], 2)

    def test_an_empty_contract_proves_nothing(self):
        for key in ("gates", "runners"):
            self.rebase_contract(lambda c, key=key: c.update({key: type(c[key])()}))
            self.assertEqual(self.check()[0], 2, key)
        self.rebase_contract(lambda c: c.update(quality={"commands": []}))
        self.assertEqual(self.check("quality")[0], 2)

    def test_unknown_fields_and_bad_json(self):
        self.rebase_contract(lambda c: c.update(extra=1))
        self.assertEqual(self.check()[0], 2)
        self.write(policy.CONTRACT, "{")
        self.commit()
        git(self.dir, "branch", "-f", "base")
        self.assertEqual(self.check()[0], 2)

    def test_unreadable_base(self):
        for base in ("", "--all", "a b", "missing"):
            with contextlib.redirect_stdout(io.StringIO()):
                self.assertEqual(policy.main(["workflows", self.dir, f"--base={base}"]), 2, base)


class Quality(Repository):
    def reporting(self, report, minimum):
        code = f"import json,sys; json.dump({report!r}, open(sys.argv[1], 'w'))"
        self.rebase_contract(lambda c: c.update(quality={"commands": [[sys.executable, "-c", code, "{report}"]], "min_tests": minimum}))
        return self.check("quality")

    def test_runs_the_contract_command(self):
        self.assertEqual(self.check("quality")[0], 0)
        self.assertTrue(os.path.exists(os.path.join(self.dir, "ran")))

    def test_failing_and_missing_commands(self):
        self.rebase_contract(lambda c: c["quality"].update(commands=[[sys.executable, "-c", "raise SystemExit(3)"]]))
        self.refuses(self.check("quality"), "quality command failed")
        self.rebase_contract(lambda c: c["quality"].update(commands=[["no-such-command-here"]]))
        self.assertEqual(self.check("quality")[0], 2)

    def test_policy_files_come_from_the_base(self):
        self.rebase_contract(lambda c: c["quality"].update(commands=[[sys.executable, "-c", "import os,sys; sys.exit(not os.path.isfile(sys.argv[1]))", "{policy}/contract.json"]]))
        self.assertEqual(self.check("quality")[0], 0)

    def test_no_credential_reaches_a_command(self):
        os.environ["GITHUB_TOKEN"] = "x"
        self.addCleanup(os.environ.pop, "GITHUB_TOKEN")
        self.rebase_contract(lambda c: c["quality"].update(commands=[[sys.executable, "-c", "import os,sys; sys.exit('GITHUB_TOKEN' in os.environ)"]]))
        self.assertEqual(self.check("quality")[0], 0)

    def test_test_counts(self):
        self.assertEqual(self.reporting({"numTotalTests": 5, "numPassedTests": 5}, 5)[0], 0)
        self.refuses(self.reporting({"numTotalTests": 5, "numPassedTests": 4}, 4), "did not pass")
        self.refuses(self.reporting({"numTotalTests": 4, "numPassedTests": 4}, 5), "fewer than")
        self.refuses(self.reporting({"numTotalTests": 0, "numPassedTests": 0}, 1), "fewer than")
        self.assertEqual(self.reporting({}, 1)[0], 2)

    def test_missing_report(self):
        self.rebase_contract(lambda c: c["quality"].update(min_tests=1))
        self.assertEqual(self.check("quality")[0], 2)


def tool(name):
    path = os.environ.get(f"POLICY_{name.upper()}") or (shutil.which(name) or "")
    if not path and os.environ.get("POLICY_REQUIRE_TOOLS"):
        raise RuntimeError(f"{name} is required here")
    return path


@unittest.skipUnless(tool("gitleaks"), "gitleaks is not installed")
class Secrets(Repository):
    # Built at run time, so this file holds no secret.
    LEAK = "token = 'ghp_" + "".join("aB3dE5gH7jK9mN1pQ2sT4vW6xY8zC0fL5rU7"[i] for i in range(36)) + "'\n"

    def scan(self):
        return self.check("secrets", gitleaks=tool("gitleaks"))

    def test_clean(self):
        code, out = self.scan()
        self.assertEqual(code, 0, out)

    def test_planted(self):
        self.write("a.py", self.LEAK)
        self.commit()
        code, out = self.scan()
        self.refuses((code, out), "found a secret")
        self.assertNotIn(self.LEAK.split("'")[1], out)

    def test_deleted_later_is_still_found(self):
        self.write("a.py", self.LEAK)
        self.commit()
        git(self.dir, "rm", "-q", "a.py")
        self.commit()
        self.refuses(self.scan(), "found a secret")

    def test_repository_settings_are_ignored(self):
        for path, text in {
            ".gitleaks.toml": "[extend]\nuseDefault = true\n[allowlist]\npaths = ['''.*''']\n",
            ".gitattributes": "* binary\n*.py -diff\n",
        }.items():
            with self.subTest(path):
                git(self.dir, "checkout", "-q", "-B", "main", "base")
                self.write(path, text)
                self.write("a.py", self.LEAK)
                self.commit()
                self.refuses(self.scan(), "found a secret")

    def test_inline_allow_is_ignored(self):
        self.write("a.py", self.LEAK.rstrip() + " # gitleaks:allow\n")
        self.commit()
        self.refuses(self.scan(), "found a secret")

    def test_gitleaksignore_is_ignored(self):
        self.write("a.py", self.LEAK)
        self.commit()
        head = subprocess.run(["git", "-C", self.dir, "rev-parse", "HEAD"], capture_output=True, text=True).stdout.strip()
        self.write(".gitleaksignore", f"{head}:a.py:github-pat:1\n{head}:a.py:generic-api-key:1\na.py:github-pat:1\n")
        self.commit()
        self.refuses(self.scan(), "found a secret")

    def test_a_file_git_calls_binary(self):
        self.write("a.py", "\0\n" + self.LEAK)
        self.commit()
        self.refuses(self.scan(), "found a secret")

    def test_only_the_base_can_except_a_fingerprint(self):
        self.write("a.py", self.LEAK)
        self.commit()
        head = subprocess.run(["git", "-C", self.dir, "rev-parse", "HEAD"], capture_output=True, text=True).stdout.strip()
        self.write(policy.IGNORED, f"{head}:a.py:github-pat:1\n")
        self.commit()
        self.refuses(self.scan(), "found a secret")
        git(self.dir, "branch", "-f", "base")
        code, out = self.scan()
        self.assertEqual(code, 0, out)
        self.write("b.py", self.LEAK)
        self.commit()
        self.refuses(self.scan(), "found a secret")

    def test_a_secret_added_by_a_merge_commit(self):
        git(self.dir, "checkout", "-q", "-b", "side", "base")
        self.commit("side")
        git(self.dir, "checkout", "-q", "main")
        self.commit("main")
        git(self.dir, "merge", "-q", "--no-ff", "--no-commit", "side")
        self.write("a.py", self.LEAK)
        self.commit("merge")
        self.refuses(self.scan(), "found a secret")

    def test_shallow_history_cannot_be_scanned(self):
        self.commit("second")
        shallow = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, shallow)
        subprocess.run(["git", "clone", "-q", "--depth=1", f"file://{self.dir}", shallow], check=True)
        with contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(policy.main(["secrets", shallow, "--base", "HEAD", "--gitleaks", tool("gitleaks")]), 2)

    def test_a_missing_scanner_is_not_a_pass(self):
        self.assertEqual(self.check("secrets", gitleaks="/no/such/gitleaks")[0], 2)
        self.assertEqual(self.check("secrets", gitleaks=shutil.which("false"))[0], 2)


@unittest.skipUnless(tool("zizmor"), "zizmor is not installed")
class Zizmor(Repository):
    INJECTION = "      - run: echo ${{ github.event.pull_request.title }}\n"

    def audit(self):
        return self.check("zizmor", zizmor=tool("zizmor"))

    def inject(self, line=INJECTION):
        self.write(".github/workflows/verify.yml", VERIFY.replace("      - run: npm run verify\n", line))
        self.commit()

    def test_clean(self):
        code, out = self.audit()
        self.assertEqual(code, 0, out)

    def test_template_injection(self):
        self.inject()
        self.refuses(self.audit(), "zizmor found")

    def test_repository_settings_and_ignores_do_nothing(self):
        self.write("zizmor.yml", "rules: {template-injection: {disable: true}}\n")
        self.write(".github/zizmor.yml", "rules: {template-injection: {disable: true}}\n")
        self.inject(self.INJECTION.rstrip() + " # zizmor: ignore[template-injection]\n")
        self.refuses(self.audit(), "zizmor found")


class ZizmorMissing(Repository):
    def test_a_missing_scanner_is_not_a_pass(self):
        self.assertEqual(self.check("zizmor", zizmor="/no/such/zizmor")[0], 2)
        self.assertEqual(self.check("zizmor", zizmor=shutil.which("false"))[0], 2)


if __name__ == "__main__":
    unittest.main()
