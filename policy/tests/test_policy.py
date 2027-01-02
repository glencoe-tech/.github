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
import tomllib
import unittest
import unittest.mock
from datetime import date

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))
import policy  # noqa: E402

SHA = "a" * 40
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


OPEN = f"""\
name: docs
on:
  pull_request:
permissions:
  contents: read
jobs:
  docs:
    runs-on: lane
    steps:
      - uses: actions/checkout@{SHA} # v7
        with:
          persist-credentials: false
      - run: npm run docs
"""
CONTRACT = {
    "version": 1,
    "locked": {"verify.yml": policy.digest(VERIFY.encode())},
    "runners": ["lane"],
    "quality": {"commands": [[sys.executable, "-c", "open('ran', 'w')"]]},
}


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
        self.write(".github/workflows/docs.yml", OPEN)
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

    def edited(self, old, new, text=VERIFY, name="verify.yml"):
        self.assertIn(old, text)
        self.write(f".github/workflows/{name}", text.replace(old, new, 1))
        self.commit()
        return self.check()

    def refuses(self, result, *texts):
        code, out = result
        self.assertEqual(code, 1, out)
        for t in texts:
            self.assertIn(t, out)


class Locked(Repository):
    """A workflow that can reach a credential. The first group passed an earlier, rule-based check."""

    def test_the_base_passes(self):
        code, out = self.check()
        self.assertEqual(code, 0, out)

    def test_any_edit_is_refused(self):
        gate, condition = "  verify:\n", "github.ref == 'refs/heads/main' && github.event_name != 'pull_request'"
        for name, (old, new) in {
            "job default shell": (gate, gate + "    defaults: {run: {shell: 'cat {0}'}}\n"),
            "workflow default shell": ("jobs:\n", "defaults: {run: {shell: 'cat {0}'}}\njobs:\n"),
            "workflow env": ("jobs:\n", "env: {BASH_ENV: x}\njobs:\n"),
            "step before the gate": ("      - run: npm ci", "      - run: echo BASH_ENV=x >> $GITHUB_ENV\n      - run: npm ci"),
            "negated branch": ("branches: [main]", "branches: [main, '!main']"),
            "release after failure": (condition, "github.ref == 'refs/heads/main' && !success()"),
            "bridge over a failed gate": ("  release:\n    needs: verify", "  b:\n    needs: verify\n    if: always()\n    runs-on: lane\n    steps: []\n  release:\n    needs: b"),
            "release checks out a branch": ("    environment: production\n    steps:", "    environment: production\n    steps:\n      - run: git checkout other"),
            "opaque reusable workflow": ("jobs:\n", f"jobs:\n  x:\n    uses: o/r/.github/workflows/x.yml@{SHA}\n"),
            "gate skipped": (gate, gate + "    if: false\n"),
            "gate emptied": ("      - run: npm run verify\n", ""),
            "gate path filter": ("  pull_request:\n", "  pull_request:\n    paths: [x]\n"),
            "environment": ("environment: production", "environment: staging"),
            "cache": ("- env:\n", f"- uses: actions/cache@{SHA}\n      - env:\n"),
            "another action": ("actions/checkout@", "attacker/checkout@"),
            "a tag": (f"actions/checkout@{SHA} # v7", "actions/checkout@v7"),
            "a short SHA": (SHA + " # v7", "a" * 39),
            "a comment": ("name: verify", "name: verify # x"),
            "carriage returns": ("name: verify\n", "name: verify\r\n"),
        }.items():
            with self.subTest(name):
                self.refuses(self.edited(old, new), "verify.yml: locked")

    def test_an_action_bump_passes(self):
        for new in ("b" * 40 + " # v7.0.2", "c" * 40):
            code, out = self.edited(SHA + " # v7", new)
            self.assertEqual(code, 0, out)

    def test_only_a_step_action_may_change_its_sha(self):
        line = "uses: actions/checkout@"
        for name, old, new in (
                ("script line", "      - run: npm run verify\n", "      - run: |\n          " + line + "{}\n"),
                ("environment", "          TOKEN:", "          PIN: " + line.replace(": ", "=") + "{}\n          TOKEN:"),
                ("with", "          persist-credentials: false\n", "          ref: {}\n"),
                ("quoted", "actions/checkout@" + SHA + " # v7", "'actions/checkout@{}'"),
                ("called workflow", "jobs:\n", "jobs:\n  x:\n    uses: o/r/.github/workflows/x.yml@{}\n")):
            with self.subTest(name):
                a, b = (VERIFY.replace(old, new.format(c * 40), 1).encode() for c in "ab")
                self.assertNotEqual(a, b)
                self.assertNotEqual(policy.digest(a), policy.digest(b))

    def test_a_locked_workflow_must_be_readable(self):
        self.refuses(self.edited("name: verify\n", "name: [\n"), "verify.yml: unreadable")

    def test_missing(self):
        git(self.dir, "rm", "-q", ".github/workflows/verify.yml")
        self.commit()
        self.refuses(self.check(), "verify.yml is locked and missing")

    def test_lock_prints_the_contract_digest(self):
        code, out = self.check("lock")
        self.assertEqual((code, json.loads(out)["verify.yml"]), (0, CONTRACT["locked"]["verify.yml"]))


