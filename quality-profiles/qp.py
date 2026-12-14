#!/usr/bin/env python3
"""GECQ-001 quality profiles: run them, lock their effective configuration, and ratchet findings.

    python3 -I quality-profiles/qp.py census    DIR
    python3 -I quality-profiles/qp.py run       PROFILE DIR
    python3 -I quality-profiles/qp.py lock      PROFILE [--check | --write]
    python3 -I quality-profiles/qp.py selftest  [PROFILE ...]
    python3 -I quality-profiles/qp.py classify  OLD.lock.json NEW.lock.json
    python3 -I quality-profiles/qp.py inventory DIR -o INVENTORY.json
    python3 -I quality-profiles/qp.py ratchet   DIR --inventory INVENTORY.json [--exceptions FILE]
    python3 -I quality-profiles/qp.py qualify   [-o RECORD.json]     release qualification: nothing may be missing or skipped

A profile is a directory holding `profile.json`, the tool configuration, `effective.lock.json` and
fixtures. Every tool is an established one, run with the profile's configuration and never the
target's own. Standard library only; the tools themselves must be on PATH at the pinned version.

Fail closed: a missing tool, a tool at another version, an unexpected exit status or unparseable
output is an error, never "no findings".
"""

from __future__ import annotations

import argparse
import configparser
import datetime as dt
from fnmatch import fnmatch
import hashlib
import json
import os
from pathlib import Path
import platform
import re
import shutil
import subprocess
import sys
import tempfile
import tomllib
from typing import Any, Iterable, Mapping, Sequence

ROOT = Path(__file__).resolve().parent
SEVERITY_ORDER = {"off": 0, "info": 1, "warn": 2, "warning": 2, "error": 3}
NOT_PROFILES = ("tests", "__pycache__")


class QualityError(RuntimeError):
    """The check could not be performed. Never a pass."""


# --------------------------------------------------------------------------- profiles
def profile_names(root: Path = ROOT) -> list[str]:
    return sorted(p.name for p in root.iterdir() if (p / "profile.json").is_file())


def load_profile(name: str, root: Path = ROOT) -> dict[str, Any]:
    path = root / name / "profile.json"
    if not path.is_file():
        raise QualityError(f"no such profile: {name}")
    profile = json.loads(path.read_text(encoding="utf-8"))
    profile["dir"] = str(root / name)
    profile["root"] = str(root)
    return profile


def census(paths: Iterable[str], root: Path = ROOT) -> list[str]:
    """Profiles a tree needs. A technology present with no profile selected is how a repository
    would drop a check, so the gate derives the list itself."""
    listed = list(paths)
    needed = []
    for name in profile_names(root):
        patterns = load_profile(name, root).get("applies") or []
        if any(fnmatch(path, pattern) for path in listed for pattern in patterns):
            needed.append(name)
    return needed


def tree(directory: Path) -> list[str]:
    listed = subprocess.run(["git", "-C", str(directory), "ls-files", "--cached", "--others", "--exclude-standard"],
                            capture_output=True, text=True, check=False)
    if listed.returncode == 0 and listed.stdout.strip():
        return [line for line in listed.stdout.splitlines() if (directory / line).is_file()]
    skip = {".git", "node_modules", ".venv", "__pycache__", ".terraform"}
    return sorted(p.relative_to(directory).as_posix() for p in directory.rglob("*")
                  if p.is_file() and not skip & set(p.relative_to(directory).parts))


# --------------------------------------------------------------------------- running tools
def _expand(argv: Sequence[str], profile: Mapping[str, Any], files: Sequence[str] = ()) -> list[str]:
    out: list[str] = []
    for arg in argv:
        if arg == "{files}":
            out.extend(files)
        else:
            out.append(arg.replace("{profile}", profile["dir"]).replace("{root}", profile.get("root", str(ROOT))))
    return out


def overlay_env(profile: Mapping[str, Any], files: Sequence[str]) -> dict[str, str]:
    """Environment for the tools: the process environment plus each overlay whose files are present.
    An overlay turns on framework rules (for example Next.js) only where that framework is used; the
    profile decides from the tree, never from a setting in the repository."""
    env = dict(os.environ)
    for overlay in profile.get("overlays") or []:
        if any(fnmatch(path, pattern) for path in files for pattern in overlay["when"]):
            env.update(overlay["env"])
    return env


