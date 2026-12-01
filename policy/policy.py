#!/usr/bin/env python3
"""The security and quality policy behind .github/workflows/policy.yml (README.md).

policy.py workflows SOURCE --base REF            check SOURCE's workflows against the rules and its contract
policy.py secrets   SOURCE --base REF --gitleaks BIN   scan SOURCE's history, ignoring every setting SOURCE carries
policy.py zizmor    SOURCE --zizmor BIN          audit SOURCE's workflows, ignoring every setting SOURCE carries
policy.py quality   SOURCE --base REF            run the contract's quality commands

The contract is SOURCE's `.github/policy/`, read from REF (the protected base branch), never from the
commit under test. Exit codes: 0 pass, 1 refused, 2 could not check. Only 0 is a pass.
"""
from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile

import yaml

HERE = os.path.dirname(os.path.abspath(__file__))
POLICY_DIR = ".github/policy"
CONTRACT = POLICY_DIR + "/contract.json"
IGNORED = POLICY_DIR + "/gitleaksignore"
WORKFLOWS = ".github/workflows"
TRIGGERS = {"pull_request", "push", "workflow_dispatch", "schedule", "workflow_call"}
DEFAULT_PR_TYPES = {"opened", "synchronize", "reopened"}
PINNED_ACTION = re.compile(r"[\w.-]+/[\w./-]+@[0-9a-f]{40}")
EXPRESSION = re.compile(r"\$\{\{.*?\}\}", re.S)
SECRETS = re.compile(r"\bsecrets\b", re.I)
MAIN_ONLY = "github.ref == 'refs/heads/main'"


class Unverifiable(Exception):
    """Something the policy needs cannot be read. Never a pass."""


# --- YAML ----------------------------------------------------------------------------------------
class Strict(yaml.SafeLoader):
    """YAML 1.2 booleans, as GitHub reads them, and no construct two parsers could read differently."""

    def compose_node(self, parent, index):
        if self.check_event(yaml.AliasEvent):
            raise Unverifiable("a YAML alias is not allowed in a workflow")
        event = self.peek_event()
        if getattr(event, "anchor", None) is not None:
            raise Unverifiable("a YAML anchor is not allowed in a workflow")
        if getattr(event, "tag", None) is not None:
            raise Unverifiable("a YAML tag is not allowed in a workflow")
        return super().compose_node(parent, index)

    def construct_mapping(self, node, deep=False):
        seen = set()
        for key, _ in node.value:
            if not isinstance(key, yaml.ScalarNode):
                raise Unverifiable("a workflow key is not a plain string")
            if key.value == "<<":
                raise Unverifiable("a YAML merge key is not allowed in a workflow")
            if key.value.lower() in seen:
                raise Unverifiable(f"duplicate key {key.value!r} in a workflow")
            seen.add(key.value.lower())
        return super().construct_mapping(node, deep)


Strict.yaml_implicit_resolvers = {
    first: [(tag, rx) for tag, rx in rules if tag not in ("tag:yaml.org,2002:bool", "tag:yaml.org,2002:timestamp")]
    for first, rules in yaml.SafeLoader.yaml_implicit_resolvers.items()}
Strict.add_implicit_resolver("tag:yaml.org,2002:bool", re.compile(r"^(?:true|True|TRUE|false|False|FALSE)$"), list("tTfF"))


def parse(path: str) -> dict:
    try:
        with open(path, "rb") as f:
            text = f.read().decode("utf-8")
        document = yaml.load(text, Strict)  # noqa: S506  a SafeLoader subclass
    except (OSError, UnicodeDecodeError, yaml.YAMLError) as e:
        raise Unverifiable(f"unreadable: {e}") from e
    if not isinstance(document, dict):
        raise Unverifiable("not a mapping")
    return document


# --- git -----------------------------------------------------------------------------------------
def git(source: str, *args: str) -> str:
    done = subprocess.run(["git", "-C", source, *args], capture_output=True, text=True)
    if done.returncode:
        raise Unverifiable(f"git {args[0]} failed: {done.stderr.strip()}")
    return done.stdout.strip()


