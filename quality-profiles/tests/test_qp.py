"""Tests for the quality-profile runner.

Two groups. The first needs nothing but Python and runs everywhere. The second (`Live*`) runs the
real tools at their pinned versions; it is skipped unless QP_LIVE=1, because the hosted runner does
not carry that toolchain yet. A skipped live test is not evidence of anything.
"""

from __future__ import annotations

import copy
import datetime as dt
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
from types import SimpleNamespace
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import qp  # noqa: E402

ROOT = Path(__file__).resolve().parents[1]
LIVE = os.environ.get("QP_LIVE") == "1"
PROFILES = ["github-actions", "go", "opentofu", "python", "shell", "sql-postgres", "typescript"]


def done(stdout: str = "", stderr: str = "", code: int = 0) -> SimpleNamespace:
    return SimpleNamespace(stdout=stdout, stderr=stderr, returncode=code)


class Profiles(unittest.TestCase):
    def test_the_implemented_profiles(self) -> None:
        self.assertEqual(qp.profile_names(ROOT), PROFILES)

    def test_every_profile_is_complete(self) -> None:
        for name in PROFILES:
            profile = qp.load_profile(name, ROOT)
            self.assertRegex(profile["version"], r"^\d+\.\d+\.\d+$", name)
            self.assertTrue(profile["material_rules"], name)
            self.assertTrue((ROOT / name / "fixtures" / "pass").is_dir(), name)
            for tool, spec in profile["tools"].items():
                self.assertRegex(spec["version"], r"\d", f"{name}/{tool} is not pinned")
            for item in profile["material_rules"]:
                self.assertTrue((ROOT / name / "fixtures" / "fail" / item["fixture"]).is_dir(),
                                f"{name}: {item['rule']} has no negative fixture")

    def test_every_committed_lock_is_intact_and_matches_its_profile(self) -> None:
        for name in PROFILES:
            profile = qp.load_profile(name, ROOT)
            lock = qp.read_lock(profile)
            self.assertEqual(lock["version"], profile["version"], name)
            self.assertEqual(lock["material_rules"], sorted(i["rule"] for i in profile["material_rules"]), name)
            self.assertEqual(lock["tools"], {tool: spec["version"] for tool, spec in profile["tools"].items()}, name)
            self.assertEqual(set(lock["checks"]), {check["id"] for check in profile["checks"]}, name)

    def test_a_hand_edited_lock_is_refused(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            shutil.copytree(ROOT / "shell", Path(directory) / "shell")
            path = Path(directory) / "shell" / "effective.lock.json"
            lock = json.loads(path.read_text())
            lock["material_rules"].remove("shellcheck:SC2086")
            path.write_text(json.dumps(lock))
            with self.assertRaisesRegex(qp.QualityError, "edited by hand"):
                qp.read_lock(qp.load_profile("shell", Path(directory)))

    def test_census_selects_profiles_from_the_tree_itself(self) -> None:
        tree = ["src/app.tsx", "scripts/x.sh", "infra/main.tf", ".github/workflows/ci.yml",
                "supabase/migrations/001.sql", "cmd/main.go", "tools/a.py", "README.md"]
        self.assertEqual(qp.census(tree, ROOT), PROFILES)
        self.assertEqual(qp.census(["README.md", "notes.sql"], ROOT), [])


class Parsers(unittest.TestCase):
    """Each parser on output recorded from the real tool."""

    def test_ruff(self) -> None:
        out = json.dumps([{"code": "S608", "filename": "/r/q.py", "message": "sql",
                           "location": {"row": 4, "column": 1}, "end_location": {"row": 5, "column": 2}}])
        self.assertEqual(qp.PARSERS["ruff-json"](done(out), {}),
                         [{"rule": "S608", "path": "/r/q.py", "line": 4, "end_line": 5, "message": "sql"}])

    def test_eslint_including_a_fatal_parse_error(self) -> None:
        out = json.dumps([{"filePath": "/r/a.ts", "messages": [
            {"ruleId": "@typescript-eslint/no-explicit-any", "line": 2, "endLine": 2, "message": "any"},
            {"ruleId": None, "line": 9, "message": "Parsing error", "fatal": True}]}])
        found = qp.PARSERS["eslint-json"](done(out), {})
        self.assertEqual([f["rule"] for f in found], ["@typescript-eslint/no-explicit-any", "fatal"])

    def test_shellcheck_squawk_tflint_actionlint(self) -> None:
        shell = json.dumps({"comments": [{"file": "a.sh", "line": 2, "endLine": 2, "code": 2086, "message": "quote"}]})
        self.assertEqual(qp.PARSERS["shellcheck-json"](done(shell), {})[0]["rule"], "SC2086")
        squawk = json.dumps([{"file": "m.sql", "line": 3, "line_end": 3, "rule_name": "ban-drop-column", "message": "m"}])
        self.assertEqual(qp.PARSERS["squawk-json"](done(squawk), {})[0]["line"], 4)
        tflint = json.dumps({"issues": [{"rule": {"name": "terraform_required_version"}, "message": "m",
                                         "range": {"filename": "main.tf", "start": {"line": 1}, "end": {"line": 3}}}], "errors": []})
        self.assertEqual(qp.PARSERS["tflint-json"](done(tflint), {})[0]["end_line"], 3)
        action = json.dumps([{"message": "untrusted", "filepath": "ci.yml", "line": 6, "kind": "expression"}])
        self.assertEqual(qp.PARSERS["actionlint-json"](done(action), {})[0]["rule"], "expression")

    def test_tflint_errors_are_errors_not_an_empty_result(self) -> None:
        with self.assertRaises(ValueError):
            qp.PARSERS["tflint-json"](done(json.dumps({"issues": [], "errors": [{"message": "plugin not found"}]})), {})

    def test_golangci_report_followed_by_a_text_summary(self) -> None:
        report = json.dumps({"Issues": [{"FromLinter": "errcheck", "Text": "unchecked", "Pos": {"Filename": "main.go", "Line": 7}}]})
        found = qp.PARSERS["golangci-json"](done(report + "\n1 issues:\n* errcheck: 1\n"), {})
        self.assertEqual((found[0]["rule"], found[0]["line"]), ("errcheck", 7))

    def test_regex_lines_for_mypy_and_tsc(self) -> None:
        mypy = qp.load_profile("python", ROOT)["checks"][2]
        found = qp.PARSERS["regex-lines"](done("mod.py:1: error: Function is missing a type annotation  [no-untyped-def]\n"), mypy)
        self.assertEqual((found[0]["rule"], found[0]["path"], found[0]["line"]), ("no-untyped-def", "mod.py", 1))
        tsc = qp.load_profile("typescript", ROOT)["checks"][2]
        found = qp.PARSERS["regex-lines"](done("src/mod.ts(1,24): error TS7006: Parameter 'value' implicitly has an 'any' type.\n"), tsc)
        self.assertEqual((found[0]["rule"], found[0]["path"]), ("TS7006", "src/mod.ts"))

    def test_suppression_directives_are_findings(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            (Path(directory) / "a.py").write_text("import json  # noqa: F401\nx = 1  # type: ignore\n")
            check = qp.load_profile("python", ROOT)["checks"][3]
            found = qp._scan(check, Path(directory), ["a.py"])
            self.assertEqual([(f["rule"], f["line"]) for f in found],
                             [("gecq:suppression-noqa", 1), ("gecq:suppression-type-ignore", 2)])


class FailClosed(unittest.TestCase):
    def profile(self, **tool: object) -> dict:
        return {"name": "t", "dir": "/nonexistent", "applies": ["*.x"],
                "tools": {"tool": {"version": "9.9.9", "argv": ["python3"], "version_argv": ["python3", "--version"], **tool}},
                "checks": [{"id": "c", "tool": "tool", "parser": "ruff-json", "argv": ["-c", "print('[]')"]}]}

    def test_a_missing_tool_is_an_error(self) -> None:
        profile = self.profile(version_argv=["definitely-not-installed-xyz", "--version"])
        with self.assertRaisesRegex(qp.QualityError, "not installed"):
            qp.tool_version(profile, "tool")

    def test_a_tool_at_another_version_is_an_error(self) -> None:
        with self.assertRaisesRegex(qp.QualityError, "must be 9.9.9"):
            qp.tool_version(self.profile(), "tool")

    def test_an_unexpected_exit_status_is_an_error(self) -> None:
        profile = self.profile(version=sys.version.split()[0])
        profile["checks"][0]["argv"] = ["-c", "import sys; sys.exit(7)"]
        with tempfile.TemporaryDirectory() as directory, self.assertRaisesRegex(qp.QualityError, "exited 7"):
            qp.run_check(profile, profile["checks"][0], Path(directory), ["a.x"])

    def test_unreadable_output_is_an_error(self) -> None:
        profile = self.profile(version=sys.version.split()[0])
        profile["checks"][0]["argv"] = ["-c", "print('not json')"]
        with tempfile.TemporaryDirectory() as directory, self.assertRaisesRegex(qp.QualityError, "could not be read"):
            qp.run_check(profile, profile["checks"][0], Path(directory), ["a.x"])

    def test_a_failing_exit_with_no_finding_read_is_an_error(self) -> None:
        profile = self.profile(version=sys.version.split()[0])
        profile["checks"][0]["argv"] = ["-c", "import sys; print('[]'); sys.exit(1)"]
        with tempfile.TemporaryDirectory() as directory, self.assertRaisesRegex(qp.QualityError, "no finding was read"):
            qp.run_check(profile, profile["checks"][0], Path(directory), ["a.x"])

    def test_checking_nothing_is_an_error(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            (Path(directory) / "README.md").write_text("x")
            with self.assertRaisesRegex(qp.QualityError, "no file"):
                qp.run_profile("python", Path(directory), ROOT)
            with self.assertRaisesRegex(qp.QualityError, "no profile applies"):
                qp.collect(Path(directory), ROOT)


class LockClassification(unittest.TestCase):
    BASE = {
        "version": "1.2.0",
        "tools": {"ruff": "0.15.20"},
        "rules": {"ruff:S608": {"severity": "error"}, "ruff:F401": {"severity": "error"},
                  "eslint:complexity@ts": {"severity": "error", "options": [20]}},
        "settings": {"ruff.toml": {"line-length": 100}},
        "checks": {"lint": {"tool": "ruff", "argv": ["check", "--ignore-noqa"]}},
        "exclusions": ["tests may assert"],
        "material_rules": ["ruff:S608"],
        "thresholds": {"complexity_ceiling": 20},
    }

    def changed(self, **edits: object) -> dict:
        new = copy.deepcopy(self.BASE)
        for key, value in edits.items():
            new[key] = value
        return qp.classify(self.BASE, new)

    def test_identical_locks(self) -> None:
        verdict = qp.classify(self.BASE, copy.deepcopy(self.BASE))
        self.assertEqual((verdict["verdict"], verdict["changes"]), ("unchanged", []))

    def test_swapping_a_material_rule_for_a_trivial_one_keeps_the_count_and_is_refused(self) -> None:
        rules = {**self.BASE["rules"]}
        del rules["ruff:S608"]
        rules["ruff:W291"] = {"severity": "error"}  # trailing whitespace
        self.assertEqual(len(rules), len(self.BASE["rules"]))
        verdict = self.changed(rules=rules)
        self.assertFalse(verdict["allowed"])
        self.assertIn({"direction": "weakening", "change": "rule removed: ruff:S608"}, verdict["changes"])
        self.assertIn({"direction": "strengthening", "change": "rule added: ruff:W291"}, verdict["changes"])
        self.assertTrue(verdict["verdict"].startswith("REFUSED"))

    def test_adding_a_rule_is_allowed_without_a_major_version(self) -> None:
        verdict = self.changed(rules={**self.BASE["rules"], "ruff:B006": {"severity": "error"}})
        self.assertTrue(verdict["allowed"])
        self.assertFalse(verdict["weakens"])

    def test_each_weakening_is_named(self) -> None:
        lowered = copy.deepcopy(self.BASE["rules"])
        lowered["ruff:F401"]["severity"] = "warn"
        cases = {
            "severity lowered: ruff:F401 error -> warn": self.changed(rules=lowered),
            "exclusion added: generated/**": self.changed(exclusions=["tests may assert", "generated/**"]),
            "material rule dropped: ruff:S608": self.changed(material_rules=[]),
            "check removed: lint": self.changed(checks={}),
        }
        for change, verdict in cases.items():
            self.assertIn({"direction": "weakening", "change": change}, verdict["changes"])
            self.assertFalse(verdict["allowed"], change)

    def test_option_setting_threshold_and_invocation_changes_need_review(self) -> None:
        loosened = copy.deepcopy(self.BASE["rules"])
        loosened["eslint:complexity@ts"]["options"] = [200]
        for verdict in (
            self.changed(rules=loosened),
            self.changed(settings={"ruff.toml": {"line-length": 400}}),
            self.changed(thresholds={"complexity_ceiling": 99}),
            self.changed(checks={"lint": {"tool": "ruff", "argv": ["check"]}}),  # --ignore-noqa dropped
        ):
            self.assertEqual([c["direction"] for c in verdict["changes"]], ["review"])
            self.assertFalse(verdict["allowed"])

    def test_a_major_version_permits_a_weakening_and_a_minor_does_not(self) -> None:
        rules = {"ruff:F401": {"severity": "error"}}
        self.assertFalse(self.changed(rules=rules, version="1.3.0")["allowed"])
        self.assertTrue(self.changed(rules=rules, version="2.0.0")["allowed"])

    def test_a_tool_upgrade_alone_is_not_a_weakening(self) -> None:
        verdict = self.changed(tools={"ruff": "0.16.0"})
        self.assertEqual(verdict["changes"], [{"direction": "tool", "change": "tool version: ruff 0.15.20 -> 0.16.0"}])
        self.assertTrue(verdict["allowed"])


class Ratchet(unittest.TestCase):
    """Findings are compared one by one. Totals are never consulted."""

    SOURCE = [
        "import os",
        "",
        "def first(query):",
        "    return run('select * from a where x = %s' % query)",
        "",
        "def second(query):",
        "    return run('select * from b where y = %s' % query)",
        "",
        "def third(value):",
        "    return value",
    ]

    def findings(self, lines: list[str], rule: str = "ruff:S608") -> list[dict]:
        with tempfile.TemporaryDirectory() as directory:
            (Path(directory) / "q.py").write_text("\n".join(lines) + "\n")
            raw = [{"rule": rule, "path": "q.py", "line": number, "end_line": number, "message": "sql"}
                   for number, line in enumerate(lines, start=1) if "%s' %" in line]
            return qp.fingerprints(raw, Path(directory))

    def inventory(self, findings: list[dict]) -> dict:
        return {"findings": [{"fingerprint": f["fingerprint"], "rule": f["rule"], "path": f["path"]} for f in findings]}

    def test_unchanged_code_passes(self) -> None:
        current = self.findings(self.SOURCE)
        verdict = qp.ratchet(current, self.inventory(current))
        self.assertEqual((verdict["result"], verdict["remaining"], verdict["resolved"]), ("PASS", 2, []))

    def test_fingerprints_survive_edits_elsewhere_in_the_file(self) -> None:
        before = {f["fingerprint"] for f in self.findings(self.SOURCE)}
        shifted = ["# a new header", "import sys", *self.SOURCE, "", "def fourth():", "    return 4"]
        self.assertEqual({f["fingerprint"] for f in self.findings(shifted)}, before)

    def test_fixing_one_and_adding_another_keeps_the_count_and_fails(self) -> None:
        inventory = self.inventory(self.findings(self.SOURCE))
        edited = list(self.SOURCE)
        edited[3] = "    return run('select * from a where x = ?', query)"      # the first is fixed
        edited[9] = "    return run('delete from c where z = %s' % value)"     # a new one appears
        current = self.findings(edited)
        self.assertEqual(len(current), len(inventory["findings"]))               # same total
        verdict = qp.ratchet(current, inventory)
        self.assertEqual(verdict["result"], "FAIL")
        self.assertEqual([f["line"] for f in verdict["new"]], [10])
        self.assertEqual(len(verdict["resolved"]), 1)

    def test_identical_lines_are_distinct_findings(self) -> None:
        twice = ["def f(q):", "    return run('x = %s' % q)", "    return run('x = %s' % q)", "    return run('x = %s' % q)"]
        self.assertEqual(len({f["fingerprint"] for f in self.findings(twice)}), 3)

    def test_editing_the_flagged_line_makes_the_finding_new(self) -> None:
        inventory = self.inventory(self.findings(self.SOURCE))
        edited = list(self.SOURCE)
        edited[3] = "    return run('select * from a where x = %s' % query.strip())"
        verdict = qp.ratchet(self.findings(edited), inventory)
        self.assertEqual((verdict["result"], len(verdict["new"])), ("FAIL", 1))

    def test_a_different_rule_on_the_same_line_is_new(self) -> None:
        inventory = self.inventory(self.findings(self.SOURCE))
        verdict = qp.ratchet(self.findings(self.SOURCE, rule="ruff:S102"), inventory)
        self.assertEqual((verdict["result"], len(verdict["new"])), ("FAIL", 2))

    def test_the_inventory_only_shrinks(self) -> None:
        inventory = self.inventory(self.findings(self.SOURCE))
        edited = list(self.SOURCE)
        edited[3] = "    return run('select * from a where x = ?', query)"
        edited[9] = "    return run('delete from c where z = %s' % value)"
        after = qp.shrink(inventory, self.findings(edited))
        self.assertEqual(len(after["findings"]), 1)
        self.assertTrue({e["fingerprint"] for e in after["findings"]} < {e["fingerprint"] for e in inventory["findings"]})
        self.assertEqual(qp.shrink(after, self.findings(self.SOURCE)), after)  # a resolved entry never returns

    def test_exceptions_are_per_finding_and_expire(self) -> None:
        current = self.findings(self.SOURCE)
        target = current[0]["fingerprint"]
        live = {"exceptions": [{"id": "GECQ-EX-0001", "fingerprint": target, "expires": "2027-03-01"}]}
        today = dt.date(2026, 12, 13)
        verdict = qp.ratchet(current, {"findings": []}, live, today)
        self.assertEqual((verdict["result"], len(verdict["new"]), verdict["excepted"]), ("FAIL", 1, 1))
        expired = {"exceptions": [{"id": "GECQ-EX-0001", "fingerprint": target, "expires": "2026-12-01"}]}
        verdict = qp.ratchet(current, {"findings": []}, expired, today)
        self.assertEqual((len(verdict["new"]), verdict["expired_exceptions_in_use"]), (2, ["GECQ-EX-0001"]))

    def test_an_empty_inventory_reports_every_finding_as_new(self) -> None:
        verdict = qp.ratchet(self.findings(self.SOURCE), {"findings": []})
        self.assertEqual((verdict["result"], len(verdict["new"])), ("FAIL", 2))


@unittest.skipUnless(LIVE, "set QP_LIVE=1 with the pinned toolchain installed to run the real tools")
class LiveProfiles(unittest.TestCase):
    def test_every_profile_passes_its_own_fixtures_and_lock(self) -> None:
        for name in PROFILES:
            self.assertEqual(qp.selftest(name, ROOT), [], name)

    def copy_python(self, directory: str) -> Path:
        root = Path(directory)
        shutil.copytree(ROOT / "python", root / "python", ignore=shutil.ignore_patterns("__pycache__", ".mypy_cache"))
        return root

    def test_a_material_rule_cannot_be_switched_off_quietly(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = self.copy_python(directory)
            config = root / "python" / "ruff.toml"
            config.write_text(config.read_text().replace('"S",             # security', '"W291",'))
            with self.assertRaisesRegex(qp.QualityError, "material rules are not enabled: ruff:S608"):
                qp.effective(qp.load_profile("python", root))
            failures = qp.selftest("python", root)
            self.assertTrue(any("material rules are not enabled" in f for f in failures), failures)

    def test_dropping_the_rule_and_its_fixture_together_is_caught_by_the_lock(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = self.copy_python(directory)
            before = qp.read_lock(qp.load_profile("python", root))
            config = root / "python" / "ruff.toml"
            config.write_text(config.read_text().replace('"S",             # security', '"W291",'))
            profile_path = root / "python" / "profile.json"
            profile = json.loads(profile_path.read_text())
            profile["material_rules"] = [item for item in profile["material_rules"] if item["rule"] != "ruff:S608"]
            profile_path.write_text(json.dumps(profile))
            shutil.rmtree(root / "python" / "fixtures" / "fail" / "sql-injection")
            after = qp.effective(qp.load_profile("python", root))
            verdict = qp.classify(before, after)
            self.assertFalse(verdict["allowed"])
            changes = {item["change"] for item in verdict["changes"]}
            self.assertIn("rule removed: ruff:S608", changes)
            self.assertIn("material rule dropped: ruff:S608", changes)
            self.assertTrue(any("committed lock" in f or "does not match" in f for f in qp.selftest("python", root)))

    def test_a_repository_cannot_configure_its_own_linter_or_suppress_inline(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            repo = Path(directory)
            (repo / "ruff.toml").write_text('[lint]\nselect = []\nignore = ["ALL"]\n')
            (repo / "pyproject.toml").write_text('[tool.ruff.lint]\nignore = ["S608"]\n[tool.mypy]\nignore_errors = true\n')
            (repo / "q.py").write_text(
                "import sqlite3\n\n\n"
                "def find(connection: sqlite3.Connection, name: str) -> list[tuple[str]]:\n"
                "    return connection.execute(\"SELECT n FROM u WHERE n = '%s'\" % name).fetchall()  # noqa: S608\n"
            )
            rules = {f["rule"] for f in qp.run_profile("python", repo, ROOT, ["q.py"])}
            self.assertIn("ruff:S608", rules)
            self.assertIn("gecq:suppression-noqa", rules)

    def test_ratchet_end_to_end_with_the_real_linter(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            repo = Path(directory)
            body = (
                "import sqlite3\n\n\n"
                "def first(connection: sqlite3.Connection, name: str) -> list[tuple[str]]:\n"
                "    return connection.execute(f\"SELECT n FROM a WHERE n = '{name}'\").fetchall()\n\n\n"
                "def second(connection: sqlite3.Connection, name: str) -> list[tuple[str]]:\n"
                "    return connection.execute(\"SELECT n FROM b WHERE n = ?\", (name,)).fetchall()\n"
            )
            (repo / "q.py").write_text(body)
            baseline = qp.collect(repo, ROOT)
            self.assertEqual([f["rule"] for f in baseline], ["ruff:S608"])
            inventory = {"findings": [{"fingerprint": f["fingerprint"]} for f in baseline]}
            self.assertEqual(qp.ratchet(qp.collect(repo, ROOT), inventory)["result"], "PASS")
            swapped = body.replace("f\"SELECT n FROM a WHERE n = '{name}'\"", '"SELECT n FROM a WHERE n = ?", (name,)') \
                          .replace('"SELECT n FROM b WHERE n = ?", (name,)', "f\"SELECT n FROM b WHERE n = '{name}'\"")
            (repo / "q.py").write_text(swapped)
            current = qp.collect(repo, ROOT)
            self.assertEqual(len(current), len(baseline))  # one fixed, one added: the total is unchanged
            verdict = qp.ratchet(current, inventory)
            self.assertEqual((verdict["result"], len(verdict["new"]), len(verdict["resolved"])), ("FAIL", 1, 1))


class CommandLine(unittest.TestCase):
    def run_tool(self, *args: str) -> subprocess.CompletedProcess[str]:
        return subprocess.run([sys.executable, "-I", str(ROOT / "qp.py"), *args], capture_output=True, text=True)

    def test_classify_exits_non_zero_on_a_refused_change(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            old, new = Path(directory) / "old.json", Path(directory) / "new.json"
            old.write_text(json.dumps(LockClassification.BASE))
            weaker = copy.deepcopy(LockClassification.BASE)
            del weaker["rules"]["ruff:S608"]
            new.write_text(json.dumps(weaker))
            self.assertEqual(self.run_tool("classify", str(old), str(new)).returncode, 1)
            self.assertEqual(self.run_tool("classify", str(old), str(old)).returncode, 0)

    def test_an_error_exits_two_and_is_never_a_pass(self) -> None:
        result = self.run_tool("run", "no-such-profile", ".")
        self.assertEqual(result.returncode, 2)
        self.assertIn("ERROR", result.stderr)


if __name__ == "__main__":
    unittest.main()
