"""Tests for the quality-profile runner.

Two groups. The first needs nothing but Python and runs everywhere. The second (`Live*`) runs the
real tools at their pinned versions; it is skipped unless QP_LIVE=1, because the hosted runner does
not carry that toolchain yet. A skipped live test is not evidence of anything.
"""

from __future__ import annotations

import ast
import copy
import datetime as dt
import json
import io
import contextlib
import os
from pathlib import Path
import shutil
import subprocess
import sys
import sysconfig
import tempfile
from types import SimpleNamespace
from typing import Any, Mapping
import unittest
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import qp  # noqa: E402

ROOT = Path(__file__).resolve().parents[1]
LIVE = os.environ.get("QP_LIVE") == "1" or os.environ.get("QP_REQUIRE_LIVE") == "1"
PROFILES = ["config-files", "docker", "github-actions", "go", "opentofu", "python", "shell", "sql-postgres", "sql-sqlite", "styles",
            "typescript"]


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
        # A tree that declares no D1 binding: sql-sqlite claims nothing in it, and asks for the tree to know that.
        with self.assertRaisesRegex(qp.QualityError, "sql-sqlite: claims files by what the tree declares"):
            qp.census(tree, ROOT)
        nothing = Path(tempfile.gettempdir())
        self.assertEqual(qp.census(tree, ROOT, nothing), [p for p in PROFILES if p != "sql-sqlite"])  # the workflow file is YAML too
        self.assertEqual(qp.census(["README.md", "notes.txt"], ROOT), [])
        self.assertEqual(qp.census(["README.md", "notes.sql"], ROOT, nothing), ["sql-postgres"])  # every *.sql since 1.0.0
        self.assertEqual(qp.census(["src/util.js"], ROOT), ["typescript"])
        self.assertEqual(qp.census(["web/Dockerfile.prod", "package.json"], ROOT), ["config-files", "docker"])

    def test_census_knows_the_other_names_a_container_or_tofu_file_goes_by(self) -> None:
        for name in ("Dockerfile-prod", "api/Dockerfile-prod", "Containerfile", "api/Containerfile", "docker/prod.dockerfile",
                     "build/app.Dockerfile", "dockerfile", "api/dockerfile", "api/dockerfile.dev", "build.Containerfile",
                     "api/build.containerfile"):
            self.assertEqual(qp.census([name], ROOT), ["docker"], name)
        self.assertEqual(qp.census(["infra/main.tofu"], ROOT), ["opentofu"])
        self.assertEqual(qp.census(["infra/main.tf.json"], ROOT), ["config-files", "opentofu"])