def contract(source: str, base: str) -> tuple[dict, list[str]]:
    """The base branch's contract, and a refusal when the commit under test changes it."""
    try:
        declared = json.loads(git(source, "show", f"{base}:{CONTRACT}"))
    except Unverifiable as e:
        raise Unverifiable(f"no {CONTRACT} on {base}: {e}") from e
    except json.JSONDecodeError as e:
        raise Unverifiable(f"{CONTRACT} on {base} is not JSON: {e}") from e
    expected = {"version", "gates", "privileged", "runners", "quality"}
    if not isinstance(declared, dict) or set(declared) != expected or declared["version"] != 1:
        raise Unverifiable(f"{CONTRACT} must have exactly {sorted(expected)}, version 1")
    if not declared["gates"] or not declared["runners"] or not declared["quality"].get("commands"):
        raise Unverifiable(f"{CONTRACT} declares no gate, no runner or no quality command: it would prove nothing")
    refused = []
    present = subprocess.run(["git", "-C", source, "rev-parse", "-q", "--verify", f"HEAD:{POLICY_DIR}"],
                             capture_output=True, text=True).stdout.strip()
    if present != git(source, "rev-parse", f"{base}:{POLICY_DIR}"):
        refused.append(f"{POLICY_DIR}/ differs from {base}: the contract changes only through the recorded bypass "
                       "(or this branch is behind: update it)")
    return declared, refused


# --- workflows -----------------------------------------------------------------------------------
def walk(node, path=""):
    """Every (path, string) in a workflow, keys included."""
    if isinstance(node, dict):
        for k, v in node.items():
            yield f"{path}.{k}", str(k)
            yield from walk(v, f"{path}.{k}")
    elif isinstance(node, list):
        for i, v in enumerate(node):
            yield from walk(v, f"{path}[{i}]")
    elif isinstance(node, str):
        yield path, node


def reads_secrets(node) -> list[str]:
    found = []
    for path, text in walk(node):
        scope = text if re.search(r"\.if$", path) else " ".join(EXPRESSION.findall(text))
        if SECRETS.search(scope):
            found.append(path)
    return found


def writes(permissions) -> bool:
    if isinstance(permissions, str):
        return permissions != "read-all"
    return not isinstance(permissions, dict) or any(v not in ("read", "none") for v in permissions.values())


def triggers(document: dict) -> dict:
    on = document.get("on")
    if isinstance(on, str):
        on = {on: None}
    elif isinstance(on, list):
        on = {t: None for t in on}
    if not isinstance(on, dict) or not on:
        raise Unverifiable("no readable `on`")
    return on


def steps(job: dict) -> list[dict]:
    found = job.get("steps") or []
    if not isinstance(found, list) or any(not isinstance(s, dict) for s in found):
        raise Unverifiable("unreadable steps")
    return found


def check_gate(name: str, job: dict | None, on: dict, commands: list[str]) -> list[str]:
    """A repository's own gate must run, unconditionally, on every pull request and push to main."""
    if not isinstance(job, dict):
        return [f"gate job {name!r} is missing"]
    out = [f"gate job {name!r} sets `{k}`: it could be skipped or pass while failing"
           for k in ("if", "continue-on-error", "uses", "needs", "strategy") if k in job]
    for k in ("pull_request", "push"):
        if k not in on:
            out.append(f"gate job {name!r}: the workflow does not run on {k}")
            continue
        filters = on[k] or {}
        allowed = {"types"} if k == "pull_request" else {"branches"}
        extra = set(filters) - allowed
        if extra:
            out.append(f"gate job {name!r}: {k} is filtered by {sorted(extra)}")
    types = (on.get("pull_request") or {}).get("types")
    if types is not None and not DEFAULT_PR_TYPES <= set(types):
        out.append(f"gate job {name!r}: pull_request types leave out {sorted(DEFAULT_PR_TYPES - set(types))}")
    if "main" not in ((on.get("push") or {}).get("branches") or ["main"]):
        out.append(f"gate job {name!r}: push does not cover main")
    ran = []
    for s in steps(job):
        if "continue-on-error" in s:
            out.append(f"gate job {name!r}: a step sets continue-on-error")
        if "run" in s and not ({"if", "shell", "working-directory"} & set(s)):
            ran.append(str(s["run"]).strip())
    out += [f"gate job {name!r} does not run exactly {c!r}" for c in commands if c not in ran]
    return out