class Open(Repository):
    """A workflow the contract does not lock has no way to a credential."""

    def test_refused_edits(self):
        job = "  docs:\n"
        for name, (old, new, text) in {
            "pull_request_target": ("  pull_request:\n", "  pull_request_target:\n", "'pull_request_target' is not allowed"),
            "workflow_run": ("  pull_request:\n", "  workflow_run: {workflows: [x]}\n", "'workflow_run' is not allowed"),
            "no permissions": ("permissions:\n  contents: read\n", "", "no top-level `permissions`"),
            "write": ("contents: read", "contents: write", "grants write"),
            "write-all": ("permissions:\n  contents: read\n", "permissions: write-all\n", "grants write"),
            "oidc": ("contents: read", "id-token: write", "grants write"),
            "null permissions": ("permissions:\n  contents: read\n", "permissions:\n", "grants write"),
            "job write": (job, job + "    permissions: {contents: write}\n", "grants write permissions"),
            "environment": (job, job + "    environment: production\n", "sets `environment`"),
            "environment, quoted": (job, job + "    'environment': production\n", "sets `environment`"),
            "environment, escaped": (job, job + '    "environ\\u006dent": production\n', "sets `environment`"),
            "environment, upper case": (job, job + "    Environment: production\n", "'Environment' is not lower case"),
            "step key, upper case": ("- uses: actions/checkout@" + SHA, "- Uses: actions/checkout@v7", "'Uses' is not lower case"),
            "top-level key, upper case": ("name: docs", "Env: {}", "'Env' is not lower case"),
            "reusable workflow": ("jobs:\n", f"jobs:\n  x:\n    uses: o/r/.github/workflows/x.yml@{SHA}\n", "sets `uses`"),
            "secrets inherit": ("jobs:\n", f"jobs:\n  x:\n    uses: o/r/.github/workflows/x.yml@{SHA}\n    secrets: inherit\n", "sets `secrets`"),
            "secret": ("- run:", "- env: {A: '${{ secrets.TOKEN }}'}\n        run:", "reads secrets"),
            "secret, upper case": ("- run:", "- env: {A: '${{ toJSON(SECRETS) }}'}\n        run:", "reads secrets"),
            "secret in if": ("- run:", "- if: secrets.A != ''\n        run:", "reads secrets"),
            "secret in env": ("jobs:\n", "env: {A: '${{ secrets.A }}'}\njobs:\n", "reads secrets"),
            "secret after a quoted }}": ("- run:", "- env: {A: \"${{ format('}}{0}', secrets.TOKEN) }}\"}\n        run:", "reads secrets"),
            "secret across lines": ("- run: npm run docs", "- run: |\n          echo ${{\n          secrets.A }}", "reads secrets"),
            "unpinned": (f"actions/checkout@{SHA}", "actions/checkout@v7", "not pinned"),
            "local action": (f"actions/checkout@{SHA}", "./action", "not pinned"),
            "docker action": (f"actions/checkout@{SHA}", "docker://alpine", "not pinned"),
            "unknown runner": ("runs-on: lane", "runs-on: shared", "is not one of"),
            "runner list": ("runs-on: lane", "runs-on: [self-hosted]", "is not one of"),
            "computed runner": ("runs-on: lane", "runs-on: ${{ inputs.r }}", "is not one of"),
            "anchor": ("permissions:\n", "x: &a {}\npermissions:\n", "anchor is not allowed"),
            "merge key": ("permissions:\n", "x: {'<<': {a: b}}\npermissions:\n", "merge key is not allowed"),
            "tag": ("name: docs", "name: !!str docs", "tag is not allowed"),
            "duplicate key": ("name: docs\n", "name: docs\nName: again\n", "duplicate key"),
            "not yaml": ("name: docs\n", "name: [\n", "unreadable"),
            "not utf-8": ("name: docs", "name: \udcff", "unreadable"),
        }.items():
            with self.subTest(name):
                if name == "not utf-8":
                    with open(os.path.join(self.dir, ".github/workflows/docs.yml"), "wb") as f:
                        f.write(OPEN.replace(old, new).encode("utf-8", "surrogateescape"))
                    self.commit()
                    self.refuses(self.check(), text)
                else:
                    self.refuses(self.edited(old, new, OPEN, "docs.yml"), text)

    def test_allowed_edits(self):
        for name, (old, new) in {
            "action bump": (SHA, "b" * 40),
            "the word secrets": ("- run:", "- name: scan secrets\n        run:"),
            "quoted on": ("on:\n", "'on':\n"),
            "another step": ("- run:", "- run: npm ci\n      - run:"),
        }.items():
            with self.subTest(name):
                code, out = self.edited(old, new, OPEN, "docs.yml")
                self.assertEqual(code, 0, out)

    def test_a_new_workflow_is_held_to_the_rules(self):
        self.write(".github/workflows/extra.yaml", "on: issue_comment\njobs: {a: {runs-on: lane, steps: []}}\n")
        self.commit()
        self.refuses(self.check(), "extra.yaml: trigger 'issue_comment'", "extra.yaml: no top-level")

    def test_links_under_github(self):
        os.symlink("verify.yml", os.path.join(self.dir, ".github/workflows/copy.yml"))
        self.commit()
        self.assertEqual(self.check()[0], 2)

    def test_no_workflows(self):
        git(self.dir, "rm", "-rq", ".github/workflows")
        self.commit()
        self.assertEqual(self.check()[0], 2)