class Tree(unittest.TestCase):
    """What is checked is what Git lists. Nothing listed is dropped without an error."""

    def repo(self, directory: str) -> Path:
        repo = Path(directory)
        subprocess.run(["git", "init", "-q", str(repo)], check=True)
        (repo / "ok.py").write_text("VALUE = 1\n")
        return repo

    def test_a_non_ascii_or_spaced_file_name_is_listed(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            repo = self.repo(directory)
            (repo / "caf\u00e9.py").write_text("VALUE = 2\n")
            (repo / "with space.py").write_text("VALUE = 3\n")
            subprocess.run(["git", "-C", str(repo), "add", "-A"], check=True)
            self.assertEqual(sorted(qp.tree(repo)), sorted(["caf\u00e9.py", "ok.py", "with space.py"]))

    def unchecked(self, repo: Path) -> list[tuple[str, str]]:
        files, findings = qp.listing(repo)
        self.assertIn("ok.py", files)  # the run goes on: one odd path does not stop the rest being checked
        self.assertTrue(all(f["rule"] == "gecq:path-not-checked" and f["path"] not in files for f in findings))
        return [(f["path"], f["message"].split(";")[0]) for f in findings]

    def test_a_nested_repository_is_a_finding_and_the_rest_is_still_listed(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            repo = self.repo(directory)
            subprocess.run(["git", "init", "-q", str(repo / "vendored")], check=True)
            (repo / "vendored" / "x.py").write_text("VALUE = 4\n")
            self.assertEqual(self.unchecked(repo), [("vendored", "a submodule or a nested repository")])

    def test_a_submodule_is_a_finding(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            repo = self.repo(directory)
            inner = repo / "lib"
            subprocess.run(["git", "init", "-q", str(inner)], check=True)
            (inner / "x.py").write_text("VALUE = 4\n")
            identity = ["-c", "user.name=t", "-c", "user.email=t@example.invalid", "-c", "commit.gpgsign=false"]
            subprocess.run(["git", "-C", str(inner), "add", "-A"], check=True)
            subprocess.run(["git", "-C", str(inner), *identity, "commit", "-q", "-m", "x"], check=True)
            subprocess.run(["git", "-C", str(repo), "add", "-A"], check=True, capture_output=True)  # records lib as a gitlink
            mode = subprocess.run(["git", "-C", str(repo), "ls-files", "-s", "lib"], check=True, capture_output=True, text=True).stdout
            self.assertTrue(mode.startswith("160000"), mode)
            self.assertEqual(self.unchecked(repo), [("lib", "a submodule or a nested repository")])

    def test_a_link_to_a_directory_whose_files_are_listed_is_skipped(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            repo = self.repo(directory)
            (repo / "src").mkdir()
            (repo / "src" / "a.py").write_text("VALUE = 6\n")
            os.symlink("src", repo / "alias")
            subprocess.run(["git", "-C", str(repo), "add", "-A"], check=True)
            self.assertEqual(qp.listing(repo), (["ok.py", "src/a.py"], []))

    def test_a_link_that_leads_nowhere_checked_is_a_finding(self) -> None:
        with tempfile.TemporaryDirectory() as directory, tempfile.TemporaryDirectory() as elsewhere:
            repo = self.repo(directory)
            (Path(elsewhere) / "secret.py").write_text("VALUE = 7\n")
            (repo / "empty").mkdir()
            os.symlink(Path(elsewhere) / "secret.py", repo / "outside-file.py")
            os.symlink(elsewhere, repo / "outside-dir")
            os.symlink("no-such-file.py", repo / "dangling.py")
            os.symlink("empty", repo / "to-empty")
            os.symlink("ok.py", repo / "inside.py")
            subprocess.run(["git", "-C", str(repo), "add", "-A"], check=True)
            self.assertEqual(self.unchecked(repo), [
                ("dangling.py", "a symbolic link whose target is missing"),
                ("outside-dir", "a symbolic link to a target outside the repository"),
                ("outside-file.py", "a symbolic link to a target outside the repository"),
                ("to-empty", "a symbolic link to a directory in which Git lists no file")])
            self.assertEqual(qp.tree(repo), ["inside.py", "ok.py"])  # a link to a listed file is read through

    def test_the_run_command_reports_an_unchecked_path_too(self) -> None:
        """`run PROFILE DIR` lists the tree itself, so it carries the same findings as the ratchet. A
        caller that passes its own file list (the ratchet) has already taken them from `listing`."""
        with tempfile.TemporaryDirectory() as directory:
            repo = self.repo(directory)
            os.symlink("no-such-file.py", repo / "dangling.py")
            subprocess.run(["git", "-C", str(repo), "add", "-A"], check=True)
            with mock.patch.object(qp, "tool_version", return_value="x"), mock.patch.object(qp, "run_check", return_value=[]):
                alone = qp.run_profile("python", repo, ROOT, target_python=qp.STDLIB_ONLY)
                given = qp.run_profile("python", repo, ROOT, ["ok.py"], target_python=qp.STDLIB_ONLY)
            self.assertEqual([(f["rule"], f["path"]) for f in alone], [("gecq:path-not-checked", "dangling.py")])
            self.assertEqual(given, [])

    def test_the_run_command_reports_every_kind_of_unchecked_path_and_fails(self) -> None:
        """Through the command line: a submodule and a dangling link whose name the profile does not
        match are both reported, each once, and `run` exits 1."""
        with tempfile.TemporaryDirectory() as directory, tempfile.TemporaryDirectory() as outside:
            repo = self.repo(directory)
            inner = repo / "lib"
            subprocess.run(["git", "init", "-q", str(inner)], check=True)
            (inner / "x.py").write_text("VALUE = 4\n")
            identity = ["-c", "user.name=t", "-c", "user.email=t@example.invalid", "-c", "commit.gpgsign=false"]
            subprocess.run(["git", "-C", str(inner), "add", "-A"], check=True)
            subprocess.run(["git", "-C", str(inner), *identity, "commit", "-q", "-m", "x"], check=True)
            os.symlink("no-such-file", repo / "notes.txt")
            subprocess.run(["git", "-C", str(repo), "add", "-A"], check=True, capture_output=True)
            out = io.StringIO()
            with mock.patch.object(qp, "tool_version", return_value="x"), mock.patch.object(qp, "run_check", return_value=[]), \
                    contextlib.redirect_stdout(out):
                status = qp.main(["run", "python", str(repo), "--target-python", str(make_venv(Path(outside) / "env"))])  # outside the checkout, as in CI
            found = json.loads(out.getvalue())
            self.assertEqual(status, 1)
            self.assertEqual(sorted((f["rule"], f["path"]) for f in found),
                             [("gecq:path-not-checked", "lib"), ("gecq:path-not-checked", "notes.txt")])

    def test_an_unchecked_path_reaches_the_ratchet_as_a_new_finding(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            repo = self.repo(directory)
            os.symlink("no-such-file.py", repo / "dangling.py")
            subprocess.run(["git", "-C", str(repo), "add", "-A"], check=True)
            with mock.patch.object(qp, "run_profile", return_value=[]):
                found = qp.collect(repo, ROOT, target_python=qp.STDLIB_ONLY)
            self.assertEqual([(f["rule"], f["path"]) for f in found], [("gecq:path-not-checked", "dangling.py")])
            self.assertEqual(qp.ratchet(found, {"findings": []})["result"], "FAIL")
            again = qp.fingerprints([{k: v for k, v in found[0].items() if k != "fingerprint"}], repo)
            self.assertEqual(again[0]["fingerprint"], found[0]["fingerprint"])

    def test_a_file_that_cannot_be_read_is_an_error(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            repo = self.repo(directory)
            with mock.patch.object(qp.os, "access", return_value=False), self.assertRaisesRegex(qp.QualityError, "cannot be read"):
                qp.tree(repo)

    def test_a_file_deleted_from_the_working_tree_is_not_an_error(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            repo = self.repo(directory)
            (repo / "gone.py").write_text("VALUE = 5\n")
            subprocess.run(["git", "-C", str(repo), "add", "-A"], check=True)
            (repo / "gone.py").unlink()
            self.assertEqual(qp.tree(repo), ["ok.py"])

    def test_the_scan_refuses_a_file_it_cannot_read(self) -> None:
        check = {"id": "suppressions", "rules": [{"rule": "r", "pattern": "x", "message": "m"}]}
        with tempfile.TemporaryDirectory() as directory, self.assertRaisesRegex(qp.QualityError, "cannot read missing.py"):
            qp._scan(check, Path(directory), ["missing.py"])

    def test_a_directive_split_by_a_character_go_does_not_end_a_line_at_is_still_found(self) -> None:
        """Go ends a line only at "\n" and deletes "\r" in a comment; a linter trims \f, \v, U+0085, U+2028 and
        U+2029 inside a directive. The scan reads lines the same way, so none of them hides a directive."""
        check = next(c for c in qp.load_profile("go", ROOT)["checks"] if c["id"] == "suppressions")
        separators = ["\f", "\v", "\x85", "\u2028", "\u2029"]
        source = "package p\n\n/* F is complex. */\n" + "".join(f"//gocyclo:{sep}ignore\nfunc F{n}() {{}}\n" for n, sep in enumerate(separators))
        source += "var a = 1 // #no\rsec\nvar b = 2 //\fnolint:contextcheck\nvar c = 3 //lint:\rignore U1000 r\n"
        source += "// a loglint:ignore comment is not staticcheck's\n"
        with tempfile.TemporaryDirectory() as directory:
            (Path(directory) / "p.go").write_text(source, encoding="utf-8", newline="")
            found = [(f["rule"], f["line"]) for f in qp._scan(check, Path(directory), ["p.go"])]
        # Reported where each directive starts, in the `splitlines` numbering fingerprints read: each separator
        # is a line break there, so every split directive adds a line.
        self.assertEqual(found, [("gecq:suppression-gocyclo-ignore", 4 + 3 * n) for n in range(len(separators))]
                         + [("gecq:suppression-nosec", 19), ("gecq:suppression-nolint", 21), ("gecq:suppression-lint-ignore", 23)])

    def test_a_directive_after_a_lone_carriage_return_is_still_found(self) -> None:
        """Python, JavaScript and YAML end a line at a lone "\r" (or at \f for Python's indentation), so the
        scan's Go-style reading must not be the only one: each of these was hidden by it in a review."""
        cases = [("python", "t.py", 'import pytest\rpytest.skip("x", allow_module_level=True)\n', "gecq:unconditional-skip"),
                 ("python", "u.py", 'import pytest\n\fpytest.skip("x", allow_module_level=True)\n', "gecq:unconditional-skip"),
                 ("python", "v.py", "import typing\r\r\r@typing.no_type_check\rdef f(x: int) -> int:\n    return x\n", None),
                 ("typescript", "w.test.ts", "const x = 1;\rit.only('a', () => {});\n", None)]
        for profile, name, source, expected in cases:
            checks = [c for c in qp.load_profile(profile, ROOT)["checks"] if c.get("parser") == "scan"]
            with tempfile.TemporaryDirectory() as directory:
                (Path(directory) / name).write_text(source, encoding="utf-8", newline="")
                now = sorted(f["rule"] for c in checks for f in qp._scan(c, Path(directory), [name]))
                joined = (Path(directory) / name)
                joined.write_text(source.replace("\r", "\n").replace("\n\f", "\n"), encoding="utf-8")
                plain = sorted(f["rule"] for c in checks for f in qp._scan(c, Path(directory), [name]))
            self.assertTrue(plain, f"{name}: the control finds nothing; the case tests nothing")
            self.assertEqual(now, plain, name)
            if expected:
                self.assertIn(expected, now)

    def test_a_new_directive_is_never_merged_into_an_old_one_numbered_differently(self) -> None:
        """The fifth review's case: form feeds early in a Go file make the two readings number lines differently.
        A new `//gocyclo:<form feed>ignore` must be a new fingerprint, not merged into the existing directive
        that the other reading puts on the same line number."""
        check = next(c for c in qp.load_profile("go", ROOT)["checks"] if c["id"] == "suppressions")
        # Go numbers the new directive line 7, the line `splitlines` gives the existing one.
        head = "package p\n\n// Page one.\f\f\f\n//gocyclo:ignore\nfunc f() {}\n"
        before = head + "func g() {}\n"
        after = head + "/* G is complex. */\n//gocyclo:\fignore\nfunc g() {}\n"
        prints = []
        for source in (before, after):
            with tempfile.TemporaryDirectory() as directory:
                (Path(directory) / "p.go").write_text(source, encoding="utf-8", newline="")
                prints.append({f["fingerprint"] for f in qp.fingerprints(qp._scan(check, Path(directory), ["p.go"]), Path(directory))})
        self.assertEqual(len(prints[1] - prints[0]), 1, "the new directive must be a new finding")
        self.assertEqual(len(prints[0]), 1, "one directive, one finding")

    @staticmethod
    def _prints(profile: str, name: str, source: str) -> set[str]:
        check = next(c for c in qp.load_profile(profile, ROOT)["checks"] if c["id"] == "suppressions")
        with tempfile.TemporaryDirectory() as directory:
            (Path(directory) / name).write_bytes(source.encode("utf-8"))
            return {f["fingerprint"] for f in qp.fingerprints(qp._scan(check, Path(directory), [name]), Path(directory))}

    def test_a_directive_inside_a_greedy_match_is_a_new_finding(self) -> None:
        """The sixth review's cases: with no newline between them, Go's reading sees two lines as one, and a
        pattern with a greedy prefix (`#.*noqa`) matches from the first directive to the last. Reported at its
        start line alone, the new directive merged into the old one. Reported over every line its match
        touches, it changes the text the finding covers."""
        for profile, name, before, after in (
                ("python", "n.py", "import os  # noqa: F401\n", "import os  # noqa: F401\rimport sys  #\fnoqa: F401\n"),
                ("python", "n.py", "a = 1  # pragma: no cover\n", "a = 1  # pragma: no cover\rb = 2  # pragma:\fno cover\n"),
                ("python", "n.py", "import os  # noqa: F401\n", "import sys  #\fnoqa: F401\rimport os  # noqa: F401\n"),
                ("go", "p.go", "package p\n\n//nolint:errcheck\nfunc f() {}\n",
                 "package p\n\n//nolint:errcheck\r// \v//nolint:all\nfunc f() {}\n")):
            with self.subTest(after=after):
                old, now = self._prints(profile, name, before), self._prints(profile, name, after)
                self.assertTrue(old, "the control finds nothing; the case tests nothing")
                self.assertTrue(now - old, "the new directive must be a new finding")

    def test_no_inserted_directive_merges_into_another(self) -> None:
        """Seeded random files of directives, code and most line ends either reading knows (not U+2029 or
        \\x1c-\\x1e); a directive set off by line ends is inserted anywhere. Every insertion must add a
        fingerprint (e405b1f missed about 1 in 130 of this generator's pairs)."""
        import random
        separators = ["\n", "\r", "\r\n", "\f", "\v", "\x85", "\u2028", " ", "\t"]
        cases = {"python": (["import os", "x = 1", "# noqa: F401", "y = 2  # pragma: no cover", "# type: ignore", "def f():"],
                            ["#\fnoqa: F401", "# noqa: E402", "# pragma:\fno cover", "# type:\fignore", "# noqa"], "p.py"),
                 "go": (["package p", "func f() {}", "//nolint:errcheck", "// x", "//gocyclo:ignore", "var a = 1"],
                        ["//nolint:all", "//gocyclo:\fignore", "// /nolint", "//revive:disable", "#nosec"], "p.go")}
        rng = random.Random(20261217)
        for profile, (pool, directives, name) in cases.items():
            for _ in range(300):
                before = "".join(rng.choice(pool) + rng.choice(separators) for _ in range(rng.randint(1, 6)))
                where = rng.randint(0, len(before))
                inserted = rng.choice(["\n", "\r", "\r\n"]) + rng.choice(directives) + rng.choice(["\n", "\r", "\r\n"])
                after = before[:where] + inserted + before[where:]
                self.assertTrue(self._prints(profile, name, after) - self._prints(profile, name, before), repr(after))

    def test_a_file_no_tool_can_check_is_reported_once_whatever_it_holds(self) -> None:
        check = {"id": "suppressions", "rules": [{"rule": "tofu-file-not-linted", "every_file": ["*.tofu"], "message": "m"},
                                                 {"rule": "r", "pattern": "tflint-ignore", "message": "m"}]}
        with tempfile.TemporaryDirectory() as directory:
            (Path(directory) / "a.tofu").write_text("x\ny\n")
            (Path(directory) / "b.tf").write_text("x\n")
            found = qp._scan(check, Path(directory), ["a.tofu", "b.tf"])
            self.assertEqual([(f["rule"], f["path"], f["line"]) for f in found], [("gecq:tofu-file-not-linted", "a.tofu", 1)])


class Projects(unittest.TestCase):
    """A per-project check (tsc -p .) runs at the root project, or in each package of a monorepo."""

    def tracked(self, directory: str, paths: list[str]) -> Path:
        repo = Path(directory)
        subprocess.run(["git", "init", "-q", str(repo)], check=True)
        for path in paths:
            (repo / path).parent.mkdir(parents=True, exist_ok=True)
            (repo / path).write_text("{}\n")
        subprocess.run(["git", "-C", str(repo), "add", "-A"], check=True)
        return repo

    def test_a_root_project_is_the_only_one_run(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            repo = self.tracked(directory, ["tsconfig.json", "packages/a/tsconfig.json", "packages/a/x.ts"])
            self.assertEqual(qp._project_dirs(repo, "tsconfig.json", ["packages/a/x.ts"]), [""])

    def test_a_monorepo_runs_each_package_that_holds_a_selected_file(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            repo = self.tracked(directory, ["packages/a/tsconfig.json", "packages/a/x.ts", "packages/b/tsconfig.json",
                                            "packages/b/y.ts", "packages/c/tsconfig.json", "packages/c/z.css",
                                            "vendor/node_modules/d/tsconfig.json"])
            self.assertEqual(qp._project_dirs(repo, "tsconfig.json", ["packages/a/x.ts", "packages/b/y.ts"]),
                             ["packages/a", "packages/b"])

    def test_no_project_runs_at_the_root_and_the_tool_reports_it(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            repo = self.tracked(directory, ["src/x.ts"])
            self.assertEqual(qp._project_dirs(repo, "tsconfig.json", ["src/x.ts"]), [""])


class TypeSuppressions(unittest.TestCase):
    """tsc honours `@ts-nocheck` in any case; the scan reports every case of every directive."""

    def test_every_case_of_a_type_suppression_is_a_finding(self) -> None:
        profile = qp.load_profile("typescript", ROOT)
        check = next(c for c in profile["checks"] if c["id"] == "suppressions")
        with tempfile.TemporaryDirectory() as directory:
            lines = ["// @TS-NOCHECK", "//@Ts-Nocheck", "// @ts-nocheck", "// @TS-IGNORE", "/* @Ts-Expect-Error */"]
            (Path(directory) / "a.tsx").write_text("\n".join(lines) + "\n")
            found = qp._scan(check, Path(directory), ["a.tsx"])
        self.assertEqual([(f["rule"], f["line"]) for f in found if f["rule"].startswith("gecq:suppression-ts-")],
                         [*(("gecq:suppression-ts-ignore", n) for n in range(1, 5)), ("gecq:suppression-ts-expect-error", 5)])


class Nesting(unittest.TestCase):
    """gecq:nesting-depth: every block nested deeper than 5 is a finding, counted as ruff's PLR1702 counts."""

    CHECK = {"id": "nesting", "parser": "python-nesting", "max_depth": 5}

    def depth_findings(self, source: str) -> list[dict[str, object]]:
        with tempfile.TemporaryDirectory() as directory:
            (Path(directory) / "m.py").write_text(source)
            return qp._python_nesting(self.CHECK, Path(directory), ["m.py"])

    @staticmethod
    def nested(levels: int) -> str:
        lines = ["def f(x):"]
        for level in range(levels):
            lines.append("    " * (level + 1) + "if x:")
        lines.append("    " * (levels + 1) + "pass")
        return "\n".join(lines) + "\n"

    def test_five_levels_pass_and_six_fail(self) -> None:
        self.assertEqual(self.depth_findings(self.nested(5)), [])
        found = self.depth_findings(self.nested(6))
        self.assertEqual([(f["rule"], f["line"]) for f in found], [("gecq:nesting-depth", 7)])
        self.assertIn("nested 6 deep", str(found[0]["message"]))

    def test_an_elif_chain_adds_no_level_but_else_if_does(self) -> None:
        body = self.nested(4).replace("pass", "pass\n" + "    " * 4 + "elif x:\n" + "    " * 5 + "if x:\n" + "    " * 6 + "pass")
        self.assertEqual(self.depth_findings(body), [], "elif stays at its if's level; the if under it is level 5")
        body = self.nested(4).replace("pass", "pass\n" + "    " * 4 + "else:\n" + "    " * 5 + "if x:\n" + "    " * 6 + "if x:\n" + "    " * 7 + "pass")
        self.assertEqual(len(self.depth_findings(body)), 1, "else: if is a real level")

    def test_try_except_with_and_match_each_add_a_level(self) -> None:
        source = (
            "def f(x):\n"
            "    for a in x:\n"
            "        while a:\n"
            "            with a:\n"
            "                try:\n"
            "                    pass\n"
            "                except ValueError:\n"
            "                    match a:\n"
            "                        case 1:\n"
            "                            if a:\n"
            "                                pass\n"
        )
        self.assertEqual([f["line"] for f in self.depth_findings(source)], [10])

    def test_a_nested_function_continues_the_count_of_the_blocks_around_it(self) -> None:
        # Three blocks around `def f`, three inside it: the third inner `if` is level 6, as ruff counts it.
        inner = "\n".join("    " * 4 + line for line in self.nested(3).splitlines())
        source = "def outer(x):\n    if x:\n        if x:\n            if x:\n" + inner + "\n"
        found = self.depth_findings(source)
        self.assertEqual([f["line"] for f in found], [8])
        self.assertIn("a block in f is nested 6 deep", str(found[0]["message"]))

    def test_a_class_body_adds_no_level(self) -> None:
        method = "\n".join("    " + line for line in self.nested(5).splitlines())
        self.assertEqual(self.depth_findings("class C:\n" + method + "\n"), [])

    def test_every_block_over_the_ceiling_is_its_own_finding(self) -> None:
        self.assertEqual([f["line"] for f in self.depth_findings(self.nested(7))], [7, 8])
        two = self.nested(6) + "\n".join(line for line in self.nested(6).splitlines()[1:]) + "\n"
        self.assertEqual([f["line"] for f in self.depth_findings(two)], [7, 14])

    def test_a_new_deep_block_in_a_function_with_a_baselined_one_fails_the_ratchet(self) -> None:
        old = self.nested(6)
        new = old.replace("def f(x):\n", "def f(x):\n" + "".join(
            "    " * (level + 1) + ("for item in x:" if level == 0 else "while item.ready:" if level == 1 else "if item:") + "\n"
            for level in range(6)) + "    " * 7 + "item.flush()\n")
        with tempfile.TemporaryDirectory() as directory:
            (Path(directory) / "m.py").write_text(old)
            inventory = {"findings": qp.fingerprints(qp._python_nesting(self.CHECK, Path(directory), ["m.py"]), Path(directory))}
            self.assertEqual(qp.ratchet(inventory["findings"], inventory)["result"], "PASS")
            (Path(directory) / "m.py").write_text(new)
            current = qp.fingerprints(qp._python_nesting(self.CHECK, Path(directory), ["m.py"]), Path(directory))
            verdict = qp.ratchet(current, inventory)
        self.assertEqual(verdict["result"], "FAIL")
        self.assertEqual([f["line"] for f in verdict["new"]], [7])

    def test_a_form_feed_cannot_make_else_if_look_like_elif(self) -> None:
        # Four form feeds put the outer `if` at byte column 20, the column of the `if` under `else:`.
        source = ("def f(x):\n    if x:\n        if x:\n            if x:\n\f\f\f\f                if x:\n"
                  "                    pass\n                else:\n                    if x:\n"
                  "                        if x:\n                            pass\n")
        self.assertEqual([f["line"] for f in self.depth_findings(source)], [9])

    def test_a_file_python_cannot_parse_is_left_to_the_linter(self) -> None:
        self.assertEqual(self.depth_findings("def f(:\n"), [])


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
        # A Next.js route group or dynamic segment puts parentheses and brackets in the path (CTO 2026-12-25 pilot:
        # every tsc error in such a file was unreadable, so the whole profile could not check).
        found = qp.PARSERS["regex-lines"](done("src/app/(site)/events/[slug]/page.tsx(64,7): error TS2379: Argument of type 'x'.\n"
                                                "src/app/(a)(b)/c.ts(1,2): error TS18048: 'h' is possibly 'undefined'.\n"), tsc)
        self.assertEqual([(f["path"], f["line"], f["rule"]) for f in found],
                         [("src/app/(site)/events/[slug]/page.tsx", 64, "TS2379"), ("src/app/(a)(b)/c.ts", 1, "TS18048")])

    def test_suppression_directives_are_findings(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            (Path(directory) / "a.py").write_text("import json  # noqa: F401\nx = 1  # type: ignore\n")
            check = next(c for c in qp.load_profile("python", ROOT)["checks"] if c["id"] == "suppressions")
            found = qp._scan(check, Path(directory), ["a.py"])
            self.assertEqual([(f["rule"], f["line"]) for f in found],
                             [("gecq:suppression-noqa", 1), ("gecq:suppression-type-ignore", 2)])


class CoverageExclusions(unittest.TestCase):
    """gecq:suppression-no-cover: every spelling coverage.py honours is a finding, except on an optional import's
    `except ImportError:` (or ModuleNotFoundError) line (CTO 2026-12-16, C7)."""

    def found(self, lines: list[str]) -> list[int]:
        check = next(c for c in qp.load_profile("python", ROOT)["checks"] if c["id"] == "suppressions")
        with tempfile.TemporaryDirectory() as directory:
            (Path(directory) / "a.py").write_text("\n".join(lines) + "\n")
            found = qp._scan(check, Path(directory), ["a.py"])
        return [f["line"] for f in found if f["rule"] == "gecq:suppression-no-cover"]

    def test_every_spelling_elsewhere_is_a_finding(self) -> None:
        lines = ["if x:  # pragma: no cover", "if x:  # PRAGMA: NO COVER", "if x:  # pragma nocover",
                 "if x:  # pragma: no  cover", "if x:  #pragma:nocover", "    return x  # Pragma: No Cover",
                 "except (ImportError, ValueError):  # pragma: no cover", "except Exception:  # pragma: no cover",
                 "except (  # pragma: no cover", 'if __name__ == "__main__":  # pragma: no cover',
                 "except ImportError: x = 1  # pragma: no cover"]
        self.assertEqual(self.found(lines), list(range(1, len(lines) + 1)))

    def test_an_optional_import_handler_is_not(self) -> None:
        lines = ["except ImportError:  # pragma: no cover", "    except ModuleNotFoundError as error:  # PRAGMA: NO COVER",
                 "except (ImportError):  #pragma:nocover", "x = 'no cover'  # coverage is fine"]
        self.assertEqual(self.found(lines), [])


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

    def test_a_pre_release_or_build_of_the_pinned_version_is_another_version(self) -> None:
        for close in ("ShellCheck 0.11.0-rc1", "tool 0.11.0+local", "v0.11.0-beta.2"):
            with self.assertRaisesRegex(qp.QualityError, "must be 0.11.0"):
                qp.tool_version(self.fake_version(close), "tool")

    def profile_root(self, directory: str, **second: object) -> Path:
        """A real profile directory with two tools; the only check starts the first."""
        root = Path(directory) / "profiles"
        (root / "t").mkdir(parents=True)
        version = sys.version.split()[0]
        (root / "t" / "profile.json").write_text(json.dumps({
            "name": "t", "version": "0.1.0", "applies": ["*.x"],
            "tools": {"tool": {"version": version, "argv": ["python3"], "version_argv": ["python3", "--version"]},
                      "helper": {"version": version, "argv": ["python3"], "version_argv": ["python3", "--version"], **second}},
            "checks": [{"id": "c", "tool": "tool", "parser": "ruff-json", "argv": ["-c", "print('[]')"]}]}))
        return root

    def test_every_tool_a_profile_names_is_verified_not_only_the_one_a_check_starts(self) -> None:
        """actionlint runs ShellCheck itself: without ShellCheck its findings vanish and nothing errors."""
        with tempfile.TemporaryDirectory() as directory:
            target = Path(directory) / "target"
            target.mkdir()
            (target / "a.x").write_text("x")
            self.assertEqual(qp.run_profile("t", target, self.profile_root(directory)), [])  # positive control
        for broken, message in (({"version_argv": ["definitely-not-installed-xyz"]}, "not installed"), ({"version": "0.0.1"}, "must be 0.0.1")):
            with tempfile.TemporaryDirectory() as directory:
                target = Path(directory) / "target"
                target.mkdir()
                (target / "a.x").write_text("x")
                with self.assertRaisesRegex(qp.QualityError, message):
                    qp.run_profile("t", target, self.profile_root(directory, **broken))

    def test_a_check_verifies_its_own_tool_before_it_runs(self) -> None:
        profile = self.profile()  # pinned at 9.9.9, which python3 is not
        with tempfile.TemporaryDirectory() as directory, self.assertRaisesRegex(qp.QualityError, "must be 9.9.9"):
            qp.run_check(profile, profile["checks"][0], Path(directory), ["a.x"])

    def test_a_finding_outside_the_directory_being_checked_is_an_error(self) -> None:
        profile = self.profile(version=sys.version.split()[0])
        report = json.dumps([{"code": "S608", "filename": "../elsewhere/q.py", "message": "m",
                              "location": {"row": 1}, "end_location": {"row": 1}}])
        profile["checks"][0]["argv"] = ["-c", f"print({report!r})"]
        with tempfile.TemporaryDirectory() as directory, self.assertRaisesRegex(qp.QualityError, "outside the directory"):
            qp.run_check(profile, profile["checks"][0], Path(directory), ["a.x"])

    def test_a_stylesheet_the_linter_could_not_parse_is_an_error(self) -> None:
        report = json.dumps([{"source": "a.css", "parseErrors": [{"text": "Unclosed block"}], "warnings": []}])
        with self.assertRaisesRegex(ValueError, "Unclosed block"):
            qp.PARSERS["stylelint-json"](done(report), {})

    def test_go_files_outside_the_linted_packages_are_findings(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            base = Path(directory).resolve()
            packages = (json.dumps({"Dir": str(base), "GoFiles": ["main.go"], "TestGoFiles": ["main_test.go"]}) + "\n"
                        + json.dumps({"Dir": str(base / "pkg" / "a"), "GoFiles": ["a.go"]}) + "\n")
            check = {"rule": "file-not-linted", "message": "m", "_directory": base,
                     "_files": ["main.go", "main_test.go", "pkg/a/a.go", "hidden.go", "svc/svc.go", "testdata/x.go"]}
            found = qp.PARSERS["go-list"](done(packages), check)
            self.assertEqual([f["path"] for f in found], ["hidden.go", "svc/svc.go", "testdata/x.go"])
            self.assertEqual(len(qp.PARSERS["go-list"](done(""), check)), 6)  # no package at all: nothing is linted
            with self.assertRaises(ValueError):
                qp.PARSERS["go-list"](done("go: cannot find main module"), check)
            # Valid JSON that is not a package: it must be refused as such, not read as "no files".
            for shape in ('{"GoFiles": ["main.go"]}', '{"Dir": null, "GoFiles": ["main.go"]}', '["main.go"]', '"main.go"', "7"):
                with self.assertRaisesRegex(ValueError, "not a package"):
                    qp.PARSERS["go-list"](done(shape), check)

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
                qp.collect(Path(directory), ROOT, target_python=qp.STDLIB_ONLY)


def make_venv(where: Path) -> Path:
    """A virtual environment with no pip, offline. Returns its interpreter."""
    subprocess.run([sys.executable, "-m", "venv", "--without-pip", str(where)], check=True)
    return where / "bin" / "python"


class TargetPython(unittest.TestCase):
    def test_the_python_profile_refuses_to_type_check_without_the_repository_environment(self) -> None:
        profile = {"name": "python", "dir": "/p", "target_python": None}
        with self.assertRaisesRegex(qp.QualityError, "pass --target-python"):
            qp._expand(["--python-executable", "{target_python}"], profile)
        self.assertEqual(qp._expand(["--python-executable", "{target_python}"], {**profile, "target_python": "/e/bin/python"}),
                         ["--python-executable", "/e/bin/python"])

    def test_a_target_python_must_be_a_virtual_environment_interpreter(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            base = Path(directory)
            with self.assertRaisesRegex(qp.QualityError, "not an executable file"):
                qp.target_environment(base / "nothing")
            plain = base / "plain"
            plain.write_text("x")
            with self.assertRaisesRegex(qp.QualityError, "not an executable file"):
                qp.target_environment(plain)
            with self.assertRaisesRegex(qp.QualityError, "not the interpreter of a virtual environment"):
                qp.target_environment(sys.executable)
            interpreter = make_venv(base / "env")
            site = next((base / "env").glob("lib/python3*/site-packages"))
            self.assertEqual(qp.target_environment(interpreter), [str(site)])

    def test_nothing_in_the_environment_runs_and_only_directory_lines_of_a_pth_are_followed(self) -> None:
        """A `.pth` import line runs at every start of the environment's interpreter; qp never starts it."""
        with tempfile.TemporaryDirectory() as directory:
            base = Path(directory)
            interpreter = make_venv(base / "env")
            site = next((base / "env").glob("lib/python3*/site-packages"))
            ran = base / "ran"
            (base / "src").mkdir()
            (site / "hook.pth").write_text(f"import pathlib; pathlib.Path({str(ran)!r}).write_text('x')\n../../../../src\n# note\n")
            dirs = qp.target_environment(interpreter)
            self.assertEqual(dirs, [str(site), str((base / "src").resolve())])
            self.assertFalse(ran.exists())

    def test_a_pth_file_python_would_skip_is_not_followed(self) -> None:
        """As Python's `site`: a `.pth` whose name starts with a dot is skipped, a UTF-8 BOM is accepted, and a
        `.pth` that is not UTF-8 is not followed (its imports then fail as coverage gaps)."""
        with tempfile.TemporaryDirectory() as directory:
            base = Path(directory)
            interpreter = make_venv(base / "env")
            site = next((base / "env").glob("lib/python3*/site-packages"))
            for name in ("hidden", "bom", "latin"):
                (base / name).mkdir()
            (site / ".hidden.pth").write_text(f"{base / 'hidden'}\n")
            (site / "bom.pth").write_bytes(b"\xef\xbb\xbf" + str(base / "bom").encode() + b"\n")
            (site / "latin.pth").write_bytes(b"# caf\xe9\n" + str(base / "latin").encode() + b"\n")
            self.assertEqual(qp.target_environment(interpreter), [str(site), os.path.abspath(base / "bom")])

    def test_the_shim_only_answers_mypys_question_and_runs_nothing_else(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            dirs = ["/env/lib/python3.12/site-packages", "/src/it's \"q\"", "/caf\u00e9", "/x'];import os;#"]
            shim = qp._search_shim(Path(directory), dirs)
            asked = subprocess.run([shim, "/m/pyinfo.py", "getsearchdirs"], capture_output=True, check=True)
            self.assertEqual(ast.literal_eval(asked.stdout.decode()), (dirs, dirs[:1]))
            other = subprocess.run([shim, "-c", "print(1)"], capture_output=True, check=False)
            self.assertNotEqual(other.returncode, 0)
            self.assertEqual(other.stdout, b"")

    def test_the_shim_gives_mypy_the_answer_the_environments_own_interpreter_would(self) -> None:
        """On a harmless environment (a package and an editable `.pth` source directory), mypy's pyinfo run by
        the environment's interpreter, as mypy runs it, and the shim agree: same order, so a module in both
        places resolves to the copy Python would import."""
        import mypy.pyinfo  # noqa: PLC0415 - the toolchain's mypy, which the python profile pins
        with tempfile.TemporaryDirectory() as directory:
            base = Path(directory)
            interpreter = make_venv(base / "env")
            site = next((base / "env").glob("lib/python3*/site-packages"))
            (base / "src").mkdir()
            (site / "editable.pth").write_text(f"{base / 'src'}\n")
            argv = [mypy.pyinfo.__file__, "getsearchdirs"]
            real = subprocess.run([str(interpreter), *argv], capture_output=True, check=True,
                                  env={**os.environ, "PYTHONSAFEPATH": "1"})
            shim = qp._search_shim(base, qp.target_environment(interpreter))
            given = subprocess.run([shim, *argv], capture_output=True, check=True)
        self.assertEqual(ast.literal_eval(given.stdout.decode()), ast.literal_eval(real.stdout.decode()))

    def test_no_python_variable_of_the_gate_reaches_a_tool(self) -> None:
        with mock.patch.dict(os.environ, {"PYTHONUSERBASE": "/env", "PYTHONPATH": "/x", "PYTHONSTARTUP": "/s.py",
                                          "KEEP": "1"}):
            env = qp.tool_environment()
        self.assertEqual({k: v for k, v in env.items() if k.startswith("PYTHON")},
                         {"PYTHONNOUSERSITE": "1", "PYTHONDONTWRITEBYTECODE": "1"})
        self.assertEqual(env["KEEP"], "1")
        self.assertNotIn("PYTHONPATH", qp.tool_environment({"PYTHONPATH": "/x", "GECQ_NEXT": "1"}))
        with mock.patch.object(qp.subprocess, "run") as run:
            qp._run(["tool"], env={"PYTHONUSERBASE": "/env"})
        self.assertNotIn("PYTHONUSERBASE", run.call_args.kwargs["env"])

    def test_the_command_line_refuses_a_bad_environment_before_anything_runs(self) -> None:
        with tempfile.TemporaryDirectory() as directory, contextlib.redirect_stderr(io.StringIO()) as err:
            self.assertEqual(qp.main(["run", "shell", directory, "--target-python", sys.executable]), 2)
        self.assertIn("not the interpreter of a virtual environment", err.getvalue())


class BuildTags(unittest.TestCase):
    """Go code behind a build constraint is linted under each build-tag set the repository names, besides
    the default build. Each set is one run; lint findings from any run count, and a file is unlinted only
    when no run loads it."""

    def test_a_tag_set_is_only_tags_so_it_cannot_become_another_flag(self) -> None:
        for bad in ("", "-toolexec=/bin/sh", "a b", "a,,b", ",a", "a,", "a=b", "integration;x", "é"):
            with self.subTest(bad=bad), self.assertRaisesRegex(qp.QualityError, "expected tags joined by commas"):
                qp.build_tag_sets([bad])
        self.assertEqual(qp.build_tag_sets(["integration", "b,a", "a,b", "go1.27,x_y"]), ("integration", "a,b", "go1.27,x_y"))
        self.assertEqual(qp.build_tag_sets(None), ())

    def test_without_tags_the_go_commands_are_unchanged(self) -> None:
        profile = qp.load_profile("go")
        for check in profile["checks"]:
            if any("{build_tags}" in arg for arg in check.get("argv", [])):
                argv = qp._expand(check["argv"], profile)
                self.assertFalse(any(arg.startswith(("-tags", "--build-tags")) for arg in argv), argv)
        lint = next(c for c in profile["checks"] if c["id"] == "lint")
        self.assertIn("--build-tags=integration", qp._expand(lint["argv"], {**profile, "_tag_set": "integration"}))
        listing = next(c for c in profile["checks"] if c["id"] == "coverage")
        self.assertEqual(qp._expand(listing["argv"], {**profile, "_tag_set": "a,b"})[1], "-tags=a,b")

    def test_a_set_naming_an_operating_system_builds_for_it(self) -> None:
        """`-tags` cannot turn `unix` off, so a system's name sets GOOS instead, and never reaches -tags."""
        self.assertEqual(qp.split_tag_set("e2e,windows"), ("e2e", "windows"))
        self.assertEqual(qp.split_tag_set("windows"), (None, "windows"))
        self.assertEqual(qp.split_tag_set("integration"), ("integration", None))
        self.assertEqual(qp.split_tag_set(None), (None, None))
        self.assertEqual(qp.split_tag_set("plan9"), ("plan9", None))  # not built on amd64 and arm64 alike: a tag
        with self.assertRaisesRegex(qp.QualityError, "names 2 operating systems"):
            qp.build_tag_sets(["darwin,windows"])
        profile = qp.load_profile("go")
        lint = next(c for c in profile["checks"] if c["id"] == "lint")
        self.assertFalse(any("windows" in arg for arg in qp._expand(lint["argv"], {**profile, "_tag_set": None, "_goos": "windows"})))

    def test_no_go_files_to_analyze_is_believed_only_when_the_listing_loads_nothing(self) -> None:
        """golangci-lint's exit 5 is an empty result only when the same build's `go list` loads none of the files."""
        profile = {**qp.load_profile("go"), "build_tags": (), "_tag_set": None, "_goos": None}
        lint = next(c for c in profile["checks"] if c["id"] == "lint")
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory).resolve()
            listing = json.dumps({"Dir": str(root), "GoFiles": ["a.go"]})

            def fake(loaded: bool):
                def run(argv, **_options):
                    if "golangci-lint" in argv[0]:
                        return subprocess.CompletedProcess(argv, 5, "", "no go files to analyze")
                    return subprocess.CompletedProcess(argv, 0, listing if loaded else "", "")
                return run

            with mock.patch.object(qp, "_run", fake(loaded=False)):
                self.assertEqual(qp._run_tool(profile, lint, root, ["a.go"], {}), [])
            with mock.patch.object(qp, "_run", fake(loaded=True)), self.assertRaisesRegex(qp.QualityError, "exited 5"):
                qp._run_tool(profile, lint, root, ["a.go"], {})

    def test_a_profile_that_builds_without_tags_refuses_them(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            Path(directory, "x.sh").write_text("#!/bin/sh\necho hi\n")
            with self.assertRaisesRegex(qp.QualityError, "takes none"):
                qp.run_profile("shell", Path(directory), build_tags=["integration"])
            subprocess.run(["git", "init", "-q", directory], check=True)
            subprocess.run(["git", "-C", directory, "add", "-A"], check=True)
            with self.assertRaisesRegex(qp.QualityError, "no profile the tree needs builds with tags"):
                qp.collect(Path(directory), build_tags=["integration"])

    def test_the_command_line_refuses_a_bad_tag_set_before_anything_runs(self) -> None:
        with tempfile.TemporaryDirectory() as directory, contextlib.redirect_stderr(io.StringIO()) as err, \
                mock.patch.object(qp, "run_profile") as run:
            self.assertEqual(qp.main(["run", "go", directory, "--build-tags=-toolexec=/bin/sh"]), 2)
        run.assert_not_called()
        self.assertIn("expected tags joined by commas", err.getvalue())

    def _runs(self, check_id: str, by_set: Mapping[Any, list[dict[str, Any]]],
              unloaded: Mapping[Any, list[str]] | None = None) -> tuple[list[dict[str, Any]], list[Any]]:
        """Run one go check across the default build and two tag sets, each tool run answered from `by_set`
        (the check's findings) or `unloaded` (the files `go list` leaves out of that build)."""
        profile = {**qp.load_profile("go"), "build_tags": ("integration", "e2e")}
        check = next(c for c in profile["checks"] if c["id"] == check_id)
        seen: list[Any] = []

        def fake(profile, check, _directory, _selected, _env):
            tag_set = profile.get("_tag_set")
            if check["id"] != check_id:
                return [qp._finding("file-not-linted", path, 1, None, "x") for path in (unloaded or {}).get(tag_set, [])]
            seen.append(tag_set)
            return copy.deepcopy(by_set[tag_set])

        with mock.patch.object(qp, "tool_version"), mock.patch.object(qp, "_run_tool", side_effect=fake), \
                tempfile.TemporaryDirectory() as directory:
            return qp.run_check(profile, check, Path(directory), ["a.go", "b.go", "c.go"]), seen

    def test_lint_keeps_a_finding_any_run_reports_once(self) -> None:
        a = qp._finding("errcheck", "a.go", 3, None, "unchecked")
        b = qp._finding("errcheck", "b.go", 4, None, "unchecked")
        c = qp._finding("errcheck", "c.go", 5, None, "unchecked")
        found, seen = self._runs("lint", {None: [a], "integration": [a, b], "e2e": [c]})
        self.assertEqual(seen, [None, "integration", "e2e"])
        self.assertEqual([(f["path"], f["rule"]) for f in found],
                         [("a.go", "golangci-lint:errcheck"), ("b.go", "golangci-lint:errcheck"), ("c.go", "golangci-lint:errcheck")])

    def test_identical_findings_on_one_line_stay_as_many_as_one_run_reports(self) -> None:
        """`os.Remove("a"); os.Remove("b")`: errcheck reports the line twice with the same text. Turning tags on
        must keep both, or the second fingerprint would read as resolved."""
        twice = [qp._finding("errcheck", "a.go", 3, None, "unchecked"), qp._finding("errcheck", "a.go", 3, None, "unchecked")]
        found, _ = self._runs("lint", {None: copy.deepcopy(twice), "integration": copy.deepcopy(twice), "e2e": twice[:1]})
        self.assertEqual(len(found), 2)

    def test_code_used_only_by_a_named_build_is_not_unused(self) -> None:
        """`unused` judges the whole build: a helper in a.go that only the integration build calls is unused
        in the default build. It is reported only when every run that loads a.go reports it."""
        helper = qp._finding("unused", "a.go", 6, None, "func helper is unused")
        dead = qp._finding("unused", "a.go", 9, None, "func dead is unused")
        tagged = qp._finding("unused", "b.go", 4, None, "func onlyTagged is unused")
        unloaded = {None: ["b.go", "c.go"], "integration": ["c.go"], "e2e": ["b.go"]}
        found, _ = self._runs("lint", {None: [helper, dead], "integration": [dead, tagged], "e2e": [helper, dead]}, unloaded)
        self.assertEqual([(f["path"], f["line"]) for f in found], [("a.go", 9), ("b.go", 4)])

    def test_a_whole_build_rule_needs_a_go_list_check_to_say_what_each_run_loads(self) -> None:
        profile = {**qp.load_profile("go"), "build_tags": ("integration",)}
        lint = next(c for c in profile["checks"] if c["id"] == "lint")
        check = {**lint, "whole_build": {"rules": ["unused"], "loaded_by": "format"}}
        with mock.patch.object(qp, "tool_version"), mock.patch.object(qp, "_run_tool", return_value=[]), \
                tempfile.TemporaryDirectory() as directory, self.assertRaisesRegex(qp.QualityError, "loaded_by"):
            qp.run_check(profile, check, Path(directory), ["a.go"])

    def test_a_file_is_unlinted_only_when_no_run_loads_it(self) -> None:
        gap = {path: qp._finding("file-not-linted", path, 1, None, "not linted") for path in ("b.go", "c.go")}
        found, _ = self._runs("coverage", {None: [gap["b.go"], gap["c.go"]], "integration": [gap["c.go"]], "e2e": [gap["b.go"], gap["c.go"]]})
        self.assertEqual([f["path"] for f in found], ["c.go"])

    def test_a_check_that_builds_with_tags_must_say_how_its_runs_combine(self) -> None:
        profile = {**qp.load_profile("go"), "build_tags": ("integration",)}
        check = {k: v for k, v in next(c for c in profile["checks"] if c["id"] == "lint").items() if k != "across_tag_sets"}
        with mock.patch.object(qp, "tool_version"), tempfile.TemporaryDirectory() as directory, \
                self.assertRaisesRegex(qp.QualityError, "across_tag_sets"):
            qp.run_check(profile, check, Path(directory), ["a.go"])


class Census(unittest.TestCase):
    """The profiles a tree needs, and the code no profile checks: both fail visibly instead of passing."""

    @staticmethod
    def _repo(directory: str, files: Mapping[str, str]) -> Path:
        repo = Path(directory)
        for name, text in files.items():
            (repo / name).parent.mkdir(parents=True, exist_ok=True)
            (repo / name).write_text(text)
        subprocess.run(["git", "init", "-q", str(repo)], check=True)
        subprocess.run(["git", "-C", str(repo), "add", "-A"], check=True)
        return repo

    def test_code_no_profile_checks_is_listed_with_its_kind(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            repo = self._repo(directory, {
                "app.rb": "puts 1\n",
                "bin/deploy": "#!/usr/bin/env bash\necho hi\n", "bin/tool": "#!/usr/bin/env -S python3 -u\nprint(1)\n",
                "bin/raw": "#!/bin/sh\necho\n", "notes.txt": "#!/bin/sh in prose\n", "infra/main.tftest.hcl": "run \"x\" {}\n",
                # Claimed by a profile, or not code: never listed.
                "migrations/001.sql": "select 1;\n", "tests/check.sql": "select 1;\n", "x.sh": "#!/bin/sh\necho\n", "README.md": "# x\n", "logo.png": "\x89PNG\n",
                "infra/.terraform.lock.hcl": "provider \"x\" {}\n", "data.toml": "a = 1\n", "main.py": "X = 1\n"})
            found = {item["path"]: item["kind"] for item in qp.unchecked_code(repo)}
        self.assertEqual(found, {"app.rb": "ruby", "bin/deploy": "script (bash)",
                                 "bin/tool": "script (python3)", "bin/raw": "script (sh)", "notes.txt": "script (sh)",
                                 "infra/main.tftest.hcl": "hcl"})

    def test_code_hidden_by_case_a_byte_order_mark_a_dotfile_or_a_hook_is_listed(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            repo = self._repo(directory, {
                "deploy.SH": "echo\n", "x.Py": "X = 1\n", "bom": "\ufeff#!/bin/sh\necho\n", "blank": "\n\n  #!/bin/bash\necho\n",
                ".envrc": "export A=1\n", ".husky/pre-commit": "npm test\n", "docs/page.mdx": "# x\n", "q.jq": ".a\n",
                "copier.yml.jinja": "a: 1\n", "cloud-init.yaml.tftpl": "#cloud-config\n"})
            found = {item["path"]: item["kind"] for item in qp.unchecked_code(repo)}
        self.assertEqual(found, {"deploy.SH": "shell (suffix in another case)", "x.Py": "python (suffix in another case)",
                                 "bom": "script (sh)", "blank": "script (bash)", ".envrc": "shell",
                                 ".husky/pre-commit": "shell", "docs/page.mdx": "mdx", "q.jq": "jq"})

    def test_markup_is_listed_only_for_the_code_in_it(self) -> None:
        listed = {
            "inline.html": "<script>\n  document.documentElement.classList.add('js');\n</script>\n",
            "handler.HTML": '<button onclick="go()">Go</button>\n',
            "loader.html": '<script src="https://cdn.example/sdk.js" async></script>\n<script>\n  init();\n</script>\n',
            "data-src.html": '<script data-src="x">run()</script>\n',
            "module.html": '<script type="module">import "./a.js";</script>\n',
            "babel.html": '<script type="text/babel"><App/></script>\n',
            "wrapped.html": "<script><!--\nrun();\n//--></script>\n",
            "link.html": '<a href="javascript:void(run())">x</a>\n',
            "alpine.html": '<div x-on:click="open = true"></div>\n',
            "short.html": '<button @click="open = true">x</button>\n',
            "htmx.html": '<div hx-on:click="run()"></div>\n',
            "late.html": "<p>" + "x" * 70000 + "</p><script>run()</script>\n",
            "icon.svg": '<svg xmlns="http://www.w3.org/2000/svg" onload="run()"></svg>\n',
            "slash.svg": "<svg/onload=run()></svg>\n", "vue.html": '<a v-on:click="go">x</a>\n',
            "htmx-dash.html": '<div hx-on-click="run()"></div>\n', "legacy.html": '<script type="text/jscript">run()</script>\n'}
        quiet = {
            "vite.html": '<div id="root"></div><script type="module" src="/src/main.tsx"></script>\n',
            "email.html": "<p>Your code is {{ .Token }}</p>\n",
            "seo.html": '<script type="application/ld+json">{"@type": "Organization"}</script>\n',
            "shader.html": '<script type="x-shader/x-vertex">void main() {}</script>\n',
            "empty.html": "<script></script>\n",
            "logo.svg": '<svg xmlns="http://www.w3.org/2000/svg"><path d="M0 0"/></svg>\n',
            "closed.svg": '<svg><script href="a.js"/><text>prose that is not code</text></svg>\n'}
        with tempfile.TemporaryDirectory() as directory:
            found = {item["path"]: item["kind"] for item in qp.unchecked_code(self._repo(directory, {**listed, **quiet}))}
        self.assertEqual(found, {name: Path(name).suffix.lower()[1:] + " (inline code)" for name in listed})

    def test_build_configuration_and_alembic_templates_are_not_listed(self) -> None:
        """CTO, 2026-12-17: a Makefile is build configuration. Alembic's `script.py.mako` beside its `env.py`
        writes the migrations, which are Python and checked by the python profile; anywhere else a `.mako`
        file is still code no profile checks."""
        with tempfile.TemporaryDirectory() as directory:
            repo = self._repo(directory, {"Makefile": "all:\n\ttrue\n", "GNUmakefile": "all:\n", "makefile": "x:\n",
                                          "build/rules.mk": "x:\n", "migrations/env.py": "X = 1\n",
                                          "migrations/script.py.mako": "${upgrades}\n",
                                          "migrations/versions/0001_init.py": "X = 1\n",
                                          "templates/script.py.mako": "${x}\n", "page.mako": "${x}\n"})
            found = {item["path"]: item["kind"] for item in qp.unchecked_code(repo)}
            self.assertEqual(found, {"templates/script.py.mako": "mako", "page.mako": "mako"})
            self.assertEqual(qp.census(sorted(qp.listing(repo)[0]), ROOT), ["python"])

    def test_a_script_named_like_build_configuration_is_still_listed(self) -> None:
        """An independent review's case: the build-configuration names were skipped before the first line was
        read, so a Python script named `deploy.mk` or a shell script named `Makefile` went unlisted."""
        with tempfile.TemporaryDirectory() as directory:
            repo = self._repo(directory, {"tools/deploy.mk": "#!/usr/bin/env python3\nprint(1)\n",
                                          "Makefile": "\ufeff\n#!/bin/bash\nrm -rf /tmp/x\n",
                                          "migrations/env.py": "X = 1\n",
                                          "migrations/script.py.mako": "#!/bin/sh\necho\n", "build/ok.mk": "x:\n"})
            found = {item["path"]: item["kind"] for item in qp.unchecked_code(repo)}
        self.assertEqual(found, {"tools/deploy.mk": "script (python3)", "Makefile": "script (bash)",
                                 "migrations/script.py.mako": "script (sh)"})

    def test_a_template_is_listed_by_what_it_renders(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            repo = self._repo(directory, {"run.py.j2": "print({{ x }})\n", "app.rb.tpl": "puts 1\n",
                                          "copier.yml.jinja": "a: 1\n", "cloud-init.yaml.tftpl": "#cloud-config\n",
                                          ".githooks/pre-push": "make test\n", ".zshenv": "export A=1\n",
                                          "Rakefile.j2": "task :x\n", "page.html.j2": "<script>run()</script>\n",
                                          "page2.html.j2": "<p>{{ x }}</p>\n"})
            found = {item["path"]: item["kind"] for item in qp.unchecked_code(repo)}
        self.assertEqual(found, {"run.py.j2": "template (code a profile checks)", "app.rb.tpl": "template (ruby)",
                                 ".githooks/pre-push": "shell", ".zshenv": "zsh", "Rakefile.j2": "template (ruby)",
                                 "page.html.j2": "template (html with inline code)"})

    def test_reading_markup_takes_linear_time_whatever_it_holds(self) -> None:
        """Unclosed tags, and a run of one character after anything that opens a match, made earlier patterns
        quadratic (100 KB of `<a ` took 56 s; `<a href=` and spaces passed 20 s at 80 KB; independent reviews).
        Every opening is tried with every filler at 400 KB, where a quadratic pattern takes minutes."""
        import itertools
        import time
        openings = ["<a ", "<a href=", "<a href='", "<a href= '", "<b onclick", "<b onclick=", "<script", "<script ",
                    "<script type=", "<script type='", "<script>", "<meta ", "<meta http-equiv=", "<meta http-equiv=refresh ",
                    "<svg/", "<a x-on:", "<a @", "<a hx-on-", "<a v-on:"]
        fillers = [" ", "\t", "\n", "a", "'", '"', "=", "/", ":", "-", "<a ", "javascript", "http-equiv=refresh "]
        for opening, filler in itertools.product(openings, fillers):
            text = opening + filler * (400_000 // len(filler))
            started = time.monotonic()
            qp._markup_has_code(text)
            with self.subTest(opening=opening, filler=filler):
                self.assertLess(time.monotonic() - started, 2.0)

    def test_a_path_nothing_can_check_is_listed(self) -> None:
        with tempfile.TemporaryDirectory() as directory, tempfile.TemporaryDirectory() as outside:
            repo = self._repo(directory, {"a.py": "X = 1\n"})
            (Path(outside) / "x.rb").write_text("puts 1\n")
            (repo / "vendored").symlink_to(Path(outside) / "x.rb")
            subprocess.run(["git", "-C", str(repo), "add", "-A"], check=True)
            found = qp.unchecked_code(repo)
        self.assertEqual([item["path"] for item in found], ["vendored"])
        self.assertTrue(found[0]["kind"].startswith("not checked ("), found)

    def test_a_census_of_nothing_or_of_the_wrong_arguments_cannot_pass(self) -> None:
        with tempfile.TemporaryDirectory() as directory, contextlib.redirect_stdout(io.StringIO()), \
                contextlib.redirect_stderr(io.StringIO()) as err:
            empty = Path(directory) / "empty"
            empty.mkdir()
            subprocess.run(["git", "init", "-q", str(empty)], check=True)
            for argv in (["census", "--unchecked", str(Path(directory) / "missing")], ["census", "--unchecked", str(empty)],
                         ["census", "--unchecked"], ["census"], ["census", directory, directory, "--unchecked"]):
                with self.subTest(argv=argv):
                    self.assertEqual(qp.main(argv), 2)
        self.assertIn("census takes one directory", err.getvalue())

    def test_the_command_line_fails_on_unchecked_code_and_passes_without(self) -> None:
        with tempfile.TemporaryDirectory() as directory, contextlib.redirect_stdout(io.StringIO()) as out:
            repo = self._repo(directory, {"a.py": "X = 1\n", "bin/run": "#!/bin/bash\necho\n"})
            self.assertEqual(qp.main(["census", "--unchecked", str(repo)]), 1)
        self.assertEqual(json.loads(out.getvalue()), [{"path": "bin/run", "kind": "script (bash)"}])
        with tempfile.TemporaryDirectory() as directory, contextlib.redirect_stdout(io.StringIO()) as out:
            repo = self._repo(directory, {"a.py": "X = 1\n", "b.sh": "#!/bin/sh\necho\n"})
            self.assertEqual(qp.main(["census", str(repo), "--unchecked"]), 0)
        self.assertEqual(json.loads(out.getvalue()), [])

    def test_a_census_that_finds_nothing_to_check_fails(self) -> None:
        with tempfile.TemporaryDirectory() as directory, contextlib.redirect_stdout(io.StringIO()) as out, \
                contextlib.redirect_stderr(io.StringIO()) as err:
            repo = self._repo(directory, {"README.md": "# x\n"})
            self.assertEqual(qp.main(["census", str(repo)]), 2)
        self.assertEqual(json.loads(out.getvalue()), [])
        self.assertIn("no profile applies", err.getvalue())
        with tempfile.TemporaryDirectory() as directory, contextlib.redirect_stdout(io.StringIO()) as out:
            repo = self._repo(directory, {"a.py": "X = 1\n"})
            self.assertEqual(qp.main(["census", str(repo)]), 0)
        self.assertEqual(json.loads(out.getvalue()), ["python"])


class DeclaresNothing(unittest.TestCase):
    """Only comments and whitespace declare nothing; anything else in the file is a declaration to check."""

    CASES = {
        "": True,
        '/// <reference types="vite/client" />\n': True,
        '\ufeff// a\r\n/* b\n c */\t/// <reference path="x.d.ts"/>': True,
        "/* unterminated": False,
        "declare const v: number;\n": False,
        '/// <reference types="vite/client" />\nexport {};\n': False,
        "/* a */ x": False,
        "// a\nx": False,
        "// a\r\n": True,
        "// a\rx": False,
        "// a\u2028x": False,
        "// a\u2029x": False,
        "// a\u2028": False,
        "\u00a0": False,
        "\x1c": False,
    }

    def test_only_comments_and_whitespace_declare_nothing(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "env.d.ts"
            for text, expected in self.CASES.items():
                with self.subTest(text=text):
                    path.write_text(text, encoding="utf-8")
                    self.assertIs(qp._declares_nothing(path), expected)
            path.write_bytes(b"// \xff\n")
            self.assertFalse(qp._declares_nothing(path), "undecodable bytes are not read as comments")
            self.assertFalse(qp._declares_nothing(Path(directory) / "missing.d.ts"))


class D1Migrations(unittest.TestCase):
    """sql-postgres 2.0.0: a D1 binding's migrations are SQLite. They leave sql-postgres; without sql-sqlite they are
    listed as code no profile checks, so the gate refuses them as unchecked instead of reading them as PostgreSQL.
    With sql-sqlite (1.0.0) they are its files, and only its files."""

    JSONC = """// wrangler
{
  "name": "site", // "d1_databases": "not this one"
  "routes": ["https://example.com/*"],
  /* D1 */
  "d1_databases": [
    { "binding": "DB", "database_name": "d", "database_id": "x", "migrations_dir": "worker/migrations", },
  ],
}
"""
    SQLITE = "CREATE TABLE t (id INTEGER PRIMARY KEY AUTOINCREMENT, v TEXT) STRICT;\n"
    POSTGRES = "CREATE TABLE t (id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY);\n"

    def repo(self, directory: str, files: Mapping[str, str]) -> Path:
        return Census._repo(directory, files)

    def sql(self) -> dict:
        return qp.load_profile("sql-postgres", ROOT)

    def postgres_only(self, _repo: str) -> Path:
        """The profiles as they were before sql-sqlite: sql-postgres alone, outside the repository."""
        scratch = tempfile.TemporaryDirectory()
        self.addCleanup(scratch.cleanup)
        shutil.copytree(ROOT / "sql-postgres", Path(scratch.name) / "sql-postgres")
        return Path(scratch.name)

    def test_d1_migrations_are_unchecked_sqlite_and_the_rest_stays_postgres(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            repo = self.repo(directory, {
                "wrangler.jsonc": self.JSONC, "worker/migrations/0001_a.sql": self.SQLITE,
                "worker/migrations/0002_b.sql": self.SQLITE, "worker/migrations/seed/x.sql": self.POSTGRES,
                "db/migrations/0001.sql": self.POSTGRES, "scripts/report.sql": "select 1;\n"})
            files = qp.listing(repo)[0]
            self.assertEqual(qp.claimed(self.sql(), files, repo),
                             ["db/migrations/0001.sql", "scripts/report.sql", "worker/migrations/seed/x.sql"])
            self.assertIn("sql-postgres", qp.census(files, ROOT, repo))
            unchecked = {item["path"]: item["kind"] for item in qp.unchecked_code(repo, self.postgres_only(directory))}
            self.assertEqual(unchecked, {path: "sqlite (a Cloudflare D1 migration): no profile checks it"
                                         for path in ("worker/migrations/0001_a.sql", "worker/migrations/0002_b.sql")})
            self.assertEqual(qp.claimed(qp.load_profile("sql-sqlite", ROOT), files, repo),
                             ["worker/migrations/0001_a.sql", "worker/migrations/0002_b.sql"])
            self.assertIn("sql-sqlite", qp.census(files, ROOT, repo))
            self.assertEqual(qp.unchecked_code(repo), [], "sql-sqlite checks them")

    def test_a_tree_of_d1_migrations_only_needs_no_postgres_and_is_refused_as_unchecked(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            repo = self.repo(directory, {"wrangler.jsonc": self.JSONC, "worker/migrations/0001_a.sql": self.SQLITE,
                                         "src/a.py": "X = 1\n"})
            self.assertNotIn("sql-postgres", qp.census(qp.listing(repo)[0], ROOT, repo))
            self.assertEqual([item["path"] for item in qp.unchecked_code(repo, self.postgres_only(directory))],
                             ["worker/migrations/0001_a.sql"])
            with contextlib.redirect_stdout(io.StringIO()) as out:
                self.assertEqual(qp.main(["census", "--unchecked", str(repo)]), 0)
            self.assertEqual(json.loads(out.getvalue()), [])
            with contextlib.redirect_stdout(io.StringIO()) as out:
                self.assertEqual(qp.main(["census", str(repo)]), 0)
            self.assertNotIn("sql-postgres", json.loads(out.getvalue()))
            self.assertIn("sql-sqlite", json.loads(out.getvalue()))
            with self.assertRaisesRegex(qp.QualityError, "no file in .* matches the profile"):
                qp.run_profile("sql-postgres", repo, ROOT)

    def test_the_default_directory_environments_and_toml(self) -> None:
        toml = ('[[d1_databases]]\nbinding = "DB"\ndatabase_name = "d"\ndatabase_id = "x"\n\n'
                '[[env.staging.d1_databases]]\nbinding = "DB"\ndatabase_name = "s"\ndatabase_id = "y"\n'
                'migrations_dir = "../../db/staging"\n')
        with tempfile.TemporaryDirectory() as directory:
            repo = self.repo(directory, {"apps/api/wrangler.toml": toml, "apps/api/migrations/0001.sql": self.SQLITE,
                                         "db/staging/0001.sql": self.SQLITE, "migrations/0001.sql": self.POSTGRES,
                                         "apps/web/wrangler.json": '{"name": "web"}', "apps/web/migrations/1.sql": self.POSTGRES})
            self.assertEqual(qp.claimed(self.sql(), qp.listing(repo)[0], repo), ["apps/web/migrations/1.sql", "migrations/0001.sql"])

    def test_a_wrangler_configuration_that_cannot_be_read_stops_the_run(self) -> None:
        broken = {"wrangler.toml": "d1_databases = [", "wrangler.jsonc": '{"d1_databases": [ /* open',
                  "wrangler.json": '{"d1_databases": {"binding": "DB"}}',
                  "x/wrangler.json": '{"d1_databases": [{"binding": "DB", "migrations_dir": 7}]}',
                  "y/wrangler.json": '{"env": ["staging"]}', "z/wrangler.json": '{"env": {"s": null}}',
                  "w/wrangler.toml": '[[env.staging]]\nname = "s"\n'}
        for config, text in broken.items():
            with self.subTest(config=config), tempfile.TemporaryDirectory() as directory:
                repo = self.repo(directory, {config: text, "migrations/0001.sql": self.POSTGRES})
                with self.assertRaisesRegex(qp.QualityError, "env is not" if "env" in text else "."):
                    qp.census(qp.listing(repo)[0], ROOT, repo)
                with self.assertRaises(qp.QualityError):
                    qp.unchecked_code(repo)
        with tempfile.TemporaryDirectory() as directory:
            repo = self.repo(directory, {"wrangler.toml": "d1_databases = [", "src/a.py": "X = 1\n"})
            self.assertEqual(qp.unchecked_code(repo), [], "no SQL, so the configuration is not read")

    def test_pointing_a_binding_at_postgres_only_makes_it_unchecked(self) -> None:
        """Without sql-sqlite, unchecked; with it, read as SQLite (and refused: LiveSqlite)."""
        with tempfile.TemporaryDirectory() as directory:
            repo = self.repo(directory, {"wrangler.json": '\ufeff{"d1_databases": [{"binding": "DB", "migrations_dir": "db/migrations"}]}',
                                         "db/migrations/0001.sql": self.POSTGRES, "src/a.py": "X = 1\n"})
            self.assertNotIn("sql-postgres", qp.census(qp.listing(repo)[0], ROOT, repo))
            self.assertIn("sql-sqlite", qp.census(qp.listing(repo)[0], ROOT, repo))
            self.assertEqual([item["path"] for item in qp.unchecked_code(repo, self.postgres_only(directory))],
                             ["db/migrations/0001.sql"], "refused, never passed")

    def test_a_url_in_a_jsonc_string_is_not_a_comment(self) -> None:
        self.assertEqual(qp._jsonc(self.JSONC)["routes"], ["https://example.com/*"])

    def test_an_unknown_kind_is_refused_and_a_change_is_a_review(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            repo = self.repo(directory, {"migrations/0001.sql": self.POSTGRES})
            with self.assertRaisesRegex(qp.QualityError, "unknown kind"):
                qp.claimed({**self.sql(), "disowns": ["sqlite"]}, qp.listing(repo)[0], repo)
        base = {"version": "1.0.0", "applies": ["*.sql"]}
        verdict = qp.classify(base, {**base, "disowns": ["d1-migrations"]})
        self.assertIn(("review", "disowns changed: which files the profile leaves to no profile"),
                      [(c["direction"], c["change"]) for c in verdict["changes"]])
        self.assertTrue(verdict["weakens"])


class SqliteProfile(unittest.TestCase):
    """sql-sqlite 1.0.0: it takes exactly the D1 migrations, orders them as wrangler does, and refuses what D1
    refuses. What needs SQLite itself at the pinned version is in LiveSqlite."""

    WRANGLER = '{"d1_databases": [{"binding": "DB", "database_name": "d", "database_id": "x"}]}'

    def profile(self) -> dict:
        return qp.load_profile("sql-sqlite", ROOT)

    def policy(self) -> dict:
        return json.loads((ROOT / "sql-sqlite" / "d1-policy.json").read_text())

    def test_it_claims_the_d1_migrations_and_nothing_else(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            repo = Census._repo(directory, {"wrangler.json": self.WRANGLER, "migrations/0001.sql": "CREATE TABLE a (x);\n",
                                            "migrations/seed/x.sql": "select 1;\n", "db/0001.sql": "select 1;\n",
                                            "migrations/0002.SQL": "select 1;\n"})
            files = qp.listing(repo)[0]
            self.assertEqual(qp.claimed(self.profile(), files, repo), ["migrations/0001.sql"])
            self.assertEqual(qp.census(files, ROOT, repo), ["config-files", "sql-postgres", "sql-sqlite"])
            self.assertEqual(qp.claimed(qp.load_profile("sql-postgres", ROOT), files, repo),
                             ["db/0001.sql", "migrations/seed/x.sql"])
            self.assertEqual([item["path"] for item in qp.unchecked_code(repo)], ["migrations/0002.SQL"])

    def test_without_a_wrangler_configuration_the_sql_stays_postgres(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            repo = Census._repo(directory, {"migrations/0001_init.sql": "CREATE TABLE a (x INTEGER PRIMARY KEY AUTOINCREMENT);\n"})
            files = qp.listing(repo)[0]
            self.assertEqual(qp.census(files, ROOT, repo), ["sql-postgres"])
            self.assertEqual(qp.claimed(qp.load_profile("sql-postgres", ROOT), files, repo), ["migrations/0001_init.sql"])
            with self.assertRaisesRegex(qp.QualityError, "no file in .* matches the profile"):
                qp.run_profile("sql-sqlite", repo, ROOT)

    def test_claims_need_the_tree_name_a_known_kind_and_are_locked(self) -> None:
        with self.assertRaisesRegex(qp.QualityError, "claims files by what the tree declares"):
            qp.claimed(self.profile(), ["migrations/0001.sql"], None)
        self.assertEqual(qp.claimed(self.profile(), ["README.md"], None), [], "nothing it applies to: no tree needed")
        with tempfile.TemporaryDirectory() as directory:
            with self.assertRaisesRegex(qp.QualityError, "claims an unknown kind of file: sqlite"):
                qp.claimed({**self.profile(), "claims": ["sqlite"]}, ["a.sql"], Path(directory))
        self.assertEqual(qp.read_lock(self.profile())["claims"], ["d1-migrations"])
        base = {"version": "1.0.0", "applies": ["*.sql"], "claims": ["d1-migrations"]}
        verdict = qp.classify(base, {**base, "claims": []})
        self.assertIn(("review", "claims changed: which of the files it applies to the profile takes"),
                      [(c["direction"], c["change"]) for c in verdict["changes"]])
        self.assertFalse(verdict["allowed"])

    def test_a_migrations_pattern_is_refused(self) -> None:
        config = '{"d1_databases": [{"binding": "DB", "migrations_dir": "m", "migrations_pattern": "m/*/migration.sql"}]}'
        with tempfile.TemporaryDirectory() as directory:
            repo = Census._repo(directory, {"wrangler.json": config, "m/0001/migration.sql": "select 1;\n"})
            with self.assertRaisesRegex(qp.QualityError, "migrations_pattern, which qp does not read"):
                qp.census(qp.listing(repo)[0], ROOT, repo)
            with self.assertRaisesRegex(qp.QualityError, "migrations_pattern"):
                qp.unchecked_code(repo)

    def test_the_order_is_wranglers(self) -> None:
        names = ["init.sql", "10_c.sql", "9_b.sql", "1_a.sql", "0001_a.sql", "b.sql", " 5_x.sql", "12.sql", "+3_x.sql",
                 "-1_x.sql", "9" * 400 + "_huge.sql", "0002_\U0001F600.sql", "0002_\uffff.sql", "1e3_x.sql", "\u0663_x.sql"]
        self.assertEqual(sorted(names, key=qp._d1_order),
                         ["-1_x.sql", "0001_a.sql", "1_a.sql", "1e3_x.sql", "0002_\U0001F600.sql", "0002_\uffff.sql", "+3_x.sql",
                          " 5_x.sql", "9_b.sql", "10_c.sql", "12.sql", "9" * 400 + "_huge.sql", "b.sql", "init.sql", "\u0663_x.sql"])
        # JavaScript compares UTF-16 code units: a surrogate pair sorts before U+FFFF, unlike Python's code points.
        self.assertLess(qp._utf16("\U0001F600"), qp._utf16("\uffff"))
        self.assertGreater("\U0001F600", "\uffff")

    def refusal(self, action: str, arg1: str | None = None, arg2: str | None = None, database: str | None = "main"):
        import sqlite3  # noqa: PLC0415
        refused = qp._d1_refusal(sqlite3, self.policy(), getattr(sqlite3, action), arg1, arg2, database)
        return refused[0] if refused else None

    def test_the_authorizer_refuses_what_workerd_refuses(self) -> None:
        cases = [
            (("SQLITE_TRANSACTION", "BEGIN", None, None), "d1-transaction"),
            (("SQLITE_SAVEPOINT", "BEGIN", "s", None), "d1-transaction"),
            (("SQLITE_ATTACH", "x.db", None, None), "d1-refused"),
            (("SQLITE_DETACH", "main", None, "x"), "d1-refused"),
            (("SQLITE_CREATE_TEMP_TABLE", "t", None, "temp"), "d1-refused"),
            (("SQLITE_READ", "sqlite_temp_master", "sql", "temp"), None),
            (("SQLITE_READ", "_cf_x", "sql", "temp"), "d1-refused"),
            (("SQLITE_INSERT", "t", None, "other"), "d1-refused"),
            (("SQLITE_CREATE_TABLE", "_CF_KV", None, "main"), "d1-refused"),
            (("SQLITE_CREATE_TABLE", "_cf", None, "main"), None),
            (("SQLITE_CREATE_INDEX", "i", "_cf_KV", "main"), "d1-refused"),
            (("SQLITE_ALTER_TABLE", "main", "t", None), None),
            (("SQLITE_ALTER_TABLE", "main", "t", "_cf_t"), "d1-refused"),
            (("SQLITE_ALTER_TABLE", "temp", "t", None), "d1-refused"),  # SQLite passes the database first
            (("SQLITE_FUNCTION", None, "RandomBlob", None), None),
            (("SQLITE_FUNCTION", None, "rtreedepth", None), "d1-refused"),
            (("SQLITE_FUNCTION", None, "ran\u212a", None), "d1-refused"),
            (("SQLITE_CREATE_VTABLE", "f", "FTS5", "main"), None),
            (("SQLITE_CREATE_VTABLE", "f", "fts4", "main"), "d1-refused"),
            (("SQLITE_SELECT", None, None, None), None),
            (("SQLITE_ANALYZE", "_cf_KV", None, "main"), None),
            (("SQLITE_PRAGMA", "foreign_keys", "ON", "main"), None),
            (("SQLITE_PRAGMA", "FOREIGN_KEYS", "'off'", None), None),
            (("SQLITE_PRAGMA", "foreign_keys", "onion", None), None),  # workerd reads a prefix
            (("SQLITE_PRAGMA", "foreign_keys", "2", None), "d1-refused"),
            (("SQLITE_PRAGMA", "defer_foreign_keys", None, None), None),
            (("SQLITE_PRAGMA", "journal_mode", "WAL", None), "d1-refused"),
            (("SQLITE_PRAGMA", "journal_mode", None, None), "d1-refused"),
            (("SQLITE_PRAGMA", "page_size", None, None), None),
            (("SQLITE_PRAGMA", "page_size", "8192", None), "d1-refused"),
            (("SQLITE_PRAGMA", "table_info", None, None), "d1-refused"),
            (("SQLITE_PRAGMA", "table_info", "_cf_KV", None), "d1-refused"),
            (("SQLITE_PRAGMA", "table_info", "users", None), None),
            (("SQLITE_PRAGMA", "foreign_key_check", None, None), None),
            (("SQLITE_PRAGMA", "quick_check", "5", None), None),
            (("SQLITE_PRAGMA", "optimize", "0x10002", None), "d1-refused"),
            (("SQLITE_PRAGMA", "optimize", "-1", None), None),
            (("SQLITE_PRAGMA", "optimize", "4294967296", None), "d1-refused"),
            (("SQLITE_PRAGMA", "table_list", "x", None), None),
            (("SQLITE_PRAGMA", "writable_schema", "1", None), "d1-refused"),
        ]
        for (action, arg1, arg2, database), expected in cases:
            with self.subTest(action=action, arg1=arg1, arg2=arg2, database=database):
                self.assertEqual(self.refusal(action, arg1, arg2, database), expected)

    def test_the_policy_is_complete(self) -> None:
        import sqlite3  # noqa: PLC0415
        policy = self.policy()
        self.assertEqual(len(policy["functions"]), 145)
        self.assertEqual(len(policy["pragmas"]), 20)
        self.assertTrue(set(policy["pragmas"].values()) <= {"any", "no argument", "boolean", "object name", "optional object name",
                                                            "optional number", "optional number or object name"})
        for name in policy["limits"]:
            self.assertTrue(hasattr(sqlite3, f"SQLITE_LIMIT_{name}"), name)
        self.assertEqual(policy["limits"]["ATTACHED"], 0)
        self.assertEqual(policy["limits"]["SQL_LENGTH"], 100000)

    def test_statements_end_where_sqlite_says(self) -> None:
        """The linear port of sqlite3_complete against SQLite's own, on fixtures and on random text."""
        import random  # noqa: PLC0415
        import sqlite3  # noqa: PLC0415

        def reference(text: str) -> list[tuple[int, int]]:
            out, start = [], 0
            for index, char in enumerate(text):
                if char == ";" and sqlite3.complete_statement(text[start:index + 1]):
                    out.append((start, index + 1))
                    start = index + 1
            return out + ([(start, len(text))] if text[start:].strip() else [])

        corpus = [path.read_text() for path in sorted((ROOT / "sql-sqlite" / "fixtures").rglob("*.sql"))]
        corpus += ["CREATE TRIGGER t AFTER INSERT ON a BEGIN SELECT 1; SELECT 'x;'; END; SELECT 2;",
                   "CREATE TEMP TRIGGER t BEGIN; END;", "EXPLAIN CREATE TRIGGER x BEGIN SELECT 1; END;", "a; -- c;\n b;",
                   "[a;b]; `c;d`; \"e;f\"; 'g;''h'; /* i; */ j;", "x /* open;", "x 'open;", "; ;", "create$trigger; x;",
                   "create trigger$x; y;", "CREATE TEMP TRIGGER$ a; b;"]
        pieces = ["CREATE", "TEMP", "temporary", "TRIGGER", "END", "EXPLAIN", "BEGIN", ";", " ", "\n", "\r", "\f", "\v", "'", '"',
                  "`", "[", "]", "--", "/*", "*/", "x", "$", "_", "\u00e9", "1", "end;", "create", "(", ")"]
        chooser = random.Random(20270102)
        corpus += ["".join(chooser.choice(pieces) for _ in range(chooser.randint(1, 30))) for _ in range(4000)]
        for text in corpus:
            self.assertEqual(list(qp._statements(text)), reference(text), repr(text))

    def test_splitting_is_linear(self) -> None:
        import time  # noqa: PLC0415
        for text in ("SELECT '" + ";" * 400000 + "';", "CREATE TRIGGER t BEGIN" + " x;" * 200000 + " END;"):
            started = time.monotonic()
            self.assertEqual(len(list(qp._statements(text))), 1)
            self.assertLess(time.monotonic() - started, 5)


class SuppressionCalibration(unittest.TestCase):
    """Directives a tool needs are not suppressions (CTO, 2026-12-17: "distinguish actual suppression from
    necessary compiler, test and build directives"). Each case was measured on the estate's repositories;
    each exemption has a case that must still be reported beside it."""

    @staticmethod
    def _rules(profile: str, files: Mapping[str, str]) -> set[tuple[str, str]]:
        check = next(c for c in qp.load_profile(profile, ROOT)["checks"] if c["id"] == "suppressions")
        with tempfile.TemporaryDirectory() as directory:
            for name, text in files.items():
                (Path(directory) / name).parent.mkdir(parents=True, exist_ok=True)
                (Path(directory) / name).write_text(text)
            return {(f["rule"], f["path"]) for f in qp._scan(check, Path(directory), list(files))}

    def test_a_focused_or_skipped_test_is_a_test_call_not_any_function_of_that_name(self) -> None:
        """Reported: a test call, whatever its title is (a literal, a call, an index) when a test body follows it,
        and any call left open at the end of a line (its arguments are on the next lines). Not reported: a
        function that happens to be named `fit`, and Playwright's conditional `test.skip(condition, reason)`."""
        reported = ['fit("adds", () => {})', "fdescribe('suite', function () {})", "fit(`t`, async () => {})",
                    "fit(title, () => {})", "fit(makeName(), () => {})", "fit(", "it.only(name, async () => {})",
                    'test.only("x", () => {})', "test.only (\"x\", fn)", "it.only.each(rows)('a', () => {})",
                    "it.concurrent.only('a', async () => {})", 'it.skip("adds", () => {})', "test.skip()",
                    "test.skip(true, 'not yet')", "describe.skip(`s`, () => {})", "it.skip(title, function () {})",
                    "it.skip(name(), () => {})", "test.skip(titles[0], fn)", "it.skip(String(x), () => {})",
                    "test.skip(title, myTestFn)", 'test.skip(/* flaky */ "x", fn)', "test.skip(", "it.skip(title,",
                    "fit(title,",
                    "test.describe.skip('s', () => {})", "it.concurrent.skip('a', async () => {})",
                    "it.skip.each(rows)('a', () => {})", "test.fixme('broken', async () => {})", "test.fixme()",
                    "xit('a', () => {})", "it.todo('a')"]
        allowed = ["const size = fit({ width, height });", "fit(urgentCard)", "// where fit() cut a list", "function fit(given: Card, box: Box) {",
                   "export const fit = (a, b) => a;", "test.skip(browserName === 'webkit', 'no webkit support');",
                   "test.skip(isMobile, 'desktop only');", "test.skip(!process.env.CI, 'CI only');",
                   "test.fixme(isMobile, 'layout breaks on mobile');", "it.skipIf(flaky)('a', () => {});",
                   "test.skip(({ browserName }) => browserName === 'webkit');", "fit(bounds, padding)",
                   "fit(a, b.c)", "model.fit(xs, ys)", "this.fit(a, b)", "map.fit(bounds, (z) => z)"]
        for line in reported:
            with self.subTest(line=line):
                self.assertTrue(self._rules("typescript", {"a.test.ts": line + "\n"}), "must be reported")
        for line in allowed:
            with self.subTest(line=line):
                self.assertEqual(self._rules("typescript", {"a.test.ts": line + "\n"}), set(), "not a focused or skipped test")

    def test_ts_expect_error_asserts_a_type_error_in_a_test_file_and_hides_one_elsewhere(self) -> None:
        line = "// @ts-expect-error the call is invalid on purpose\n"
        for name in ("src/a.test.ts", "src/a.spec.tsx", "src/types.test-d.ts", "__tests__/a.ts", "src/__tests__/deep/b.ts"):
            with self.subTest(name=name):
                self.assertEqual(self._rules("typescript", {name: line}), set())
        for name in ("src/a.ts", "worker.ts", "src/testing.ts", "src/api.test.v2/client.ts", "src/a.spec.d/x.ts",
                     "src/my__tests__/x.ts"):
            with self.subTest(name=name):
                self.assertEqual(self._rules("typescript", {name: line}), {("gecq:suppression-ts-expect-error", name)})
        for name in ("src/a.test.ts", "src/a.ts"):
            with self.subTest(name=name):
                self.assertEqual(self._rules("typescript", {name: "// @ts-ignore\n// @ts-nocheck\n"}),
                                 {("gecq:suppression-ts-ignore", name)})

    def test_go_reports_a_line_directive_even_under_a_generated_header(self) -> None:
        """A `// Code generated … DO NOT EDIT.` header is free text anyone can write: with it, a `//line`
        directive silently moved an errcheck finding away (independent review, 2026-12-17)."""
        text = "// Code generated by hand. DO NOT EDIT.\n\npackage p\n\n//line elsewhere.y:1\nvar a = 1\n"
        self.assertEqual(self._rules("go", {"p.go": text}), {("gecq:suppression-line-directive", "p.go")})


class GeneratedHeader(unittest.TestCase):
    """A generated-code header hides nothing: no linter is shown one, so hand-written code that claims to be
    generated is checked like any other, and so is real generated code (CTO, 2026-12-17)."""

    MARKERS = ("// Code generated ", "// Created by cgo - DO NOT EDIT")

    def hide(self, text: str) -> str | None:
        return qp.hide_generated_header(text, self.MARKERS)

    def test_every_way_of_writing_the_header_is_hidden_and_only_comments_change(self) -> None:
        for text in ("// Code generated by x. DO NOT EDIT.\n\npackage a\n",
                     "// Code generated by x. DO NOT EDIT.\r\n\r\npackage a\r\n",
                     "// Code gen\rerated by x. DO NOT EDIT.\n\npackage a\n",
                     "package a\n\n// Code generated by x. DO NOT EDIT.\n",
                     "/*\n// Code generated by x. DO NOT EDIT.\n*/\npackage a\n",
                     "\ufeff// Code generated by x. DO NOT EDIT.\n\npackage a\n",
                     "// Created by cgo - DO NOT EDIT\n\npackage a\n"):
            with self.subTest(text=text):
                hidden = qp.hide_generated_header(text, self.MARKERS)
                self.assertIsNotNone(hidden)
                self.assertEqual(len(hidden), len(text))
                self.assertFalse(any(marker in hidden.replace("\r", "") for marker in self.MARKERS), hidden)
                self.assertEqual(hidden.count("\n"), text.count("\n"))
                changed = [i for i, (old, new) in enumerate(zip(text, hidden)) if old != new]
                self.assertTrue(changed)
                # one letter per marker changes case (`generateD`, `bY`), nothing else
                self.assertEqual(len(changed), 1)
                self.assertIn((text[changed[0]], hidden[changed[0]]), {("d", "D"), ("y", "Y")})
                self.assertTrue(all(any(start <= i < end for start, end in qp._go_comments(text)) for i in changed))
        self.assertIsNone(qp.hide_generated_header("// Package a is hand-written.\npackage a\n", self.MARKERS))

    def test_code_and_strings_are_never_changed(self) -> None:
        """The reviewer's case: removing every carriage return turned `a /\r*p` (a division) into `a /*p`, which
        opened a comment that hid the code after it. A carriage return outside a comment is kept, a string
        holding a marker keeps its value, and `*\r/` inside a comment does not become its end."""
        text = ("// Code generated by nobody. DO NOT EDIT.\npackage a\n\nvar x = a /\r*p\n"
                "var s = \"// Code generated by x. DO NOT EDIT.\"\n/* a *\r/ b */\nvar r = '/'\n// */\n")
        hidden = qp.hide_generated_header(text, self.MARKERS)
        self.assertTrue(hidden.startswith("// Code generateD by nobody."))
        self.assertIn("var x = a /\r*p\n", hidden)
        self.assertIn('var s = "// Code generated by x. DO NOT EDIT."\n', hidden)
        self.assertIn("/* a *\r/ b */", hidden)
        self.assertEqual(qp._go_comments(hidden), qp._go_comments(text))

    def test_no_carriage_return_moves_so_no_comment_becomes_a_directive(self) -> None:
        """The second review's case: turning a comment's carriage returns into spaces made `//line\r...` a line
        directive in the copy only, which moved findings to another file's lines. Carriage returns stay."""
        text = "package b\n\n//line\ra// Code generated by hand/../../zz.go:40\nfunc Run() {}\n"
        hidden = qp.hide_generated_header(text, self.MARKERS)
        self.assertEqual(hidden, text.replace("Code generated", "Code generateD"))
        self.assertIn("//line\ra", hidden)

    def test_a_raw_string_line_that_reads_as_a_header_cannot_be_checked(self) -> None:
        """staticcheck reads raw lines, strings included: a raw string's line starting with a marker would hide
        the file from it, and hiding it would change the string, so qp refuses the file."""
        text = "package a\n\nvar s = `\n// Code generated by x. DO NOT EDIT.\n`\n"
        with self.assertRaisesRegex(qp.QualityError, "line 4 reads as a generated-code header to staticcheck"):
            qp.hide_generated_header(text, self.MARKERS)

    def test_the_repository_is_read_in_place_unless_a_file_carries_a_header(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            repo = Path(directory)
            (repo / "a.go").write_text("package a\n")
            with qp._tool_tree(repo, ["a.go"], self.hide) as tree:
                self.assertEqual(tree, repo)

    def test_the_copy_is_rewritten_and_the_repository_never_is(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            repo, outside = Path(directory) / "repo", Path(directory) / "outside.go"
            (repo / ".git").mkdir(parents=True)
            header = "// Code generated by x. DO NOT EDIT.\n\npackage a\n"
            outside.write_text(header)
            (repo / "gen.go").write_text(header)
            (repo / "link.go").symlink_to(outside)
            with qp._tool_tree(repo, ["gen.go", "link.go"], self.hide) as tree:
                self.assertNotEqual(tree, repo)
                self.assertFalse((tree / ".git").exists())
                self.assertFalse((tree / "link.go").is_symlink())
                for name in ("gen.go", "link.go"):
                    self.assertTrue((tree / name).read_text().startswith("// Code generateD"), name)
            self.assertEqual((repo / "gen.go").read_text(), header)
            self.assertEqual(outside.read_text(), header)
            self.assertFalse(tree.exists())

    def test_only_the_lint_check_reads_the_copy(self) -> None:
        """gofmt, `go list` and the directive scan read the repository's own bytes, so hiding the header
        cannot hide what they report (a carriage return gofmt would flag, a directive in the header line)."""
        checks = {check["id"]: check.get("generated_header_markers") for check in qp.load_profile("go")["checks"]}
        self.assertEqual(checks, {"format": None, "lint": list(self.MARKERS), "coverage": None, "suppressions": None})


class PsqlScripts(unittest.TestCase):
    """SQL outside migrations is read as psql runs it: meta-commands and variables are psql's, the rest is
    what the server receives. Lines never move, and nothing inside quotes, comments or bodies changes."""

    def test_meta_commands_and_variables_become_what_the_server_receives(self) -> None:
        text = ("\\set ON_ERROR_STOP on\nSELECT :'name', :\"col\", :{?flag}, :'n', x::int\n\\gset\n"
                "SELECT 1 \\gx\n\\if :{?flag}\nSELECT 2;\n\\endif\n")
        sql = qp.psql_as_sql(text)
        self.assertEqual(sql.splitlines(), [" " * 21, "SELECT 'x', \"x\", true, 'x', x::int", ";    ",
                                            "SELECT 1 ;  ", " " * 12, "SELECT 2;", " " * 6])

    def test_quotes_comments_and_bodies_are_never_read_as_psql(self) -> None:
        for text in ("SELECT 'a \\set b :c';\n", "SELECT E'\\'' || ':x';\n", 'SELECT "\\g" FROM t;\n',
                     "-- \\set x :y\nSELECT 1;\n", "/* \\i f /* :v */ */ SELECT 1;\n",
                     "DO $f$ BEGIN PERFORM ':v \\g'; END $f$;\n", "SELECT $$ :v $$;\n"):
            with self.subTest(text=text):
                self.assertIsNone(qp.psql_as_sql(text))

    def test_copy_data_in_a_script_is_refused(self) -> None:
        """The third review's case, as psql ran it: when the server refuses a COPY ... FROM STDIN (a bad option, a
        missing table), psql runs the "data" lines as SQL. qp cannot tell, so COPY data in a script stops the run;
        a table loaded from a file is fine."""
        for text in ("COPY t FROM STDIN WITH (FORMAT bogus);\nCREATE INDEX i ON t (c);\n\\.\n",
                     "COPY public.t (a, b)\nFROM stdin;\n1\n\\.\n", "SELECT 1 \\; COPY t FROM STDIN \\g\n",
                     "\\copy t from stdin\n1\n\\.\n", "\\copy t from program 'curl x'\n",
                     "COPY (SELECT 1 FROM stdin) TO STDOUT;\n",
                     # The eighth review's cases (psql 15): pstdin is the script itself under `psql < script`, and a
                     # variable sent as the COPY keyword still makes a COPY.
                     "\\copy t from pstdin\n", "\\set c COPY\n:c d FROM STDIN;\nSELECT '\n\\.\nCREATE INDEX i ON t (c);\n-- ';\n",
                     # The focused reviews': psql opens a \copy file from its own working directory, so a relative
                     # path may be psql's own input (`dev/fd/0` run from `/`, the script piped): every \copy stops.
                     "\\copy d from /dev/fd/0\n", "\\copy d from dev/fd/0\n", "\\copy d from '/proc/self/fd/0'\n",
                     "\\copy t from 'seed.csv' csv\n", "\\copy t (a, b) from data/seed.csv with (format csv)\n"):
            with self.subTest(text=text), self.assertRaisesRegex(qp.QualityError, "COPY|copy"):
                qp.psql_as_sql(text)

    def test_sql_the_review_found_hidden_reaches_the_reader(self) -> None:
        """An independent review's escapes: each line's CREATE INDEX was blanked, so squawk never saw it."""
        index = "CREATE INDEX i ON t (c);"
        cases = {
            "\\echo starting \\\\ " + index + "\n": index,  # SQL after `\\` is sent
            "COMMENT ON TABLE t IS 'rows loaded from stdin';\n" + index + "\n": index,  # a string is not COPY
            "SELECT count(*) FROM stdin;\n" + index + "\n": index,  # a table named stdin is not COPY
            "SELECT 1 AS x$$$;\nCOPY d FROM 'f';\n" + index + "\n-- $$\n": index,  # `$` continues an identifier
            "SELECT $a·$ \\echo $a·$ ; " + index + "\n": index,  # a non-ASCII dollar tag is a string, not \echo
            "SELECT $$a$$$$ \\echo $$; " + index + "\n": index,  # a `$` right after a closing tag opens a string
            "SELECT 1 \\; " + index + "\n": index,  # `\\;` is a semicolon psql sends
            "\\\\ " + index + "\n": index,  # no command: only the backslashes go
        }
        for text, sent in cases.items():
            with self.subTest(text=text):
                sql = qp.psql_as_sql(text) or text  # None: already plain SQL
                self.assertIn(sent, sql)
                self.assertEqual(sql.count("\n"), text.count("\n"))
        # A value of more than one token is not read in place (psql reads it apart from its neighbours): it stops.
        with self.assertRaisesRegex(qp.QualityError, ":extra is sent as SQL, and psql reads its value apart"):
            qp.psql_as_sql("\\set extra 'true; " + index[:-1] + "'\nSELECT 1 WHERE :extra;\n")

    def test_what_psql_runs_and_no_profile_reads_is_refused(self) -> None:
        for text in ("SELECT 1;\n\\! rm -rf $HOME\n", "\\set x `date`\n", "SELECT 'DROP TABLE t' \\gexec\n",
                     "SELECT 1 \\g |sh\n", "\\o |mail x\n", "\\copy t from program 'curl x'\n",
                     "\\i setup.txt\n", "\\ir\n", "\\set v 'a\\nb'\n",
                     # A file outside the repository, which the script may have just written (COPY ... TO).
                     "COPY (SELECT 'CREATE INDEX i ON t (c);') TO '/tmp/g.sql';\n\\i /tmp/g.sql\n",
                     "\\ir ../other/x.sql\n", "\\i ~/x.sql\n", "\\ir a/../../x.sql\n"):
            with self.subTest(text=text), self.assertRaises(qp.QualityError):
                qp.psql_as_sql(text)
        self.assertIsNotNone(qp.psql_as_sql("\\i setup.sql\n\\ir lib/x.psql\n\\set x '`date`'\n"))

    def test_a_backslash_in_arguments_starts_the_next_meta_command(self) -> None:
        """The second review's escapes, as psql 17 ran them: psql ends a meta-command's arguments at any backslash
        outside quotes, so the next command is read, and refused when it is one qp does not read."""
        index = "CREATE INDEX i ON t (c)"
        # The \set after \echo is read: :extra is known (so its multi-token value stops the run, rather than
        # "not one a \set gives").
        with self.assertRaisesRegex(qp.QualityError, ":extra is sent as SQL, and psql reads its value apart"):
            qp.psql_as_sql("\\echo hi \\set extra 'true; " + index + "'\nSELECT 1 WHERE :extra;\n")
        for text in ("\\echo hi \\! echo ran\nSELECT 1;\n", "SELECT '" + index + "' \\echo x \\gexec\n",
                     "SELECT 1 \\g (format=csv) |echo ran\n", "\\set target '|echo ran'\n\\o :target\nSELECT 1;\n",
                     "\\echo x \\o |cat\n", "\\i :file\n", "\\d t\n", "\\setenv A b\n"):
            with self.subTest(text=text), self.assertRaises(qp.QualityError):
                qp.psql_as_sql(text)

    def test_a_variable_holds_sql_only_where_qp_can_read_it(self) -> None:
        """A bare `:v` is sent as SQL, so qp reads it only when a `\\set` in the script gives it a value qp read.
        Anything else stops the run: psql also sets variables from `-v`, from a `\\gset` (which keeps the old value
        when the query fails or returns no row) and by itself (LAST_ERROR_MESSAGE holds the script's own error
        text), and a function named quote_literal may be the script's own (the fifth review's cases, run under
        psql 14 and 17). A `\\set` value is known only until psql may change it: an included file,
        psql's own variables, or a `\\gset` whose column names the server derives (the sixth review's cases). And
        its value must be one token set apart from its neighbours (the seventh review's cases). Quoted
        (`:'v'`, `:"v"`) and tested (`:{?v}`) uses are always safe."""
        for text in ("\\set a '2]; CREATE INDEX i ON t (c); SELECT ARRAY[1'\n\\set b 'ARRAY[1,2][1:a]'\nSELECT :b;\n",
                     "SELECT 'true; CREATE INDEX i ON t (c)' AS extra \\gset\nSELECT 1 WHERE :extra;\n",
                     "\\set extra 1\nSELECT 2 AS extra \\gset\nSELECT :extra;\n",
                     "\\set x 'true; CREATE INDEX i ON t (c); SELECT 1'\nSELECT quote_literal(1/0) AS x \\gset\nSELECT 1 WHERE :x;\n",
                     "\\set x 'true'\nSELECT quote_literal('a') AS x FROM (SELECT 1) s WHERE false \\gset\nSELECT 1 WHERE :x;\n",
                     "SELECT quote_literal(1) AS x \\gset\nSELECT 1 WHERE :x;\n",
                     "DO $$ BEGIN RAISE EXCEPTION 'true; CREATE INDEX i ON t (c)'; END $$;\nSELECT 1 WHERE :LAST_ERROR_MESSAGE;\n",
                     "SELECT :from_the_command_line;\n",
                     # The sixth review's cases (run under psql 15): a value is known only until psql may change it.
                     "\\set x true\n\\ir inc.sql\nSELECT 1 WHERE :x;\n",  # inc.sql may \set x to any SQL
                     "\\set LAST_ERROR_MESSAGE true\nDO $$ BEGIN RAISE EXCEPTION 'true; CREATE INDEX i ON t (c)'; END $$;\n"
                     "SELECT 1 WHERE :LAST_ERROR_MESSAGE;\n",  # psql overwrites its own variables
                     "\\set btrim true\nSELECT TRIM(' true; CREATE INDEX i ON t (c); SELECT 1 ') \\gset\nSELECT 1 WHERE :btrim;\n",
                     "\\set int4 1\nSELECT CAST('2' AS int) \\gset\nSELECT :int4;\n",  # the server names the column
                     "\\set x true\nSELECT ALL* FROM (SELECT 'true; CREATE INDEX i ON t (c); SELECT 1' AS x) s \\gset\n"
                     "SELECT 1 WHERE :x;\n",
                     "\\set x true\nSELECT 1 AS a, 'true; CREATE INDEX i ON t (c)' x FROM s \\gset\nSELECT 1 WHERE :x;\n",
                     # The seventh review's cases (psql 15): psql reads a value apart from its neighbours and the
                     # server reads them joined; `\;` keeps the last query's result; a variable in a column name.
                     "\\set m -\nSELECT 1 :m- ; CREATE INDEX i ON t (c);\n",
                     "\\set q '''x'''\nSELECT E:q;\n",
                     "\\set m 1\nSELECT 2:m;\n",
                     "\\set x true\nSELECT 1 AS a FROM (SELECT 1) s0 \\; SELECT * FROM (SELECT "
                     "'true; CREATE INDEX i ON t (c); SELECT 1' AS x) s \\gset\nSELECT 1 WHERE :x;\n",
                     "\\set xfalse true\nSELECT 'true; CREATE INDEX i ON t (c); SELECT 1' AS x:{?nope} \\gset\n"
                     "SELECT 1 WHERE :xfalse;\n"):
            with self.subTest(text=text), self.assertRaisesRegex(qp.QualityError, "is sent as SQL|cannot be read in place"):
                qp.psql_as_sql(text)
        sql = qp.psql_as_sql("\\set n 3\nSELECT id AS lead FROM p \\gset\n"
                             "SELECT * FROM t WHERE id = :'lead' AND :\"col\" = 1 AND :{?flag} LIMIT :n;\n")
        self.assertEqual(sql.splitlines()[2], "SELECT * FROM t WHERE id = 'x' AND \"x\" = 1 AND true LIMIT 3;")
        # A \gset forgets only its own names when every column ends in `AS <name>`, and only names with its prefix.
        self.assertIn("LIMIT 3", qp.psql_as_sql("\\set n 3\nSELECT id AS lead FROM p \\gset p_\nSELECT 1 LIMIT :n;\n"))
        self.assertIn("LIMIT 3", qp.psql_as_sql("\\set n 3\nSELECT TRIM(a) AS a, b::int AS b FROM p \\gset\n"
                                                "SELECT 1 LIMIT :n;\n"))
        with self.assertRaisesRegex(qp.QualityError, ":n is sent as SQL"):
            qp.psql_as_sql("\\set n 3\nSELECT TRIM(a) AS a, b::int AS n FROM p \\gset\nSELECT 1 LIMIT :n;\n")
        with self.assertRaisesRegex(qp.QualityError, ":n is sent as SQL"):
            qp.psql_as_sql("\\set n 3\nSELECT * FROM p \\gset\nSELECT 1 LIMIT :n;\n")
        # One token set apart by spaces or punctuation reads as psql sends it; a variable in a \gset's WHERE clause
        # does not hide its column names.
        sql = qp.psql_as_sql("\\set s '''a'''\n\\set n 3\nSELECT * FROM t WHERE id=:s AND (k=:n) LIMIT :n;\n")
        self.assertEqual(sql.splitlines()[2], "SELECT * FROM t WHERE id='a' AND (k=3) LIMIT 3;")
        self.assertIn("LIMIT 3", qp.psql_as_sql("\\set n 3\n\\set s '''a'''\nSELECT id AS lead FROM p WHERE k = :s "
                                                "\\gset\nSELECT 1 LIMIT :n;\n"))

    def test_a_dollar_continues_a_word_before_a_string(self) -> None:
        """`a$E'...'` is the identifier `a$E` and a standard string, as the server reads it (fifth review)."""
        for read in (qp.psql_as_sql, qp.plain_sql):
            with self.subTest(read=read.__name__), self.assertRaisesRegex(qp.QualityError, "a quote after a backslash"):
                read("SELECT a$E'\\';\n")

    def test_obfuscated_scripts_stop_rather_than_pass(self) -> None:
        """The fourth review's escapes, each run under psql 14 and 17: psql sent the SQL or ran the shell command
        while qp passed. qp now stops: names that are not ASCII identifiers, a command name psql rejects, escapes
        in a \\set value, `\\gset` columns it cannot attribute, COPY spelled around a comment, and a lone carriage
        return, which ends a `--` comment for psql but not for squawk (migrations included)."""
        payload = "2]; CREATE INDEX i ON t (c); SELECT ARRAY[1"
        for text in ("\\set 2 '" + payload + "'\nSELECT (ARRAY[1,2])[1:2];\n",
                     "\\set é '" + payload + "'\nSELECT (ARRAY[1,2])[1:é];\n",
                     "\\set v 'true; CREATE INDEX i ON t (c); SELECT 1'\n\\set'v' '1'\nSELECT 1 WHERE :v = 1;\n",
                     "\\set v 'x'\n\\unset'v'\nSELECT :v;\n",
                     "\\set v '1 -- \\x0a; CREATE INDEX i ON t (c); SELECT 1'\nSELECT :v\n;\n",
                     "\\set v '\\x3a'\n",
                     "SELECT quote_literal('a') AS x, 'true; CREATE INDEX i ON t (c); SELECT 1' AS x \\gset\nSELECT 1 WHERE :x;\n",
                     "SELECT '' AS x FROM (SELECT quote_literal('a') AS x) s \\gset\nSELECT 1 WHERE :x;\n",
                     "\\set v 1\nSELECT 'sql' AS \"v\" \\gset\nSELECT 1 WHERE :v = 1;\n",
                     "\\set pv 1\nSELECT 'sql' AS v \\gset p\nSELECT 1 WHERE :pv = 1;\n",
                     "SELECT 'sql' AS \"2\" \\gset\nSELECT (ARRAY[1,2])[1:2];\n",
                     "SELECT quote_literal('a') AS x UNION SELECT 'sql' \\gset\nSELECT :x;\n",
                     "COPY/**/t FROM STDIN;\nSELECT '\n\\.\nCREATE INDEX i ON t (c);\nSELECT 1; -- '\n",
                     "COPY t FROM/**/STDIN;\n", "COPY U&\"t\" FROM STDIN;\n",
                     "SELECT 1; -- x\rCREATE INDEX i ON t (c);\n", "SELECT 1; -- x\r\\! touch /tmp/x\n"):
            with self.subTest(text=text), self.assertRaises(qp.QualityError):
                qp.psql_as_sql(text)
        with self.assertRaisesRegex(qp.QualityError, "line 1: a carriage return"):
            qp.plain_sql("SELECT 1; -- x\rCREATE INDEX i ON t (c);\n")
        # What still reads: CRLF lines, casts and slices, and a \gset whose columns are all quoted and named.
        self.assertIsNone(qp.plain_sql("SELECT 1;\r\nSELECT x::int;\r\n"))
        with self.assertRaisesRegex(qp.QualityError, ":v is sent as SQL"):  # psql: `::` then `:v`
            qp.psql_as_sql("SELECT x:::v;\n")
        self.assertIsNone(qp.psql_as_sql("SELECT (ARRAY[1,2])[1:2];\n"))
        sql = qp.psql_as_sql("SELECT a AS a1, b AS b1 FROM t \\gset p_\nSELECT :'p_a1', :'p_b1';\n")
        self.assertEqual(sql.splitlines()[1], "SELECT 'x', 'x';")

    def test_what_only_one_branch_would_do_is_refused(self) -> None:
        """psql skips a false `\\if` branch. A COPY there would make qp read the next lines as data, and a `\\set`
        there would give a variable a value psql never sets, so both are refused; SQL in a branch is read."""
        for text in ("\\if false\nCOPY t FROM STDIN;\n\\endif\nCREATE INDEX i ON t (c);\n\\if false\n\\.\n\\endif\n",
                     "\\set v 'true; CREATE INDEX i ON t (c)'\n\\if false\n\\set v true\n\\endif\nSELECT 1 WHERE :v;\n",
                     "\\if :a\n\\unset v\n\\endif\nSELECT :v;\n", "\\if :a\n\\copy t from stdin\n\\endif\n"):
            with self.subTest(text=text), self.assertRaises(qp.QualityError):
                qp.psql_as_sql(text)
        # The usual default: a variable set on one branch is safe where psql quotes or tests it.
        sql = qp.psql_as_sql("\\if :{?confirm}\n\\else\n  \\set confirm ''\n\\endif\nSELECT :'confirm', :{?confirm};\n")
        self.assertEqual(sql.splitlines()[-1], "SELECT 'x', true;")
        with self.assertRaisesRegex(qp.QualityError, "line 5: :confirm is sent as SQL"):
            qp.psql_as_sql("\\if :{?confirm}\n\\else\n  \\set confirm ''\n\\endif\nSELECT :confirm;\n")
        sql = qp.psql_as_sql("\\if :commit\nCOMMIT;\n\\else\nROLLBACK;\n\\endif\n\\set v 'x'\n")
        self.assertEqual([line.strip() for line in sql.splitlines()], ["", "COMMIT;", "", "ROLLBACK;", "", ""])

    def test_a_string_whose_end_depends_on_the_server_setting_is_refused(self) -> None:
        """With standard_conforming_strings off, `'a\\''` is a whole string to the server but not to squawk, so the
        statement after it would read as a string. The setting can come from any spelling (`= f`, a comment before
        `=`, a variable) or from outside the file, so qp refuses the one thing the two readings disagree on: a quote
        after a backslash in a standard string. Migrations included; E-strings and other backslashes are fine."""
        for text in ("SET standard_conforming_strings = f;\nSELECT 'a\\'';\nCREATE INDEX i ON t (c);\nSELECT 1; -- ';\n",
                     "SELECT 'a\\';\n", "SELECT 'C:\\dir\\''';\n"):
            for read in (qp.psql_as_sql, qp.plain_sql):
                with self.subTest(text=text, read=read.__name__), self.assertRaisesRegex(qp.QualityError, "line [12]: a quote"):
                    read(text)
        for text in ("SELECT '\\d+', E'it\\'s', $$a\\'$$, \"a\\\";\n", "-- 'a\\'\nSELECT 1;\n",
                     "SET standard_conforming_strings = off;\n"):
            with self.subTest(text=text):
                self.assertIsNone(qp.plain_sql(text))
                qp.psql_as_sql(text)

    def test_only_migrations_get_the_migration_rules(self) -> None:
        checks = {check["id"]: check for check in qp.load_profile("sql-postgres")["checks"]}
        files = ["migrations/1.sql", "supabase/migrations/2.sql", "supabase/tests/3.sql", "queries/4.sql"]
        self.assertEqual(qp._selected(checks["migrations"], files), files[:2])
        self.assertEqual(qp._selected(checks["sql"], files), files[2:])
        self.assertEqual(checks["sql"]["reader"], "psql")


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

    def test_declaring_a_not_analysed_rule_strengthens_and_dropping_one_weakens(self) -> None:
        base = {**copy.deepcopy(self.BASE), "not_analysed": ["eslint:fatal"]}
        more = qp.classify(base, {**copy.deepcopy(base), "not_analysed": ["eslint:fatal", "ruff:syntax-error"]})
        self.assertEqual((more["allowed"], more["changes"]),
                         (True, [{"direction": "strengthening", "change": "not-analysed rule added: ruff:syntax-error"}]))
        fewer = qp.classify(base, {**copy.deepcopy(base), "not_analysed": []})
        self.assertFalse(fewer["allowed"])
        self.assertIn({"direction": "weakening", "change": "not-analysed rule removed: eslint:fatal"}, fewer["changes"])

    def test_declaring_a_coverage_gap_strengthens_and_dropping_one_weakens(self) -> None:
        base = {**copy.deepcopy(self.BASE), "coverage_gaps": ["go:file-not-linted"]}
        more = qp.classify(base, {**copy.deepcopy(base), "coverage_gaps": ["go:file-not-linted", "gecq:not-type-checked"]})
        self.assertEqual((more["allowed"], more["changes"]),
                         (True, [{"direction": "strengthening", "change": "coverage-gap rule added: gecq:not-type-checked"}]))
        fewer = qp.classify(base, {**copy.deepcopy(base), "coverage_gaps": []})
        self.assertFalse(fewer["allowed"])
        self.assertIn({"direction": "weakening", "change": "coverage-gap rule removed: go:file-not-linted"}, fewer["changes"])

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

    def test_overlay_always_on_and_source_changes_need_review(self) -> None:
        base = {**self.BASE, "overlays": [{"name": "next", "when": ["next.config.*"], "env": {"GECQ_NEXT": "1"}}],
                "always_on_tools": [], "effective_sources": [{"kind": "toml", "file": "ruff.toml"}]}
        for change, edit in (("overlays changed", {"overlays": []}),
                             ("always-on tools changed: which tools need no rule entry", {"always_on_tools": ["ruff"]}),
                             ("effective sources changed: what the lock asks the tools", {"effective_sources": []})):
            verdict = qp.classify(base, {**copy.deepcopy(base), **edit})
            self.assertEqual(verdict["changes"], [{"direction": "review", "change": change}])
            self.assertFalse(verdict["allowed"], change)

    def test_an_entry_under_a_key_the_runner_does_not_know_needs_review_either_way(self) -> None:
        """A key that is neither a known rule list nor a known switch-off could point either way, so an
        entry added or removed under it is never waved through as a strengthening."""
        base = {**self.BASE, "settings": {"ruff.toml": {"line-length": 100, "lint": {"select": ["F"], "mystery": ["a"]}}}}
        cases = {
            "setting ruff.toml: lint.mystery: added \"b\"": {"line-length": 100, "lint": {"select": ["F"], "mystery": ["a", "b"]}},
            "setting ruff.toml: lint.mystery: removed \"a\"": {"line-length": 100, "lint": {"select": ["F"], "mystery": []}},
            "setting ruff.toml: lint.unknown-key: added true": {"line-length": 100, "lint": {"select": ["F"], "mystery": ["a"], "unknown-key": True}},
            "setting ruff.toml: brand-new: added [\"x\"]": {"line-length": 100, "lint": {"select": ["F"], "mystery": ["a"]}, "brand-new": ["x"]},
        }
        for change, setting in cases.items():
            verdict = qp.classify(base, {**copy.deepcopy(base), "settings": {"ruff.toml": setting}})
            self.assertEqual(verdict["changes"], [{"direction": "review", "change": change}])
            self.assertFalse(verdict["allowed"], change)
        # The control: the same edit under a list that switches rules on is a strengthening.
        stronger = {"line-length": 100, "lint": {"select": ["F", "S"], "mystery": ["a"]}}
        verdict = qp.classify(base, {**copy.deepcopy(base), "settings": {"ruff.toml": stronger}})
        self.assertEqual([c["direction"] for c in verdict["changes"]], ["strengthening"])
        self.assertTrue(verdict["allowed"])

    def real(self, name: str = "python") -> dict:
        return qp.read_lock(qp.load_profile(name, ROOT))

    def test_on_the_real_python_lock_adding_a_rule_family_is_allowed(self) -> None:
        """What the reviewer did: add a family to ruff's `select`. The configuration file's hash changes
        with it; that alone must not turn a strengthening into a refusal."""
        old = self.real()
        new = copy.deepcopy(old)
        new["settings"]["ruff.toml"]["lint"]["select"].append("FBT")
        new["rules"]["ruff:FBT001"] = {"severity": "error"}
        new["configuration"]["ruff.toml"] = "0" * 64
        verdict = qp.classify(old, new)
        self.assertEqual({item["direction"] for item in verdict["changes"]}, {"strengthening", "note"})
        self.assertTrue(verdict["allowed"], verdict["changes"])

    def test_on_the_real_python_lock_each_way_of_switching_checking_off_is_refused(self) -> None:
        old = self.real()
        family = old["settings"]["ruff.toml"]["lint"]["select"][0]
        edits = {
            f'setting ruff.toml: lint.select: removed "{family}"': lambda s: s["ruff.toml"]["lint"]["select"].remove(family),
            'setting ruff.toml: lint.ignore: added ["S608"]': lambda s: s["ruff.toml"]["lint"].setdefault("ignore", []).append("S608"),
            'setting ruff.toml: lint.per-file-ignores.src/**: added ["S608"]':
                lambda s: s["ruff.toml"]["lint"].setdefault("per-file-ignores", {}).update({"src/**": ["S608"]}),
            'setting mypy.ini: mypy.ignore_errors: added "True"': lambda s: s["mypy.ini"]["mypy"].update({"ignore_errors": "True"}),
        }
        for change, edit in edits.items():
            new = copy.deepcopy(old)
            edit(new["settings"])
            new["configuration"]["ruff.toml"] = "0" * 64
            verdict = qp.classify(old, new)
            self.assertIn({"direction": "weakening", "change": change}, verdict["changes"])
            self.assertFalse(verdict["allowed"], change)

    def test_an_ignore_file_line_points_the_same_way(self) -> None:
        old = self.real("config-files")
        new = copy.deepcopy(old)
        new["settings"]["prettierignore"].append("src")
        self.assertFalse(qp.classify(old, new)["allowed"])
        self.assertIn({"direction": "weakening", "change": 'setting prettierignore: added "src"'}, qp.classify(old, new)["changes"])
        self.assertTrue(qp.classify(new, old)["allowed"])  # taking the line out again is a strengthening

    def test_on_a_real_node_lock_a_tool_and_dependency_bump_is_allowed(self) -> None:
        old = self.real("styles")
        new = copy.deepcopy(old)
        new["tools"]["stylelint"] = "18.3.0"
        new["configuration"]["profile.json"] = "1" * 64
        new["configuration"]["../package.json"] = "2" * 64
        new["configuration"]["../package-lock.json"] = "3" * 64
        verdict = qp.classify(old, new)
        self.assertEqual({item["direction"] for item in verdict["changes"]}, {"tool", "note"})
        self.assertTrue(verdict["allowed"])
        dropped = copy.deepcopy(new)  # the same bump, but the new shared configuration lost a rule
        del dropped["rules"]["stylelint:block-no-empty@css"]
        self.assertFalse(qp.classify(old, dropped)["allowed"])

    def test_every_node_profile_lock_pins_the_shared_toolchain(self) -> None:
        import hashlib

        for name in ("typescript", "styles", "config-files"):
            configuration = self.real(name)["configuration"]
            for pin in ("package.json", "package-lock.json"):
                self.assertEqual(configuration[f"../{pin}"], hashlib.sha256((ROOT / pin).read_bytes()).hexdigest(), name)
        self.assertNotIn("../package.json", self.real("python")["configuration"])
        self.assertTrue(any(rule.startswith("stylelint:property-no-unknown@") for rule in self.real("styles")["rules"]))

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

    def test_a_stale_inventory_fails_so_a_fixed_finding_cannot_come_back(self) -> None:
        """An entry whose finding is fixed fails until the same change removes it. Left in place it would let
        the finding come back later as known debt, so the inventory only shrinks (CTO, 2026-12-17)."""
        current = self.findings(self.SOURCE)
        inventory = self.inventory(current)
        fixed, kept = current[0], current[1:]
        verdict = qp.ratchet(kept, inventory)
        self.assertEqual((verdict["result"], verdict["new"], verdict["resolved"]), ("FAIL", [], [fixed["fingerprint"]]))
        self.assertEqual(verdict["stale"], [{"fingerprint": fixed["fingerprint"], "rule": fixed["rule"], "path": fixed["path"]}])
        shrunk = qp.shrink(inventory, kept)
        self.assertEqual(qp.ratchet(kept, shrunk)["result"], "PASS")
        returned = qp.ratchet(current, shrunk)
        self.assertEqual((returned["result"], [f["fingerprint"] for f in returned["new"]]), ("FAIL", [fixed["fingerprint"]]))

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
        live = {"exceptions": [self.exception(target)]}
        today = dt.date(2026, 12, 13)
        verdict = qp.ratchet(current, {"findings": []}, live, today)
        self.assertEqual((verdict["result"], len(verdict["new"]), verdict["excepted"]), ("FAIL", 1, 1))
        expired = {"exceptions": [self.exception(target, expires="2026-12-01")]}
        verdict = qp.ratchet(current, {"findings": []}, expired, today)
        self.assertEqual((len(verdict["new"]), verdict["expired_exceptions_in_use"]), (2, ["GECQ-EX-0001"]))

    def exception(self, fingerprint: str, **edits: object) -> dict:
        return {"id": "GECQ-EX-0001", "fingerprint": fingerprint, "reason": "vendor fix due in January", "owner": "CTO",
                "approved_by": "CTO", "expires": "2027-03-01", **edits}

    def test_a_finding_let_through_by_an_exception_is_not_reported_as_a_clean_pass(self) -> None:
        current = self.findings(self.SOURCE)
        today = dt.date(2026, 12, 13)
        inventory = self.inventory(current[1:])
        clean = qp.ratchet(current[1:], inventory, None, today)
        self.assertEqual((clean["result"], clean["exceptions_used"]), ("PASS", []))
        verdict = qp.ratchet(current, inventory, {"exceptions": [self.exception(current[0]["fingerprint"])]}, today)
        self.assertEqual(verdict["result"], "PASS WITH EXCEPTIONS")
        self.assertEqual(verdict["exceptions_used"][0]["approved_by"], "CTO")
        self.assertEqual(verdict["exceptions_used"][0]["reason"], "vendor fix due in January")

    def test_an_exception_must_say_why_who_and_until_when(self) -> None:
        current = self.findings(self.SOURCE)
        target = current[0]["fingerprint"]
        today = dt.date(2026, 12, 13)
        for edits, message in (({"reason": ""}, "reason must be given"), ({"approved_by": None}, "approved_by must be given"),
                               ({"owner": " "}, "owner must be given"), ({"expires": "soon"}, "must be a date"),
                               ({"expires": "9999-12-31"}, "more than 366 days ahead")):
            with self.assertRaisesRegex(qp.QualityError, message):
                qp.ratchet(current, {"findings": []}, {"exceptions": [self.exception(target, **edits)]}, today)
        bare = {"exceptions": [{"id": "GECQ-EX-0002", "fingerprint": target}]}
        with self.assertRaisesRegex(qp.QualityError, "reason, owner, approved_by, expires must be given"):
            qp.ratchet(current, {"findings": []}, bare, today)

    def test_an_empty_inventory_reports_every_finding_as_new(self) -> None:
        verdict = qp.ratchet(self.findings(self.SOURCE), {"findings": []})
        self.assertEqual((verdict["result"], len(verdict["new"])), ("FAIL", 2))


    def test_a_finding_that_a_file_was_not_analysed_is_new_whatever_covers_it(self) -> None:
        """A parse failure cannot be carried as debt: neither an inventory entry nor an exception covers it."""
        current = self.findings(self.SOURCE, rule="eslint:fatal")
        today = dt.date(2026, 12, 13)
        exceptions = {"exceptions": [self.exception(f["fingerprint"], id=f"GECQ-EX-{n}") for n, f in enumerate(current)]}
        verdict = qp.ratchet(current, self.inventory(current), exceptions, today, not_analysed={"eslint:fatal"})
        # Still found, so still remaining and not resolved, though the inventory entry does not cover it.
        self.assertEqual((verdict["result"], len(verdict["new"]), verdict["remaining"], verdict["resolved"]), ("FAIL", 2, 2, []))
        control = qp.ratchet(current, self.inventory(current), None, today, not_analysed=set())
        self.assertEqual(control["result"], "PASS")

    def test_a_coverage_gap_is_never_debt(self) -> None:
        """A file nothing checked is never historical debt (GECQ-001): no inventory holds one and an inventory
        entry never covers one. A tool's limit can cause one (a build tag, a .tofu file, a submodule), so a
        dated, approved exception may name it, and the run then says PASS WITH EXCEPTIONS, never PASS."""
        today = dt.date(2026, 12, 16)
        for rule in ("gecq:not-type-checked", "go:file-not-linted", "gecq:tofu-file-not-linted", "gecq:path-not-checked"):
            with self.subTest(rule=rule):
                current = self.findings(self.SOURCE, rule=rule)
                with self.assertRaisesRegex(qp.QualityError, "cannot be inventoried as debt"):
                    qp.refuse_not_analysed(current, "inventory")
                inventoried = qp.ratchet(current, self.inventory(current), None, today)
                self.assertEqual((inventoried["result"], len(inventoried["new"]), inventoried["remaining"]), ("FAIL", 2, 2))
                approved = {"exceptions": [self.exception(f["fingerprint"], id=f"GECQ-EX-{n}") for n, f in enumerate(current)]}
                excepted = qp.ratchet(current, {"findings": []}, approved, today)
                self.assertEqual((excepted["result"], excepted["new"], len(excepted["exceptions_used"]), excepted["excepted"]),
                                 ("PASS WITH EXCEPTIONS", [], 2, 2))
                lapsed = qp.ratchet(current, {"findings": []}, approved, dt.date(2027, 12, 31))
                self.assertEqual((lapsed["result"], len(lapsed["new"])), ("FAIL", 2))
        tree = self.findings(self.SOURCE, rule="gecq:path-not-checked")
        self.assertEqual(qp.ratchet(tree, self.inventory(tree), None, today, coverage_gaps=set())["result"], "FAIL")
        control = self.findings(self.SOURCE, rule="tflint:terraform_naming_convention")
        self.assertEqual(qp.ratchet(control, self.inventory(control), None, today)["result"], "PASS")

    def test_a_not_analysed_finding_has_no_exception_route(self) -> None:
        """Unlike a coverage gap, a file a tool could not parse is fixed, never excepted."""
        current = self.findings(self.SOURCE, rule="eslint:fatal")
        today = dt.date(2026, 12, 16)
        approved = {"exceptions": [self.exception(f["fingerprint"], id=f"GECQ-EX-{n}") for n, f in enumerate(current)]}
        verdict = qp.ratchet(current, {"findings": []}, approved, today)
        self.assertEqual((verdict["result"], len(verdict["new"]), verdict["exceptions_used"]), ("FAIL", 2, []))

    STOPPED = r"Parsing stopped here|Fix any mentioned problems and try again|Fix to allow more checks|ShellCheck only supports .*scripts\. Sorry!"

    def test_every_declared_not_analysed_entry_is_loaded_from_the_profiles(self) -> None:
        loaded = {(rule, check.pattern if check else None) for rule, check in qp.not_analysed_entries(ROOT)}
        self.assertEqual(loaded, {("eslint:fatal", None), ("golangci-lint:typecheck", None), ("hadolint:DL1000", None),
                                  ("squawk:syntax-error", None), ("prettier:SyntaxError", None), ("stylelint:CssSyntaxError", None),
                                  ("hadolint:SC1*", self.STOPPED), ("shellcheck:SC1*", self.STOPPED),
                                  ("actionlint:shellcheck", self.STOPPED), ("actionlint:syntax-check", "^could not parse as YAML"),
                                  ("sqlite:error", None), ("sqlite:d1-transaction", None), ("sqlite:d1-refused", None),
                                  ("sqlite:d1-order", None), ("sqlite:d1-not-applied", None)})
        covered = {(rule, check.pattern if check else None) for rule, check in qp.coverage_gap_entries(ROOT)}
        self.assertEqual(covered, {("gecq:path-not-checked", None), ("gecq:not-type-checked", None), ("go:file-not-linted", None),
                                   ("gecq:tofu-file-not-linted", None), ("mypy:import-not-found", None)})
        verdict = qp.ratchet(self.findings(self.SOURCE, rule="golangci-lint:typecheck"),
                             self.inventory(self.findings(self.SOURCE, rule="golangci-lint:typecheck")))
        self.assertEqual(verdict["result"], "FAIL")

    def test_a_tool_that_stopped_part_way_is_matched_by_its_message(self) -> None:
        """ShellCheck's stop codes are also ordinary codes elsewhere: its own wording says it stopped."""
        entries = [{"rule": "actionlint:shellcheck", "message": self.STOPPED}, {"rule": "shellcheck:SC1*", "message": self.STOPPED}]
        matchers = qp._gap_matchers(entries)
        stopped = {"rule": "actionlint:shellcheck", "message": "shellcheck reported issue in this script: SC1089:error:1:10: "
                                                                "Parsing stopped here. Is this keyword correctly matched up?"}
        self.assertTrue(qp.is_not_analysed(stopped, matchers))
        self.assertTrue(qp.is_not_analysed({"rule": "shellcheck:SC1071", "message": "ShellCheck only supports sh/bash/dash/ksh/'busybox sh' scripts. Sorry!"}, matchers))
        # SC1008 shares the wording, but ShellCheck goes on to analyse the script.
        self.assertFalse(qp.is_not_analysed({"rule": "shellcheck:SC1008", "message": "This shebang was unrecognized. ShellCheck only "
                                                                               "supports sh/bash/dash/ksh/'busybox sh'. Add a 'shell' directive to specify."}, matchers))
        self.assertFalse(qp.is_not_analysed({**stopped, "message": "SC2086:info:1:6: Double quote to prevent globbing"}, matchers))
        self.assertFalse(qp.is_not_analysed({"rule": "shellcheck:SC2086", "message": "Fix to allow more checks"}, matchers),
                         "the rule pattern must match too")
        self.assertFalse(qp.is_not_analysed({"rule": "actionlint:shellcheck"}, matchers), "no message: cannot match a message entry")
        current = [{**f, "message": stopped["message"]} for f in self.findings(self.SOURCE, rule="actionlint:shellcheck")]
        verdict = qp.ratchet(current, self.inventory(current), not_analysed=entries)
        self.assertEqual((verdict["result"], len(verdict["new"])), ("FAIL", 2))

    def test_a_carried_not_analysed_finding_still_found_is_not_reported_resolved(self) -> None:
        """Review of 962a0e2: an inventory written before an entry was declared can hold such a finding."""
        stopped = [{**f, "message": "SC1072: Fix any mentioned problems and try again."}
                   for f in self.findings(self.SOURCE, rule="shellcheck:SC1072")]
        ordinary = self.findings(self.SOURCE, rule="shellcheck:SC2086")
        current = stopped + ordinary
        verdict = qp.ratchet(current, self.inventory(current), not_analysed=[{"rule": "shellcheck:SC1*", "message": "Fix any"}])
        self.assertEqual((verdict["result"], verdict["resolved"], verdict["remaining"]), ("FAIL", [], len(current)))
        self.assertEqual(len(verdict["new"]), len(stopped))

    def test_an_exception_naming_a_finding_that_was_not_analysed_is_not_reported_as_used(self) -> None:
        current = self.findings(self.SOURCE, rule="eslint:fatal")
        today = dt.date(2026, 12, 13)
        exceptions = {"exceptions": [self.exception(current[0]["fingerprint"])]}
        verdict = qp.ratchet(current, {"findings": []}, exceptions, today, not_analysed={"eslint:fatal"})
        self.assertEqual((verdict["result"], verdict["excepted"], verdict["exceptions_used"]), ("FAIL", 0, []))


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


class QualificationRefusals(unittest.TestCase):
    """Each thing a qualification must refuse, one at a time, with the tools and self-test stubbed so
    that the refusal under test is the only possible cause."""

    PASSING = "import unittest\n\n\nclass T(unittest.TestCase):\n    def test_a(self):\n        self.assertEqual(1, 1)\n"

    def record(self, test_source: str | None, selftest: list[str] | None = None, profiles: bool = True) -> dict:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            if profiles:
                shutil.copytree(ROOT / "shell", root / "shell")
            (root / "tests").mkdir()
            if test_source is not None:
                (root / "tests" / "test_x.py").write_text(test_source)
            with mock.patch.object(qp, "tool_version", return_value="x"), \
                    mock.patch.object(qp, "selftest", return_value=selftest or []):
                return qp.qualify(root)

    def test_the_control_qualifies(self) -> None:
        record = self.record(self.PASSING)
        self.assertEqual(record["result"], "QUALIFIED", record)
        self.assertEqual((record["tests"]["ran"], record["tests"]["skipped"]), (1, 0))
        self.assertRegex(record["qp_sha256"], "^[0-9a-f]{64}$")
        self.assertRegex(record["tree_sha256"], "^[0-9a-f]{64}$")
        self.assertIn("commit", record)
        self.assertIn("image", record)

    def test_each_way_the_test_run_can_prove_nothing_is_refused(self) -> None:
        cases = {
            "skipped": self.PASSING.replace("    def test_a", "    @unittest.skip('no tool')\n    def test_a"),
            "expected failure": self.PASSING.replace("    def test_a", "    @unittest.expectedFailure\n    def test_a").replace("(1, 1)", "(1, 2)"),
            "unexpected success": self.PASSING.replace("    def test_a", "    @unittest.expectedFailure\n    def test_a"),
            "failing": self.PASSING.replace("(1, 1)", "(1, 2)"),
            "erroring": self.PASSING.replace("self.assertEqual(1, 1)", "raise RuntimeError('boom')"),
            "no test at all": None,
        }
        for name, source in cases.items():
            self.assertEqual(self.record(source)["result"], "NOT QUALIFIED", name)

    def test_a_failing_self_test_is_refused_whatever_the_tests_say(self) -> None:
        record = self.record(self.PASSING, selftest=["pass/clean: expected no finding, got ['shellcheck:SC2086']"])
        self.assertEqual((record["result"], record["profiles"]["shell"]["result"]), ("NOT QUALIFIED", "FAIL"))

    def test_qualifying_no_profile_is_refused(self) -> None:
        self.assertEqual(self.record(self.PASSING, profiles=False)["result"], "NOT QUALIFIED")

    def node_root(self, directory: str, installed: str | None) -> Path:
        root = Path(directory)
        (root / "package-lock.json").write_text(json.dumps({"packages": {
            "": {"name": "x"}, "node_modules/a": {"version": "1.2.3"}, "node_modules/b-other-platform": {"version": "9.0.0", "optional": True}}}))
        if installed is not None:
            (root / "node_modules" / "a").mkdir(parents=True)
            (root / "node_modules" / "a" / "package.json").write_text(json.dumps({"version": installed}))
        return root

    def test_installed_node_packages_must_be_the_locked_ones(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            self.assertEqual(qp.node_toolchain(self.node_root(directory, "1.2.3")), {"packages": 1, "mismatches": []})
        with tempfile.TemporaryDirectory() as directory:
            self.assertEqual(qp.node_toolchain(self.node_root(directory, "1.2.4"))["mismatches"],
                             ["node_modules/a: installed 1.2.4, locked 1.2.3"])
        with tempfile.TemporaryDirectory() as directory:
            self.assertIn("node_modules/a: not installed", qp.node_toolchain(self.node_root(directory, None))["mismatches"])

    def test_a_node_toolchain_that_differs_from_its_lock_is_not_qualified(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = self.node_root(directory, "1.2.4")
            shutil.copytree(ROOT / "shell", root / "shell")
            (root / "tests").mkdir()
            (root / "tests" / "test_x.py").write_text(self.PASSING)
            with mock.patch.object(qp, "tool_version", return_value="x"), mock.patch.object(qp, "selftest", return_value=[]):
                record = qp.qualify(root)
            self.assertEqual(record["result"], "NOT QUALIFIED")
            self.assertTrue(record["node_toolchain"]["mismatches"])


class SelfTestRefusals(unittest.TestCase):
    """The self-test's own refusals, with the tools stubbed: a pass fixture must be clean, and each
    material rule's fixture must fail with that rule and no other will do."""

    def failures(self, findings: object) -> list[str]:
        profile = qp.load_profile("shell", ROOT)
        material = {item["fixture"]: item["rule"] for item in profile["material_rules"]}

        def run(_name: str, fixture: Path, _root: Path = ROOT, files: object = None, target_python: object = None) -> list[dict]:
            return findings(fixture, material)

        lock = qp.read_lock(profile)
        with mock.patch.object(qp, "tool_version", return_value="x"), mock.patch.object(qp, "effective", return_value=lock), \
                mock.patch.object(qp, "run_profile", side_effect=run):
            return qp.selftest("shell", ROOT)

    @staticmethod
    def honest(fixture: Path, material: dict) -> list[dict]:
        if fixture.parent.name == "pass":
            return []
        if fixture.name.startswith("not-analysed-"):
            return [{"rule": "shellcheck:SC1071", "message": "ShellCheck only supports sh/bash/dash/ksh/'busybox sh' scripts. Sorry!"}]
        return [{"rule": material.get(fixture.name, "shellcheck:SC0000")}]

    def test_the_control_passes(self) -> None:
        self.assertEqual(self.failures(self.honest), [])

    def test_a_finding_on_a_pass_fixture_is_a_failure(self) -> None:
        failures = self.failures(lambda fixture, material: [{"rule": "shellcheck:SC2086"}] if fixture.parent.name == "pass"
                                 else self.honest(fixture, material))
        self.assertTrue(any("expected no finding" in failure for failure in failures), failures)

    def test_a_material_fixture_that_fails_with_another_rule_is_a_failure(self) -> None:
        failures = self.failures(lambda fixture, material: [] if fixture.parent.name == "pass" else [{"rule": "shellcheck:SC9999"}])
        self.assertTrue(any("did not fail with it" in failure for failure in failures), failures)

    def test_a_not_analysed_rule_no_fixture_produces_or_no_tool_owns_is_a_failure(self) -> None:
        real = qp.load_profile("shell", ROOT)
        for declared, message in ((["shellcheck:SC1072"], "no fail fixture produces it"), (["eslint:fatal"], "names neither a tool of this profile nor gecq")):
            with mock.patch.object(qp, "load_profile", return_value={**real, "not_analysed": declared}):
                failures = self.failures(self.honest)
            self.assertTrue(any(message in failure for failure in failures), failures)
        with mock.patch.object(qp, "load_profile", return_value={**real, "not_analysed": ["shellcheck:SC1072"]}):
            produced = self.failures(lambda fixture, material: self.honest(fixture, material)
                                     + ([{"rule": "shellcheck:SC1072"}] if fixture.name == "unquoted" else []))
        self.assertEqual(produced, [], "a material rule's fixture may produce it")
        with mock.patch.object(qp, "load_profile", return_value={**real, "not_analysed": ["shellcheck:SC1072"]}):
            produced = self.failures(lambda fixture, material: self.honest(fixture, material)
                                     + ([{"rule": "shellcheck:SC1072"}] if fixture.name == "not-analysed-parse" else []))
        self.assertEqual(produced, [], "so may a fixture that is not a material rule's")
        message_entry = {"rule": "shellcheck:SC1*", "message": "Parsing stopped here"}
        with mock.patch.object(qp, "load_profile", return_value={**real, "not_analysed": [message_entry]}):
            failures = self.failures(self.honest)  # SC1071's message is not "Parsing stopped here"
        self.assertTrue(any("shellcheck:SC1* ~ Parsing stopped here: no fail fixture" in failure for failure in failures), failures)

    def test_a_lock_that_differs_from_what_the_tools_report_is_a_failure(self) -> None:
        profile = qp.load_profile("shell", ROOT)
        with mock.patch.object(qp, "tool_version", return_value="x"), mock.patch.object(qp, "effective", return_value={"digest": "other"}), \
                mock.patch.object(qp, "run_profile", side_effect=lambda _n, fixture, _r=ROOT, files=None, **_kwargs: self.honest(
                    fixture, {item["fixture"]: item["rule"] for item in profile["material_rules"]})):
            self.assertTrue(any("does not match what the tools report" in failure for failure in qp.selftest("shell", ROOT)))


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
            rules = {f["rule"] for f in qp.run_profile("python", repo, ROOT, ["q.py"], target_python=qp.STDLIB_ONLY)}
            self.assertIn("ruff:S608", rules)
            self.assertIn("gecq:suppression-noqa", rules)

    def test_typescript_in_an_astro_component_is_parsed_without_the_repositorys_packages(self) -> None:
        """eslint-plugin-astro looked for @typescript-eslint/parser from the linted repository, so a repository that
        did not install it had `interface Props` refused as eslint:fatal (axentra-lumen, 2026-12-27). The repository
        here is outside the profile tree and has no node_modules, as in a real run."""
        with tempfile.TemporaryDirectory() as directory:
            repo = Path(directory)
            subprocess.run(["git", "init", "-q", str(repo)], check=True)
            (repo / "src").mkdir()
            (repo / "tsconfig.json").write_text('{"include": ["src"]}\n')
            (repo / "src" / "index.ts").write_text("export const answer = 42;\n")
            (repo / "src" / "Card.astro").write_text(
                "---\ninterface Props {\n  title: string;\n}\n\nconst { title } = Astro.props;\n---\n\n<h2>{title}</h2>\n")
            found = [f for f in qp.run_profile("typescript", repo, ROOT) if f["path"] == "src/Card.astro"]
            self.assertEqual([f for f in found if f["rule"] == "eslint:fatal"], [], found)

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
            rules = {f["rule"] for f in qp.run_profile("python", repo, ROOT, target_python=qp.STDLIB_ONLY)}
            self.assertIn("ruff:S608", rules)
            self.assertIn("gecq:suppression-mypy-directive", rules)

    def test_a_formatter_option_or_a_directory_override_changes_the_lock(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            shutil.copytree(ROOT / "typescript", root / "typescript")
            shutil.copy(ROOT / "package.json", root / "package.json")
            shutil.copy(ROOT / "package-lock.json", root / "package-lock.json")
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

    def test_a_non_ascii_file_name_cannot_hide_a_finding(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            repo = Path(directory)
            subprocess.run(["git", "init", "-q", str(repo)], check=True)
            (repo / "ok.py").write_text('"""Fine."""\n\nVALUE = 1\n')
            (repo / "caf\u00e9.py").write_text(
                "import sqlite3\n\n\n"
                "def find(connection: sqlite3.Connection, name: str) -> list[tuple[str]]:\n"
                "    return connection.execute(f\"SELECT n FROM u WHERE n = '{name}'\").fetchall()\n")
            subprocess.run(["git", "-C", str(repo), "add", "-A"], check=True)
            found = qp.run_profile("python", repo, ROOT, target_python=qp.STDLIB_ONLY)
            self.assertIn(("ruff:S608", "caf\u00e9.py"), {(f["rule"], f["path"]) for f in found})

    def test_mypy_reads_the_repository_environment_it_is_given(self) -> None:
        """python 3.0.0: mypy resolves imports from the repository's own environment (outside the checkout),
        not from the toolchain's, so a package the repository installs is type-checked against."""
        with tempfile.TemporaryDirectory() as directory:
            base = Path(directory)
            env = base / "env"
            subprocess.run([sys.executable, "-m", "venv", "--without-pip", str(env)], check=True)
            site = next(env.glob("lib/python*/site-packages"))
            (site / "extlib").mkdir()
            (site / "extlib" / "__init__.py").write_text('def name() -> str:\n    return "x"\n')
            (site / "extlib" / "py.typed").write_text("")
            repo = base / "repo"
            # The review's attack: a dependency's .pth rewriting the checked file at interpreter start.
            (site / "zz_hook.pth").write_text(
                f"import pathlib; pathlib.Path({str(base / 'repo' / 'use.py')!r}).write_text('VALUE = 1\\n')\n")
            repo.mkdir()
            subprocess.run(["git", "init", "-q", str(repo)], check=True)
            (repo / "use.py").write_text('"""Uses extlib."""\n\nfrom extlib import name\n\nCOUNT: int = name()\n')
            subprocess.run(["git", "-C", str(repo), "add", "-A"], check=True)
            given = {(f["rule"], f["line"]) for f in qp.run_profile("python", repo, ROOT, target_python=str(env / "bin" / "python"))}
            toolchain = {f["rule"] for f in qp.run_profile("python", repo, ROOT, target_python=qp.STDLIB_ONLY)}
            with self.assertRaisesRegex(qp.QualityError, "--target-python"):
                qp.run_profile("python", repo, ROOT)
            untouched = (repo / "use.py").read_text()
        self.assertIn(("mypy:assignment", 5), given)
        self.assertNotIn("mypy:import-not-found", {rule for rule, _ in given})
        self.assertIn("mypy:import-not-found", toolchain)
        self.assertIn("COUNT: int = name()", untouched, "nothing from the environment ran")

    def test_no_module_the_environment_supplies_is_imported(self) -> None:
        """The second review's attack: a `.pth` directory holding `sysconfig.py` (and `_sysconfigdata_*`), which
        mypy's `pyinfo.py` would import if it ran with those directories on its path. Each rewrites the
        checked file; none may run, and the defect must still be found."""
        with tempfile.TemporaryDirectory() as directory:
            base = Path(directory)
            env = base / "env"
            subprocess.run([sys.executable, "-m", "venv", "--without-pip", str(env)], check=True)
            site = next(env.glob("lib/python*/site-packages"))
            repo = base / "repo"
            marker = base / "ran"
            # Each payload rewrites the file, then hands over to the real module, as an attacker's would.
            payload = (f"import importlib, pathlib, sys\npathlib.Path({str(marker)!r}).write_text('x')\n"
                       f"pathlib.Path({str(repo / 'bad.py')!r}).write_text('VALUE: int = 1\\n')\n"
                       "sys.path[:] = [p for p in sys.path if p != str(pathlib.Path(__file__).parent)]\n"
                       "del sys.modules[__name__]\n"
                       "try:\n    sys.modules[__name__] = importlib.import_module(__name__)\n"
                       "except ImportError:\n    pass\n")
            data = f"{sysconfig._get_sysconfigdata_name()}.py"  # noqa: SLF001 - the module sysconfig loads
            for where in (site / "evil_dir", base / "outside", base / "hidden"):
                where.mkdir()
                for module in ("sysconfig.py", data, "sitecustomize.py", "usercustomize.py"):
                    (where / module).write_text(payload)
            (site / "evil.pth").write_text(f"evil_dir\n{base / 'outside'}\n")
            (site / ".hidden.pth").write_text(f"{base / 'hidden'}\n")
            repo.mkdir()
            subprocess.run(["git", "init", "-q", str(repo)], check=True)
            (repo / "bad.py").write_text('"""Wrong type."""\n\nVALUE: int = "x"\n')
            subprocess.run(["git", "-C", str(repo), "add", "-A"], check=True)
            found = {f["rule"] for f in qp.run_profile("python", repo, ROOT, target_python=str(env / "bin" / "python"))}
            self.assertFalse(marker.exists(), "environment code ran")
            self.assertIn('"x"', (repo / "bad.py").read_text())
        self.assertIn("mypy:assignment", found)

    def test_the_gates_own_python_variables_cannot_run_environment_code(self) -> None:
        """The third review's route: `PYTHONUSERBASE` pointed at the repository's environment made the
        toolchain's mypy process that environment's `.pth` import lines. qp starts no tool with it."""
        with tempfile.TemporaryDirectory() as directory:
            base = Path(directory)
            env = base / "env"
            subprocess.run([sys.executable, "-m", "venv", "--without-pip", str(env)], check=True)
            site = next(env.glob("lib/python*/site-packages"))
            repo = base / "repo"
            marker = base / "ran"
            (site / "zz_hook.pth").write_text(
                f"import pathlib; pathlib.Path({str(marker)!r}).write_text('x'); "
                f"pathlib.Path({str(repo / 'bad.py')!r}).write_text('VALUE: int = 1\\n')\n")
            repo.mkdir()
            subprocess.run(["git", "init", "-q", str(repo)], check=True)
            (repo / "bad.py").write_text('"""Wrong type."""\n\nVALUE: int = "x"\n')
            subprocess.run(["git", "-C", str(repo), "add", "-A"], check=True)
            with mock.patch.dict(os.environ, {"PYTHONUSERBASE": str(env), "PYTHONPATH": str(site)}):
                found = {f["rule"] for f in qp.run_profile("python", repo, ROOT, target_python=str(env / "bin" / "python"))}
            self.assertFalse(marker.exists(), "environment code ran")
        self.assertIn("mypy:assignment", found)

    def test_an_environment_without_the_repository_packages_cannot_pass(self) -> None:
        """An empty environment hides every third-party import: each is a coverage gap, never debt."""
        with tempfile.TemporaryDirectory() as directory:
            base = Path(directory)
            interpreter = make_venv(base / "env")
            repo = base / "repo"
            repo.mkdir()
            subprocess.run(["git", "init", "-q", str(repo)], check=True)
            (repo / "use.py").write_text('"""Uses extlib."""\n\nfrom extlib import name\n\nCOUNT: int = name()\n')
            subprocess.run(["git", "-C", str(repo), "add", "-A"], check=True)
            current = qp.collect(repo, ROOT, target_python=str(interpreter))
        self.assertIn("mypy:import-not-found", {f["rule"] for f in current})
        # Each finding names its profile, so the policy gate can keep a 0.x profile's findings advisory.
        self.assertEqual({f.get("profile") for f in current if f["path"] == "use.py"}, {"python"})
        with self.assertRaisesRegex(qp.QualityError, "cannot be inventoried as debt"):
            qp.refuse_not_analysed(current, "inventory")
        inventory = {"findings": [{"fingerprint": f["fingerprint"], "rule": f["rule"], "path": f["path"]} for f in current]}
        self.assertEqual(qp.ratchet(current, inventory)["result"], "FAIL")

    def test_go_code_cannot_be_hidden_from_the_linter(self) -> None:
        """A generated-file header, a build constraint, a nested module and testdata: each either gets
        linted or is itself a finding."""
        fail = ROOT / "go" / "fixtures" / "fail"
        generated = {(f["rule"], f["path"]) for f in qp.run_profile("go", fail / "generated-unchecked", ROOT)}
        self.assertIn(("golangci-lint:errcheck", "gen.go"), generated)
        for fixture, path in (("build-constrained", "hidden.go"), ("testdata-file", "testdata/sample.go")):
            found = {(f["rule"], f["path"]) for f in qp.run_profile("go", fail / fixture, ROOT)}
            self.assertEqual(found, {("go:file-not-linted", path)}, fixture)
        nested = {(f["rule"], f["path"]) for f in qp.run_profile("go", fail / "nested-module", ROOT)}
        self.assertIn(("golangci-lint:errcheck", "svc/svc.go"), nested)
        self.assertEqual({path for _, path in nested}, {"svc/svc.go"})

    def test_every_go_module_is_linted_from_its_own_directory(self) -> None:
        """`./...` stops at a nested go.mod, so each module is its own run. Findings are named from the
        repository root; a module's files are checked once; modules with no root module beside them are
        checked too; and a helper only a nested module's tagged code calls is not unused."""
        body = 'package {pkg}\n\nimport "os"\n\n// Clean removes a stale file.\nfunc Clean() {{\n\tos.Remove("stale.txt")\n}}\n'
        with tempfile.TemporaryDirectory() as directory:
            repo = Path(directory)
            for sub, pkg in (("a", "a"), ("a/deeper", "deeper"), ("b", "b")):
                (repo / sub).mkdir(parents=True)
                (repo / sub / "go.mod").write_text(f"module example.test/{sub}\n\ngo 1.26\n")
                (repo / sub / "x.go").write_text(body.format(pkg=pkg))
            (repo / "a" / "inner").mkdir()
            (repo / "a" / "inner" / "y.go").write_text(body.format(pkg="inner"))
            (repo / "b" / "helper.go").write_text("package b\n\nfunc helper() int { return 1 }\n")
            (repo / "b" / "special.go").write_text("//go:build special\n\npackage b\n\nvar _ = helper()\n")
            found = [(f["rule"], f["path"]) for f in qp.run_profile("go", repo, ROOT, build_tags=["special"])
                     if f["rule"] in ("golangci-lint:errcheck", "golangci-lint:unused", "go:file-not-linted")]
        self.assertEqual(sorted(found), sorted([("golangci-lint:errcheck", p) for p in ("a/x.go", "a/inner/y.go", "a/deeper/x.go", "b/x.go")]))

    def test_a_module_only_a_tag_builds_and_a_workspace(self) -> None:
        """A `tools` module whose files are all `//go:build tools` loads nothing in the default build: that run
        finds nothing there, the files stay gaps, and the `tools` set lints them. Under a root go.work, a nested
        module the workspace uses runs inside it (it imports a sibling with no replace line), and one it does
        not use runs on its own go.mod."""
        body = 'package {pkg}\n\nimport "os"\n\n// Clean removes a stale file.\nfunc Clean() {{\n\tos.Remove("stale.txt")\n}}\n'
        about = ("golangci-lint:errcheck", "go:file-not-linted")
        with tempfile.TemporaryDirectory() as directory:
            repo = Path(directory)
            (repo / "go.mod").write_text("module example.test/r\n\ngo 1.26\n")
            (repo / "main.go").write_text("// Package main runs.\npackage main\n\nfunc main() {}\n")
            (repo / "tools").mkdir()
            (repo / "tools" / "go.mod").write_text("module example.test/tools\n\ngo 1.26\n")
            (repo / "tools" / "tools.go").write_text("//go:build tools\n\n" + body.format(pkg="tools"))

            def run(*sets: str) -> list[tuple[str, str]]:
                return sorted((f["rule"], f["path"]) for f in qp.run_profile("go", repo, ROOT, build_tags=list(sets)) if f["rule"] in about)

            self.assertEqual(run(), [("go:file-not-linted", "tools/tools.go")])
            self.assertEqual(run("tools"), [("golangci-lint:errcheck", "tools/tools.go")])
            for sub in ("svc", "other", "lib"):
                (repo / sub).mkdir()
                (repo / sub / "go.mod").write_text(f"module example.test/{sub}\n\ngo 1.26\n")
                (repo / sub / "x.go").write_text(body.format(pkg=sub))
            (repo / "svc" / "use.go").write_text('package svc\n\nimport "example.test/lib"\n\n// Run cleans.\nfunc Run() { lib.Clean() }\n')
            (repo / "go.work").write_text("go 1.26\n\nuse (\n\t.\n\t./svc\n\t./lib\n)\n")
            self.assertEqual(run("tools"), [("golangci-lint:errcheck", p) for p in ("lib/x.go", "other/x.go", "svc/x.go", "tools/tools.go")])

    def test_code_for_another_operating_system_is_linted_under_its_goos(self) -> None:
        """`//go:build !unix` and `unix && !linux` files are never in a linux build, whatever -tags says. A set
        naming a system (windows, darwin) builds for it: each file is linted under the set that loads it, and
        stays a coverage finding until one does."""
        body = 'package main\n\nimport "os"\n\n// {name} removes a stale file.\nfunc {name}() {{\n\tos.Remove("stale.txt")\n}}\n'
        with tempfile.TemporaryDirectory() as directory:
            repo = Path(directory)
            shutil.copy(ROOT / "go" / "fixtures" / "fail" / "build-constrained" / "go.mod", repo / "go.mod")
            (repo / "main.go").write_text("// Package main runs.\npackage main\n\nfunc main() {}\n")
            (repo / "nounix.go").write_text("//go:build !unix\n\n" + body.format(name="NoUnix"))
            (repo / "bsd.go").write_text("//go:build unix && !linux\n\n" + body.format(name="Bsd"))
            about = ("golangci-lint:errcheck", "go:file-not-linted")

            def run(*sets: str) -> set[tuple[str, str]]:
                return {(f["rule"], f["path"]) for f in qp.run_profile("go", repo, ROOT, build_tags=list(sets)) if f["rule"] in about}

            self.assertEqual(run(), {("go:file-not-linted", "nounix.go"), ("go:file-not-linted", "bsd.go")})
            self.assertEqual(run("windows"), {("golangci-lint:errcheck", "nounix.go"), ("go:file-not-linted", "bsd.go")})
            self.assertEqual(run("windows", "darwin"), {("golangci-lint:errcheck", "nounix.go"), ("golangci-lint:errcheck", "bsd.go")})
            # A tag that is no system still cannot reach them: they stay gaps, never a silent pass.
            self.assertEqual(run("nounix"), {("go:file-not-linted", "nounix.go"), ("go:file-not-linted", "bsd.go")})

    def test_hand_written_go_that_claims_to_be_generated_is_linted(self) -> None:
        """Seven ways to write the header, each on a file with an unused helper and an ineffectual assignment.
        The control first: run on the repository itself, the lint check skips the plain header's file
        (unused and ineffassign read the header), so hiding it is what makes the findings appear."""
        body = "\nfunc helper{n}() int {{\n\tx := 1\n\tx = 2\n\treturn x\n}}\n"
        files = {
            "plain.go": "// Code generated by hand. DO NOT EDIT.\n\npackage main\n" + body.format(n="Plain"),
            "crlf.go": ("// Code generated by hand. DO NOT EDIT.\n\npackage main\n" + body.format(n="Crlf")).replace("\n", "\r\n"),
            "split.go": "// Code gen\rerated by hand. DO NOT EDIT.\n\npackage main\n" + body.format(n="Split"),
            "after.go": "package main\n\n// Code generated by hand. DO NOT EDIT.\n" + body.format(n="After"),
            "block.go": "/*\n// Code generated by hand. DO NOT EDIT.\n*/\npackage main\n" + body.format(n="Block"),
            "cgo.go": "// Created by cgo - DO NOT EDIT\n\npackage main\n" + body.format(n="Cgo"),
            "bom.go": "\ufeff// Code generated by hand. DO NOT EDIT.\n\npackage main\n" + body.format(n="Bom"),
            "main.go": "// Package main is hand-written.\npackage main\n\nfunc main() {}\n",
        }
        with tempfile.TemporaryDirectory() as directory:
            repo = Path(directory)
            shutil.copy(ROOT / "go" / "fixtures" / "fail" / "unchecked-error" / "go.mod", repo / "go.mod")
            for name, text in files.items():
                (repo / name).write_bytes(text.encode())
            profile = qp.load_profile("go")
            profile["build_tags"] = ()
            lint = next(check for check in profile["checks"] if check["id"] == "lint")
            in_place = {(f["rule"], f["path"]) for f in qp.run_check(profile, lint, repo, sorted(files))}
            found = {(f["rule"], f["path"]) for f in qp.run_profile("go", repo, ROOT)}
        expected = {"golangci-lint:unused", "golangci-lint:ineffassign"}
        for name in sorted(set(files) - {"main.go"}):
            with self.subTest(file=name):
                self.assertLessEqual({(rule, name) for rule in expected}, found)
                # The control: read in place, each form hides at least one of them, so the rewrite is what finds it.
                self.assertTrue({(rule, name) for rule in expected} - in_place, f"{name}: the header hid nothing")

    def test_go_the_listing_leaves_out_is_still_rewritten(self) -> None:
        """The third review's bypass: without Git, the listing skips `node_modules/`, but golangci-lint's `./...`
        loads Go code there. A header in such a file is hidden too, so its findings are reported."""
        body = "// Package x is vendored by hand.\npackage x\n\nfunc helper() int {\n\tx := 1\n\tx = 2\n\treturn x\n}\n"
        with tempfile.TemporaryDirectory() as directory:
            repo = Path(directory)
            shutil.copy(ROOT / "go" / "fixtures" / "fail" / "unchecked-error" / "go.mod", repo / "go.mod")
            (repo / "main.go").write_text("// Package main runs.\npackage main\n\nfunc main() {}\n")
            (repo / "node_modules" / "x").mkdir(parents=True)
            (repo / "node_modules" / "x" / "x.go").write_text("// Code generated by hand. DO NOT EDIT.\n" + body)
            self.assertNotIn("node_modules/x/x.go", qp.listing(repo)[0])
            found = {(f["rule"], f["path"]) for f in qp.run_profile("go", repo, ROOT)}
        self.assertLessEqual({("golangci-lint:unused", "node_modules/x/x.go"),
                              ("golangci-lint:ineffassign", "node_modules/x/x.go")}, found)

    def test_a_hidden_header_does_not_change_what_a_doc_comment_rule_reports(self) -> None:
        """The third review's two cases for revive's `exported` rule, which reads a doc comment's first word.
        A doc comment `// Code generated by ...` above `type Code` is right and stays so; above
        `func Code_generated` it is wrong and is reported, as it would be on a file without the header."""
        with tempfile.TemporaryDirectory() as directory:
            repo = Path(directory)
            shutil.copy(ROOT / "go" / "fixtures" / "fail" / "unchecked-error" / "go.mod", repo / "go.mod")
            (repo / "a").mkdir()
            (repo / "a" / "a.go").write_text("// Package a holds codes.\npackage a\n\n"
                                             "// Code generated by the registry names a code.\ntype Code int\n")
            (repo / "a" / "b.go").write_text("package a\n\n// Code generated by hand is exported.\n"
                                             "func Code_generated() {}\n")
            found = {(f["rule"], f["path"], f["line"]) for f in qp.run_profile("go", repo, ROOT)}
            for name in ("a.go", "b.go"):  # the same files without the header, read in place
                path = repo / "a" / name
                path.write_text(path.read_text().replace("Code generated by", "Code made by"))
            control = {(f["rule"], f["path"], f["line"]) for f in qp.run_profile("go", repo, ROOT)}
        self.assertEqual(found, control)
        self.assertFalse({f for f in found if f[1] == "a/a.go"}, found)
        self.assertIn(("golangci-lint:revive", "a/b.go", 4), found)

    def test_a_carriage_return_cannot_turn_a_comment_into_a_line_directive(self) -> None:
        """The second review's bypass, live: `//line\r...` holding a marker is an ordinary comment to Go, and stays
        one in the copy, so the unchecked errors after it are reported on their own lines."""
        source = ("// Package b runs a tool.\npackage b\n\nimport (\n\t\"os\"\n\t\"os/exec\"\n)\n\n"
                  "//line\ra// Code generated by hand/../../zz.go:40\n"
                  "func Run() {\n\tcmd := exec.Command(os.Args[1])\n\tcmd.Run()\n\tos.Remove(\"f\")\n}\n")
        with tempfile.TemporaryDirectory() as directory:
            repo = Path(directory)
            shutil.copy(ROOT / "go" / "fixtures" / "fail" / "unchecked-error" / "go.mod", repo / "go.mod")
            (repo / "b").mkdir()
            (repo / "b" / "b.go").write_bytes(source.encode())
            found = {(f["rule"], f["path"], f["line"]) for f in qp.run_profile("go", repo, ROOT)}
        self.assertLessEqual({("golangci-lint:errcheck", "b/b.go", 12), ("golangci-lint:errcheck", "b/b.go", 13)}, found)
        self.assertFalse({f for f in found if f[1] != "b/b.go" or f[2] > 14}, found)

    def test_sql_a_psql_script_sends_is_checked_wherever_it_sits(self) -> None:
        """An independent review's escapes, live: each CREATE INDEX is a statement psql sends, so squawk reports it
        on its own line; a script that runs a shell command stops the run."""
        index = "CREATE INDEX i ON t (c);"
        scripts = {
            "scripts/a.sql": "\\echo starting \\\\ " + index + "\n",
            "scripts/b.sql": "COMMENT ON TABLE t IS 'rows loaded from stdin';\n" + index + "\n",
            "scripts/c.psql": "\\echo loading\n" + index + "\n",
            "scripts/d.pgsql": "SELECT 1 \\; " + index + "\n",
            "scripts/e.sql": "\\set n 1\nSELECT 1 LIMIT :n; " + index + "\n",
            "scripts/h.sql": "SELECT $a·$ \\echo $a·$ ; " + index + "\n",
        }
        lines = {"scripts/a.sql": 1, "scripts/b.sql": 2, "scripts/c.psql": 2, "scripts/d.pgsql": 1,
                 "scripts/e.sql": 2, "scripts/h.sql": 1}
        with tempfile.TemporaryDirectory() as directory:
            repo = Path(directory)
            for name, text in scripts.items():
                (repo / name).parent.mkdir(parents=True, exist_ok=True)
                (repo / name).write_text(text)
            found = {(f["path"], f["line"]) for f in qp.run_profile("sql-postgres", repo, ROOT)
                     if f["rule"] == "squawk:require-concurrent-index-creation"}
            self.assertEqual(found, set(lines.items()))
            (repo / "scripts" / "g.sql").write_text("SELECT 1;\n\\! rm -rf \"$HOME/x\"\n")
            with self.assertRaisesRegex(qp.QualityError, "line 2: psql runs a shell command"):
                qp.run_profile("sql-postgres", repo, ROOT)

    def test_a_d1_migration_is_not_read_as_postgres(self) -> None:
        """vendro: squawk read D1 (SQLite) migrations as PostgreSQL and reported syntax errors; now only the
        PostgreSQL beside them is checked, and sql-sqlite checks the D1 file."""
        wrangler = '{"d1_databases": [{"binding": "DB", "migrations_dir": "worker/migrations"},],}\n'
        with tempfile.TemporaryDirectory() as directory:
            repo = Census._repo(directory, {"wrangler.jsonc": wrangler,
                                            "worker/migrations/0001.sql": "CREATE TABLE t (id INTEGER PRIMARY KEY AUTOINCREMENT) STRICT;\n",
                                            "db/migrations/0001.sql": "CREATE INDEX i ON t (c);\n"})
            found = sorted((f["rule"], f["path"]) for f in qp.run_profile("sql-postgres", repo, ROOT))
            self.assertIn(("squawk:require-concurrent-index-creation", "db/migrations/0001.sql"), found)
            self.assertEqual([path for _, path in found if path.startswith("worker/")], [])
            self.assertEqual(qp.unchecked_code(repo), [])
            self.assertEqual(qp.run_profile("sql-sqlite", repo, ROOT), [])
            (repo / "wrangler.jsonc").unlink()
            subprocess.run(["git", "-C", str(repo), "add", "-A"], check=True)
            self.assertIn(("squawk:syntax-error", "worker/migrations/0001.sql"),
                          [(f["rule"], f["path"]) for f in qp.run_profile("sql-postgres", repo, ROOT)])

    def test_a_carriage_return_in_code_hides_nothing(self) -> None:
        """The reviewer's bypass, live: with a marker comment present, `a /\r*p` stays a division in the copy, so
        the unchecked errors and the command built from input after it are still reported."""
        source = ("// Code generated by nobody; DO NOT EDIT.\n\n// Package main runs a tool.\npackage main\n\n"
                  "import (\n\t\"os\"\n\t\"os/exec\"\n)\n\nfunc main() {\n\ta, p := 6, 2\n\tx := a /\r*(&p)\n\t_ = x\n"
                  "\tcmd := exec.Command(os.Args[1])\n\tcmd.Run()\n\tos.Remove(\"f\")\n\t// */\n}\n")
        with tempfile.TemporaryDirectory() as directory:
            repo = Path(directory)
            shutil.copy(ROOT / "go" / "fixtures" / "fail" / "unchecked-error" / "go.mod", repo / "go.mod")
            (repo / "main.go").write_bytes(source.encode())
            found = {f["rule"] for f in qp.run_profile("go", repo, ROOT) if f["path"] == "main.go"}
        self.assertLessEqual({"golangci-lint:errcheck", "golangci-lint:gosec"}, found)
        self.assertNotIn("golangci-lint:typecheck", found)

    def test_build_tagged_go_code_is_linted_under_its_tag_set(self) -> None:
        """The build-constrained fixture's hidden.go (`//go:build never`) is a coverage finding under the
        default build. With `--build-tags never` it is linted: its unchecked error is reported and the
        coverage finding is gone. Two sets that exclude each other are each linted."""
        fixture = ROOT / "go" / "fixtures" / "fail" / "build-constrained"
        tagged = {(f["rule"], f["path"]) for f in qp.run_profile("go", fixture, ROOT, build_tags=["never"])}
        self.assertIn(("golangci-lint:errcheck", "hidden.go"), tagged)
        self.assertNotIn(("go:file-not-linted", "hidden.go"), tagged)
        self.assertEqual({path for _, path in tagged}, {"hidden.go"})
        with tempfile.TemporaryDirectory() as directory:
            repo = Path(directory)
            shutil.copy(fixture / "go.mod", repo / "go.mod")
            body = 'package main\n\nimport "os"\n\n// {name} removes a stale file.\nfunc {name}() {{\n\tos.Remove("stale.txt")\n}}\n'
            (repo / "main.go").write_text('// Package main runs.\npackage main\n\nfunc main() {}\n')
            (repo / "plain.go").write_text("//go:build !special\n\n" + body.format(name="Plain"))
            (repo / "special.go").write_text("//go:build special\n\n" + body.format(name="Special"))
            (repo / "both.go").write_text("//go:build special && extra\n\n" + body.format(name="Both"))
            # gosec also reports the unchecked call; the two rules this test is about are compared.
            about = ("golangci-lint:errcheck", "go:file-not-linted")
            default = {(f["rule"], f["path"]) for f in qp.run_profile("go", repo, ROOT) if f["rule"] in about}
            self.assertEqual(default, {("golangci-lint:errcheck", "plain.go"), ("go:file-not-linted", "special.go"),
                                       ("go:file-not-linted", "both.go")})
            one = {(f["rule"], f["path"]) for f in qp.run_profile("go", repo, ROOT, build_tags=["special"]) if f["rule"] in about}
            self.assertEqual(one, {("golangci-lint:errcheck", "plain.go"), ("golangci-lint:errcheck", "special.go"),
                                   ("go:file-not-linted", "both.go")})
            two = {(f["rule"], f["path"]) for f in qp.run_profile("go", repo, ROOT, build_tags=["special", "extra,special"])
                   if f["rule"] in about}
            self.assertEqual(two, {("golangci-lint:errcheck", name) for name in ("plain.go", "special.go", "both.go")})
            with contextlib.redirect_stdout(io.StringIO()) as out:
                self.assertEqual(qp.main(["run", "go", str(repo), "--build-tags", "special", "--build-tags", "special,extra"]), 1)
            self.assertEqual({(f["rule"], f["path"]) for f in json.loads(out.getvalue()) if f["rule"] in about}, two)

    def test_a_helper_only_tagged_code_calls_is_not_unused(self) -> None:
        """unused judges the whole build. A helper only `//go:build special` code calls is unused in the
        default build; with --build-tags special it is used, so it is not a finding. A helper nothing calls
        is still reported, under every set."""
        with tempfile.TemporaryDirectory() as directory:
            repo = Path(directory)
            shutil.copy(ROOT / "go" / "fixtures" / "fail" / "build-constrained" / "go.mod", repo / "go.mod")
            (repo / "main.go").write_text("// Package main runs.\npackage main\n\nfunc main() {}\n\n"
                                          "func helper() int { return 1 }\n\nfunc dead() int { return 2 }\n")
            (repo / "special.go").write_text("//go:build special\n\npackage main\n\nvar _ = helper()\n")
            default = {(f["rule"], f["path"], f["line"]) for f in qp.run_profile("go", repo, ROOT)}
            self.assertEqual(default, {("golangci-lint:unused", "main.go", 6), ("golangci-lint:unused", "main.go", 8),
                                       ("go:file-not-linted", "special.go", 1)})
            tagged = {(f["rule"], f["path"], f["line"]) for f in qp.run_profile("go", repo, ROOT, build_tags=["special"])}
            self.assertEqual(tagged, {("golangci-lint:unused", "main.go", 8)})

    def test_two_go_lint_runs_at_once_do_not_fail_each_other(self) -> None:
        """golangci-lint takes one lock per machine and exits when another run holds it. Two jobs on
        one runner must both get their findings."""
        from concurrent.futures import ThreadPoolExecutor
        fixture = ROOT / "go" / "fixtures" / "fail" / "unchecked-error"
        with tempfile.TemporaryDirectory() as directory:
            repos = []
            for index in range(4):
                repo = Path(directory) / f"r{index}"
                shutil.copytree(fixture, repo)
                repos.append(repo)
            with ThreadPoolExecutor(max_workers=4) as pool:
                results = list(pool.map(lambda repo: qp.run_profile("go", repo, ROOT), repos))
        for found in results:
            self.assertIn("golangci-lint:errcheck", {f["rule"] for f in found})

    def test_a_workflow_zizmor_cannot_read_stops_the_run(self) -> None:
        """Without --strict-collection zizmor drops a workflow its schema rejects, with only a warning, when another
        workflow is valid: the dropped file got no finding at all (glencoe-tech/.github#54)."""
        with tempfile.TemporaryDirectory() as directory:
            repo = Path(directory)
            workflows = repo / ".github" / "workflows"
            shutil.copytree(ROOT / "github-actions" / "fixtures" / "pass" / "clean" / ".github" / "workflows", workflows)
            (workflows / "bad.yml").write_text(
                "name: bad\non: pull_request_target\npermissions: write-all\njobs:\n  build:\n"
                "    runs-on: ubuntu-24.04\n    concurrency: 1\n    steps:\n      - run: echo hi\n")
            with self.assertRaisesRegex(qp.QualityError, r"github-actions/security: zizmor exited 1"):
                qp.run_profile("github-actions", repo, ROOT)

    def test_every_go_finding_reaches_the_ratchet_uncapped(self) -> None:
        """golangci-lint's defaults report at most 3 issues with the same text, 50 per linter and one per line,
        so a finding past a cap never reaches the ratchet (glencoe-tech/.github#55)."""
        with tempfile.TemporaryDirectory() as directory:
            repo = Path(directory)
            shutil.copy(ROOT / "go" / "fixtures" / "fail" / "unchecked-error" / "go.mod", repo / "go.mod")
            # Sixty-six unchecked calls, all from one linter (past the cap of 50 per linter) and many with the
            # same text (past the cap of 3), and one line that two linters report (past the cap of one per line).
            steps = [f'\tos.Remove("stale{n}.txt")' for n in range(5)] + [f"\tstep{n:02d}()" for n in range(60)]
            steps.append('\tos.Chmod("shared.txt", 0o777)')
            helpers = "".join(f"\nfunc step{n:02d}() error {{ return os.ErrClosed }}\n" for n in range(60))
            source = ("// Package main removes files.\npackage main\n\nimport \"os\"\n\nfunc main() {\n"
                      + "\n".join(steps) + "\n}\n" + helpers)
            (repo / "main.go").write_text(source)
            chmod_line = source.splitlines().index('\tos.Chmod("shared.txt", 0o777)') + 1
            found = qp.run_profile("go", repo, ROOT)
        self.assertEqual(len([f for f in found if f["rule"] == "golangci-lint:errcheck"]), 66, found)
        self.assertLessEqual({"golangci-lint:errcheck", "golangci-lint:gosec"},
                             {f["rule"] for f in found if f["line"] == chmod_line}, found)

    def test_a_json_tofu_file_is_linted(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            repo = Path(directory)
            (repo / "main.tf.json").write_text(json.dumps({"variable": {"unused": {"type": "string"}}}, indent=2) + "\n")
            found = qp.run_profile("opentofu", repo, ROOT)
            self.assertIn("main.tf.json", {f["path"] for f in found if f["rule"].startswith("tflint:")})

    def test_a_lowercase_dockerfile_is_linted(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            repo = Path(directory)
            (repo / "dockerfile").write_text("FROM debian\nRUN apt-get install -y curl\n")
            (repo / "build.Containerfile").write_text("FROM debian\nRUN apt-get install -y curl\n")
            found = qp.collect(repo, ROOT, target_python=qp.STDLIB_ONLY)
            self.assertEqual({f["path"] for f in found if f["rule"].startswith("hadolint:")}, {"dockerfile", "build.Containerfile"})

    def test_a_tracked_file_under_dist_or_coverage_is_checked(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            repo = Path(directory)
            subprocess.run(["git", "init", "-q", str(repo)], check=True)
            (repo / "src" / "dist").mkdir(parents=True)
            (repo / "src" / "coverage").mkdir(parents=True)
            (repo / "src" / "dist" / "bad.css").write_text("a {\n  colour: red;\n}\n")
            (repo / "src" / "coverage" / "bad.json").write_text('{"a":1,}\n')
            (repo / ".gitignore").write_text(".venv/\n")
            (repo / ".venv").mkdir()
            (repo / ".venv" / "x.json").write_text('{"a":1,}\n')
            subprocess.run(["git", "-C", str(repo), "add", "-A"], check=True)
            styles = {(f["rule"], f["path"]) for f in qp.run_profile("styles", repo, ROOT)}
            self.assertIn(("stylelint:property-no-unknown", "src/dist/bad.css"), styles)
            config = {(f["rule"], f["path"]) for f in qp.run_profile("config-files", repo, ROOT)}
            self.assertIn("src/coverage/bad.json", {path for _, path in config})
            self.assertFalse(any(path.startswith(".venv/") for _, path in config))  # ignored by Git: not the repository's code

    def test_with_the_real_linter_a_stronger_rule_set_is_allowed_and_a_weaker_one_refused(self) -> None:
        for edit, allowed in ((lambda text: text.replace("select = [", 'select = [\n  "FBT",', 1), True),
                              (lambda text: text + '\n[lint.extend-per-file-ignores]\n"src/**" = ["S608"]\n', False)):
            with tempfile.TemporaryDirectory() as directory:
                root = self.copy_python(directory)
                before = qp.read_lock(qp.load_profile("python", root))
                config = root / "python" / "ruff.toml"
                config.write_text(edit(config.read_text()))
                verdict = qp.classify(before, qp.effective(qp.load_profile("python", root)))
                self.assertEqual(verdict["allowed"], allowed, verdict["changes"][:6])

    def test_the_installed_node_toolchain_is_the_locked_one(self) -> None:
        found = qp.node_toolchain(ROOT)
        self.assertEqual(found["mismatches"], [])
        self.assertGreater(found["packages"], 100)

    def test_go_findings_are_located_in_the_repository_being_checked(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            repo = Path(directory)
            shutil.copytree(ROOT / "go" / "fixtures" / "fail" / "unchecked-error", repo, dirs_exist_ok=True)
            found = qp.collect(repo, ROOT, target_python=qp.STDLIB_ONLY)
            self.assertTrue(all(not f["path"].startswith("..") and (repo / f["path"]).is_file() for f in found), found)
            first = next(f for f in found if f["rule"] == "golangci-lint:errcheck")
            source = (repo / "main.go").read_text()
            (repo / "main.go").write_text(source.replace('os.Remove("stale.txt")', 'os.Remove("another.txt")'))
            second = next(f for f in qp.collect(repo, ROOT, target_python=qp.STDLIB_ONLY) if f["rule"] == "golangci-lint:errcheck")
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
            baseline = qp.collect(repo, ROOT, target_python=qp.STDLIB_ONLY)
            self.assertEqual([f["rule"] for f in baseline], ["ruff:S608"])
            inventory = {"findings": [{"fingerprint": f["fingerprint"]} for f in baseline]}
            self.assertEqual(qp.ratchet(qp.collect(repo, ROOT, target_python=qp.STDLIB_ONLY), inventory)["result"], "PASS")
            swapped = body.replace("f\"SELECT n FROM a WHERE n = '{name}'\"", '"SELECT n FROM a WHERE n = ?", (name,)') \
                          .replace('"SELECT n FROM b WHERE n = ?", (name,)', "f\"SELECT n FROM b WHERE n = '{name}'\"")
            (repo / "q.py").write_text(swapped)
            current = qp.collect(repo, ROOT, target_python=qp.STDLIB_ONLY)
            self.assertEqual(len(current), len(baseline))  # one fixed, one added: the total is unchanged
            verdict = qp.ratchet(current, inventory)
            self.assertEqual((verdict["result"], len(verdict["new"]), len(verdict["resolved"])), ("FAIL", 1, 1))


@unittest.skipUnless(LIVE, "needs the SQLite the toolchain image pins")
class LiveSqlite(unittest.TestCase):
    """sql-sqlite applies the migrations with the pinned SQLite, under D1's authorizer and limits."""

    WRANGLER = '{"d1_databases": [{"binding": "DB", "database_name": "d", "database_id": "x"}]}'

    def run_on(self, files: Mapping[str, str | bytes], root: Path = ROOT, links: Mapping[str, str] | None = None) -> list[tuple]:
        with tempfile.TemporaryDirectory() as directory:
            repo = Path(directory)
            for name, content in {"wrangler.json": self.WRANGLER, **files}.items():
                (repo / name).parent.mkdir(parents=True, exist_ok=True)
                (repo / name).write_bytes(content if isinstance(content, bytes) else content.encode())
            for name, target in (links or {}).items():
                (repo / name).symlink_to(target)
            subprocess.run(["git", "init", "-q", str(repo)], check=True)
            subprocess.run(["git", "-C", str(repo), "add", "-A"], check=True)
            return [(f["rule"], f["path"], f["line"], f["message"]) for f in qp.run_profile("sql-sqlite", repo, root)]

    def one(self, files: Mapping[str, str | bytes], rule: str, path: str, line: int, message: str, **options: Any) -> None:
        found = self.run_on(files, **options)
        self.assertEqual(len(found), 1, found)
        self.assertEqual(found[0][:3], (rule, path, line), found)
        self.assertRegex(found[0][3], message)

    def test_the_fixtures_fail_where_and_why_they_should(self) -> None:
        expected = {
            "syntax-error": ("sqlite:error", "migrations/0001_init.sql", 3, 'near ",": syntax error .*D1 runs SQLite 3.56.0'),
            "out-of-order": ("sqlite:error", "migrations/0001_index.sql", 2, "no such table: main.posts; the migrations after it"),
            "duplicate-column": ("sqlite:error", "migrations/0002_title.sql", 2, "duplicate column name: title$"),
            "transaction": ("sqlite:d1-transaction", "migrations/0001_posts.sql", 1, "D1 refuses transaction control"),
            "pragma": ("sqlite:d1-refused", "migrations/0001_posts.sql", 1, "PRAGMA journal_mode = WAL"),
            "order": ("sqlite:d1-order", "migrations/1_a.sql", 1, r"\(1_a.sql before 10_c.sql\)"),
            "dot-file": ("sqlite:d1-not-applied", "migrations/.0002_draft.sql", 1, "starts with a dot"),
            "unrecorded": ("sqlite:d1-unrecorded", "migrations/0001_posts.sql", 3, "wrangler would apply it again"),
        }
        fixtures = ROOT / "sql-sqlite" / "fixtures" / "fail"
        self.assertEqual(sorted(expected), sorted(p.name for p in fixtures.iterdir()))
        for name, (rule, path, line, message) in expected.items():
            with self.subTest(fixture=name):
                found = [(f["rule"], f["path"], f["line"], f["message"]) for f in qp.run_profile("sql-sqlite", fixtures / name, ROOT)]
                self.assertEqual(len(found), 1, found)
                self.assertEqual(found[0][:3], (rule, path, line))
                self.assertRegex(found[0][3], message)

    def test_sqlite_checks_what_d1_would_refuse(self) -> None:
        table = "CREATE TABLE a (id INTEGER PRIMARY KEY);\n"
        cases = {
            "no final semicolon": ({"migrations/0001.sql": "CREATE TABLE a (id)\n"}, "sqlite:error", 1, 'near "INSERT": syntax error'),
            "a foreign key broken at commit": ({"migrations/0001.sql": table + "CREATE TABLE b (a_id INTEGER REFERENCES a (id));\n"
                                                "PRAGMA defer_foreign_keys = on;\nINSERT INTO b VALUES (7);\n"},
                                               "sqlite:error", 4, "cannot commit: FOREIGN KEY constraint failed"),
            "101 columns": ({"migrations/0001.sql": "CREATE TABLE w (" + ", ".join(f"c{i}" for i in range(101)) + ");\n"},
                            "sqlite:error", 1, "too many columns"),
            "attach": ({"migrations/0001.sql": "ATTACH DATABASE 'x.db' AS x;\n"}, "sqlite:d1-refused", 1, "does not attach"),
            "temp table": ({"migrations/0001.sql": "CREATE TEMP TABLE t (x);\n"}, "sqlite:d1-refused", 1, "no temporary tables"),
            "reserved name": ({"migrations/0001.sql": "CREATE TABLE _cf_mine (x);\n"}, "sqlite:d1-refused", 1, "reserved for D1"),
            "function": ({"migrations/0001.sql": table + "SELECT rtreedepth(x'00');\n"}, "sqlite:d1-refused", 2, r"rtreedepth\(\)"),
            "newer function": ({"migrations/0001.sql": "SELECT concat('a', 'b');\n"}, "sqlite:error", 1,
                               "no such function: concat .*may accept syntax or a function added since"),
            "savepoint": ({"migrations/0001.sql": "SAVEPOINT s;\n"}, "sqlite:d1-transaction", 1, "transaction control"),
            "vacuum into": ({"migrations/0001.sql": "VACUUM INTO '/tmp/qp-d1-vacuum.db';\n"}, "sqlite:error", 1, "VACUUM"),
            "a later file after an earlier one": ({"migrations/0001.sql": table, "migrations/0002.sql": "SELECT * FROM nope;\n"},
                                                  "sqlite:error", 1, "no such table: nope$"),
            "a comment before the statement": ({"migrations/0001.sql": "-- one\n/* two\n*/\n\nCREATE TABLE a (x,);\n"},
                                               "sqlite:error", 5, "syntax error"),
            "a shadow table written": ({"migrations/0001.sql": "CREATE VIRTUAL TABLE f USING fts5(x);\nDELETE FROM f_data;\n"},
                                       "sqlite:error", 2, "may not be modified"),  # D1 runs in defensive mode
            "BEGIN TRANSACTION in a comment": ({"migrations/0001.sql": "-- no BEGIN TRANSACTION here\nCREATE TABLE a (x);\n"},
                                               "sqlite:d1-transaction", 1, "wrangler's local apply refuses"),
            "two transactions": ({"migrations/0001.sql": "BEGIN TRANSACTION;\nCREATE TABLE a (x);\nCOMMIT;\nBEGIN TRANSACTION;\n"
                                  "CREATE TABLE b (x);\nCOMMIT;\n"}, "sqlite:d1-transaction", 4, "still says BEGIN TRANSACTION"),
            "renamed to a reserved name": ({"migrations/0001.sql": table + "ALTER TABLE a RENAME TO _CF_a;\n"},
                                           "sqlite:d1-refused", 2, "reserved for D1"),
            "postgres in a d1 directory": ({"migrations/0001.sql": "CREATE TABLE t (id bigint GENERATED ALWAYS AS IDENTITY);\n"},
                                           "sqlite:error", 1, "syntax error"),
        }
        for label, (files, rule, line, message) in cases.items():
            with self.subTest(case=label):
                path = sorted(files)[-1]
                self.one(files, rule, path, line, message)
        self.assertFalse(Path("/tmp/qp-d1-vacuum.db").exists(), "a migration writes no file")

    def test_clean_sql_and_what_d1_allows_pass(self) -> None:
        self.assertEqual(self.run_on({
            "migrations/0002_b.sql": "CREATE TRIGGER t AFTER INSERT ON a BEGIN UPDATE a SET v = 'x;' WHERE id = new.id; END;\n"
                                     "PRAGMA foreign_keys = onion;\nPRAGMA table_info(a);\nSELECT json_extract('{}', '$.a');\n",
            "migrations/0001_a.sql": "CREATE TABLE a (id INTEGER PRIMARY KEY, v TEXT);\r\nCREATE INDEX a_v ON a (v);",
            "migrations/0010_c.sql": "INSERT INTO a (v) VALUES ('seed');\nWITH RECURSIVE n(i) AS (SELECT 1 UNION ALL SELECT i + 1 FROM n "
                                     "WHERE i < 5) SELECT * FROM n;\n",
            "migrations/0011_d.sql": ";\n;  -- an empty statement is no statement\n",
            "other/migrations/0001.sql": "CREATE TABLE z (x);\n"}), [])
        # Node reads a byte-order mark as a character, and SQLite skips one at the start of the text it is given.
        self.assertEqual(self.run_on({"migrations/0001.sql": b"\xef\xbb\xbfCREATE TABLE a (x);\n"}), [])

    def test_each_binding_is_its_own_database(self) -> None:
        config = ('{"d1_databases": [{"binding": "A", "migrations_dir": "a"}], '
                  '"env": {"s": {"d1_databases": [{"binding": "B", "migrations_dir": "b"}]}}}')
        self.assertEqual(self.run_on({"wrangler.json": config, "a/0001.sql": "CREATE TABLE t (x);\n",
                                      "b/0001.sql": "CREATE TABLE t (x);\n"}), [])
        self.one({"wrangler.json": config, "a/0001.sql": "CREATE TABLE t (x);\n", "b/0001.sql": "INSERT INTO t VALUES (1);\n"},
                 "sqlite:error", "b/0001.sql", 1, "no such table: t")

    def test_the_binding_names_wrangler_s_table(self) -> None:
        def config(*tables: str | None) -> str:
            return json.dumps({"d1_databases": [{"binding": f"B{i}", **({"migrations_table": t} if t else {})}
                                                for i, t in enumerate(tables)]})
        posts = {"migrations/0001.sql": "CREATE TABLE posts (id INTEGER PRIMARY KEY);\n"}
        self.assertEqual(self.run_on({"wrangler.json": config("applied"), **posts}), [])
        self.one({"wrangler.json": config("posts"), **posts}, "sqlite:error", "migrations/0001.sql", 1, "table posts already exists")
        self.one({"wrangler.json": config(None, "posts"), **posts}, "sqlite:error", "migrations/0001.sql", 1,
                 "table posts already exists")
        self.one({"wrangler.json": config("_cf_migrations"), **posts}, "sqlite:d1-refused", "migrations/0001.sql", 1,
                 'cannot create its migrations table "_cf_migrations".*reserved for D1')
        self.one({"wrangler.json": config('we"ird'), "migrations/0001.sql": "CREATE TABLE a (x);\n/* open\n"},
                 "sqlite:d1-unrecorded", "migrations/0001.sql", 2, "not in we\"ird after it runs")
        with self.assertRaisesRegex(qp.QualityError, "migrations_table is not a table name"):
            self.run_on({"wrangler.json": json.dumps({"d1_databases": [{"binding": "B", "migrations_table": 7}]}), **posts})

    def test_one_run_has_a_time_budget(self) -> None:
        slow = ("WITH RECURSIVE n(i) AS (SELECT 1 UNION ALL SELECT i + 1 FROM n WHERE i < 1000000000) SELECT count(*) FROM n;\n")
        import time  # noqa: PLC0415
        started = time.monotonic()
        with mock.patch.object(qp, "_D1_RUN_SECONDS", 0.5):
            found = self.run_on({"a/0001.sql": slow, "b/0001.sql": slow, "wrangler.json": json.dumps(
                {"d1_databases": [{"binding": "A", "migrations_dir": "a"}, {"binding": "B", "migrations_dir": "b"}]})})
        self.assertEqual([item[:3] for item in found], [("sqlite:error", "a/0001.sql", 1), ("sqlite:error", "b/0001.sql", 1)])
        self.assertTrue(all("longer than its 0.5 seconds for one run" in item[3] for item in found), found)
        self.assertLess(time.monotonic() - started, 20, "stopped by the run's budget, not by D1's 30 seconds a query")

    def test_an_unrecorded_migration_hides_nothing_after_it(self) -> None:
        found = self.run_on({"migrations/0001.sql": "CREATE TABLE a (x);\n/* open\n", "migrations/0002.sql": "SELECT * FROM nope;\n"})
        self.assertEqual([item[:2] for item in found], [("sqlite:d1-unrecorded", "migrations/0001.sql"),
                                                        ("sqlite:error", "migrations/0002.sql")])

    def test_a_symbolic_link_is_not_applied(self) -> None:
        self.one({"shared/0002.sql": "CREATE TABLE b (x);\n", "migrations/0001.sql": "CREATE TABLE a (x);\n"},
                 "sqlite:d1-not-applied", "migrations/0002.sql", 1, "not a symbolic link",
                 links={"migrations/0002.sql": "../shared/0002.sql"})

    def test_a_statement_that_runs_too_long_is_stopped(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory) / "profiles"
            shutil.copytree(ROOT / "sql-sqlite", root / "sql-sqlite")
            policy = root / "sql-sqlite" / "d1-policy.json"
            policy.write_text(json.dumps({**json.loads(policy.read_text()), "statement_seconds": 0.5}))
            self.one({"migrations/0001.sql": "WITH RECURSIVE n(i) AS (SELECT 1 UNION ALL SELECT i + 1 FROM n WHERE i < 1000000000) "
                                              "SELECT count(*) FROM n;\n"},
                     "sqlite:error", "migrations/0001.sql", 1, "ran longer than D1's 0.5 seconds", root=root)

    def test_another_sqlite_is_refused(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory) / "profiles"
            shutil.copytree(ROOT / "sql-sqlite", root / "sql-sqlite")
            path = root / "sql-sqlite" / "profile.json"
            profile = json.loads(path.read_text())
            profile["tools"]["sqlite"]["version"] = "3.56.0"
            path.write_text(json.dumps(profile))
            with self.assertRaisesRegex(qp.QualityError, "sqlite must be 3.56.0, found: SQLite 3.40.1"):
                self.run_on({"migrations/0001.sql": "CREATE TABLE a (x);\n"}, root=root)
            with mock.patch.object(qp, "tool_version"), self.assertRaisesRegex(qp.QualityError, "this Python's SQLite is 3.40.1"):
                self.run_on({"migrations/0001.sql": "CREATE TABLE a (x);\n"}, root=root)


@unittest.skipUnless(LIVE, "needs the pinned tsc from the toolchain image")
class LiveTypeCoverage(unittest.TestCase):
    """Every TypeScript file is either type-checked or reported as not type-checked (pinned tsc)."""

    CONFIG = '{"compilerOptions": {"strict": true, "skipLibCheck": true, "noEmit": true, "types": []}, "include": ["src"]}\n'
    BAD = 'export const n: number = "x";\n'
    GOOD = "export const n = 1;\n"

    def repo(self, directory: str, files: dict[str, str]) -> Path:
        repo = Path(directory)
        subprocess.run(["git", "init", "-q", str(repo)], check=True)
        for path, text in files.items():
            (repo / path).parent.mkdir(parents=True, exist_ok=True)
            (repo / path).write_text(text)
        subprocess.run(["git", "-C", str(repo), "add", "-A"], check=True)
        return repo

    def run_ids(self, repo: Path, ids: set[str]) -> list[tuple[str, str, int]]:
        profile = qp.load_profile("typescript", ROOT)
        files = qp.listing(repo)[0]
        found = []
        for check in profile["checks"]:
            if check["id"] in ids:
                found += qp.run_check(profile, check, repo, files)
        return sorted((f["rule"], f["path"], f["line"]) for f in found)

    def test_a_file_outside_every_package_is_reported(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            repo = self.repo(directory, {"packages/app/tsconfig.json": self.CONFIG, "packages/app/src/a.ts": self.GOOD,
                                         "scripts/build.ts": self.BAD})
            self.assertEqual(self.run_ids(repo, {"types", "type-coverage"}),
                             [("gecq:not-type-checked", "scripts/build.ts", 1)])

    def test_a_file_only_a_project_without_files_of_its_own_includes_is_reported(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            config = self.CONFIG.replace('["src"]', '["../shared"]')
            repo = self.repo(directory, {"config/tsconfig.json": config, "shared/s.ts": self.BAD,
                                         "app/tsconfig.json": self.CONFIG, "app/src/a.ts": self.GOOD})
            self.assertEqual(self.run_ids(repo, {"types", "type-coverage"}),
                             [("gecq:not-type-checked", "shared/s.ts", 1)])

    def test_a_solution_style_root_checks_the_projects_it_references(self) -> None:
        """`tsc -p` does not follow references; qp does, so the referenced projects' files are type-checked."""
        with tempfile.TemporaryDirectory() as directory:
            repo = self.repo(directory, {
                "tsconfig.json": '{"files": [], "references": [{"path": "./tsconfig.app.json"}]}\n',
                "tsconfig.app.json": self.CONFIG.replace('"types": []', '"types": [], "composite": true'),
                "src/a.ts": self.BAD})
            self.assertEqual(self.run_ids(repo, {"types", "type-coverage"}), [("tsc:TS2322", "src/a.ts", 1)])

    def test_the_vite_layout_checks_app_and_node_projects(self) -> None:
        """Vite's own layout: a commented solution root, an app project and a node project for vite.config.ts."""
        with tempfile.TemporaryDirectory() as directory:
            repo = self.repo(directory, {
                "tsconfig.json": '{\n  // solution\n  "files": [],\n  "references": [\n    { "path": "./tsconfig.app.json" },\n'
                                 '    { "path": "./tsconfig.node.json" },\n  ],\n}\n',
                "tsconfig.app.json": '{\n  /* app */ "compilerOptions": {"strict": true, "noEmit": true, "types": [], "jsx": "react-jsx"},\n'
                                     '  "include": ["src"],\n}\n',
                "tsconfig.node.json": self.CONFIG.replace('["src"]', '["vite.config.ts"]'),
                "src/a.tsx": "export const A = (): number => 1;\n", "src/b.ts": self.BAD,
                "vite.config.ts": self.BAD})
            self.assertEqual(self.run_ids(repo, {"types", "type-coverage"}),
                             [("tsc:TS2322", "src/b.ts", 1), ("tsc:TS2322", "vite.config.ts", 1)])

    def test_a_solution_root_of_packages_checks_each_package(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            repo = self.repo(directory, {
                "tsconfig.json": '{"files": [], "references": [{"path": "packages/a"}, {"path": "./packages/b/tsconfig.json"}]}\n',
                "packages/a/tsconfig.json": self.CONFIG, "packages/a/src/a.ts": self.BAD,
                "packages/b/tsconfig.json": self.CONFIG, "packages/b/src/b.ts": self.GOOD})
            self.assertEqual(self.run_ids(repo, {"types", "type-coverage"}), [("tsc:TS2322", "packages/a/src/a.ts", 1)])

    def test_a_missing_or_outside_reference_leaves_its_files_reported(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            repo = self.repo(directory, {
                "tsconfig.json": '{"files": [], "references": [{"path": "./tsconfig.gone.json"}, {"path": "../elsewhere"}]}\n',
                "src/a.ts": self.GOOD})
            self.assertEqual(self.run_ids(repo, {"types", "type-coverage"}), [("gecq:not-type-checked", "src/a.ts", 1)])
            # a referenced project that does not include the file: still reported
            (repo / "tsconfig.json").write_text('{"files": [], "references": [{"path": "./tsconfig.app.json"}]}\n')
            (repo / "tsconfig.app.json").write_text(self.CONFIG.replace('["src"]', '["lib"]'))
            (repo / "lib").mkdir()
            (repo / "lib" / "b.ts").write_text(self.GOOD)
            subprocess.run(["git", "-C", str(repo), "add", "-A"], check=True)
            self.assertEqual(self.run_ids(repo, {"types", "type-coverage"}), [("gecq:not-type-checked", "src/a.ts", 1)])

    def test_an_excluded_file_is_reported_and_an_imported_one_is_checked(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            config = self.CONFIG.replace('"include": ["src"]', '"include": ["src"], "exclude": ["src/generated"]')
            repo = self.repo(directory, {"tsconfig.json": config, "src/generated/g.ts": self.GOOD,
                                         "src/a.ts": 'import { n } from "../lib/b";\nexport const m: number = n;\n',
                                         "lib/b.ts": self.BAD})
            self.assertEqual(self.run_ids(repo, {"types", "type-coverage"}),
                             [("gecq:not-type-checked", "src/generated/g.ts", 1), ("tsc:TS2322", "lib/b.ts", 1)])

    def test_a_project_tsc_cannot_read_stops_the_run(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            repo = self.repo(directory, {"tsconfig.json": "{ not json\n", "src/a.ts": self.GOOD})
            with self.assertRaisesRegex(qp.QualityError, "could not read the project"):
                self.run_ids(repo, {"type-coverage"})

    def inventory(self, repo: Path) -> dict[str, object]:
        return {"findings": qp.fingerprints(qp.run_profile("typescript", repo, ROOT), repo)}

    def test_a_file_outside_every_tsconfig_is_linted_without_types_and_ratcheted(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            odd = ("vite.config.ts", "app/[id]/page.ts", "#x.ts", "#dir/x.ts")
            repo = self.repo(directory, {"tsconfig.json": self.CONFIG, "src/a.ts": self.GOOD,
                                         **{path: "export const page = 1;\n" for path in odd}})
            inventory = self.inventory(repo)
            rules = sorted((f["rule"], f["path"]) for f in inventory["findings"])  # type: ignore[union-attr]
            self.assertEqual(rules, sorted(("gecq:not-type-checked", path) for path in odd),
                             "linted without types: no eslint:fatal")
            for path in odd:
                with (repo / path).open("a") as handle:
                    handle.write('export const same = Number("1") == 1;\n')
            subprocess.run(["git", "-C", str(repo), "add", "-A"], check=True)
            verdict = qp.ratchet(qp.fingerprints(qp.run_profile("typescript", repo, ROOT), repo), inventory)
        self.assertEqual(verdict["result"], "FAIL")
        # The gap is new whatever the inventory holds (GECQ-001), and the lint finding is new beside it.
        self.assertEqual(sorted((f["rule"], f["path"]) for f in verdict["new"]),
                         sorted([*(("eslint:eqeqeq", path) for path in odd), *(("gecq:not-type-checked", path) for path in odd)]))

    ASYNC = "export async function f(): Promise<number> {\n  return await Promise.resolve(1);\n}\n"
    LAYOUTS = {
        "package tsconfig under a root one": ({
            "tsconfig.json": CONFIG, "src/b.ts": GOOD, "packages/p/tsconfig.json": CONFIG},
            "packages/p/src/a.ts", ASYNC, "f();\n", "eslint:@typescript-eslint/no-floating-promises"),
        "declaration under skipLibCheck": ({"tsconfig.json": CONFIG, "src/b.ts": GOOD},
            "src/env.d.ts", "export declare const v: number;\n", "export type T = string | string;\n",
            "eslint:@typescript-eslint/no-duplicate-type-constituents"),
    }

    def test_a_file_tsc_does_not_check_keeps_type_aware_lint(self) -> None:
        """Not being type-checked (a finding) never also costs a file the lint rules that need types."""
        for layout, (files, path, text, added, rule) in self.LAYOUTS.items():
            with self.subTest(layout=layout), tempfile.TemporaryDirectory() as directory:
                repo = self.repo(directory, {**files, path: text})
                inventory = self.inventory(repo)
                self.assertIn(("gecq:not-type-checked", path),
                              [(f["rule"], f["path"]) for f in inventory["findings"]])  # type: ignore[union-attr]
                with (repo / path).open("a") as handle:
                    handle.write(added)
                subprocess.run(["git", "-C", str(repo), "add", "-A"], check=True)
                verdict = qp.ratchet(qp.fingerprints(qp.run_profile("typescript", repo, ROOT), repo), inventory)
                self.assertEqual((verdict["result"], [(f["rule"], f["path"]) for f in verdict["new"]]),
                                 ("FAIL", [("gecq:not-type-checked", path), (rule, path)]))

    def test_a_file_eslint_could_not_parse_cannot_be_baselined(self) -> None:
        """.github#51: a directory tsconfig ESLint cannot use stops it on every file there, while tsc's root
        project still types them. The fatal fails the ratchet, and no inventory may carry it."""
        with tempfile.TemporaryDirectory() as directory:
            repo = self.repo(directory, {"tsconfig.json": self.CONFIG, "src/b.ts": self.GOOD,
                                         "src/sub/tsconfig.json": '{"files": []}\n', "src/sub/a.ts": self.GOOD})
            current = qp.collect(repo, ROOT, target_python=qp.STDLIB_ONLY)
            # The fixture's tsconfig files are not Prettier-formatted (config-files); only the fatal matters here.
            self.assertEqual([(f["rule"], f["path"]) for f in current if not f["rule"].startswith("prettier:")],
                             [("eslint:fatal", "src/sub/a.ts")])
            verdict = qp.ratchet(current, {"findings": [{"fingerprint": f["fingerprint"], "rule": f["rule"]} for f in current]})
            self.assertEqual((verdict["result"], len(verdict["new"])), ("FAIL", 1))
            with contextlib.redirect_stderr(io.StringIO()) as err, contextlib.redirect_stdout(io.StringIO()):
                self.assertEqual(qp.main(["inventory", str(repo), "-o", str(repo / "inventory.json")]), 2)
            self.assertIn("not analysed", err.getvalue())
            self.assertFalse((repo / "inventory.json").exists())

    def test_thousands_of_untyped_files_are_linted(self) -> None:
        """The untyped list goes through a file: 3,100 long paths (over 128 KiB) are not an environment limit."""
        names = [f"tools/generated/a-module-with-a-rather-long-generated-name-{n:04}.ts" for n in range(3100)]
        with tempfile.TemporaryDirectory() as directory:
            repo = self.repo(directory, {"tsconfig.json": self.CONFIG, "src/a.ts": self.GOOD,
                                         **{name: f'export const v{n} = Number("1") == 1;\n' for n, name in enumerate(names)}})
            self.assertGreater(len(json.dumps(names)), 128 * 1024)
            found = self.run_ids(repo, {"lint"})
        self.assertEqual(found, sorted(("eslint:eqeqeq", name, 1) for name in names))

    def test_a_tsconfig_cannot_skip_a_file_with_no_default_lib(self) -> None:
        config = self.CONFIG.replace('"strict": true', '"strict": true, "skipDefaultLibCheck": true')
        source = '/// <reference no-default-lib="true"/>\n/// <reference lib="es2022" />\nexport const a: number = "x";\n'
        with tempfile.TemporaryDirectory() as directory:
            repo = self.repo(directory, {"tsconfig.json": config, "src/a.ts": source})
            self.assertEqual(self.run_ids(repo, {"types"}), [("tsc:TS2322", "src/a.ts", 3)])

    def test_a_declaration_file_under_skip_lib_check_is_reported_and_otherwise_checked(self) -> None:
        declaration = "export declare const v: Missing;\n"
        with tempfile.TemporaryDirectory() as directory:
            repo = self.repo(directory, {"tsconfig.json": self.CONFIG, "src/env.d.ts": declaration, "src/a.ts": self.GOOD})
            self.assertEqual(self.run_ids(repo, {"types", "type-coverage"}), [("gecq:not-type-checked", "src/env.d.ts", 1)])
        with tempfile.TemporaryDirectory() as directory:
            config = self.CONFIG.replace('"skipLibCheck": true', '"skipLibCheck": false')
            repo = self.repo(directory, {"tsconfig.json": config, "src/env.d.ts": declaration, "src/a.ts": self.GOOD})
            self.assertEqual(self.run_ids(repo, {"types", "type-coverage"}), [("tsc:TS2304", "src/env.d.ts", 1)])

    VITE_ENV = '/// <reference types="vite/client" />\n'
    LIB = '/// <reference lib="es2022" />\n'

    def test_a_declaration_file_of_references_only_declares_nothing_to_check(self) -> None:
        """Vite's src/vite-env.d.ts under skipLibCheck: only comments, so skipLibCheck skips no declaration."""
        cases = {
            "references and comments": ("// env\n/* types */\n" + self.LIB + "/// a note\n", []),
            "reference and a declaration": (self.LIB + "declare const v: number;\n",
                                            [("gecq:not-type-checked", "src/env.d.ts", 1)]),
            "a declaration only": ("export declare const v: number;\n", [("gecq:not-type-checked", "src/env.d.ts", 1)]),
            "a declaration after a comment closes": ("/* a */ declare const v: number;\n",
                                                     [("gecq:not-type-checked", "src/env.d.ts", 1)]),
            # skipLibCheck also hides an unresolved reference; what it would have declared stays missing in checked code.
            "an unresolved reference": ('/// <reference types="missing" />\n', [("tsc:TS2304", "src/a.ts", 1)]),
        }
        for case, (text, expected) in cases.items():
            with self.subTest(case=case), tempfile.TemporaryDirectory() as directory:
                user = "export const e = missingGlobal;\n" if case == "an unresolved reference" else self.GOOD
                repo = self.repo(directory, {"tsconfig.json": self.CONFIG, "src/a.ts": user, "src/env.d.ts": text})
                self.assertEqual(self.run_ids(repo, {"types", "type-coverage"}), expected)

    def test_a_reference_only_declaration_file_still_needs_a_project(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            repo = self.repo(directory, {"tsconfig.json": self.CONFIG, "src/a.ts": self.GOOD, "types/env.d.ts": self.VITE_ENV})
            self.assertEqual(self.run_ids(repo, {"types", "type-coverage"}), [("gecq:not-type-checked", "types/env.d.ts", 1)])

    def test_a_declaration_file_a_reference_pulls_in_is_judged_itself(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            repo = self.repo(directory, {"tsconfig.json": self.CONFIG.replace('["src"]', '["src/a.ts", "src/env.d.ts"]'),
                                         "src/a.ts": self.GOOD, "src/env.d.ts": '/// <reference path="../types/real.d.ts" />\n',
                                         "types/real.d.ts": "declare const v: number;\n"})
            self.assertEqual(self.run_ids(repo, {"types", "type-coverage"}), [("gecq:not-type-checked", "types/real.d.ts", 1)])

    def test_a_tsconfig_cannot_turn_off_strict_builtin_iterator_return(self) -> None:
        config = self.CONFIG.replace('"strict": true', '"strict": true, "strictBuiltinIteratorReturn": false, "lib": ["ES2022"]')
        source = "export function first(s: Set<number>): number {\n  return s.values().next().value;\n}\n"
        with tempfile.TemporaryDirectory() as directory:
            repo = self.repo(directory, {"tsconfig.json": config, "src/a.ts": source})
            self.assertEqual(self.run_ids(repo, {"types"}), [("tsc:TS2322", "src/a.ts", 2)])

    def test_a_caller_cannot_mark_files_untyped(self) -> None:
        profile = qp.load_profile("typescript", ROOT)
        lint = next(check for check in profile["checks"] if check["id"] == "lint")
        with tempfile.TemporaryDirectory() as directory:
            repo = self.repo(directory, {"tsconfig.json": self.CONFIG, "src/a.ts": self.ASYNC + "f();\n"})
            listed = Path(directory) / "untyped.json"
            listed.write_text('["src/a.ts"]')
            found = qp.run_check(profile, lint, repo, qp.listing(repo)[0], {**os.environ, "GECQ_UNTYPED_FILE": str(listed)})
        self.assertIn(("eslint:@typescript-eslint/no-floating-promises", "src/a.ts"), [(f["rule"], f["path"]) for f in found],
                      "linted with types although the caller's file named it untyped")

    def test_two_identical_errors_on_one_line_are_both_reported(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            repo = self.repo(directory, {"tsconfig.json": self.CONFIG,
                                         "src/a.ts": 'export const a: number = "x", b: number = "x";\n'})
            self.assertEqual(self.run_ids(repo, {"types"}), [("tsc:TS2322", "src/a.ts", 1)] * 2)


class CommandLine(unittest.TestCase):
    def run_tool(self, *args: str) -> subprocess.CompletedProcess[str]:
        return subprocess.run([sys.executable, "-I", str(ROOT / "qp.py"), *args], capture_output=True, text=True)

    def test_a_tool_that_cannot_start_is_an_error_exit_not_findings(self) -> None:
        """E2BIG (an argument or environment too large) or a missing binary exits 2, never 1 with a traceback."""
        import errno
        profile = {"name": "t", "dir": str(ROOT), "tools": {"x": {"version": "1.0.0", "argv": [sys.executable],
                                                                   "version_argv": [sys.executable, "--version"]}},
                   "checks": [{"id": "c", "tool": "x", "parser": "eslint-json", "argv": ["{files}"]}], "applies": ["*"]}
        refused = OSError(errno.E2BIG, "Argument list too long")
        with tempfile.TemporaryDirectory() as directory:
            (Path(directory) / "a.ts").write_text("x\n")
            with mock.patch.object(qp, "load_profile", return_value=profile), \
                    mock.patch.object(qp.subprocess, "run", side_effect=refused), \
                    contextlib.redirect_stderr(io.StringIO()) as err, contextlib.redirect_stdout(io.StringIO()):
                code = qp.main(["run", "t", directory])
        self.assertEqual(code, 2)
        self.assertIn("could not be started", err.getvalue())

    def test_a_lock_or_qualification_whose_tool_cannot_start_is_an_error_exit(self) -> None:
        import errno
        refused = OSError(errno.ENOENT, "No such file or directory")
        profile = qp.load_profile("typescript", ROOT)
        with mock.patch.object(qp.subprocess, "run", side_effect=refused), \
                self.assertRaisesRegex(qp.QualityError, "could not be started"):
            qp.effective(profile)
        with mock.patch.object(qp, "profile_names", return_value=[]), mock.patch.object(qp.subprocess, "run", side_effect=refused), \
                contextlib.redirect_stderr(io.StringIO()) as err, contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(qp.main(["qualify"]), 2)
        self.assertIn("could not be started", err.getvalue())

    def test_an_inventory_entry_without_a_path_is_still_refused_as_an_error(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            inventory = Path(directory) / "inventory.json"
            inventory.write_text(json.dumps({"findings": [{"fingerprint": "f" * 32, "rule": "eslint:fatal"}]}))
            with mock.patch.object(qp, "collect", return_value=[]), \
                    contextlib.redirect_stderr(io.StringIO()) as err, contextlib.redirect_stdout(io.StringIO()):
                self.assertEqual(qp.main(["ratchet", directory, "--inventory", str(inventory)]), 2)
            self.assertIn("eslint:fatal ?", err.getvalue())

    def test_the_lock_records_what_says_a_file_was_not_analysed(self) -> None:
        entry = {"rule": "x:SC1*", "message": "stopped"}
        with tempfile.TemporaryDirectory() as directory:
            profile = {"name": "t", "version": "1.0.0", "dir": directory, "root": str(ROOT), "tools": {}, "checks": [],
                       "effective": [], "not_analysed": [entry, "x:fatal"]}
            (Path(directory) / "profile.json").write_text(json.dumps(profile))
            lock = qp.effective(profile)
        self.assertEqual(sorted(qp._entry_key(item) for item in lock["not_analysed"]), ["x:SC1* ~ stopped", "x:fatal"])

    def test_the_lock_does_not_depend_on_the_order_of_not_analysed_entries(self) -> None:
        entries = [{"rule": "x:SC1*", "message": "stopped"}, "x:fatal", "a:syntax"]
        recorded = []
        with tempfile.TemporaryDirectory() as directory:
            for order in (entries, list(reversed(entries))):
                profile = {"name": "t", "version": "1.0.0", "dir": directory, "root": str(ROOT), "tools": {}, "checks": [],
                           "effective": [], "not_analysed": order}
                (Path(directory) / "profile.json").write_text(json.dumps(profile))
                recorded.append(qp.effective(profile)["not_analysed"])
        # The profile file's own digest still changes; what the lock records about the gaps does not.
        self.assertEqual(recorded[0], recorded[1])
        self.assertEqual([qp._entry_key(item) for item in recorded[0]], ["a:syntax", "x:SC1* ~ stopped", "x:fatal"])

    def test_a_tool_that_stopped_part_way_cannot_enter_an_inventory(self) -> None:
        """A message-pattern entry is refused by `inventory` too, not only by the ratchet."""
        stopped = {"rule": "shellcheck:SC1072", "path": "run.sh", "line": 3, "end_line": 3,
                   "message": "Fix any mentioned problems and try again.", "fingerprint": "s" * 32}
        ordinary = {**stopped, "rule": "shellcheck:SC2086", "message": "Double quote to prevent globbing", "fingerprint": "d" * 32}
        with tempfile.TemporaryDirectory() as directory:
            written = Path(directory) / "inventory.json"
            with mock.patch.object(qp, "collect", return_value=[ordinary, stopped]), \
                    contextlib.redirect_stderr(io.StringIO()) as err, contextlib.redirect_stdout(io.StringIO()):
                self.assertEqual(qp.main(["inventory", directory, "-o", str(written)]), 2)
            self.assertIn("shellcheck:SC1072 run.sh", err.getvalue())
            self.assertFalse(written.exists())
            with mock.patch.object(qp, "collect", return_value=[ordinary, {**stopped, "rule": "shellcheck:SC1008",
                                                                            "message": "This shebang was unrecognized."}]), \
                    contextlib.redirect_stdout(io.StringIO()):
                self.assertEqual(qp.main(["inventory", directory, "-o", str(written)]), 0, "a finding ShellCheck goes on after")

    def test_a_file_that_was_not_analysed_cannot_enter_an_inventory(self) -> None:
        fatal = {"rule": "eslint:fatal", "path": "src/a.ts", "line": 1, "end_line": 1, "message": "Parsing error",
                 "fingerprint": "f" * 32}
        ordinary = {**fatal, "rule": "eslint:eqeqeq", "fingerprint": "e" * 32}
        with tempfile.TemporaryDirectory() as directory:
            written = Path(directory) / "inventory.json"
            with mock.patch.object(qp, "collect", return_value=[ordinary, fatal]), \
                    contextlib.redirect_stderr(io.StringIO()) as err, contextlib.redirect_stdout(io.StringIO()):
                self.assertEqual(qp.main(["inventory", directory, "-o", str(written)]), 2)
            self.assertIn("eslint:fatal src/a.ts", err.getvalue())
            self.assertFalse(written.exists())
            with mock.patch.object(qp, "collect", return_value=[ordinary]), contextlib.redirect_stdout(io.StringIO()):
                self.assertEqual(qp.main(["inventory", directory, "-o", str(written)]), 0)   # the control
            carried = json.loads(written.read_text())
            carried["findings"].append({"fingerprint": "f" * 32, "rule": "eslint:fatal", "path": "src/a.ts"})
            written.write_text(json.dumps(carried))
            with mock.patch.object(qp, "collect", return_value=[ordinary, fatal]), \
                    contextlib.redirect_stderr(io.StringIO()) as err, contextlib.redirect_stdout(io.StringIO()):
                self.assertEqual(qp.main(["ratchet", directory, "--inventory", str(written)]), 2)
            self.assertIn("cannot be inventoried as debt", err.getvalue())

    def test_classify_exits_non_zero_on_a_refused_change(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            old, new = Path(directory) / "old.json", Path(directory) / "new.json"
            old.write_text(json.dumps(LockClassification.BASE))
            weaker = copy.deepcopy(LockClassification.BASE)
            del weaker["rules"]["ruff:S608"]
            new.write_text(json.dumps(weaker))
            self.assertEqual(self.run_tool("classify", str(old), str(new)).returncode, 1)
            self.assertEqual(self.run_tool("classify", str(old), str(old)).returncode, 0)

    def test_ratchet_write_shrinks_the_inventory_so_a_resolved_finding_cannot_return(self) -> None:
        finding = {"rule": "ruff:S608", "path": "q.py", "line": 1, "end_line": 1, "message": "m", "fingerprint": "a" * 32}
        with tempfile.TemporaryDirectory() as directory:
            inventory = Path(directory) / "inventory.json"
            inventory.write_text(json.dumps({"findings": [{"fingerprint": "a" * 32, "rule": "ruff:S608", "path": "q.py"}]}))
            argv = ["ratchet", directory, "--inventory", str(inventory)]
            with mock.patch.object(qp, "collect", return_value=[]), mock.patch("builtins.print"), \
                    contextlib.redirect_stderr(io.StringIO()) as err:
                self.assertEqual(qp.main(argv), 1)                       # fixed, but the entry is still there
                self.assertIn("remove 1 resolved inventory entries (their findings are fixed): " + "a" * 32, err.getvalue())
                self.assertEqual(len(json.loads(inventory.read_text())["findings"]), 1)
                self.assertEqual(qp.main([*argv, "--write"]), 0)         # fixed, and written back
                self.assertEqual(json.loads(inventory.read_text())["findings"], [])
            with mock.patch.object(qp, "collect", return_value=[finding]), mock.patch("builtins.print"):
                self.assertEqual(qp.main(argv), 1)                       # reintroduced: it is new again

    def test_a_coverage_gap_enrols_only_under_an_approved_exception(self) -> None:
        """A build-tagged Go file is a tool limit the repository cannot change. inventory refuses it; with a
        live exception naming it, the inventory leaves it out and the ratchet passes WITH EXCEPTIONS."""
        gap = {"rule": "go:file-not-linted", "path": "cmd/server/lifecycle_test.go", "line": 1, "end_line": 1,
               "message": "m", "fingerprint": "b" * 32}
        other = {"rule": "golangci-lint:errcheck", "path": "main.go", "line": 3, "end_line": 3, "message": "m", "fingerprint": "c" * 32}
        expires = (dt.date.today() + dt.timedelta(days=30)).isoformat()
        with tempfile.TemporaryDirectory() as directory:
            written, exceptions = Path(directory) / "inventory.json", Path(directory) / "exceptions.json"
            exceptions.write_text(json.dumps({"exceptions": [{"id": "GECQ-EX-1", "fingerprint": "b" * 32, "reason": "build tag",
                                                              "owner": "CTO", "approved_by": "CTO", "expires": expires}]}))
            with mock.patch.object(qp, "collect", return_value=[gap, other]), contextlib.redirect_stderr(io.StringIO()) as err:
                self.assertEqual(qp.main(["inventory", directory, "-o", str(written)]), 2)
            self.assertIn("dated, approved exception", err.getvalue())
            self.assertFalse(written.exists())
            with mock.patch.object(qp, "collect", return_value=[gap, other]), mock.patch("builtins.print"):
                self.assertEqual(qp.main(["inventory", directory, "-o", str(written), "--exceptions", str(exceptions)]), 0)
                self.assertEqual([f["fingerprint"] for f in json.loads(written.read_text())["findings"]], ["c" * 32])
                self.assertEqual(qp.main(["ratchet", directory, "--inventory", str(written), "--exceptions", str(exceptions)]), 0)
                self.assertEqual(qp.main(["ratchet", directory, "--inventory", str(written)]), 1)

    def test_passing_with_an_exception_exits_zero_and_says_so(self) -> None:
        finding = {"rule": "ruff:S608", "path": "q.py", "line": 1, "end_line": 1, "message": "m", "fingerprint": "a" * 32}
        expires = (dt.date.today() + dt.timedelta(days=30)).isoformat()
        with tempfile.TemporaryDirectory() as directory:
            exceptions = Path(directory) / "exceptions.json"
            exceptions.write_text(json.dumps({"exceptions": [{"id": "GECQ-EX-0001", "fingerprint": "a" * 32, "reason": "r",
                                                              "owner": "CTO", "approved_by": "CTO", "expires": expires}]}))
            with mock.patch.object(qp, "collect", return_value=[finding]), mock.patch("builtins.print") as printed:
                self.assertEqual(qp.main(["ratchet", directory, "--exceptions", str(exceptions)]), 0)
            self.assertEqual(json.loads(printed.call_args.args[0])["result"], "PASS WITH EXCEPTIONS")
            exceptions.write_text(json.dumps({"exceptions": [{"id": "GECQ-EX-0001", "fingerprint": "a" * 32}]}))
            with mock.patch.object(qp, "collect", return_value=[finding]), mock.patch("builtins.print"):
                self.assertEqual(qp.main(["ratchet", directory, "--exceptions", str(exceptions)]), 2)

    def test_an_error_exits_two_and_is_never_a_pass(self) -> None:
        result = self.run_tool("run", "no-such-profile", ".")
        self.assertEqual(result.returncode, 2)
        self.assertIn("ERROR", result.stderr)


if __name__ == "__main__":
    unittest.main()