def needs_chain(jobs: dict, name: str) -> set[str]:
    seen, queue = set(), [name]
    while queue:
        needs = (jobs.get(queue.pop()) or {}).get("needs") or []
        for n in [needs] if isinstance(needs, str) else needs:
            if n not in seen:
                seen.add(n)
                queue.append(n)
    return seen


def check_privileged(name: str, job: dict, jobs: dict, declared: dict | None, gates: set[str]) -> list[str]:
    """A job with an environment can read production credentials."""
    if declared is None:
        return [f"job {name!r} uses an environment the contract does not declare"]
    out = []
    env = job["environment"]
    env = env.get("name") if isinstance(env, dict) else env
    if env != declared["environment"]:
        out.append(f"job {name!r}: environment is {env!r}, the contract declares {declared['environment']!r}")
    if job.get("runs-on") != declared["runs-on"]:
        out.append(f"job {name!r}: runs-on is {job.get('runs-on')!r}, the contract declares {declared['runs-on']!r}")
    condition = str(job.get("if", ""))
    if MAIN_ONLY not in [c.strip() for c in condition.split("&&")] or "||" in condition:
        out.append(f"job {name!r}: `if` must be a plain && of conditions, one of them {MAIN_ONLY}")
    if re.search(r"\b(always|failure|cancelled)\s*\(", condition, re.I):
        out.append(f"job {name!r}: `if` would run after a failed gate")
    if not needs_chain(jobs, name) & gates:
        out.append(f"job {name!r} does not need a gate job")
    out += [f"job {name!r} sets `{k}`" for k in ("container", "services", "continue-on-error", "uses") if k in job]
    for s in steps(job):
        action = str(s.get("uses", ""))
        caches = [k for k in (s.get("with") or {}) if "cache" in str(k).lower()]
        if caches or re.match(r"actions/cache[/@]", action, re.I):
            out.append(f"job {name!r}: a step restores a cache that other runs can write")
        if re.match(r"actions/download-artifact@", action, re.I):
            out.append(f"job {name!r}: a step downloads an artifact another job made")
    return out


def check_workflow(filename: str, document: dict, declared: dict) -> list[str]:
    out = []
    on = triggers(document)
    out += [f"trigger {t!r} is not allowed" for t in sorted(set(on) - TRIGGERS)]
    if "permissions" not in document:
        out.append("no top-level `permissions`")
    elif writes(document["permissions"]):
        out.append("top-level `permissions` grants write")
    outside = {k: v for k, v in document.items() if k not in ("jobs", "on")}
    out += [f"secrets are read outside a job ({p})" for p in reads_secrets(outside)]
    jobs = document.get("jobs")
    if not isinstance(jobs, dict) or not jobs:
        raise Unverifiable("no readable `jobs`")
    gates = declared["gates"].get(filename, {})
    privileged = declared["privileged"].get(filename, {})
    for name, commands in gates.items():
        out += check_gate(name, jobs.get(name), on, commands)
    out += [f"privileged job {n!r} is missing or lost its environment" for n in privileged
            if not isinstance(jobs.get(n), dict) or "environment" not in jobs[n]]
    for name, job in jobs.items():
        if not isinstance(job, dict):
            raise Unverifiable(f"unreadable job {name!r}")
        if "permissions" in job and writes(job["permissions"]):
            out.append(f"job {name!r} grants write permissions")
        if "secrets" in job:
            out.append(f"job {name!r} passes secrets to another workflow")
        if "environment" in job:
            out += check_privileged(name, job, jobs, privileged.get(name), set(gates))
        else:
            out += [f"job {name!r} reads secrets without an environment ({p})" for p in reads_secrets(job)]
        if "uses" not in job and (not isinstance(job.get("runs-on"), str) or job["runs-on"] not in declared["runners"]):
            out.append(f"job {name!r}: runs-on {job.get('runs-on')!r} is not one of {declared['runners']}")
        called = [job["uses"]] if "uses" in job else []
        for use in called + [s["uses"] for s in steps(job) if "uses" in s]:
            if not PINNED_ACTION.fullmatch(str(use)):
                out.append(f"job {name!r}: {use!r} is not pinned to a full commit SHA")
    return out