def tool_version(profile: Mapping[str, Any], tool: str) -> str:
    """The version the tool reports. It must contain the version the profile pins."""
    spec = profile["tools"][tool]
    argv = _expand(spec["version_argv"], profile)
    if shutil.which(argv[0]) is None and not Path(argv[0]).exists():
        raise QualityError(f"{profile['name']}: tool {tool!r} is not installed ({argv[0]})")
    done = subprocess.run(argv, capture_output=True, text=True, check=False)
    reported = (done.stdout + done.stderr).strip()
    first = reported.splitlines()[0] if reported else "nothing"
    if done.returncode != 0:
        raise QualityError(f"{profile['name']}: {tool}: the version command exited {done.returncode}: {first}")
    # The pinned version as a whole token: 0.11.0 must not be satisfied by 0.11.00 or 10.11.0.
    if not re.search(rf"(?<![0-9.]){re.escape(spec['version'])}(?![0-9A-Za-z]|\.[0-9])", reported):
        raise QualityError(f"{profile['name']}: {tool} must be {spec['version']}, found: {first}")
    return spec["version"]


def _selected(check: Mapping[str, Any], files: Sequence[str]) -> list[str]:
    patterns = check.get("files")
    if not patterns:
        return list(files)
    return [path for path in files if any(fnmatch(path, pattern) for pattern in patterns)]


def run_check(profile: Mapping[str, Any], check: Mapping[str, Any], directory: Path, files: Sequence[str],
              env: Mapping[str, str] | None = None) -> list[dict[str, Any]]:
    selected = _selected(check, files)
    if check.get("files") and not selected:
        return []
    if check["parser"] == "scan":
        return _scan(check, directory, selected)
    tool_version(profile, check["tool"])
    argv = _expand(profile["tools"][check["tool"]]["argv"] + check["argv"], profile, selected)
    # A tool that caches results by content can answer with what it found in another directory.
    # Each variable named in `fresh_cache_env` points at a new, empty directory for this run only.
    with tempfile.TemporaryDirectory(prefix="qp-cache-") as cache:
        run_env = {**(env if env is not None else os.environ), **{name: cache for name in check.get("fresh_cache_env", [])}}
        done = subprocess.run(argv, cwd=directory, capture_output=True, text=True, check=False, env=run_env)
    if done.returncode not in check.get("ok_exit", [0, 1]):
        raise QualityError(f"{profile['name']}/{check['id']}: {check['tool']} exited {done.returncode}: "
                           f"{(done.stderr or done.stdout).strip()[:400]}")
    try:
        found = PARSERS[check["parser"]](done, check)
    except (ValueError, KeyError, TypeError) as error:
        raise QualityError(f"{profile['name']}/{check['id']}: output of {check['tool']} could not be read ({error})") from error
    if done.returncode != 0 and not found and not check.get("exit_without_findings_ok"):
        raise QualityError(f"{profile['name']}/{check['id']}: {check['tool']} exited {done.returncode} but no finding "
                           f"was read: {(done.stderr or done.stdout).strip()[:300]}")
    for item in found:
        item["path"] = _relative(item["path"], directory)
        if item["path"].startswith("../") or Path(item["path"]).is_absolute():
            raise QualityError(f"{profile['name']}/{check['id']}: {check['tool']} reported a file outside the directory "
                               f"being checked: {item['path']}")
        item["rule"] = f"{check['tool']}:{item['rule']}"
        item["check"] = check["id"]
    return found


def _relative(path: str, directory: Path) -> str:
    candidate = Path(path)
    if candidate.is_absolute():
        try:
            return candidate.resolve().relative_to(directory.resolve()).as_posix()
        except ValueError:
            return candidate.as_posix()
    return candidate.as_posix().removeprefix("./")


def _json(text: str, kind: type, what: str) -> Any:
    """Parse a tool's JSON report and insist on its shape. Empty output, the wrong top-level type or
    trailing garbage is an unreadable report, never an empty one."""
    if not text.strip():
        raise ValueError(f"{what} produced no report")
    value = json.loads(text)
    if not isinstance(value, kind):
        raise ValueError(f"{what} report is a {type(value).__name__}, expected a {kind.__name__}")
    return value


def _finding(rule: str, path: str, line: int, end: int | None, message: str) -> dict[str, Any]:
    return {"rule": str(rule), "path": path, "line": int(line), "end_line": int(end or line), "message": message.strip()}


def _ruff_json(done, _check):
    return [_finding(i["code"] or "syntax-error", i["filename"], i["location"]["row"], i["end_location"]["row"], i["message"])
            for i in _json(done.stdout, list, "ruff")]


def _eslint_json(done, _check):
    out = []
    for item in _json(done.stdout, list, "eslint"):
        for message in item["messages"]:
            out.append(_finding(message.get("ruleId") or "fatal", item["filePath"], message.get("line") or 1,
                                message.get("endLine"), message["message"]))
    return out


def _shellcheck_json(done, _check):
    return [_finding(f"SC{i['code']}", i["file"], i["line"], i["endLine"], i["message"])
            for i in _json(done.stdout, dict, "shellcheck")["comments"]]