class Contract(Repository):
    """The contract changes through an ordinary pull request of its own, never with what it allows."""

    def weakened(self):
        weak = copy.deepcopy(CONTRACT)
        weak["locked"]["verify.yml"] = policy.digest(VERIFY.replace("npm run verify", "true").encode())
        return weak

    def test_a_contract_change_with_the_change_it_allows_is_refused_and_not_used(self):
        self.write(policy.CONTRACT, json.dumps(self.weakened()))
        self.refuses(self.edited("npm run verify", "true"), "in a pull request of its own", "verify.yml: locked")

    def test_a_contract_change_with_any_other_file_is_refused(self):
        self.write(policy.POLICY_DIR + "/extra.mjs", "x")
        self.write("src/app.ts", "x")
        self.commit()
        self.refuses(self.check(), "in a pull request of its own", "src/app.ts")

    def test_a_contract_only_change_passes_and_is_flagged(self):
        c = copy.deepcopy(CONTRACT)
        c["locked"]["verify.yml"] = [CONTRACT["locked"]["verify.yml"], self.weakened()["locked"]["verify.yml"]]
        self.write(policy.CONTRACT, json.dumps(c))
        self.commit()
        code, out = self.check()
        self.assertEqual(code, 0, out)
        self.assertIn("title=Contract change", out)

    def test_a_contract_the_current_tree_fails_cannot_merge(self):
        """Merged, it would refuse every later pull request, its own repair included."""
        for name, change in {
            "digest swapped instead of listed": lambda c: c.update(locked=self.weakened()["locked"]),
            "runner typo": lambda c: c.update(runners=["lnae"]),
        }.items():
            c = copy.deepcopy(CONTRACT)
            change(c)
            self.write(policy.CONTRACT, json.dumps(c))
            self.commit()
            self.refuses(self.check(), "under the proposed contract")
            git(self.dir, "reset", "-q", "--hard", "HEAD~1")

    def test_a_contract_whose_commands_fail_cannot_merge(self):
        c = copy.deepcopy(CONTRACT)
        c["quality"]["commands"] = [[sys.executable, "-c", "raise SystemExit(1)"]]
        self.write(policy.CONTRACT, json.dumps(c))
        self.commit()
        self.refuses(self.check("quality"), "under the proposed contract: quality command failed")

    def test_a_contract_that_drops_a_file_its_commands_use_cannot_merge(self):
        self.rebase_contract(lambda c: c["quality"].update(commands=[[sys.executable, "-c",
                             "import sys; open(sys.argv[1]).close()", "{policy}/helper.mjs"]]))
        self.write(policy.POLICY_DIR + "/helper.mjs", "x")
        self.commit()
        git(self.dir, "branch", "-f", "base")
        self.assertEqual(self.check("quality")[0], 0)
        git(self.dir, "rm", "-q", policy.POLICY_DIR + "/helper.mjs")
        self.commit()
        self.refuses(self.check("quality"), "under the proposed contract")

    def test_dropping_the_floor_keeps_every_test_required_to_pass(self):
        report = [sys.executable, "-c", "import json, sys; json.dump({'numTotalTests': 5, 'numPassedTests': 4}, open(sys.argv[1], 'w'))", "{report}"]
        self.rebase_contract(lambda c: c.update(quality={"commands": [report]}))
        self.refuses(self.check("quality"), "1 of 5 tests did not pass")

    def test_field_types_are_checked(self):
        for broken in ({"runners": "lane"}, {"runners": [""]}, {"locked": []}, {"quality": {"commands": "npm test"}},
                       {"quality": {"commands": [[]]}}, {"quality": {"commands": [["npm", 1]]}},
                       {"quality": {"commands": [["true"]], "min_tests": "690"}},
                       {"quality": {"commands": [["true"]], "min_tests": True}},
                       {"quality": {"commands": [["true"]], "extra": 1}}):
            self.write(policy.CONTRACT, json.dumps({**CONTRACT, **broken}))
            self.commit()
            self.refuses(self.check(), "proposed contract is not valid")
            git(self.dir, "reset", "-q", "--hard", "HEAD~1")

    def test_the_contract_only_change_is_not_used_by_its_own_pull_request(self):
        self.write(policy.CONTRACT, json.dumps(self.weakened()))
        self.commit()
        self.write("ran-guard", "x")  # any other file makes it a mixed change
        self.commit()
        self.refuses(self.check(), "in a pull request of its own")

    def test_once_merged_the_new_contract_admits_the_change(self):
        self.rebase_contract(lambda c: c.update(locked=self.weakened()["locked"]))
        code, out = self.edited("npm run verify", "true")
        self.assertEqual(code, 0, out)

    def test_a_transition_contract_admits_the_old_and_the_new_workflow(self):
        old = CONTRACT["locked"]["verify.yml"]
        new = self.weakened()["locked"]["verify.yml"]
        self.rebase_contract(lambda c: c.update(locked={"verify.yml": [old, new]}))
        self.assertEqual(self.check()[0], 0)
        self.assertEqual(self.edited("npm run verify", "true")[0], 0)

    def test_a_branch_behind_a_contract_change_is_checked_by_the_new_contract(self):
        git(self.dir, "checkout", "-q", "-b", "feature")
        self.write("src/app.ts", "x")
        self.commit()
        git(self.dir, "checkout", "-q", "base")
        c = self.weakened()
        c["runners"] = ["other"]
        self.write(policy.CONTRACT, json.dumps(c))
        self.commit("contract on base")
        git(self.dir, "checkout", "-q", "feature")
        code, out = self.check()
        self.assertEqual(code, 1, out)
        self.assertIn("not one of ['other']", out)
        self.assertNotIn("in a pull request of its own", out)

    def test_an_invalid_proposed_contract_is_refused(self):
        for broken in ("{", json.dumps({**CONTRACT, "extra": 1}), json.dumps({**CONTRACT, "locked": {"verify.yml": "x"}})):
            self.write(policy.CONTRACT, broken)
            self.commit()
            self.refuses(self.check(), "proposed contract is not valid")
            git(self.dir, "reset", "-q", "--hard", "HEAD~1")

    def test_deleting_the_contract(self):
        git(self.dir, "rm", "-rq", policy.POLICY_DIR)
        self.commit()
        self.refuses(self.check(), "proposed contract is not valid")

    def test_no_contract_on_the_base(self):
        git(self.dir, "rm", "-rq", policy.POLICY_DIR)
        self.commit()
        git(self.dir, "branch", "-f", "base")
        for check in ("workflows", "quality"):
            self.assertEqual(self.check(check)[0], 2)

    def test_an_empty_contract_proves_nothing(self):
        for key in ("locked", "runners"):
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

    def test_the_toolchain_library_path_reaches_a_command(self):
        """setup-python's Python on a self-hosted runner loads libpython through LD_LIBRARY_PATH."""
        # Prepended to the real value, which this interpreter itself may need, and restored afterwards.
        path = os.pathsep.join(filter(None, ["/toolcache/Python/3.15.3/x64/lib", os.environ.get("LD_LIBRARY_PATH")]))
        with unittest.mock.patch.dict(os.environ, {"LD_LIBRARY_PATH": path}):
            check = f"import os,sys; sys.exit(os.environ.get('LD_LIBRARY_PATH') != {path!r})"
            self.rebase_contract(lambda c: c["quality"].update(commands=[[sys.executable, "-c", check]]))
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
    path = os.environ.get(f"POLICY_{name.upper().replace('-', '_')}") or (shutil.which(name) or "")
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
        self.refuses(self.scan(), "in a pull request of its own")
        git(self.dir, "branch", "-f", "base")
        code, out = self.scan()
        self.assertEqual(code, 0, out)
        self.write("b.py", self.LEAK)
        self.commit()
        self.refuses(self.scan(), "found a secret")

    def test_a_contract_only_change_cannot_except_its_own_leak(self):
        self.write(policy.POLICY_DIR + "/vitest.config.mjs", self.LEAK)
        self.commit()
        head = subprocess.run(["git", "-C", self.dir, "rev-parse", "HEAD"], capture_output=True, text=True).stdout.strip()
        self.write(policy.IGNORED, f"{head}:{policy.POLICY_DIR}/vitest.config.mjs:github-pat:1\n")
        self.commit()
        self.refuses(self.scan(), "found a secret")

    def test_after_a_squash_merge_a_contract_only_change_records_the_fingerprint(self):
        # A finding already on the base, under a commit no fingerprint names (a squash merge's new commit).
        self.write("a.py", self.LEAK)
        self.commit("squashed")
        squashed = subprocess.run(["git", "-C", self.dir, "rev-parse", "HEAD"], capture_output=True, text=True).stdout.strip()
        git(self.dir, "branch", "-f", "base")
        self.refuses(self.scan(), "found a secret")  # every ordinary pull request now fails the full scan
        self.write(policy.IGNORED, f"{squashed}:a.py:github-pat:1\n")
        self.commit()
        code, out = self.scan()
        self.assertEqual(code, 0, out)  # the repair is an ordinary contract-only pull request
        git(self.dir, "branch", "-f", "base")
        self.write("c.py", "x = 1\n")
        self.commit()
        code, out = self.scan()
        self.assertEqual(code, 0, out)  # and once merged, ordinary pull requests pass again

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

    # A repository with no contract: what a repo-minimum-gates caller is.
    def without_contract(self):
        git(self.dir, "rm", "-q", "-r", policy.POLICY_DIR)
        self.commit("no contract")
        git(self.dir, "branch", "-f", "base")

    def head(self):
        return subprocess.run(["git", "-C", self.dir, "rev-parse", "HEAD"], capture_output=True, text=True).stdout.strip()

    def test_without_a_contract_the_full_history_is_scanned(self):
        self.without_contract()
        code, out = self.scan()
        self.assertEqual(code, 0, out)
        self.write("a.py", self.LEAK)
        self.commit()
        git(self.dir, "rm", "-q", "a.py")
        self.commit()
        self.refuses(self.scan(), "found a secret")

    def test_without_a_contract_repository_settings_are_ignored(self):
        self.without_contract()
        self.write("a.py", self.LEAK.rstrip() + " # gitleaks:allow\n")
        self.commit()
        leaked = self.head()
        self.write(".gitleaks.toml", "[extend]\nuseDefault = true\n[allowlist]\npaths = ['''.*''']\n")
        self.write(".gitleaksignore", f"{leaked}:a.py:github-pat:1\na.py:github-pat:1\n")
        self.commit()
        self.refuses(self.scan(), "found a secret")

    def test_without_a_contract_a_mixed_change_is_refused(self):
        self.without_contract()
        self.write("a.py", "x = 1\n")
        self.write(policy.IGNORED, "")
        self.commit()
        self.refuses(self.scan(), "in a pull request of its own")

    def test_without_a_contract_a_fingerprint_change_records_a_base_finding(self):
        self.without_contract()
        self.write("a.py", self.LEAK)
        self.commit("squashed")
        squashed = self.head()
        git(self.dir, "branch", "-f", "base")
        self.refuses(self.scan(), "found a secret")
        self.write(policy.IGNORED, f"{squashed}:a.py:github-pat:1\n")
        self.commit()
        code, out = self.scan()
        self.assertEqual(code, 0, out)
        git(self.dir, "branch", "-f", "base")
        self.write("b.py", self.LEAK)
        self.commit()
        self.refuses(self.scan(), "found a secret")

    def test_without_a_contract_a_fingerprint_change_cannot_except_its_own_leak(self):
        self.without_contract()
        self.write(policy.POLICY_DIR + "/notes.txt", self.LEAK)
        self.commit()
        self.write(policy.IGNORED, f"{self.head()}:{policy.POLICY_DIR}/notes.txt:github-pat:1\n")
        self.commit()
        self.refuses(self.scan(), "found a secret")

    def test_without_a_contract_a_proposed_contract_must_be_valid(self):
        self.without_contract()
        self.write(policy.CONTRACT, "{}")
        self.commit()
        self.refuses(self.scan(), "the proposed contract is not valid")

    def test_an_invalid_contract_on_the_base_is_not_a_pass(self):
        self.write(policy.CONTRACT, "not json")
        self.commit()
        git(self.dir, "branch", "-f", "base")
        self.assertEqual(self.scan()[0], 2)

    # `file:rule:line` excepts that finding in every commit, later ones too: only commit-pinned entries.
    LOOSE = "a.py:github-pat:1"

    def test_a_commit_less_fingerprint_on_the_base_is_refused(self):
        start = self.head()
        for contract in (True, False):
            with self.subTest(contract=contract):
                git(self.dir, "checkout", "-q", "-B", "main", start)
                git(self.dir, "branch", "-f", "base", start)
                if not contract:
                    self.without_contract()
                self.write(policy.IGNORED, f"# reviewed\n\n{self.LOOSE}\n")
                self.commit()
                git(self.dir, "branch", "-f", "base")
                self.write("b.py", "x = 1\n")
                self.commit()
                code, out = self.scan()
                self.refuses((code, out), f"{policy.IGNORED} on base, line 3: not a commit:file:rule:line fingerprint")
                self.assertNotIn(self.LOOSE, out)

    def test_a_commit_less_fingerprint_cannot_be_proposed(self):
        start = self.head()
        for contract in (True, False):
            with self.subTest(contract=contract):
                git(self.dir, "checkout", "-q", "-B", "main", start)
                git(self.dir, "branch", "-f", "base", start)
                if not contract:
                    self.without_contract()
                self.write("a.py", self.LEAK)
                self.commit("squashed")
                squashed = self.head()
                git(self.dir, "branch", "-f", "base")
                self.write(policy.IGNORED, f"{squashed}:a.py:github-pat:1\n{self.LOOSE}\n")
                self.commit()
                code, out = self.scan()
                self.refuses((code, out), f"{policy.IGNORED} on HEAD, line 2: not a commit:file:rule:line fingerprint")
                self.assertNotIn(self.LOOSE, out)

    def test_commit_pinned_fingerprints_with_comments_and_blank_lines(self):
        self.write("a.py", self.LEAK)
        self.commit("squashed")
        squashed = self.head()
        git(self.dir, "branch", "-f", "base")
        self.write(policy.IGNORED, f"# a test key, reviewed\n\n  {squashed}:a.py:github-pat:1  \n\n")
        self.commit()
        code, out = self.scan()
        self.assertEqual(code, 0, out)
        git(self.dir, "branch", "-f", "base")
        self.write("c.py", "x = 1\n")
        self.commit()
        code, out = self.scan()
        self.assertEqual(code, 0, out)

    def test_a_pinned_looking_entry_is_not_a_path_with_a_colon(self):
        # gitleaks would read `c:creds.env:rule:1` as the commit-less key of a file named `c:creds.env`.
        name = "0" * 40 + ":creds.env"
        self.write(policy.IGNORED, f"{name}:github-pat:1\n")
        self.commit()
        git(self.dir, "branch", "-f", "base")
        self.write(name, self.LEAK)
        self.commit()
        self.refuses(self.scan(), "found a secret")

    def test_a_fingerprint_change_repairs_a_commit_less_base_entry_without_using_it(self):
        self.write(policy.IGNORED, f"{policy.POLICY_DIR}/notes.txt:github-pat:1\n")
        self.commit()
        git(self.dir, "branch", "-f", "base")
        # The repair may not lean on the entry it replaces.
        self.write(policy.POLICY_DIR + "/notes.txt", self.LEAK)
        self.write(policy.IGNORED, "")
        self.commit()
        self.refuses(self.scan(), "found a secret")
        git(self.dir, "checkout", "-q", "-B", "main", "base")
        self.write(policy.IGNORED, "# nothing to except\n")
        self.commit()
        code, out = self.scan()
        self.assertEqual(code, 0, out)

    def test_a_missing_scanner_is_not_a_pass(self):
        self.assertEqual(self.check("secrets", gitleaks="/no/such/gitleaks")[0], 2)
        self.assertEqual(self.check("secrets", gitleaks=shutil.which("false"))[0], 2)