def check_workflows(source: str, base: str) -> list[str]:
    declared, out = contract(source, base)
    root = os.path.join(source, ".github")
    for folder, dirs, files in os.walk(root):
        out += [f"{os.path.relpath(os.path.join(folder, n), source)} is a symlink" for n in dirs + files
                if os.path.islink(os.path.join(folder, n))]
    directory = os.path.join(source, WORKFLOWS)
    if os.path.islink(directory) or not os.path.isdir(directory):
        raise Unverifiable(f"no {WORKFLOWS} directory")
    names = sorted(n for n in os.listdir(directory) if n.lower().endswith((".yml", ".yaml")))
    for missing in sorted((set(declared["gates"]) | set(declared["privileged"])) - set(names)):
        out.append(f"{WORKFLOWS}/{missing} is missing")
    for n in names:
        if os.path.islink(os.path.join(directory, n)):
            continue  # already refused
        try:
            out += [f"{WORKFLOWS}/{n}: {m}" for m in check_workflow(n, parse(os.path.join(directory, n)), declared)]
        except Unverifiable as e:
            out.append(f"{WORKFLOWS}/{n}: {e}")
    return out


# --- scanners ------------------------------------------------------------------------------------
def run(command: list[str], cwd: str, env: dict | None = None) -> int:
    print("+", " ".join(command), flush=True)
    return subprocess.run(command, cwd=cwd, env=env).returncode


def scan_secrets(source: str, base: str, gitleaks: str) -> list[str]:
    """Scans a bare copy of HEAD's history, so no file in the repository can configure the scan.

    gitleaks reads `.gitleaks.toml` and `.gitleaksignore` from the directory it scans, and git can be
    told by a committed `.gitattributes`, or a NUL byte, to print a file as binary. A bare copy has no
    files; `--text` and the empty attribute tree cover the rest; `--remerge-diff` shows what a merge itself added.
    Known false positives are the fingerprints (commit, file, rule, line) in the base's IGNORED file.
    """
    with tempfile.TemporaryDirectory() as scratch:
        bare = os.path.join(scratch, "history.git")
        head = git(source, "rev-parse", "HEAD")
        if git(source, "rev-parse", "--is-shallow-repository") != "false":
            raise Unverifiable("the checkout is shallow: its history cannot be scanned")
        if run(["git", "init", "-q", "--bare", bare], scratch) or run(
                ["git", "-C", bare, "fetch", "-q", "--no-tags", os.path.abspath(source), f"{head}:refs/heads/scan"], scratch):
            raise Unverifiable("cannot copy the history")
        env = {"PATH": os.environ["PATH"], "HOME": scratch, "GIT_CONFIG_NOSYSTEM": "1",
               "GIT_ATTR_SOURCE": git(bare, "hash-object", "-t", "tree", "-w", "/dev/null")}
        ignored = os.path.join(scratch, "ignored")
        with open(ignored, "w", encoding="utf-8") as f:
            if git(source, "ls-tree", base, IGNORED):
                f.write(git(source, "show", f"{base}:{IGNORED}") + "\n")
        code = run([gitleaks, "git", bare, "--gitleaks-ignore-path", ignored, "--config", os.path.join(HERE, "gitleaks.toml"), "--redact=100", "--no-banner",
                    "--no-color", "--verbose", "--ignore-gitleaks-allow", "--exit-code", "9",
                    "--log-opts=--text --remerge-diff --full-history refs/heads/scan"], scratch, env)
    if code not in (0, 9):
        raise Unverifiable(f"gitleaks exited {code}")
    return ["gitleaks found a secret in the history"] if code else []