def _golangci_json(done, _check):
    # golangci-lint prints its JSON report first and may print a text summary after it.
    text = done.stdout.lstrip()
    if not text:
        raise ValueError("golangci-lint produced no report")
    report, _ = json.JSONDecoder().raw_decode(text)
    if not isinstance(report, dict) or "Issues" not in report or "Report" not in report:
        raise ValueError("golangci-lint report has no Issues and Report sections")
    issues = report["Issues"] or []
    return [_finding(i["FromLinter"], i["Pos"]["Filename"], i["Pos"]["Line"], None, i["Text"]) for i in issues]


def _tflint_json(done, _check):
    data = _json(done.stdout, dict, "tflint")
    if "issues" not in data:
        raise ValueError("tflint report has no issues section")
    if data.get("errors"):
        raise ValueError(data["errors"][0].get("message", "tflint error"))
    return [_finding(i["rule"]["name"], i["range"]["filename"], i["range"]["start"]["line"], i["range"]["end"]["line"], i["message"])
            for i in data.get("issues", [])]


def _squawk_json(done, _check):
    return [_finding(i["rule_name"], i["file"], int(i["line"]) + 1, int(i.get("line_end", i["line"])) + 1, i["message"])
            for i in _json(done.stdout, list, "squawk")]


def _actionlint_json(done, _check):
    return [_finding(i["kind"], i["filepath"], i["line"], None, i["message"]) for i in _json(done.stdout, list, "actionlint")]


def _zizmor_json(done, _check):
    out = []
    for item in _json(done.stdout, list, "zizmor"):
        location = next((loc for loc in item["locations"] if loc.get("symbolic", {}).get("kind") == "Primary"), item["locations"][0])
        path = location["symbolic"]["key"]["Local"]["verbatim_path"] if "Local" in location["symbolic"]["key"] else "?"
        start = location["concrete"]["location"]["start_point"]["row"] + 1
        end = location["concrete"]["location"]["end_point"]["row"] + 1
        out.append(_finding(item["ident"], path, start, end, item["desc"]))
    return out


def _stylelint_json(done, _check):
    out = []
    for item in _json(done.stdout if done.stdout.strip() else done.stderr, list, "stylelint"):
        if item.get("parseErrors"):
            raise ValueError(f"{item.get('source')}: {item['parseErrors'][0].get('text', 'parse error')}")
        for warning in item.get("warnings", []):
            out.append(_finding(warning["rule"], item["source"], warning.get("line") or 1, warning.get("endLine"), warning["text"]))
    return out


def _hadolint_json(done, _check):
    return [_finding(i["code"], i["file"], i["line"], None, i["message"]) for i in _json(done.stdout, list, "hadolint")]


def _regex_lines(done, check):
    """One finding per matching line. Every other non-empty line must be one the check declares as
    harmless (`quiet`); an unexpected line is an unreadable report, so a crash cannot pass as clean."""
    pattern = re.compile(check["pattern"])
    quiet = [re.compile(item) for item in check.get("quiet", [])]
    out = []
    for line in (done.stdout + "\n" + done.stderr).splitlines():
        text = line.strip()
        if not text or line[:1] in (" ", "\t"):  # blank, or the indented continuation of the line above
            continue
        match = pattern.match(text)
        if match:
            groups = match.groupdict()
            out.append(_finding(groups.get("rule") or check["rule"], groups["path"], int(groups.get("line") or 1), None,
                                groups.get("message") or check.get("message", text)))
        elif not any(item.search(text) for item in quiet):
            raise ValueError(f"unexpected output: {text[:160]}")
    return out


def _scan(check: Mapping[str, Any], directory: Path, files: Sequence[str]) -> list[dict[str, Any]]:
    """Directives that silence a tool are findings themselves: nothing is suppressed to get green."""
    rules = [(rule["rule"], re.compile(rule["pattern"]), rule["message"]) for rule in check["rules"]]
    out = []
    for path in files:
        try:
            lines = (directory / path).read_text(encoding="utf-8", errors="replace").splitlines()
        except OSError:
            continue
        for number, line in enumerate(lines, start=1):
            for rule, pattern, message in rules:
                if pattern.search(line):
                    out.append({**_finding(rule, path, number, None, message), "rule": f"gecq:{rule}", "check": check["id"]})
    return out


PARSERS = {
    "ruff-json": _ruff_json, "eslint-json": _eslint_json, "shellcheck-json": _shellcheck_json,
    "golangci-json": _golangci_json, "tflint-json": _tflint_json, "squawk-json": _squawk_json,
    "actionlint-json": _actionlint_json, "zizmor-json": _zizmor_json, "regex-lines": _regex_lines,
    "stylelint-json": _stylelint_json, "hadolint-json": _hadolint_json,
}