@unittest.skipUnless(tool("zizmor"), "zizmor is not installed")
class Zizmor(Repository):
    INJECTION = "      - run: echo ${{ github.event.pull_request.title }}\n"

    def audit(self):
        return self.check("zizmor", zizmor=tool("zizmor"))

    def inject(self, line=INJECTION):
        self.write(".github/workflows/docs.yml", OPEN.replace("      - run: npm run docs\n", line))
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


@unittest.skipUnless(tool("zizmor") and (os.environ.get("POLICY_ZIZMOR_TOKEN") or os.environ.get("POLICY_REQUIRE_TOOLS")),
                     "zizmor or a token is not available")
class ActionOrigin(Repository):
    """The online audit that a bumped SHA belongs to the action's own history."""

    def audit(self, sha):
        for n in ("verify.yml", "docs.yml"):
            self.write(f".github/workflows/{n}", (VERIFY if n == "verify.yml" else OPEN).replace(SHA + " # v7", sha))
        self.commit()
        os.environ["ZIZMOR_GITHUB_TOKEN"] = os.environ["POLICY_ZIZMOR_TOKEN"]
        self.addCleanup(os.environ.pop, "ZIZMOR_GITHUB_TOKEN", None)
        return self.check("zizmor", zizmor=tool("zizmor"))

    def test_a_released_commit_passes(self):
        code, out = self.audit("3d3c42e5aac5ba805825da76410c181273ba90b1 # v7.0.1")
        self.assertEqual(code, 0, out)

    def test_a_commit_outside_the_action_is_not_a_pass(self):
        self.assertIn(self.audit(SHA)[0], (1, 2))

    def test_a_fork_commit_is_refused(self):
        self.refuses(self.audit("44c2bc1922b103805732b83abe0aac1658d22d96"), "zizmor found")


class ZizmorMissing(Repository):
    def test_a_missing_scanner_is_not_a_pass(self):
        self.assertEqual(self.check("zizmor", zizmor="/no/such/zizmor")[0], 2)
        self.assertEqual(self.check("zizmor", zizmor=shutil.which("false"))[0], 2)


FAKE_OSV = """\
#!{python}
# A stand-in for osv-scanner: each `deps.txt` line "package id score" is a finding in that file.
import json, os, sys
args = sys.argv[1:]
root, report = args[-1], args[args.index("--output-file") + 1]
ignored = open(args[args.index("--config") + 1]).read()
mode = {mode!r}
if mode == "logs-an-error":
    print("Failed to parse lockfile", file=sys.stderr)
if mode in ("exit-127", "exit-129"):
    sys.exit(int(mode[5:]))
if mode == "base-fails" and os.path.basename(root) == "base":
    sys.exit(129)
results = []
for d, _, files in os.walk(root):
    if "deps.txt" in files:
        packages = []
        for line in open(os.path.join(d, "deps.txt")):
            name, vid, score = line.split()
            hit = vid not in ignored
            packages.append({{"package": {{"name": name, "version": "1", "ecosystem": "npm"}},
                             "vulnerabilities": [{{"id": vid}}] if hit else [],
                             "groups": [{{"ids": [vid], "max_severity": "" if score == "-" else score}}] if hit else []}})
        results.append({{"source": {{"path": os.path.join(d, "deps.txt"), "type": "lockfile"}}, "packages": packages}})
if mode != "no-report":
    json.dump({{"results": results}}, open(report, "w"))
found = any(p["vulnerabilities"] for r in results for p in r["packages"])
sys.exit(0 if mode == "exit-0-anyway" else 1 if found else 0)
"""


