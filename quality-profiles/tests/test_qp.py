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
LIVE = os.environ.get("QP_LIVE") == "1" or os.environ.get("QP_REQUIRE_LIVE") == "1"
PROFILES = ["config-files", "docker", "github-actions", "go", "opentofu", "python", "shell", "sql-postgres", "styles", "typescript"]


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
            self.assertEqual(lock["applies"], profile["applies"], name)
            self.assertEqual(lock["tool_commands"], {tool: {"argv": spec["argv"], "version_argv": spec["version_argv"]}
                                                     for tool, spec in profile["tools"].items()}, name)
            self.assertEqual(lock["configuration"], qp.configuration_digests(ROOT / name), name)
            self.assertIn("profile.json", lock["configuration"], name)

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
                "supabase/migrations/001.sql", "cmd/main.go", "tools/a.py", "README.md",
                "services/api/Dockerfile", "src/site.scss"]
        self.assertEqual(qp.census(tree, ROOT), PROFILES)  # the workflow file is YAML too
        self.assertEqual(qp.census(["README.md", "notes.sql"], ROOT), [])
        self.assertEqual(qp.census(["src/util.js"], ROOT), ["typescript"])
        self.assertEqual(qp.census(["web/Dockerfile.prod", "package.json"], ROOT), ["config-files", "docker"])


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
        report = json.dumps({"Issues": [{"FromLinter": "errcheck", "Text": "unchecked", "Pos": {"Filename": "main.go", "Line": 7}}],
                             "Report": {"Linters": []}})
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

    def fake_version(self, printed: str, code: int = 0, pinned: str = "0.11.0") -> dict:
        return self.profile(version=pinned, version_argv=["python3", "-c", f"import sys; print({printed!r}); sys.exit({code})"])

    def test_the_pinned_version_must_match_as_a_whole_token(self) -> None:
        for close in ("ShellCheck 0.11.00", "ShellCheck 10.11.0", "ShellCheck 0.11.0.1", "ShellCheck 0.11.01"):
            with self.assertRaisesRegex(qp.QualityError, "must be 0.11.0"):
                qp.tool_version(self.fake_version(close), "tool")
        for exact in ("ShellCheck 0.11.0", "v0.11.0", "version: 0.11.0", "tool 0.11.0 (compiled: yes)", "tool has version 0.11.0."):
            self.assertEqual(qp.tool_version(self.fake_version(exact), "tool"), "0.11.0")

    def test_a_version_command_that_fails_is_an_error_even_when_it_prints_the_version(self) -> None:
        with self.assertRaisesRegex(qp.QualityError, "version command exited 7"):
            qp.tool_version(self.fake_version("ShellCheck 0.11.0", code=7), "tool")

    def test_an_empty_or_misshapen_report_is_an_error_for_every_json_parser(self) -> None:
        for name in ("ruff-json", "eslint-json", "shellcheck-json", "golangci-json", "tflint-json", "squawk-json",
                     "actionlint-json", "zizmor-json", "stylelint-json", "hadolint-json"):
            for bad in ("", "   ", "{}" if name not in ("shellcheck-json", "golangci-json", "tflint-json") else "[]", "null", "not json"):
                with self.assertRaises((ValueError, KeyError, TypeError), msg=f"{name} accepted {bad!r}"):
                    qp.PARSERS[name](done(bad), {})
        with self.assertRaises((ValueError, KeyError)):
            qp.PARSERS["shellcheck-json"](done("{}"), {})       # no comments section
        with self.assertRaises(ValueError):
            qp.PARSERS["golangci-json"](done("{} trailing"), {})  # no Issues and Report sections
        with self.assertRaises(ValueError):
            qp.PARSERS["tflint-json"](done("{}"), {})

    def test_a_line_the_check_does_not_recognize_is_an_error(self) -> None:
        check = qp.load_profile("python", ROOT)["checks"][0]  # ruff format
        self.assertEqual(qp.PARSERS["regex-lines"](done("3 files already formatted\n"), check), [])
        self.assertEqual(len(qp.PARSERS["regex-lines"](done("Would reformat: a.py\n1 file would be reformatted\n"), check)), 1)
        with self.assertRaisesRegex(ValueError, "unexpected output"):
            qp.PARSERS["regex-lines"](done("thread 'main' panicked at src/main.rs\n"), check)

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

    def test_changes_the_rule_list_cannot_see_still_need_review(self) -> None:
        """What the reviewer did on copies: wrap a tool, widen a formatter option, add an override for
        one directory, change which files the profile covers. Each left the old lock identical."""
        base = {**self.BASE, "applies": ["*.sh"], "tool_commands": {"shellcheck": {"argv": ["shellcheck"]}},
                "configuration": {"profile.json": "a" * 64, "eslint.config.mjs": "b" * 64}}
        cases = {
            "tool command changed: how a tool is found or started": {"tool_commands": {"shellcheck": {"argv": ["./wrapper"]}}},
            "applies changed: which files the profile covers": {"applies": ["*.bash"]},
            "configuration file changed: eslint.config.mjs": {"configuration": {"profile.json": "a" * 64, "eslint.config.mjs": "c" * 64}},
            "configuration file changed: prettier.config.mjs": {"configuration": {**base["configuration"], "prettier.config.mjs": "d" * 64}},
        }
        for change, edit in cases.items():
            verdict = qp.classify(base, {**copy.deepcopy(base), **edit})
            self.assertIn({"direction": "review", "change": change}, verdict["changes"])
            self.assertFalse(verdict["allowed"], change)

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

    def test_the_same_statement_moved_to_another_function_is_new(self) -> None:
        """The reviewer's case: two functions whose surroundings are identical. Fixing the statement in
        the first and adding the same statement to the second used to produce the same fingerprint."""
        def source(first_body: str, second_body: str) -> list[str]:
            return ["def first(conn, name):", "    conn.begin()", f"    {first_body}", "    conn.commit()", "",
                    "def second(conn, name):", "    conn.begin()", f"    {second_body}", "    conn.commit()"]
        unsafe, safe = "return run('select * from t where n = %s' % name)", "return run('select * from t where n = ?', name)"
        before = self.findings(source(unsafe, safe))
        after = self.findings(source(safe, unsafe))
        self.assertEqual((len(before), len(after)), (1, 1))
        self.assertNotEqual(before[0]["fingerprint"], after[0]["fingerprint"])
        verdict = qp.ratchet(after, self.inventory(before))
        self.assertEqual((verdict["result"], len(verdict["new"]), len(verdict["resolved"])), ("FAIL", 1, 1))

    def test_editing_the_statement_next_door_does_not_make_a_finding_new(self) -> None:
        before = {f["fingerprint"] for f in self.findings(self.SOURCE)}
        edited = list(self.SOURCE)
        edited[2] = "def first(query):  # a comment added here changes the header: that finding is new"
        edited.insert(7, "    log('second called')")       # a neighbour of the second finding
        after = self.findings(edited)
        self.assertEqual(len(before & {f["fingerprint"] for f in after}), 1)  # the second is unchanged
        self.assertIn(next(f for f in after if "from b" in edited[f["line"] - 1])["fingerprint"], before)

    def test_a_finding_in_a_file_that_cannot_be_read_is_an_error(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            ghost = [{"rule": "x:Y", "path": "../../elsewhere/main.go", "line": 7, "end_line": 7, "message": "m"}]
            with self.assertRaisesRegex(qp.QualityError, "cannot read"):
                qp.fingerprints(ghost, Path(directory))
            (Path(directory) / "a.py").write_text("x = 1\n")
            beyond = [{"rule": "x:Y", "path": "a.py", "line": 40, "end_line": 40, "message": "m"}]
            with self.assertRaisesRegex(qp.QualityError, "beyond the end"):
                qp.fingerprints(beyond, Path(directory))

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


class Qualification(unittest.TestCase):
    """A development run may skip the tool-dependent tests. A release qualification may not."""

    def test_the_live_tests_are_named_and_skipped_only_in_development_mode(self) -> None:
        live = [name for name in dir(LiveProfiles) if name.startswith("test_")]
        self.assertGreaterEqual(len(live), 8)
        if not LIVE:
            self.assertTrue(LiveProfiles.__unittest_skip__)
            self.assertIn("not a qualification", LiveProfiles.__unittest_skip_why__)

    def test_qualification_refuses_when_a_tool_is_missing_or_a_test_skips(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            shutil.copytree(ROOT / "shell", root / "shell")
            (root / "tests").mkdir()
            (root / "tests" / "test_skip.py").write_text(
                "import unittest\n\n\nclass T(unittest.TestCase):\n    @unittest.skip('no tool')\n    def test_a(self):\n        pass\n")
            profile = json.loads((root / "shell" / "profile.json").read_text())
            profile["tools"]["shellcheck"]["version_argv"] = ["definitely-not-installed-xyz", "--version"]
            (root / "shell" / "profile.json").write_text(json.dumps(profile))
            record = qp.qualify(root)
            self.assertEqual(record["result"], "NOT QUALIFIED")
            self.assertEqual(record["profiles"]["shell"]["result"], "FAIL")
            self.assertIn("not installed", record["profiles"]["shell"]["error"])
            self.assertEqual(record["tests"]["skipped"], 1)


@unittest.skipUnless(LIVE, "development run without the pinned toolchain: the real tools were not run, "
                           "so this is not a qualification (run `qp.py qualify` in the toolchain image)")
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

    def test_gitignore_and_inline_switches_cannot_hide_a_finding(self) -> None:
        """The reviewer's list: a tracked file added to .gitignore, and directives that switch a tool off."""
        with tempfile.TemporaryDirectory() as directory:
            repo = Path(directory)
            subprocess.run(["git", "init", "-q", str(repo)], check=True)
            (repo / "q.py").write_text(
                "import sqlite3\n\n\n"
                "def find(connection: sqlite3.Connection, name: str) -> list[tuple[str]]:\n"
                "    return connection.execute(f\"SELECT n FROM u WHERE n = '{name}'\").fetchall()\n"
            )
            (repo / "off.py").write_text('# mypy: ignore-errors\nVALUE: int = "wrong"\n')
            subprocess.run(["git", "-C", str(repo), "add", "-A"], check=True)
            (repo / ".gitignore").write_text("q.py\noff.py\n")
            rules = {f["rule"] for f in qp.run_profile("python", repo, ROOT)}
            self.assertIn("ruff:S608", rules)
            self.assertIn("gecq:suppression-mypy-directive", rules)

    def test_a_formatter_option_or_a_directory_override_changes_the_lock(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            shutil.copytree(ROOT / "typescript", root / "typescript")
            shutil.copy(ROOT / "package.json", root / "package.json")
            os.symlink(ROOT / "node_modules", root / "node_modules")
            before = qp.read_lock(qp.load_profile("typescript", root))
            (root / "typescript" / "prettier.config.mjs").write_text("export default { printWidth: 100000 };\n")
            config = root / "typescript" / "eslint.config.mjs"
            config.write_text(config.read_text().replace(
                "export default config;",
                'config.push({ files: ["**/payments/**"], rules: { "@typescript-eslint/no-floating-promises": "off", "no-warning-comments": "error" } });\nexport default config;'))
            verdict = qp.classify(before, qp.effective(qp.load_profile("typescript", root)))
            changes = {item["change"] for item in verdict["changes"]}
            self.assertIn("configuration file changed: prettier.config.mjs", changes)
            self.assertIn("configuration file changed: eslint.config.mjs", changes)
            self.assertFalse(verdict["allowed"])

    def test_go_findings_are_located_in_the_repository_being_checked(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            repo = Path(directory)
            shutil.copytree(ROOT / "go" / "fixtures" / "fail" / "unchecked-error", repo, dirs_exist_ok=True)
            found = qp.collect(repo, ROOT)
            self.assertTrue(all(not f["path"].startswith("..") and (repo / f["path"]).is_file() for f in found), found)
            first = next(f for f in found if f["rule"] == "golangci-lint:errcheck")
            source = (repo / "main.go").read_text()
            (repo / "main.go").write_text(source.replace('os.Remove("stale.txt")', 'os.Remove("another.txt")'))
            second = next(f for f in qp.collect(repo, ROOT) if f["rule"] == "golangci-lint:errcheck")
            self.assertNotEqual(first["fingerprint"], second["fingerprint"])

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