def run_profile(name: str, directory: Path, root: Path = ROOT, files: Sequence[str] | None = None) -> list[dict[str, Any]]:
    profile = load_profile(name, root)
    listed = [path for path in (files if files is not None else tree(directory))
              if any(fnmatch(path, pattern) for pattern in profile.get("applies") or ["*"])]
    if not listed:
        raise QualityError(f"{name}: no file in {directory} matches the profile; a check over nothing is not a pass")
    findings: list[dict[str, Any]] = []
    env = overlay_env(profile, files if files is not None else listed)
    for check in profile["checks"]:
        findings.extend(run_check(profile, check, directory, listed, env))
    return sorted(findings, key=lambda f: (f["path"], f["line"], f["rule"]))


# --------------------------------------------------------------------------- effective configuration lock
def _normal_text(text: str) -> list[str]:
    return [line.strip() for line in text.splitlines() if line.strip() and not line.strip().startswith("#")]


def _ini(text: str) -> dict[str, dict[str, str]]:
    parser = configparser.ConfigParser()
    parser.read_string(text)
    return {section: dict(parser[section]) for section in parser.sections()}


def effective(profile: Mapping[str, Any]) -> dict[str, Any]:
    """What the profile actually enforces, asked of the tools: each rule's identity, severity and
    options, the exclusions, and the settings. Rule counts are not recorded because they prove nothing."""
    base = Path(profile["dir"])
    rules: dict[str, Any] = {}
    settings: dict[str, Any] = {}
    for source in profile["effective"]:
        kind = source["kind"]
        if kind in ("toml", "json", "ini", "text"):
            text = (base / source["file"]).read_text(encoding="utf-8")
            settings[source["file"]] = {"toml": tomllib.loads, "json": json.loads, "ini": _ini, "text": _normal_text}[kind](text)
            continue
        argv = _expand(profile["tools"][source["tool"]]["argv"] + source["argv"], profile)
        done = subprocess.run(argv, cwd=base / source.get("cwd", "."), capture_output=True, text=True, check=False,
                              env={**os.environ, **(source.get("env") or {})})
        if done.returncode != 0:
            raise QualityError(f"{profile['name']}: {' '.join(argv[:3])} exited {done.returncode}: {done.stderr.strip()[:300]}")
        tool = source["tool"]
        if kind == "ruff-settings":
            block = re.search(r"^linter\.rules\.enabled = \[\n(.*?)\n\]", done.stdout, re.DOTALL | re.MULTILINE)
            if not block:
                raise QualityError(f"{profile['name']}: ruff did not list its enabled rules")
            for code in re.findall(r"\(([A-Z]+\d+)\)", block.group(1)):
                rules[f"{tool}:{code}"] = {"severity": "error"}
            for key in source.get("settings", []):
                found = re.search(rf"^{re.escape(key)} = (.+)$", done.stdout, re.MULTILINE)
                settings[f"ruff:{key}"] = found.group(1).strip() if found else None
        elif kind == "eslint-print-config":
            config = json.loads(done.stdout)
            label = source["label"]
            for rule, value in (config.get("rules") or {}).items():
                level = value[0] if isinstance(value, list) else value
                severity = {0: "off", 1: "warn", 2: "error"}.get(level, level)
                if severity == "off":
                    continue
                rules[f"{tool}:{rule}@{label}"] = {"severity": severity, "options": value[1:] if isinstance(value, list) else []}
            settings[f"eslint:{label}:linterOptions"] = config.get("linterOptions")
            parser_options = (config.get("languageOptions") or {}).get("parserOptions") or {}
            settings[f"eslint:{label}:parserOptions"] = {k: v for k, v in parser_options.items() if k in ("projectService", "project", "ecmaFeatures")}
        elif kind == "tsc-showconfig":
            settings["tsc:compilerOptions"] = json.loads(done.stdout).get("compilerOptions")
        elif kind == "golangci-linters":
            listed = json.loads(done.stdout)
            for item in listed.get("Enabled") or []:
                rules[f"{tool}:{item['name']}"] = {"severity": "error"}
        else:
            raise QualityError(f"{profile['name']}: unknown effective source {kind!r}")
    material = sorted(item["rule"] for item in profile.get("material_rules", []))
    missing = [rule for rule in material if not rule.startswith("gecq:") and not any(
        key == rule or key.startswith(rule + "@") for key in rules) and not _rule_is_builtin(profile, rule)]
    if missing:
        raise QualityError(f"{profile['name']}: material rules are not enabled: {', '.join(missing)}")
    lock = {
        "profile": profile["name"],
        "version": profile["version"],
        "tools": {tool: spec["version"] for tool, spec in sorted(profile["tools"].items())},
        # How each tool is found and started is part of what is enforced.
        "tool_commands": {tool: {"argv": spec["argv"], "version_argv": spec["version_argv"]}
                          for tool, spec in sorted(profile["tools"].items())},
        "applies": list(profile.get("applies", [])),
        # Every file of the profile except its fixtures and this lock, by content hash. The rule list
        # above is sampled per file class; this is what makes any other change to the configuration
        # (an override for one directory, a formatter option) show up as a difference.
        "configuration": configuration_digests(base),
        "rules": dict(sorted(rules.items())),
        "settings": settings,
        # How each tool is invoked is part of what is enforced: a dropped flag weakens a check as
        # surely as a dropped rule.
        "checks": {check["id"]: {key: value for key, value in check.items() if key != "id"} for check in profile["checks"]},
        "exclusions": sorted(profile.get("exclusions", [])),
        "material_rules": material,
        "thresholds": profile.get("thresholds", {}),
        "overlays": profile.get("overlays", []),
    }
    lock["digest"] = digest(lock)
    return lock