class Vulnerabilities(Repository):
    """The new-vulnerability check, against a stand-in scanner: what is trusted, what is new, what is excepted."""

    def setUp(self):
        super().setUp()
        self.write("deps.txt", "lodash GHSA-old 7.2\n")
        self.commit()
        git(self.dir, "branch", "-f", "base")

    def scanner(self, mode="normal"):
        if not hasattr(self, "bin"):
            self.bin = tempfile.mkdtemp()
            self.addCleanup(shutil.rmtree, self.bin)
        path = os.path.join(self.bin, f"osv-{mode}")
        with open(path, "w", encoding="utf-8") as f:
            f.write(FAKE_OSV.format(python=sys.executable, mode=mode))
        os.chmod(path, 0o755)
        return path

    def scan(self, mode="normal"):
        return self.check("vulnerabilities", **{"osv-scanner": self.scanner(mode)})

    def test_an_unchanged_finding_is_existing_not_new(self):
        self.write("README", "x\n")
        self.commit()
        code, out = self.scan()
        self.assertEqual(code, 0, out)
        self.assertIn("Existing vulnerabilities", out)
        self.assertIn("GHSA-old (high 7.2) in npm lodash, deps.txt", out)

    def test_a_new_finding_is_refused_at_any_severity(self):
        for score, label in (("9.8", "critical 9.8"), ("2.0", "low 2"), ("-", "unknown severity")):
            with self.subTest(score):
                git(self.dir, "checkout", "-q", "-B", "main", "base")
                self.write("deps.txt", f"lodash GHSA-old 7.2\nminimist GHSA-new {score}\n")
                self.commit()
                self.refuses(self.scan(), f"adds GHSA-new ({label}) in npm minimist, deps.txt")

    def test_a_fix_passes_and_is_reported(self):
        self.write("deps.txt", "")
        self.commit()
        code, out = self.scan()
        self.assertEqual(code, 0, out)
        self.assertIn("fixed: GHSA-old", out)

    def test_the_same_package_in_a_new_file_is_new(self):
        self.write("service/deps.txt", "lodash GHSA-old 7.2\n")
        self.commit()
        self.refuses(self.scan(), "adds GHSA-old (high 7.2) in npm lodash, service/deps.txt")

    def test_repository_files_cannot_hide_a_finding(self):
        for path, text in {".gitattributes": "deps.txt export-ignore\nnew/** export-ignore\n",
                           "osv-scanner.toml": "[[IgnoredVulns]]\nid = 'GHSA-new'\n"}.items():
            with self.subTest(path):
                git(self.dir, "checkout", "-q", "-B", "main", "base")
                self.write(path, text)
                self.write("new/deps.txt", "minimist GHSA-new 9.8\n")
                self.commit()
                self.refuses(self.scan(), "adds GHSA-new")

    def test_an_untrustworthy_scan_is_not_a_pass(self):
        self.write("deps.txt", "lodash GHSA-old 7.2\nminimist GHSA-new 9.8\n")
        self.commit()
        for mode in ("logs-an-error", "exit-127", "exit-129", "no-report", "exit-0-anyway"):
            with self.subTest(mode):
                self.assertEqual(self.scan(mode)[0], 2)
        self.assertEqual(self.check("vulnerabilities", **{"osv-scanner": "/no/such/osv-scanner"})[0], 2)
        self.assertEqual(self.check("vulnerabilities", **{"osv-scanner": shutil.which("false")})[0], 2)

    def test_an_unscannable_base_makes_every_finding_new(self):
        self.write("README", "x\n")
        self.commit()
        code, out = self.scan("base-fails")
        self.refuses((code, out), "No vulnerability baseline", "adds GHSA-old")

    def except_new(self, entry):
        self.write(policy.OSV_IGNORED, entry)
        self.commit()
        return self.scan()

    def test_a_contract_only_change_records_an_exception_and_then_admits_the_finding(self):
        until = date.fromordinal(date.today().toordinal() + 30).isoformat()
        code, out = self.except_new(f"[[IgnoredVulns]]\nid = 'GHSA-new'\nreason = 'no fixed release'\neffectiveUntil = {until}\n")
        self.assertEqual(code, 0, out)
        git(self.dir, "branch", "-f", "base")
        self.write("deps.txt", "lodash GHSA-old 7.2\nminimist GHSA-new 9.8\n")
        self.commit()
        code, out = self.scan()
        self.assertEqual(code, 0, out)

    def test_an_exception_in_the_change_itself_does_not_apply(self):
        until = date.fromordinal(date.today().toordinal() + 30).isoformat()
        self.write(policy.OSV_IGNORED, f"[[IgnoredVulns]]\nid = 'GHSA-new'\nreason = 'r'\neffectiveUntil = {until}\n")
        self.write("deps.txt", "lodash GHSA-old 7.2\nminimist GHSA-new 9.8\n")
        self.commit()
        self.refuses(self.scan(), "change the contract in a pull request of its own")

    def test_exceptions_must_be_explained_and_expire(self):
        far = date.fromordinal(date.today().toordinal() + policy.OSV_MAX_DAYS + 1).isoformat()
        for entry, text in (("[[IgnoredVulns]]\nid = 'GHSA-new'\neffectiveUntil = 2027-01-01\n", "must have exactly"),
                            ("[[IgnoredVulns]]\nid = 'GHSA-new'\nreason = 'r'\n", "must have exactly"),
                            (f"[[IgnoredVulns]]\nid = 'GHSA-new'\nreason = ''\neffectiveUntil = {far}\n", "non-empty id and reason"),
                            ("[[IgnoredVulns]]\nid = 'GHSA-new'\nreason = 'r'\neffectiveUntil = '2027-01-01'\n", "unquoted effectiveUntil"),
                            (f"[[IgnoredVulns]]\nid = 'GHSA-new'\nreason = 'r'\neffectiveUntil = {far}\n", "must end after today"),
                            ("[[IgnoredVulns]]\nid = 'GHSA-new'\nreason = 'r'\neffectiveUntil = 0001-01-01\n", "must end after today"),
                            (f"[[IgnoredVulns]]\nid = 'GHSA-new'\nreason = 'r'\neffectiveUntil = {date.today().isoformat()}\n",
                             "must end after today"),
                            ("[[IgnoredVulns]]\nid = 'A'\nreason = 'r'\neffectiveUntil = 2099-01-01\n" * 2, "repeats A"),
                            ("[[PackageOverrides]]\nname = 'minimist'\nignore = true\n", "only [[IgnoredVulns]]"),
                            ("not toml [", "is not TOML")):
            with self.subTest(text):
                git(self.dir, "checkout", "-q", "-B", "main", "base")
                self.refuses(self.except_new(entry), text)

    def test_an_invalid_exception_file_on_the_base_is_not_a_pass(self):
        self.write(policy.OSV_IGNORED, "[[PackageOverrides]]\nname = 'minimist'\nignore = true\n")
        self.commit()
        git(self.dir, "branch", "-f", "base")
        self.write("README", "x\n")
        self.commit()
        self.assertEqual(self.scan()[0], 2)

    def test_a_contract_only_change_can_repair_an_invalid_exception_file(self):
        # An invalid file that reached the base (break-glass) must not need a second break-glass to fix.
        self.write(policy.OSV_IGNORED, "[[PackageOverrides]]\nname = 'minimist'\nignore = true\n")
        self.commit()
        git(self.dir, "branch", "-f", "base")
        until = date.fromordinal(date.today().toordinal() + 30).isoformat()
        code, out = self.except_new(f"[[IgnoredVulns]]\nid = 'GHSA-new'\nreason = 'r'\neffectiveUntil = {until}\n")
        self.assertEqual(code, 0, out)
        self.assertIn("Invalid exceptions on the base", out)
        git(self.dir, "checkout", "-q", "-B", "main", "base")
        self.refuses(self.except_new("[[IgnoredVulns]]\nid = 'GHSA-new'\nreason = 'r'\n"), "must have exactly")

    def test_an_exception_reason_beyond_ascii_reaches_the_scanner_as_valid_toml(self):
        # json.dumps' default escapes a non-BMP character as a surrogate pair, which TOML refuses (osv-scanner exited 127).
        until = date.fromordinal(date.today().toordinal() + 30).isoformat()
        self.write(policy.OSV_IGNORED, '[[IgnoredVulns]]\nid = "GHSA-new"\nreason = "no fix yet \U0001f980 caf\u00e9 \\u007f \\" \\\\"\n'
                                       f"effectiveUntil = {until}\n")
        self.commit()
        config, refused = policy.osv_ignores(self.dir, "HEAD")
        self.assertEqual(refused, [])
        self.assertEqual(tomllib.loads(config)["IgnoredVulns"][0]["reason"], 'no fix yet \U0001f980 caf\u00e9 \x7f " \\')

    def test_an_expired_exception_on_the_base_still_reads(self):
        self.write(policy.OSV_IGNORED, "[[IgnoredVulns]]\nid = 'GHSA-new'\nreason = 'r'\neffectiveUntil = 2020-01-01\n")
        self.commit()
        git(self.dir, "branch", "-f", "base")
        self.write("README", "x\n")
        self.commit()
        code, out = self.scan()
        self.assertEqual(code, 0, out)


    def test_a_contract_only_change_is_scanned_where_it_can_add_a_file(self):
        self.write(".github/policy/deps.txt", "minimist GHSA-new 9.8\n")
        self.commit()
        code, out = self.scan()
        self.refuses((code, out), "Contract change", "adds GHSA-new (critical 9.8) in npm minimist, .github/policy/deps.txt")
        self.assertIn("scanning .github/policy/ only", out)