def scan_zizmor(source: str, zizmor: str) -> list[str]:
    """Audits a copy of `.github`, offline, with the repository's own settings and ignores disabled."""
    with tempfile.TemporaryDirectory() as scratch:
        copy = os.path.join(scratch, "repository")
        shutil.copytree(os.path.join(source, WORKFLOWS), os.path.join(copy, WORKFLOWS), symlinks=True)
        env = {"PATH": os.environ["PATH"], "HOME": scratch}
        code = run([zizmor, "--offline", "--no-config", "--no-ignores", "--no-progress", "--color=never",
                    "--min-severity=medium", copy], scratch, env)
    if code not in (0, 11, 12, 13, 14):
        raise Unverifiable(f"zizmor exited {code}")
    return ["zizmor found a medium or high finding"] if code else []


# --- quality -------------------------------------------------------------------------------------
def quality(source: str, base: str) -> list[str]:
    declared, out = contract(source, base)
    if out:
        return out
    spec = declared["quality"]
    with tempfile.TemporaryDirectory() as scratch:
        tar = os.path.join(scratch, "policy.tar")
        git(source, "archive", "--format=tar", "-o", tar, base, POLICY_DIR)
        subprocess.run(["tar", "-xf", tar, "-C", scratch], check=True)
        report = os.path.join(scratch, "tests.json")
        env = {k: os.environ[k] for k in ("PATH", "HOME", "LANG", "RUNNER_TEMP") if k in os.environ} | {"CI": "true"}
        for command in spec["commands"]:
            argv = [a.replace("{policy}", os.path.join(scratch, POLICY_DIR)).replace("{report}", report) for a in command]
            if run(argv, source, env):
                return [f"quality command failed: {' '.join(command)}"]
        if "min_tests" in spec:
            out += check_report(report, spec["min_tests"])
    return out


def check_report(path: str, minimum: int) -> list[str]:
    try:
        with open(path, encoding="utf-8") as f:
            r = json.load(f)
        total, passed = r["numTotalTests"], r["numPassedTests"]
    except (OSError, ValueError, KeyError, TypeError) as e:
        raise Unverifiable(f"no readable test report: {e!r}") from e
    print(f"tests: {passed} passed of {total}, at least {minimum} required")
    out = []
    if passed != total:
        out.append(f"{total - passed} of {total} tests did not pass (skipped and todo tests count)")
    if passed < minimum:
        out.append(f"{passed} tests passed, fewer than the contract's {minimum}")
    return out


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n", 1)[0])
    ap.add_argument("check", choices=["workflows", "secrets", "zizmor", "quality"])
    ap.add_argument("source")
    ap.add_argument("--base", default="")
    ap.add_argument("--gitleaks", default="")
    ap.add_argument("--zizmor", default="")
    a = ap.parse_args(argv)
    try:
        if a.check != "zizmor" and not re.fullmatch(r"[\w./-]+", a.base):
            raise Unverifiable(f"unreadable base ref {a.base!r}")
        refused = {"workflows": lambda: check_workflows(a.source, a.base),
                   "secrets": lambda: scan_secrets(a.source, a.base, a.gitleaks),
                   "zizmor": lambda: scan_zizmor(a.source, a.zizmor),
                   "quality": lambda: quality(a.source, a.base)}[a.check]()
    except (Unverifiable, OSError, subprocess.SubprocessError, KeyError, TypeError, AttributeError) as e:
        print(f"::error::policy {a.check}: could not check: {e}")
        return 2
    for r in refused:
        print(f"::error::policy {a.check}: {r}")
    print(f"policy {a.check}: {'REFUSED' if refused else 'passed'}")
    return 1 if refused else 0


if __name__ == "__main__":
    sys.exit(main())