def configuration_digests(base: Path) -> dict[str, str]:
    out: dict[str, str] = {}
    for path in sorted(base.rglob("*")):
        relative = path.relative_to(base).as_posix()
        if (not path.is_file() or path.is_symlink() or relative.split("/")[0] in ("fixtures", "__pycache__", "node_modules")
                or relative == "effective.lock.json"):
            continue
        out[relative] = hashlib.sha256(path.read_bytes()).hexdigest()
    return out


def _rule_is_builtin(profile: Mapping[str, Any], rule: str) -> bool:
    """Rules of tools that have no rule switch (a formatter, shellcheck, squawk, tsc, mypy codes)."""
    tool, _, code = rule.partition(":")
    if tool in profile.get("always_on_tools", []):
        return True
    return any(check.get("tool") == tool and check.get("rule") == code for check in profile["checks"])


def digest(lock: Mapping[str, Any]) -> str:
    body = {key: value for key, value in lock.items() if key != "digest"}
    return hashlib.sha256(json.dumps(body, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


def lock_path(profile: Mapping[str, Any]) -> Path:
    return Path(profile["dir"]) / "effective.lock.json"


def read_lock(profile: Mapping[str, Any]) -> dict[str, Any]:
    path = lock_path(profile)
    if not path.is_file():
        raise QualityError(f"{profile['name']}: effective.lock.json is missing")
    lock = json.loads(path.read_text(encoding="utf-8"))
    if lock.get("digest") != digest(lock):
        raise QualityError(f"{profile['name']}: effective.lock.json was edited by hand (digest mismatch)")
    return lock


def classify(old: Mapping[str, Any], new: Mapping[str, Any]) -> dict[str, Any]:
    """Name every difference between two locks and say which way it points. A rule that disappears
    is a weakening even when another rule appears in the same change: totals are never compared."""
    changes: list[dict[str, str]] = []

    def add(direction: str, what: str) -> None:
        changes.append({"direction": direction, "change": what})

    old_rules, new_rules = old.get("rules", {}), new.get("rules", {})
    for rule in sorted(set(old_rules) - set(new_rules)):
        add("weakening", f"rule removed: {rule}")
    for rule in sorted(set(new_rules) - set(old_rules)):
        add("strengthening", f"rule added: {rule}")
    for rule in sorted(set(old_rules) & set(new_rules)):
        before, after = old_rules[rule], new_rules[rule]
        b, a = SEVERITY_ORDER.get(str(before.get("severity")), 3), SEVERITY_ORDER.get(str(after.get("severity")), 3)
        if a < b:
            add("weakening", f"severity lowered: {rule} {before.get('severity')} -> {after.get('severity')}")
        elif a > b:
            add("strengthening", f"severity raised: {rule} {before.get('severity')} -> {after.get('severity')}")
        if before.get("options") != after.get("options"):
            add("review", f"options changed: {rule} {json.dumps(before.get('options'))} -> {json.dumps(after.get('options'))}")
    for item in sorted(set(new.get("exclusions", [])) - set(old.get("exclusions", []))):
        add("weakening", f"exclusion added: {item}")
    for item in sorted(set(old.get("exclusions", [])) - set(new.get("exclusions", []))):
        add("strengthening", f"exclusion removed: {item}")
    for rule in sorted(set(old.get("material_rules", [])) - set(new.get("material_rules", []))):
        add("weakening", f"material rule dropped: {rule}")
    for key in sorted(set(old.get("settings", {})) | set(new.get("settings", {}))):
        if old.get("settings", {}).get(key) != new.get("settings", {}).get(key):
            add("review", f"setting changed: {key}")
    for key in sorted(set(old.get("checks", {})) - set(new.get("checks", {}))):
        add("weakening", f"check removed: {key}")
    for key in sorted(set(new.get("checks", {})) - set(old.get("checks", {}))):
        add("strengthening", f"check added: {key}")
    for key in sorted(set(old.get("checks", {})) & set(new.get("checks", {}))):
        if old["checks"][key] != new["checks"][key]:
            add("review", f"check invocation changed: {key}")
    for key in sorted(set(old.get("thresholds", {})) | set(new.get("thresholds", {}))):
        if old.get("thresholds", {}).get(key) != new.get("thresholds", {}).get(key):
            add("review", f"threshold changed: {key}")
    if old.get("overlays", []) != new.get("overlays", []):
        add("review", "overlays changed")
    if old.get("applies", []) != new.get("applies", []):
        add("review", "applies changed: which files the profile covers")
    if old.get("tool_commands", {}) != new.get("tool_commands", {}):
        add("review", "tool command changed: how a tool is found or started")
    before, after = old.get("configuration", {}), new.get("configuration", {})
    for path in sorted(set(before) | set(after)):
        if before.get(path) != after.get(path):
            add("review", f"configuration file changed: {path}")
    for tool in sorted(set(old.get("tools", {})) | set(new.get("tools", {}))):
        if old.get("tools", {}).get(tool) != new.get("tools", {}).get(tool):
            add("tool", f"tool version: {tool} {old.get('tools', {}).get(tool)} -> {new.get('tools', {}).get(tool)}")
    needs_major = any(item["direction"] in ("weakening", "review") for item in changes)
    major = lambda version: int(str(version).split(".")[0])  # noqa: E731
    bumped = major(new.get("version", "0")) > major(old.get("version", "0"))
    return {
        "changes": changes,
        "weakens": needs_major,
        "major_bumped": bumped,
        "allowed": not needs_major or bumped,
        "verdict": "unchanged" if not changes else "allowed" if (not needs_major or bumped)
        else "REFUSED: a weakening or an option change needs a major version and the CTO's approval",
    }


# --------------------------------------------------------------------------- self-test
def selftest(name: str, root: Path = ROOT) -> list[str]:
    """Prove the profile against its own fixtures and its lock. Returns the failures."""
    profile = load_profile(name, root)
    failures: list[str] = []
    for tool in profile["tools"]:
        tool_version(profile, tool)
    try:
        if read_lock(profile) != effective(profile):
            failures.append("effective.lock.json does not match what the tools report; regenerate it and review the difference")
    except QualityError as error:
        failures.append(str(error))
    fixtures = Path(profile["dir"]) / "fixtures"
    passing = sorted(p for p in (fixtures / "pass").iterdir() if p.is_dir()) if (fixtures / "pass").is_dir() else []
    if not passing:
        failures.append("no pass fixture: a profile must show it accepts correct code")
    for fixture in passing:
        found = run_profile(name, fixture, root)
        if found:
            failures.append(f"pass/{fixture.name}: expected no finding, got {sorted({f['rule'] for f in found})}")
    covered: set[str] = set()
    for item in profile.get("material_rules", []):
        fixture = fixtures / "fail" / item["fixture"]
        if not fixture.is_dir():
            failures.append(f"material rule {item['rule']}: fixture fail/{item['fixture']} is missing")
            continue
        rules = {f["rule"] for f in run_profile(name, fixture, root)}
        if item["rule"] not in rules:
            failures.append(f"material rule {item['rule']}: fail/{item['fixture']} did not fail with it (got {sorted(rules) or 'nothing'})")
        covered.add(item["fixture"])
    extra = sorted(p.name for p in (fixtures / "fail").iterdir() if p.is_dir() and p.name not in covered) if (fixtures / "fail").is_dir() else []
    for fixture in extra:
        if not run_profile(name, fixtures / "fail" / fixture, root):
            failures.append(f"fail/{fixture}: expected a finding, got none")
    return failures


# --------------------------------------------------------------------------- release qualification
def qualify(root: Path = ROOT) -> dict[str, Any]:
    """The mandatory conformance run. Every tool must be present at its pinned version, every profile
    must pass its self-test, and the whole test suite must run with the real tools and skip nothing.
    A run in which a tool was missing or a test was skipped is a failure, never a qualification."""
    record: dict[str, Any] = {
        "kind": "gecq-profile-qualification",
        "date": dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "platform": f"{platform.system()} {platform.machine()} {platform.release()}",
        "python": platform.python_version(),
        "profiles": {},
    }
    ok = True
    for name in profile_names(root):
        profile = load_profile(name, root)
        entry: dict[str, Any] = {"version": profile["version"], "tools": {}, "material_rules": len(profile.get("material_rules", []))}
        try:
            for tool in profile["tools"]:
                entry["tools"][tool] = tool_version(profile, tool)
            entry["lock_digest"] = read_lock(profile)["digest"]
            entry["selftest_failures"] = selftest(name, root)
        except QualityError as error:
            entry["error"] = str(error)
        entry["result"] = "PASS" if not entry.get("error") and not entry.get("selftest_failures") else "FAIL"
        ok = ok and entry["result"] == "PASS"
        record["profiles"][name] = entry
    done = subprocess.run([sys.executable, "-I", "-m", "unittest", "discover", "-s", str(root / "tests")],
                          capture_output=True, text=True, check=False, env={**os.environ, "QP_LIVE": "1", "QP_REQUIRE_LIVE": "1"})
    tail = done.stderr.strip().splitlines()[-4:]
    ran = re.search(r"Ran (\d+) tests?", done.stderr)
    skipped = re.search(r"skipped=(\d+)", done.stderr)
    record["tests"] = {"ran": int(ran.group(1)) if ran else 0, "skipped": int(skipped.group(1)) if skipped else 0,
                       "exit": done.returncode, "summary": tail[-1] if tail else ""}
    if done.returncode != 0 or record["tests"]["skipped"] or not record["tests"]["ran"]:
        ok = False
    record["result"] = "QUALIFIED" if ok else "NOT QUALIFIED"
    return record


# --------------------------------------------------------------------------- finding-level ratchet
def _normal(line: str) -> str:
    return " ".join(line.split())


def _indent(line: str) -> int:
    return len(line) - len(line.lstrip(" \t"))


def _ancestors(lines: Sequence[str], start: int) -> list[str]:
    """The headers of the blocks that enclose line `start` (1-based), outermost first: each earlier
    line indented less than everything found so far. For `return x` inside `def second():` inside
    `class Store:` this is the class line and the def line. It places a finding in its function or
    block without depending on line numbers or on the statements next to it."""
    found: list[str] = []
    limit = _indent(lines[start - 1]) if 0 < start <= len(lines) else 0
    for line in reversed(lines[: start - 1]):
        if not line.strip():
            continue
        depth = _indent(line)
        if depth < limit:
            found.append(_normal(line))
            limit = depth
            if depth == 0:
                break
    return list(reversed(found))


def fingerprints(findings: Sequence[Mapping[str, Any]], directory: Path) -> list[dict[str, Any]]:
    """A stable identity for each finding: its rule, its file, the flagged text and the chain of
    blocks that enclose it. Line numbers and neighbouring statements are not part of it, so editing
    elsewhere in the file, or the line next door, leaves it unchanged; the same statement in another
    function is a different finding. Identical findings in the same block are told apart by order.

    Limits, stated: renaming the file or the enclosing function makes its findings new; and replacing
    one statement with an identical one in the same block cannot be seen (it is the same code).

    A finding whose file cannot be read is an error, never a fingerprint of nothing."""
    cache: dict[str, list[str]] = {}
    seen: dict[str, int] = {}
    out = []
    for finding in sorted(findings, key=lambda f: (f["path"], f["line"], f["rule"])):
        if finding["path"] not in cache:
            source = directory / finding["path"]
            try:
                cache[finding["path"]] = source.read_text(encoding="utf-8", errors="replace").splitlines()
            except OSError as error:
                raise QualityError(f"{finding['rule']}: cannot read {finding['path']} to identify the finding ({error.strerror})") from error
        lines = cache[finding["path"]]
        start, end = max(finding["line"], 1), max(finding.get("end_line") or finding["line"], finding["line"], 1)
        if start > len(lines) + 1:
            raise QualityError(f"{finding['rule']}: {finding['path']}:{start} is beyond the end of the file")
        region = [_normal(line) for line in lines[start - 1 : end]]
        base = hashlib.sha256(json.dumps([finding["rule"], finding["path"], region, _ancestors(lines, start)]).encode()).hexdigest()
        ordinal = seen.get(base, 0)
        seen[base] = ordinal + 1
        out.append({**finding, "fingerprint": hashlib.sha256(f"{base}:{ordinal}".encode()).hexdigest()[:32]})
    return out


def ratchet(current: Sequence[Mapping[str, Any]], inventory: Mapping[str, Any], exceptions: Mapping[str, Any] | None = None,
            today: dt.date | None = None) -> dict[str, Any]:
    """Compare findings with the remediation inventory by fingerprint, never by count.

    new: in neither the inventory nor a live exception. These fail.
    resolved: inventory entries no longer found. They leave the inventory and cannot return.
    """
    today = today or dt.date.today()
    known = {entry["fingerprint"] for entry in inventory.get("findings", [])}
    live, expired = set(), []
    for entry in (exceptions or {}).get("exceptions", []):
        if dt.date.fromisoformat(entry["expires"]) >= today:
            live.add(entry["fingerprint"])
        else:
            expired.append(entry["id"])
    present = {finding["fingerprint"] for finding in current}
    new = [finding for finding in current if finding["fingerprint"] not in known and finding["fingerprint"] not in live]
    used_expired = [entry["id"] for entry in (exceptions or {}).get("exceptions", [])
                    if entry["id"] in expired and entry["fingerprint"] in present]
    return {
        "result": "FAIL" if new else "PASS",
        "new": new,
        "resolved": sorted(known - present),
        "remaining": len(known & present),
        "excepted": len(live & present),
        "expired_exceptions_in_use": used_expired,
    }


def shrink(inventory: Mapping[str, Any], current: Sequence[Mapping[str, Any]]) -> dict[str, Any]:
    """The inventory after this run. It only loses entries: a finding not in it is never added."""
    present = {finding["fingerprint"] for finding in current}
    return {**inventory, "findings": [entry for entry in inventory.get("findings", []) if entry["fingerprint"] in present]}


def collect(directory: Path, root: Path = ROOT) -> list[dict[str, Any]]:
    files = tree(directory)
    names = census(files, root)
    if not names:
        raise QualityError(f"{directory}: no profile applies; nothing was checked")
    findings: list[dict[str, Any]] = []
    for name in names:
        findings.extend(run_profile(name, directory, root, files))
    return fingerprints(findings, directory)


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("command", choices=("census", "run", "lock", "selftest", "classify", "inventory", "ratchet", "qualify"))
    parser.add_argument("args", nargs="*")
    parser.add_argument("--check", action="store_true")
    parser.add_argument("--write", action="store_true")
    parser.add_argument("-o", "--output", type=Path)
    parser.add_argument("--inventory", type=Path)
    parser.add_argument("--exceptions", type=Path)
    options = parser.parse_args(argv)
    try:
        return _dispatch(options)
    except QualityError as error:
        print(f"quality-profiles: ERROR: {error}", file=sys.stderr)
        return 2


def _dispatch(options: argparse.Namespace) -> int:
    args = options.args
    if options.command == "qualify":
        record = qualify()
        text = json.dumps(record, indent=2)
        if options.output:
            options.output.write_text(text + "\n", encoding="utf-8")
        print(text)
        return int(record["result"] != "QUALIFIED")
    if options.command == "census":
        print(json.dumps(census(tree(Path(args[0])))))
        return 0
    if options.command == "run":
        found = run_profile(args[0], Path(args[1]).resolve())
        print(json.dumps(found, indent=2))
        return int(bool(found))
    if options.command == "lock":
        profile = load_profile(args[0])
        for tool in profile["tools"]:
            tool_version(profile, tool)
        lock = effective(profile)
        if options.write:
            lock_path(profile).write_text(json.dumps(lock, indent=2, sort_keys=True) + "\n", encoding="utf-8")
            print(f"{profile['name']}: wrote lock {lock['digest'][:12]} ({len(lock['rules'])} rule entries)")
            return 0
        same = read_lock(profile) == lock
        print(f"{profile['name']}: lock {'matches' if same else 'DIFFERS from'} the tools' effective configuration")
        return int(not same)
    if options.command == "selftest":
        failed = False
        for name in args or profile_names():
            failures = selftest(name)
            failed = failed or bool(failures)
            print(f"{name}: {'PASS' if not failures else 'FAIL'}")
            for failure in failures:
                print(f"  - {failure}")
        return int(failed)
    if options.command == "classify":
        verdict = classify(json.loads(Path(args[0]).read_text()), json.loads(Path(args[1]).read_text()))
        print(json.dumps(verdict, indent=2))
        return int(not verdict["allowed"])
    directory = Path(args[0]).resolve()
    current = collect(directory)
    if options.command == "inventory":
        inventory = {"kind": "gecq-remediation-inventory", "created": dt.date.today().isoformat(),
                     "findings": [{"fingerprint": f["fingerprint"], "rule": f["rule"], "path": f["path"]} for f in current]}
        (options.output or Path("inventory.json")).write_text(json.dumps(inventory, indent=2) + "\n", encoding="utf-8")
        print(f"inventory: {len(current)} findings")
        return 0
    inventory = json.loads(options.inventory.read_text()) if options.inventory else {"findings": []}
    exceptions = json.loads(options.exceptions.read_text()) if options.exceptions else None
    verdict = ratchet(current, inventory, exceptions)
    print(json.dumps(verdict, indent=2))
    return int(verdict["result"] != "PASS")


if __name__ == "__main__":
    raise SystemExit(main())