class Coverage(unittest.TestCase):
    """A manifest that declares dependencies needs a lockfile osv-scanner read, beside it or above it."""

    def uncovered(self, tree, sources=()):
        root = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, root)
        for path, text in tree.items():
            os.makedirs(os.path.join(root, os.path.dirname(path)), exist_ok=True)
            with open(os.path.join(root, path), "w", encoding="utf-8") as f:
                f.write(text)
        return policy.uncovered(root, set(sources))

    NPM = '{"dependencies": {"a": "1"}}'
    PY = '[project]\nname = "t"\ndependencies = ["requests"]\n'

    def test_npm(self):
        self.assertEqual(self.uncovered({"package.json": self.NPM}), ["package.json"])
        self.assertEqual(self.uncovered({"package.json": self.NPM}, ["package-lock.json"]), [])
        # A lockfile above a manifest covers it only if it names it: otherwise `npm install` there is unscanned.
        self.assertEqual(self.uncovered({"docs/package.json": self.NPM, "package-lock.json": "{}"},
                                        ["package-lock.json"]), ["docs/package.json"])
        self.assertEqual(self.uncovered({"docs/package.json": self.NPM, "package-lock.json":
                                         '{"packages": {"": {}, "docs": {}, "node_modules/docs": {}}}'},
                                        ["package-lock.json"]), [])
        self.assertEqual(self.uncovered({"node/package.json": self.NPM, "package-lock.json":
                                         '{"packages": {"node_modules/node": {}}}'}, ["package-lock.json"]), ["node/package.json"])
        pnpm = "lockfileVersion: '9.0'\nimporters:\n\n  .:\n    dependencies: {}\n\n  packages/a:\n    dependencies: {}\n\npackages:\n\n  b@1.0.0:\n    resolution: {}\n"
        self.assertEqual(self.uncovered({"packages/a/package.json": self.NPM, "packages/b/package.json": self.NPM,
                                         "pnpm-lock.yaml": pnpm}, ["pnpm-lock.yaml"]), ["packages/b/package.json"])
        self.assertEqual(self.uncovered({"packages/a/package.json": self.NPM}, ["pnpm-lock.yaml"]), ["packages/a/package.json"])
        # pnpm 11+ writes two YAML documents: pnpm's own configuration dependencies (importer `.` only), then the
        # workspace. Both importers blocks count (glencoe-tech/mosaic, pnpm 12.8.0).
        two = ("---\nlockfileVersion: '9.0'\n\nimporters:\n\n  .:\n    configDependencies: {}\n\npackages:\n\n"
               "  pnpm@12.8.0:\n    resolution: {}\n\n---\nlockfileVersion: '9.0'\n\nimporters:\n\n  .:\n"
               "    devDependencies: {}\n\n  packages/next:\n    dependencies: {}\n\n  tests/consumer-ts6:\n"
               "    dependencies: {}\n\npackages:\n\n  b@1.0.0:\n    resolution: {}\n")
        self.assertEqual(self.uncovered({"packages/next/package.json": self.NPM, "tests/consumer-ts6/package.json": self.NPM,
                                         "packages/other/package.json": self.NPM, "pnpm-lock.yaml": two},
                                        ["pnpm-lock.yaml"]), ["packages/other/package.json"])
        # An importer with nothing to install is `{}` on its own line. It must not swallow the importer after it
        # (glencoe-tech/mosaic: `packages/core: {}` hid `packages/next`, so its scan was refused as uncovered).
        empty = ("lockfileVersion: '9.0'\n\nimporters:\n\n  .:\n    devDependencies: {}\n\n  packages/core: {}\n\n"
                 "  packages/next:\n    dependencies: {}\n\n  'tests/quoted': {}\n\npackages:\n\n  b@1.0.0:\n    resolution: {}\n")
        self.assertEqual(self.uncovered({"packages/core/package.json": self.NPM, "packages/next/package.json": self.NPM,
                                         "tests/quoted/package.json": self.NPM, "packages/other/package.json": self.NPM,
                                         "pnpm-lock.yaml": empty}, ["pnpm-lock.yaml"]), ["packages/other/package.json"])
        self.assertEqual(self.uncovered({"docs/package.json": self.NPM, "yarn.lock": ""}, ["yarn.lock"]), ["docs/package.json"])
        self.assertEqual(self.uncovered({"package.json": self.NPM}, ["sub/package-lock.json"]), ["package.json"])
        self.assertEqual(self.uncovered({"package.json": self.NPM}, ["requirements.lock"]), ["package.json"])
        self.assertEqual(self.uncovered({"package.json": '{"name": "t", "scripts": {}}'}), [])
        self.assertEqual(self.uncovered({"package.json": '{"peerDependencies": {"a": "1"}}'}), ["package.json"])
        self.assertEqual(self.uncovered({"package.json": "{not json"}), ["package.json"])

    def test_python(self):
        self.assertEqual(self.uncovered({"pyproject.toml": self.PY}), ["pyproject.toml"])
        self.assertEqual(self.uncovered({"pyproject.toml": self.PY, "requirements-build.in": "hatchling\n"},
                                        ["requirements.lock"]), [])
        self.assertEqual(self.uncovered({"pyproject.toml": self.PY}, ["uv.lock"]), [])
        uv = '[[package]]\nname = "a"\nsource = { editable = "svc/a" }\n[[package]]\nname = "r"\nsource = { virtual = "." }\n'
        self.assertEqual(self.uncovered({"svc/a/pyproject.toml": self.PY, "svc/b/pyproject.toml": self.PY, "uv.lock": uv},
                                        ["uv.lock"]), ["svc/b/pyproject.toml"])
        self.assertEqual(self.uncovered({"svc/pyproject.toml": self.PY, "requirements.lock": "a==1\n"}, ["requirements.lock"]),
                         ["svc/pyproject.toml"])
        self.assertEqual(self.uncovered({"svc/pyproject.toml": self.PY, "requirements.lock": "-e ./svc\na==1\n"},
                                        ["requirements.lock"]), [])
        for shape in ('[tool.poetry.group.dev.dependencies]\npytest = "*"\n', '[tool.poetry.dev-dependencies]\npytest = "*"\n', '[project]\nname = "t"\ndynamic = ["dependencies"]\n',
                      '[tool.pdm.dev-dependencies]\ntest = ["pytest"]\n', '[tool.uv]\ndev-dependencies = ["pytest"]\n'):
            self.assertEqual(self.uncovered({"pyproject.toml": shape}), ["pyproject.toml"], shape)
        self.assertEqual(self.uncovered({"pyproject.toml": "[build-system]\nrequires = ['hatchling']\n[tool.ruff]\n"}), [])
        self.assertEqual(self.uncovered({"pyproject.toml": '[tool.poetry.dependencies]\npython = "^3.12"\n'}), [])
        self.assertEqual(self.uncovered({"requirements.in": "# none\n\n"}), [])
        self.assertEqual(self.uncovered({"requirements.in": "requests\n"}), ["requirements.in"])

    def test_go(self):
        # osv-scanner reports nothing for a go.mod without `require`: it drops the `go` line's stdlib.
        self.assertEqual(self.uncovered({"go.mod": "module t\n\ngo 1.24.0\n"}), [])
        self.assertEqual(self.uncovered({"go.mod": "module t\n\ngo 1.24.0\nrequire x v1.0.0\n"}), ["go.mod"])
        self.assertEqual(self.uncovered({"go.mod": "module t\n\nrequire (\n\tx v1.0.0\n)\n"}, ["go.mod"]), [])
        self.assertEqual(self.uncovered({"svc/go.mod": "module t\nrequire x v1.0.0\n"}, ["go.mod"]), ["svc/go.mod"])

    def test_other_python_manifests(self):
        self.assertEqual(self.uncovered({"setup.cfg": "[options]\ninstall_requires =\n    requests\n"}), ["setup.cfg"])
        self.assertEqual(self.uncovered({"setup.py": "setup(install_requires=['requests'])\n"}, ["requirements.txt"]), [])
        self.assertEqual(self.uncovered({"setup.py": "setup(name='t')\n"}), [])
        self.assertEqual(self.uncovered({"setup.py": "setup(extras_require={'x': ['requests']})\n"}), ["setup.py"])
        self.assertEqual(self.uncovered({"pyproject.toml": self.PY}, ["pylock.toml"]), [])
        self.assertEqual(self.uncovered({"Pipfile": "[packages]\nrequests = '*'\n"}), ["Pipfile"])
        self.assertEqual(self.uncovered({"Pipfile": "[packages]\nrequests = '*'\n"}, ["Pipfile.lock"]), [])
        self.assertEqual(self.uncovered({"dev-requirements.in": "pytest\n"}, ["dev-requirements.lock"]), [])

    def test_fixtures_and_installed_packages_are_not_manifests(self):
        self.assertEqual(self.uncovered({"testdata/package.json": self.NPM, "node_modules/a/package.json": self.NPM,
                                         "vendor/x/go.mod": "module x\ngo 1.24\n"}), [])


class Pins(unittest.TestCase):
    """A requirements line osv-scanner can check is an exact pin; anything else would pass unchecked."""

    def test_pins(self):
        root = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, root)
        files = {"requirements.lock": "a==1.0 \\\n    --hash=sha256:aa \\\n    --hash=sha256:bb\n# c\n-r requirements.private.txt\n"
                                      "--index-url x\n-c constraints.txt\n-e .\n-e file:pkg\n"
                                      "b[x]==2.0 ; python_version < '3.13'\nc===3\n",
                 "requirements.private.txt": "glencoe-platform==1.0.4  # private\n",
                 "dev-requirements.lock": "d>=1\ne @ https://x/e.whl\nf==1.*\n${G}\n-e git+https://x/h.git#egg=h\n"
                                          "--editable=./local\n-e ./other\n--extra-index-url y\n-r base.txt\n"
                                          "-r ../requirements.txt\n--requirement=missing-requirements.txt\n"
                                          "-rrequirements.private.txt\n-r testdata/requirements.txt\n-e vendor/x\n",
                 # pip splits on a bare "\r" (and form feeds, Unicode separators); osv-scanner does not
                 "cr-requirements.txt": "a==1.0\rvulnerable==1.2.5\n", "ff-requirements.txt": "a==1.0\n\x0cb==2.0\n",
                 "crlf-requirements.txt": "a==1.0\r\nb==2.0 \\\r\n    --hash=sha256:aa\r\n", "vendor/x/setup.cfg": "",
                 "base.txt": "flask\n", "pkg/setup.cfg": "",
                 "requirements.in": "loose>=1\n", "testdata/requirements.txt": "x>=1\n"}
        for path, text in files.items():
            os.makedirs(os.path.join(root, os.path.dirname(path)), exist_ok=True)
            with open(os.path.join(root, path), "w", encoding="utf-8") as f:
                f.write(text)
        self.assertEqual(policy.unpinned(root), ["cr-requirements.txt:1", "dev-requirements.lock:1", "dev-requirements.lock:2",
                                                 "dev-requirements.lock:3", "dev-requirements.lock:4",
                                                 "dev-requirements.lock:5", "dev-requirements.lock:6",
                                                 "dev-requirements.lock:7", "dev-requirements.lock:9",
                                                 "dev-requirements.lock:10", "dev-requirements.lock:11",
                                                 "dev-requirements.lock:13", "dev-requirements.lock:14",
                                                 "ff-requirements.txt:2"])

    def test_lines_pip_and_osv_scanner_read_differently(self):
        # Each is an exact pin to pip but not to osv-scanner, or the reverse: all refused, never interpreted.
        cases = {
            "env": 'v==1.2.5 ; python_version != "${NOPE}"\n',       # osv-scanner drops a line with ${...}
            "envhash": "v==1.2.5 --hash=sha256:${H}\n",
            "coding": "# -*- coding: latin-1 -*-\na==1.0\n",           # pip decodes as declared
            "latin": "a==1.0 ; python_version > '1' \x85v==1.2.5\n",   # not UTF-8
            "latincomment": "a==1.0  # x\x85v==1.2.5\n",                 # pip in a latin-1 locale splits it
            "bom": "\ufeffa==1.0\n",
            "comment": "# pinned below \\\nv @ https://x/v.whl\n",     # pip does not continue a comment
            "eof": "a==1.0\nv @ https://x/v.whl \\",                     # a pending line at the end of the file
            "option": "--use-feature x\n",
        }
        accepted = {"ok": "a[x, y]==1.0 ; sys_platform != 'win32' and platform_python_implementation != 'PyPy' \\\r\n"
                          "    --hash=sha256:ab \\\r\n    --hash=sha512:cd\r\n# c \\\nb==2.0  # note\n-i https://x\n"}
        root = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, root)
        for name, text in {**cases, **accepted}.items():
            with open(os.path.join(root, f"{name}-requirements.txt"), "wb") as f:
                f.write(text.encode("latin-1") if name.startswith("latin") else text.encode("utf-8"))
        self.assertEqual(sorted(p.split("-")[0] for p in policy.unpinned(root)), sorted(cases))

    def test_a_symlinked_dependency_file_is_refused(self):
        root = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, root)
        os.makedirs(os.path.join(root, "real"))
        for name in ("deps.txt", "real/requirements.txt"):
            with open(os.path.join(root, name), "w", encoding="utf-8") as f:
                f.write("v==1.2.5\n")
        os.symlink("deps.txt", os.path.join(root, "requirements.txt"))
        os.symlink("real", os.path.join(root, "linkdir"))
        with open(os.path.join(root, "app-requirements.txt"), "w", encoding="utf-8") as f:
            f.write("-r linkdir/requirements.txt\n-r real/requirements.txt\n")
        self.assertEqual(policy.linked(root), ["requirements.txt"])
        self.assertEqual(policy.unpinned(root), ["app-requirements.txt:1"])

    def test_timeout_stays_under_osv_scanners_own(self):
        # A slow OSV fails here first, before osv-scanner's own 300 s query timeout.
        self.assertLessEqual(policy.OSV_TIMEOUT, 300)


LOCK = """{{"name": "t", "version": "1.0.0", "lockfileVersion": 3, "requires": true, "packages": {{
  "": {{"name": "t", "version": "1.0.0", "dependencies": {{{deps}}}}},
  {entries}}}}}
"""


def lockfile(**versions):
    deps = ", ".join(f'"{n}": "{v}"' for n, v in versions.items())
    entries = ",\n  ".join(f'"node_modules/{n}": {{"version": "{v}", "resolved": "https://registry.npmjs.org/{n}/-/{n}-{v}.tgz"}}'
                           for n, v in versions.items())
    return LOCK.format(deps=deps, entries=entries)


@unittest.skipUnless(tool("osv-scanner"), "osv-scanner is not installed")
class OsvScanner(Repository):
    """The real pinned scanner and the OSV database: the stand-in's assumptions hold for it."""

    def scan(self):
        return self.check("vulnerabilities", **{"osv-scanner": tool("osv-scanner")})

    def test_no_dependencies(self):
        code, out = self.scan()
        self.assertEqual(code, 0, out)
        self.assertIn("head: 0 packages", out)

    def test_a_clean_dependency(self):
        self.write("package-lock.json", lockfile(minimist="1.2.8"))
        self.commit()
        code, out = self.scan()
        self.assertEqual(code, 0, out)
        self.assertIn("head: 1 packages in 1 files, 0 vulnerabilities", out)

    def test_a_vulnerable_dependency_is_refused_and_an_existing_one_is_not(self):
        self.write("package-lock.json", lockfile(minimist="1.2.5"))
        self.commit()
        self.refuses(self.scan(), "in npm minimist, package-lock.json")
        git(self.dir, "branch", "-f", "base")
        self.write("README", "x\n")
        self.commit()
        code, out = self.scan()
        self.assertEqual(code, 0, out)

    def test_the_fix_passes(self):
        self.write("package-lock.json", lockfile(minimist="1.2.5"))
        self.commit()
        git(self.dir, "branch", "-f", "base")
        self.write("package-lock.json", lockfile(minimist="1.2.8"))
        self.commit()
        code, out = self.scan()
        self.assertEqual(code, 0, out)
        self.assertIn("fixed: ", out)

    def test_repository_files_cannot_hide_a_finding(self):
        for path, text in {".gitattributes": "package-lock.json export-ignore\n",
                           ".gitignore": "package-lock.json\n",
                           "osv-scanner.toml": "[[PackageOverrides]]\nname = 'minimist'\nignore = true\n",
                           ".osv-scanner.toml": "[[PackageOverrides]]\nname = 'minimist'\nignore = true\n"}.items():
            with self.subTest(path):
                git(self.dir, "checkout", "-q", "-B", "main", "base")
                self.write(path, text)
                self.write("package-lock.json", lockfile(minimist="1.2.5"))
                git(self.dir, "add", "-f", "package-lock.json")
                self.commit()
                self.refuses(self.scan(), "in npm minimist, package-lock.json")

    def test_a_base_exception_is_honoured(self):
        until = date.fromordinal(date.today().toordinal() + 30).isoformat()
        self.write(policy.OSV_IGNORED, f"[[IgnoredVulns]]\nid = 'GHSA-xvch-5gv4-984h'\nreason = 'test'\neffectiveUntil = {until}\n")
        self.commit()
        git(self.dir, "branch", "-f", "base")
        self.write("package-lock.json", lockfile(minimist="1.2.5"))
        self.commit()
        code, out = self.scan()
        self.assertEqual(code, 0, out)

    def test_a_base_exception_with_a_reason_beyond_ascii_is_honoured(self):
        until = date.fromordinal(date.today().toordinal() + 30).isoformat()
        self.write(policy.OSV_IGNORED, f"[[IgnoredVulns]]\nid = 'GHSA-xvch-5gv4-984h'\nreason = 'awaiting upstream \U0001f980'\n"
                                       f"effectiveUntil = {until}\n")
        self.commit()
        git(self.dir, "branch", "-f", "base")
        self.write("package-lock.json", lockfile(minimist="1.2.5"))
        self.commit()
        code, out = self.scan()
        self.assertEqual(code, 0, out)

    def base_then(self, base, head):
        for path, text in base.items():
            self.write(path, text)
        self.commit()
        git(self.dir, "branch", "-f", "base")
        for path, text in head.items():
            self.write(path, text)
        self.commit()
        return self.scan()

    def test_an_expired_exception_does_not_apply(self):
        self.refuses(self.base_then(
            {policy.OSV_IGNORED: "[[IgnoredVulns]]\nid = 'GHSA-xvch-5gv4-984h'\nreason = 'test'\neffectiveUntil = 2020-01-01\n"},
            {"package-lock.json": lockfile(minimist="1.2.5")}), "in npm minimist, package-lock.json")

    def test_a_version_change_keeps_a_finding_and_adds_only_what_is_new(self):
        code, out = self.base_then({"package-lock.json": lockfile(minimist="1.2.5")}, {"package-lock.json": lockfile(minimist="1.2.4")})
        self.assertEqual(code, 0, out)
        code, out = self.base_then({}, {"package-lock.json": lockfile(minimist="1.2.0")})
        self.refuses((code, out), "in npm minimist, package-lock.json")
        self.assertEqual(out.count("::error::policy vulnerabilities: adds"), 1, out)

    def test_an_unreadable_lockfile_on_the_head_is_not_a_pass(self):
        code, out = self.base_then({}, {"package.json": '{"dependencies": {"minimist": "1.2.5"}}', "package-lock.json": "{not json"})
        self.assertEqual(code, 2, out)
        self.assertIn("could not check: osv-scanner exited 127", out)

    def test_an_unscannable_base_hides_nothing(self):
        code, out = self.base_then({"package.json": '{"dependencies": {"minimist": "1.2.5"}}', "package-lock.json": "{not json"},
                                   {"package-lock.json": lockfile(minimist="1.2.5")})
        self.refuses((code, out), "No vulnerability baseline", "osv-scanner exited 127", "in npm minimist, package-lock.json")

    def test_a_manifest_without_a_lockfile_is_not_a_pass(self):
        for path, text in (("package.json", '{"dependencies": {"minimist": "1.2.5"}}'),
                           ("pyproject.toml", '[project]\nname = "t"\ndependencies = ["requests==2.19.1"]\n')):
            with self.subTest(path):
                git(self.dir, "checkout", "-q", "-B", "main", "base")
                self.write(path, text)
                self.commit()
                code, out = self.scan()
                self.assertEqual(code, 2, out)
                self.assertIn(f"{path} declare dependencies", out)

    def test_go_profile(self):
        go = "module example.com/t\n\ngo 1.24.0\n"
        code, out = self.base_then({"go.mod": go, "clients/typescript/package.json": '{"dependencies": {"minimist": "1.2.8"}}',
                                    "clients/typescript/package-lock.json": lockfile(minimist="1.2.8")},
                                   {"go.mod": go + "\nrequire golang.org/x/net v0.1.0\n"})
        self.refuses((code, out), "in Go golang.org/x/net, go.mod")

    def test_python_profile(self):
        project = '[project]\nname = "t"\ndependencies = ["requests"]\n'
        code, out = self.base_then({"pyproject.toml": project, "requirements-build.in": "hatchling\n",
                                    "requirements.private.txt": "glencoe-platform==1.0.4\n",
                                    "requirements.lock": "idna==3.10 \\\n    --hash=sha256:" + "0" * 64 + "\n"},
                                   {"requirements.runtime.lock": "requests==2.19.1\n"})
        self.refuses((code, out), "in PyPI requests, requirements.runtime.lock")

    def test_a_contract_only_change_cannot_add_a_dependency(self):
        code, out = self.base_then({}, {".github/policy/package-lock.json": lockfile(minimist="1.2.5")})
        self.refuses((code, out), "in npm minimist, .github/policy/package-lock.json")

    def test_a_year_one_exception_does_not_apply(self):
        # osv-scanner reads a zero date as never expiring; the policy never hands it an ended entry.
        self.refuses(self.base_then(
            {policy.OSV_IGNORED: "[[IgnoredVulns]]\nid = 'GHSA-xvch-5gv4-984h'\nreason = 'test'\neffectiveUntil = 0001-01-01\n"},
            {"package-lock.json": lockfile(minimist="1.2.5")}), "in npm minimist, package-lock.json")

    def test_an_unpinned_requirement_is_not_a_pass(self):
        code, out = self.base_then({}, {"pyproject.toml": '[project]\nname = "t"\ndependencies = ["requests"]\n',
                                        "requirements.txt": "requests>=2\n"})
        self.assertEqual(code, 2, out)
        self.assertIn("not exact `==` pins", out)

    def test_a_standard_library_only_go_module_passes(self):
        code, out = self.base_then({}, {"go.mod": "module example.com/t\n\ngo 1.24.0\n"})
        self.assertEqual(code, 0, out)


if __name__ == "__main__":
    unittest.main()
