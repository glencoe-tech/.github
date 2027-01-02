#!/usr/bin/env python3
"""The security and quality policy behind .github/workflows/policy.yml (README.md).

policy.py workflows SOURCE --base REF            check SOURCE's workflows against its contract's locks and the rules
policy.py secrets   SOURCE --base REF --gitleaks BIN   scan SOURCE's history, ignoring every setting SOURCE carries
policy.py zizmor    SOURCE --zizmor BIN          audit SOURCE's workflows, ignoring every setting SOURCE carries
policy.py vulnerabilities SOURCE --base REF --osv-scanner BIN   refuse dependency vulnerabilities the change adds
policy.py quality   SOURCE --base REF            run the contract's quality commands
policy.py profiles  SOURCE --base REF --policy-root DIR --image IMAGE   run the stack quality profiles (policy-v3)
policy.py lock      SOURCE                       print each workflow's digest, for a contract's `locked`

The contract is SOURCE's `.github/policy/`, read from REF (the protected base branch), never from the
commit under test. It changes through a pull request that changes nothing else. `secrets` alone runs
without a contract, so repo-minimum-gates can give every repository this scan. Exit codes: 0 pass,
1 refused, 2 could not check. Only 0 is a pass.
"""
from __future__ import annotations

import argparse
import functools
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
import tomllib
from datetime import date

import yaml

HERE = os.path.dirname(os.path.abspath(__file__))
POLICY_DIR = ".github/policy"
CONTRACT = POLICY_DIR + "/contract.json"
IGNORED = POLICY_DIR + "/gitleaksignore"
OSV_IGNORED = POLICY_DIR + "/osv-scanner.toml"
FINGERPRINT = re.compile(r"[0-9a-f]{40}:.+:[^:]+:[0-9]+")
WORKFLOWS = ".github/workflows"
TRIGGERS = {"pull_request", "push", "workflow_dispatch", "schedule", "workflow_call"}
PINNED_ACTION = re.compile(r"[\w.-]+/[\w./-]+@[0-9a-f]{40}")
SECRETS = re.compile(r"\bsecrets\b", re.I)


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


def parse(content: bytes) -> dict:
    try:
        document = yaml.load(content.decode("utf-8"), Strict)  # noqa: S506  a SafeLoader subclass
    except (UnicodeDecodeError, yaml.YAMLError) as e:
        raise Unverifiable(f"unreadable: {e}") from e
    if not isinstance(document, dict):
        raise Unverifiable("not a mapping")
    return document


# --- git -----------------------------------------------------------------------------------------
def git(source: str, *args: str, env: dict | None = None) -> str:
    done = subprocess.run(["git", "-C", source, *args], capture_output=True, text=True, env=env)
    if done.returncode:
        raise Unverifiable(f"git {args[0]} failed: {done.stderr.strip()}")
    return done.stdout.strip()


def load(source: str, ref: str) -> dict:
    """The contract committed at `ref`, refused unless it is complete."""
    try:
        declared = json.loads(git(source, "show", f"{ref}:{CONTRACT}"))
    except Unverifiable as e:
        raise Unverifiable(f"no {CONTRACT} on {ref}: {e}") from e
    except json.JSONDecodeError as e:
        raise Unverifiable(f"{CONTRACT} on {ref} is not JSON: {e}") from e
    expected = {"version", "locked", "runners", "quality"}
    if not isinstance(declared, dict) or set(declared) - {"profiles"} != expected or declared["version"] != 1:
        raise Unverifiable(f"{CONTRACT} on {ref} must have exactly {sorted(expected)}, optionally `profiles`, version 1")
    where = f"{CONTRACT} on {ref}"
    declared["profiles"] = profiles_spec(declared.get("profiles", {"mode": CLEAN}), where)
    if not isinstance(declared["locked"], dict) or not declared["locked"]:
        raise Unverifiable(f"{where}: `locked` must be a non-empty object: it would prove nothing")
    runners = declared["runners"]
    if not isinstance(runners, list) or not runners or not all(isinstance(r, str) and r for r in runners):
        raise Unverifiable(f"{where}: `runners` must be a non-empty list of runner labels")
    spec = declared["quality"]
    if not isinstance(spec, dict) or not set(spec) <= {"commands", "min_tests"}:
        raise Unverifiable(f"{where}: `quality` must be an object with `commands` and, optionally, `min_tests`")
    commands = spec.get("commands")
    if not isinstance(commands, list) or not commands or not all(
            isinstance(c, list) and c and all(isinstance(a, str) and a for a in c) for c in commands):
        raise Unverifiable(f"{where}: `quality.commands` must be a non-empty list of commands, each a non-empty list of strings")
    if "min_tests" in spec and (type(spec["min_tests"]) is not int or spec["min_tests"] < 1):
        raise Unverifiable(f"{where}: `quality.min_tests` must be a whole number of at least 1")
    for name, allowed in declared["locked"].items():
        digests = [allowed] if isinstance(allowed, str) else allowed
        if not isinstance(digests, list) or not digests or not all(isinstance(d, str) and re.fullmatch(r"[0-9a-f]{64}", d) for d in digests):
            raise Unverifiable(f"{CONTRACT} on {ref}: `locked.{name}` must be a digest or a non-empty list of digests")
        declared["locked"][name] = digests
    return declared


def changed_paths(source: str, base: str) -> tuple[str, list[str]]:
    """The merge base, and the paths the change under test touches since it."""
    merge_base = git(source, "merge-base", base, "HEAD")
    return merge_base, [p for p in git(source, "diff", "--name-only", "--no-renames", "-z", merge_base, "HEAD").split("\0") if p]


def contract(source: str, base: str) -> tuple[dict, dict | None, list[str]]:
    """The base's contract, the proposed one for a contract-only change (else None), and the refusals.

    The commit under test is always checked against the base's contract. A change to the contract is an
    ordinary pull request of its own: nothing else may change with it, so a pull request cannot loosen the
    rules it is itself checked by. It must also pass under the contract it proposes, so it cannot leave
    the repository with a contract every later pull request fails, its own repair included. Whoever may
    merge to the base merges it. The ruleset's bypass is for when the policy cannot run, not for this.
    """
    declared = load(source, base)
    _, changed = changed_paths(source, base)
    # The no-regressions baseline is not a rule but a list of findings: a pull request that fixes some removes
    # them in the same change. `policy profiles` refuses any change to it but a shrink.
    inventory = declared["profiles"].get("baseline", {}).get("inventory")
    _, proposed, refused = contract_change(source, [p for p in changed if p != inventory])
    return declared, proposed, refused


def contract_change(source: str, changed: list[str], required: bool = True) -> tuple[bool, dict | None, list[str]]:
    """Whether `changed` touches only POLICY_DIR, the contract HEAD proposes, and the refusals.

    With `required` false (a base with no contract), HEAD need not propose one, but one it adds must be valid.
    """
    own = [p for p in changed if p.startswith(POLICY_DIR + "/")]
    if not own:
        return False, None, []
    if len(own) != len(changed):
        others = sorted(set(changed) - set(own))
        return False, None, [f"{POLICY_DIR}/ changes together with {len(others)} other file(s), {', '.join(others[:3])}"
                             f"{' …' if len(others) > 3 else ''}: change the contract in a pull request of its own, "
                             "merged before the change it allows"]
    proposed = None
    if required or git(source, "ls-tree", "HEAD", CONTRACT):
        try:
            proposed = load(source, "HEAD")
        except Unverifiable as e:
            return False, None, [f"the proposed contract is not valid, and every later pull request would fail on it: {e}"]
    print(f"::warning title=Contract change::this pull request changes only {POLICY_DIR}/ ({', '.join(own)}). "
          "Merging it changes the rules every later pull request is checked against. Read the diff before merging.")
    return True, proposed, []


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
        # Anywhere in a string that holds an expression: where an expression ends depends on its quoting.
        if SECRETS.search(text) and ("${{" in text or path.endswith(".if")):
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


def value(node: yaml.Node | None, key: str) -> yaml.Node | None:
    return next((v for k, v in node.value if k.value == key), None) if isinstance(node, yaml.MappingNode) else None


def digest(content: bytes) -> str:
    """The whole file's digest, the same only for another commit SHA (and ` # v…` comment) of a step's pinned action."""
    parse(content)  # refuses what two parsers could read differently
    text = content.decode("utf-8")
    jobs = value(yaml.compose(text, Strict), "jobs")
    spans = []
    for _, job in jobs.value if isinstance(jobs, yaml.MappingNode) else []:
        found = value(job, "steps")
        for step in found.value if isinstance(found, yaml.SequenceNode) else []:
            uses = value(step, "uses")
            if isinstance(uses, yaml.ScalarNode):
                spans.append((uses.start_mark.index, uses.end_mark.index))
    for start, end in sorted(spans, reverse=True):
        if PINNED_ACTION.fullmatch(text[start:end]):
            comment = re.match(r" # v[\w.]+(?=\n)", text[end:])
            text = text[:end - 40] + "SHA" + text[end + (comment.end() if comment else 0):]
    return hashlib.sha256(text.encode()).hexdigest()


def check_open(document: dict, declared: dict) -> list[str]:
    """A workflow the contract does not lock. It must have no way to a credential."""
    out = []
    out += [f"trigger {t!r} is not allowed" for t in sorted(set(triggers(document)) - TRIGGERS)]
    if "permissions" not in document:
        out.append("no top-level `permissions`")
    elif writes(document["permissions"]):
        out.append("top-level `permissions` grants write")
    out += [f"reads secrets ({p})" for p in reads_secrets(document)]
    jobs = document.get("jobs")
    if not isinstance(jobs, dict) or not jobs:
        raise Unverifiable("no readable `jobs`")
    for name, job in jobs.items():
        if not isinstance(job, dict):
            raise Unverifiable(f"unreadable job {name!r}")
        for keys in (document, job, *steps(job)):
            out += [f"key {k!r} is not lower case: GitHub may still read it" for k in keys if k != str(k).lower()]
        if "permissions" in job and writes(job["permissions"]):
            out.append(f"job {name!r} grants write permissions")
        out += [f"job {name!r} sets `{k}`: only a locked workflow may" for k in ("environment", "secrets", "uses") if k in job]
        if not isinstance(job.get("runs-on"), str) or job["runs-on"] not in declared["runners"]:
            out.append(f"job {name!r}: runs-on {job.get('runs-on')!r} is not one of {declared['runners']}")
        out += [f"job {name!r}: {s['uses']!r} is not pinned to a full commit SHA" for s in steps(job)
                if "uses" in s and not PINNED_ACTION.fullmatch(str(s["uses"]))]
    return out


def committed(source: str, folder: str) -> dict[str, bytes]:
    """The regular files committed under `folder`, read from Git so no checkout setting or link changes them."""
    found = {}
    for entry in filter(None, git(source, "ls-tree", "-r", "-z", "HEAD", folder + "/").split("\0")):
        meta, path = entry.split("\t", 1)
        mode, _, blob = meta.split()
        if mode not in ("100644", "100755"):
            raise Unverifiable(f"{path} is not a regular file")
        found[path] = subprocess.run(["git", "-C", source, "cat-file", "blob", blob], capture_output=True, check=True).stdout
    return found


def workflow_files(source: str) -> dict[str, bytes]:
    committed(source, ".github")  # refuses a link anywhere under .github
    files = {os.path.basename(p): c for p, c in committed(source, WORKFLOWS).items()
             if os.path.dirname(p) == WORKFLOWS and p.lower().endswith((".yml", ".yaml"))}
    if not files:
        raise Unverifiable(f"no workflow in {WORKFLOWS}")
    return files


def workflows_under(declared: dict, files: dict[str, bytes]) -> list[str]:
    out = [f"{WORKFLOWS}/{n} is locked and missing" for n in sorted(set(declared["locked"]) - set(files))]
    for n, content in sorted(files.items()):
        try:
            if n in declared["locked"]:
                found = [] if digest(content) in declared["locked"][n] else [
                    f"locked, and its digest is {digest(content)}: first merge a contract-only pull request that allows it"]
            else:
                found = check_open(parse(content), declared)
        except (Unverifiable, UnicodeDecodeError) as e:
            found = [str(e)]
        out += [f"{WORKFLOWS}/{n}: {m}" for m in found]
    return out


def check_workflows(source: str, base: str) -> list[str]:
    declared, proposed, out = contract(source, base)
    files = workflow_files(source)
    out += workflows_under(declared, files)
    if proposed is not None:
        out += [f"under the proposed contract: {m}" for m in workflows_under(proposed, files)]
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
    Known false positives are the fingerprints (commit, file, rule, line) in the base's IGNORED file. Each
    names its commit, and excepts only the finding with exactly that fingerprint. gitleaks gets no ignore
    file: it would read `file:rule:line` in every commit, and `c:a:rule:line` too, for a path named `c:a`.
    A base with no contract (a repo-minimum-gates caller) gets the same scan and the same POLICY_DIR rule.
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
        # Empty, so gitleaks reads no ignore file of its own choosing.
        ignored = os.path.join(scratch, "ignored")
        open(ignored, "w", encoding="utf-8").close()
        # A contract-only change scans only its own commits: it is how a repository records a fingerprint
        # for a finding already on the base (after a squash merge, say), which a full scan would refuse first.
        if git(source, "ls-tree", base, CONTRACT):
            _, proposed, refused = contract(source, base)
            only = proposed is not None
        else:
            only, _, refused = contract_change(source, changed_paths(source, base)[1], required=False)
        if refused:
            return refused
        # A fingerprint-only change scans only its own commits, which no base entry can name, and is the
        # repair for the base's file: it answers for the file it proposes instead.
        pinned, refused = (set(), fingerprints(source, "HEAD")[1]) if only else fingerprints(source, base)
        if refused:
            return refused
        report = os.path.join(scratch, "report.json")
        scope = f"{changed_paths(source, base)[0]}..refs/heads/scan" if only else "--full-history refs/heads/scan"
        code = run([gitleaks, "git", bare, "--gitleaks-ignore-path", ignored, "--config", os.path.join(HERE, "gitleaks.toml"), "--redact=100", "--no-banner",
                    "--no-color", "--verbose", "--ignore-gitleaks-allow", "--exit-code", "9", "--report-format", "json",
                    "--report-path", report, f"--log-opts=--text --remerge-diff {scope}"], scratch, env)
        if code not in (0, 9):
            raise Unverifiable(f"gitleaks exited {code}")
        with open(report, encoding="utf-8") as f:
            found = json.load(f) if code else []
    left = [x for x in found if x["Fingerprint"] not in pinned]
    if len(left) < len(found):
        print(f"{len(found) - len(left)} finding(s) excepted by a fingerprint in the base's {IGNORED}")
    return ["gitleaks found a secret in the history"] if left or (code and not found) else []


def fingerprints(source: str, ref: str) -> tuple[set[str], list[str]]:
    """The commit-pinned fingerprints in `ref`'s IGNORED file, and a refusal for each other line."""
    if not git(source, "ls-tree", ref, IGNORED):
        return set(), []
    pinned, refused = set(), []
    # Unstripped, so the line numbers are the file's.
    text = subprocess.run(["git", "-C", source, "show", f"{ref}:{IGNORED}"], capture_output=True, text=True, check=True).stdout
    for n, line in enumerate(text.split("\n"), 1):
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        if FINGERPRINT.fullmatch(line):
            pinned.add(line)
        else:
            refused.append(f"{IGNORED} on {ref}, line {n}: not a commit:file:rule:line fingerprint")
    return pinned, refused


def scan_zizmor(source: str, zizmor: str) -> list[str]:
    """Audits a copy of the workflows with the repository's own settings and ignores disabled.

    With ZIZMOR_GITHUB_TOKEN the online audits run too: they refuse an action SHA that is not in the
    action's own history (a fork's commit), which the lock's allowance for bumps would otherwise let in.
    """
    with tempfile.TemporaryDirectory() as scratch:
        copy = os.path.join(scratch, "repository")
        os.makedirs(os.path.join(copy, WORKFLOWS))
        for n, content in workflow_files(source).items():
            with open(os.path.join(copy, WORKFLOWS, n), "wb") as f:
                f.write(content)
        env = {"PATH": os.environ["PATH"], "HOME": scratch}
        token = os.environ.get("ZIZMOR_GITHUB_TOKEN")
        mode = [] if token else ["--offline"]
        code = run([zizmor, *mode, "--no-config", "--no-ignores", "--no-progress", "--color=never",
                    "--min-severity=medium", copy], scratch, env | ({"ZIZMOR_GITHUB_TOKEN": token} if token else {}))
    if code not in (0, 11, 12, 13, 14):
        raise Unverifiable(f"zizmor exited {code}")
    return ["zizmor found a medium or high finding"] if code else []


# --- vulnerabilities -----------------------------------------------------------------------------
OSV_FIELDS = {"id", "reason", "effectiveUntil"}
OSV_MAX_DAYS = 366
# A scan is stopped after this long (an untrustworthy scan). It stays at or under osv-scanner's own 300 s
# OSV query timeout (pkg/osvscanner/scan.go), so a slow OSV fails fast here, before osv-scanner's own error.
OSV_TIMEOUT = 300
NPM_LOCKS = {"package-lock.json", "npm-shrinkwrap.json", "pnpm-lock.yaml", "yarn.lock", "bun.lock"}
PYTHON_LOCKS = {"uv.lock", "poetry.lock", "pdm.lock", "Pipfile.lock", "pylock.toml"}
UNSCANNED_DIRS = {"node_modules", "vendor", "testdata"}


def toml_string(text: str) -> str:
    """A TOML basic string. JSON's ASCII escapes write a non-BMP character as a surrogate pair, which TOML
    refuses (osv-scanner then exits 127), so characters are written as UTF-8; DEL is the one control
    character JSON leaves bare that TOML does not allow."""
    return json.dumps(text, ensure_ascii=False).replace("\x7f", "\\u007f")


def osv_ignores(source: str, ref: str, proposed: bool = False) -> tuple[str, list[str]]:
    """The osv-scanner config holding the exceptions at `ref` that are in effect today, and the refusals.

    The file is osv-scanner's own format, restricted to `[[IgnoredVulns]]` entries that each carry an `id`,
    a `reason` and an `effectiveUntil` date, so no exception is silent or indefinite. The config handed to
    osv-scanner is written here and holds only the entries whose date is after today: osv-scanner reads a
    zero date (year 1 in UTC) as never expiring (internal/config/config.go isInEffect), so its own expiry
    is never relied on. A proposed entry must end after today and within OSV_MAX_DAYS. Ids are unique.
    """
    if not git(source, "ls-tree", ref, OSV_IGNORED):
        return "", []
    text = git(source, "show", f"{ref}:{OSV_IGNORED}")
    where = f"{OSV_IGNORED} on {ref}"
    try:
        entries = tomllib.loads(text)
    except tomllib.TOMLDecodeError as e:
        return "", [f"{where} is not TOML: {e}"]
    out, config, seen, today = [], [], set(), date.today().toordinal()
    if set(entries) - {"IgnoredVulns"}:
        out.append(f"{where} may hold only [[IgnoredVulns]] entries, not {sorted(set(entries) - {'IgnoredVulns'})}")
    for n, e in enumerate(entries.get("IgnoredVulns", [])):
        if not isinstance(e, dict) or set(e) != OSV_FIELDS:
            out.append(f"{where}: entry {n + 1} must have exactly {sorted(OSV_FIELDS)}")
            continue
        if not all(isinstance(e[k], str) and e[k].strip() for k in ("id", "reason")) or not isinstance(e["effectiveUntil"], date):
            out.append(f"{where}: entry {n + 1} needs a non-empty id and reason and an unquoted effectiveUntil date")
            continue
        until = e["effectiveUntil"] if type(e["effectiveUntil"]) is date else e["effectiveUntil"].date()
        if e["id"] in seen:
            out.append(f"{where}: entry {n + 1} repeats {e['id']}")
        seen.add(e["id"])
        if proposed and not today < until.toordinal() <= today + OSV_MAX_DAYS:
            out.append(f"{where}: entry {n + 1} ({e['id']}) is in effect until {until}: it must end after today and "
                       f"within {OSV_MAX_DAYS} days")
        elif until.toordinal() > today:
            config.append(f"[[IgnoredVulns]]\nid = {toml_string(e['id'])}\nreason = {toml_string(e['reason'])}\n"
                          f"effectiveUntil = {until.isoformat()}\n")
        else:
            print(f"exception for {e['id']} ended {until}: not applied")
    return "\n".join(config), out


def export(source: str, rev: str, dest: str, subtree: str = "") -> None:
    """The files committed at `rev` (only those under `subtree`, if given), every one of them.

    Not `git archive`: it leaves out what a committed `.gitattributes` marks `export-ignore`, even with
    GIT_ATTR_SOURCE set (git 2.51). A throwaway index and `checkout-index` have no such attribute, and
    the empty attribute tree and the config without system or global files leave no filter to run.
    """
    env = {"PATH": os.environ["PATH"], "HOME": os.path.dirname(dest), "GIT_INDEX_FILE": dest + ".index",
           "GIT_ATTR_SOURCE": git(source, "hash-object", "-t", "tree", "-w", "/dev/null"),
           "GIT_CONFIG_NOSYSTEM": "1", "GIT_CONFIG_GLOBAL": os.devnull}
    os.makedirs(dest)
    if subtree and not git(source, "ls-tree", rev, subtree):
        return
    for args in (["read-tree", f"{rev}:{subtree}" if subtree else rev], ["checkout-index", "--all", "--force", f"--prefix={dest}/"]):
        done = subprocess.run(["git", "-C", source, *args], capture_output=True, text=True, env=env)
        if done.returncode:
            raise Unverifiable(f"cannot export {rev}: git {args[0]}: {done.stderr.strip()}")
    os.remove(dest + ".index")


def files(root: str):
    """Every file under `root` but those in UNSCANNED_DIRS, as paths relative to it."""
    for directory, dirs, names in os.walk(root):
        dirs[:] = sorted(d for d in dirs if d not in UNSCANNED_DIRS)
        for n in sorted(names):
            yield os.path.relpath(os.path.join(directory, n), root)


def requirements_lock(name: str) -> bool:
    """A pip-compile lock (`requirements.lock`, `dev-requirements.lock`): osv-scanner reads only `*requirements*.txt` by name."""
    return "requirements" in name and name.endswith(".lock")


def requirements_file(name: str) -> bool:
    return requirements_lock(name) or ("requirements" in name and name.endswith(".txt"))


def python_lock(name: str) -> bool:
    return name in PYTHON_LOCKS or requirements_file(name)


def local(root: str, path: str, target: str) -> str:
    """`target`, named in `path`, as a path relative to `root` if it is a local path inside it, else ""."""
    target = target.removeprefix("file:")
    if not target or "://" in target or re.match(r"[a-z]+\+", target) or os.path.isabs(target):
        return ""
    resolved = os.path.normpath(os.path.join(os.path.dirname(path), target))
    return "" if resolved == ".." or resolved.startswith("../") else resolved


@functools.lru_cache(maxsize=None)
def members(root: str, lock: str) -> frozenset[str]:
    """The directories (relative to `root`) whose manifests the lockfile `lock` resolves, beyond its own.

    Only formats that name their members: npm `packages`, pnpm `importers`, uv editable or virtual sources,
    and a requirements file's local `-e` lines. Any other lockfile covers its own directory only.
    """
    here, name, out = os.path.dirname(lock), os.path.basename(lock), set()
    try:
        with open(os.path.join(root, lock), "rb") as f:
            raw = f.read()
        if name in ("package-lock.json", "npm-shrinkwrap.json"):
            out = {k for k in json.loads(raw).get("packages", {}) if k and "node_modules" not in k.split("/")}
        elif name == "pnpm-lock.yaml":
            text = raw.decode()
            # Every `importers:` block: pnpm 11 and later write the lockfile as two YAML documents, the first
            # for pnpm's own configuration dependencies (importer `.` only), the second for the workspace.
            # One importer per line: a member's name never crosses a line break, and an importer with nothing
            # to install is written as an empty flow mapping (`packages/core: {}`), which still names it.
            out = {member for block in re.finditer(r"^importers:\n((?:[ \t]+.*\n|\n)*)", text, re.M)
                   for member in re.findall(r"^  ['\"]?([^'\"\s:][^'\"\n]*?)['\"]?:(?:[ \t]*\{\})?[ \t]*$", block[1], re.M)} - {"."}
        elif name == "uv.lock":
            for package in tomllib.loads(raw.decode()).get("package", []):
                source = package.get("source") or {}
                out |= {source[k] for k in ("editable", "virtual") if isinstance(source.get(k), str)}
        elif requirements_file(name):
            for m in re.finditer(r"^\s*(?:-e|--editable)(?:\s+|=)(\S+)", raw.decode(), re.M):
                target = local(root, lock, m[1])
                out |= {os.path.relpath(target, here) if here else target} if target else set()
    except (OSError, ValueError, UnicodeDecodeError, AttributeError):
        return frozenset()
    return frozenset(os.path.normpath(os.path.join(here, m)) for m in out)


def needs_lock(root: str, path: str) -> str:
    """The ecosystem whose lockfile `path` needs, if it is a manifest that declares dependencies. Unreadable counts."""
    name = os.path.basename(path)
    if name not in ("go.mod", "package.json", "pyproject.toml", "setup.py", "setup.cfg", "Pipfile") \
            and not ("requirements" in name and name.endswith(".in")):
        return ""
    kind = {"go.mod": "go", "package.json": "npm"}.get(name, "python")
    try:
        with open(os.path.join(root, path), "rb") as f:
            raw = f.read()
        if name == "go.mod":
            # Only `require` declares a dependency: osv-scanner does not report the `go` line's stdlib
            # (pkg/osvscanner/osvscanner.go filterAndOverrideGoVersion), so a go.mod without one yields nothing.
            return kind if re.search(rb"^\s*require\b", raw, re.M) else ""
        if name in ("setup.py", "setup.cfg"):
            return kind if b"install_requires" in raw or b"extras_require" in raw else ""
        if name == "Pipfile":
            data = tomllib.loads(raw.decode())
            return kind if data.get("packages") or data.get("dev-packages") else ""
        if name == "package.json":
            data = json.loads(raw)
            return kind if any(isinstance(data.get(k), dict) and data[k]
                               for k in ("dependencies", "devDependencies", "optionalDependencies", "peerDependencies")) else ""
        if name == "pyproject.toml":
            data = tomllib.loads(raw.decode())
            project, tool = data.get("project", {}), data.get("tool", {})
            poetry = tool.get("poetry", {})
            declared = [project.get("dependencies"), project.get("optional-dependencies"), data.get("dependency-groups"),
                        {"dependencies", "optional-dependencies"} & set(project.get("dynamic", [])),
                        {k: v for k, v in (poetry.get("dependencies") or {}).items() if k != "python"},
                        poetry.get("dev-dependencies"),
                        any(isinstance(g, dict) and g.get("dependencies") for g in (poetry.get("group") or {}).values()),
                        tool.get("pdm", {}).get("dev-dependencies"), tool.get("uv", {}).get("dev-dependencies")]
            return kind if any(declared) else ""
        return kind if any(line.split("#")[0].strip() for line in raw.decode().splitlines()) else ""
    except (ValueError, UnicodeDecodeError, AttributeError):
        return kind


NAME = r"[A-Za-z0-9](?:[A-Za-z0-9._-]*[A-Za-z0-9])?"
# A requirements line this check accepts: an exact pin, an environment marker in plain characters, and
# hashes. Anything else is refused, not interpreted: pip and osv-scanner read requirements files
# differently (environment variables, encodings, line joins, options), and a line they read differently
# could install a package osv-scanner never looks up. pip-compile writes only this form.
PIN = re.compile(NAME + r"(\[\s*" + NAME + r"(\s*,\s*" + NAME + r")*\s*\])?\s*===?\s*[A-Za-z0-9][A-Za-z0-9.+!_-]*"
                 r"(\s*;\s*[A-Za-z0-9_.<>=!~'\" ()-]+)?(\s+--hash[=\s](sha256|sha384|sha512):[0-9a-f]+)*")
# Options pip-compile and hand-written lock files use. None installs a package but -r and -e, checked below.
OPTIONS = {"-r", "--requirement", "-e", "--editable", "-c", "--constraint", "-i", "--index-url", "--extra-index-url",
           "-f", "--find-links", "--trusted-host", "--no-binary", "--only-binary", "--prefer-binary", "--require-hashes",
           "--pre", "--no-index"}
MANIFESTS = {"go.mod", "go.sum", "package.json", "pyproject.toml", "setup.py", "setup.cfg", "Pipfile"}


def logical_lines(content: str):
    """(first line number, text) for each logical line, joined as pip joins them (pip req_file.join_lines)."""
    pending, start = [], 0
    for number, line in enumerate(content.split("\n"), 1):
        line = line.removesuffix("\r")
        comment = re.match(r"\s*#", line)
        if line.endswith("\\") and not comment:
            start = start if pending else number
            pending.append(line[:-1])
            continue
        if pending:
            yield start, "".join(pending) + (" " + line if comment else line)
            pending = []
        else:
            yield number, line
    if pending:
        yield start, "".join(pending)


def unpinned(root: str) -> list[str]:
    """`file:line` for each requirements line this check cannot vouch osv-scanner reads as pip installs it.

    Accepted: exact `==` pins (PIN), the options in OPTIONS, comments. `-e` must be a directory in the
    tree, whose own manifest must then be covered (`uncovered`); `-r` a requirements file in the tree,
    checked in turn; neither under UNSCANNED_DIRS or through a symlink. The file must be plain UTF-8: no
    BOM, no coding declaration, no line break pip sees and osv-scanner (which splits on "\\n") does not.
    """
    out = []
    real_root = os.path.realpath(root)
    for path in files(root):
        if not requirements_file(os.path.basename(path)):
            continue
        with open(os.path.join(root, path), "rb") as f:
            raw = f.read()
        try:
            content = raw.decode("utf-8")
        except UnicodeDecodeError as e:
            out.append(f"{path}:{raw.count(b'%c' % 10, 0, e.start) + 1}")
            continue
        joined = re.search(r"\ufeff|\r(?!\n)|[\x0b\x0c\x1c-\x1e\x85\u2028\u2029]", content) or \
            re.search(r"coding[:=]", "\n".join(content.split("\n")[:2]))  # pip honours a PEP 263 declaration
        if joined:
            out.append(f"{path}:{content.count(chr(10), 0, joined.start()) + 1}")
            continue
        for number, logical in logical_lines(content):
            text = re.sub(r"(^|\s)#.*", "", logical).strip()
            if not text:
                continue
            if not text.startswith("-"):
                bad = not PIN.fullmatch(text)
            else:
                if text.startswith("--"):
                    long = re.match(r"(--[a-z-]+)(?:=|\s+|$)(.*)", text)
                    option, value = (long[1], long[2]) if long else (None, "")
                else:
                    option, value = text[:2], text[2:].lstrip(" =")
                bad = option not in OPTIONS
                if not bad and option in ("-r", "--requirement", "-e", "--editable"):
                    target = local(root, path, value.strip())
                    full = os.path.join(root, target)
                    bad = (not target or bool(UNSCANNED_DIRS & set(target.split("/")))
                           or os.path.realpath(full) != os.path.normpath(os.path.join(real_root, target))
                           or (not os.path.isdir(full) if option in ("-e", "--editable")
                               else not os.path.isfile(full) or not requirements_file(os.path.basename(target))))
            if bad:
                out.append(f"{path}:{number}")
    return out


def linked(root: str) -> list[str]:
    """Dependency files committed as symbolic links: osv-scanner does not read them, pip and npm do."""
    return [p for p in files(root) if os.path.islink(os.path.join(root, p))
            and (os.path.basename(p) in MANIFESTS | NPM_LOCKS | PYTHON_LOCKS or python_lock(os.path.basename(p))
                 or ("requirements" in os.path.basename(p) and os.path.basename(p).endswith(".in")))]


def uncovered(root: str, sources: set[str]) -> list[str]:
    """Manifests that declare dependencies with no lockfile osv-scanner read beside them, or above them naming them."""
    out = []
    for path in files(root):
        kind = needs_lock(root, path)
        if not kind:
            continue
        here = os.path.dirname(path)
        if kind == "go":
            covered = path in sources
        else:
            covered = any((os.path.basename(s) in NPM_LOCKS if kind == "npm" else python_lock(os.path.basename(s)))
                          and (os.path.dirname(s) == here or (here or ".") in members(root, s)) for s in sources)
        if not covered:
            out.append(path)
    return out


def severity(score: str) -> tuple[float, str]:
    try:
        s = float(score)
    except (TypeError, ValueError):
        return 11.0, "unknown severity"  # sorts first: an unrated finding is never assumed low
    return s, ("critical" if s >= 9 else "high" if s >= 7 else "medium" if s >= 4 else "low") + f" {s:g}"


def osv_scan(osv: str, root: str, config: str, scratch: str) -> tuple[dict, int, set[str]]:
    """Every (file, ecosystem, package, vulnerability) osv-scanner reports under `root`, the package count and the files read.

    Trusted only when osv-scanner exits 0 (none) or 1 (some), logged no error and wrote a complete report.
    Its exit 1 outranks a logged error (cmd/osv-scanner/internal/cmd/run.go), so with --verbosity=error any
    output on stderr is an error and the scan is not trusted. Call analysis is off: it builds the code.
    Resolution is off: locked versions need none, and it would query registries for private packages.
    """
    report = os.path.join(scratch, os.path.basename(root) + ".json")
    locks = [x for p in files(root) if requirements_lock(os.path.basename(p)) for x in ("-L", "requirements.txt:" + os.path.join(root, p))]
    command = [osv, "scan", "source", "--recursive", "--no-ignore", "--allow-no-lockfiles", "--all-packages",
               "--no-call-analysis=all", "--no-resolve", "--config", config, "--format", "json", "--output-file", report,
               "--verbosity", "error", *locks, root]
    print("+", " ".join(command), flush=True)
    started = time.monotonic()
    done = subprocess.run(command, cwd=scratch, env={"PATH": os.environ["PATH"], "HOME": scratch},
                          capture_output=True, text=True, timeout=OSV_TIMEOUT)
    print(f"osv-scanner exited {done.returncode} after {time.monotonic() - started:.1f} s")
    if done.returncode not in (0, 1) or done.stderr.strip():
        raise Unverifiable(f"osv-scanner exited {done.returncode}: {done.stderr.strip()[-2000:] or 'no message'}")
    try:
        with open(report, encoding="utf-8") as f:
            results = json.load(f)["results"]
    except (OSError, ValueError, KeyError) as e:
        raise Unverifiable(f"osv-scanner wrote no readable report: {e!r}") from e
    found, packages, sources = {}, 0, set()
    for r in results:
        path = os.path.relpath(r["source"]["path"], root)
        for p in r["packages"]:
            packages += 1
            sources.add(path)
            groups = p.get("groups") or []
            if p.get("vulnerabilities") and not groups:
                raise Unverifiable(f"osv-scanner reported vulnerabilities without groups for {p['package']['name']}")
            for g in groups:
                found[(path, p["package"]["ecosystem"], p["package"]["name"], min(g["ids"]))] = g.get("max_severity", "")
    if (done.returncode == 1) != bool(found):
        raise Unverifiable(f"osv-scanner exited {done.returncode} but reported {len(found)} vulnerabilities")
    return found, packages, sources


def describe(key: tuple, score: str) -> str:
    path, ecosystem, name, vid = key
    return f"{vid} ({severity(score)[1]}) in {ecosystem} {name}, {path}"


def scan_vulnerabilities(source: str, base: str, osv: str) -> list[str]:
    """Refuses every known vulnerability the change adds to its dependencies, at any severity.

    The baseline is the merge base, scanned in the same job against the same database, so an advisory
    published today for a dependency already on the base is not this change's: it is reported as
    existing. A finding is a (file, ecosystem, package, vulnerability); changing a version keeps it.
    If the base cannot be scanned, the baseline is empty and every finding counts as new: a stricter
    check, never a looser one. A head whose manifests declare dependencies that no lockfile osv-scanner
    read covers cannot be checked. Exceptions are the base's OSV_IGNORED. A contract-only change is
    scanned within `.github/policy/` only, where it can add a file, and its exceptions must be valid.
    """
    _, proposed, refused = contract(source, base)
    if refused:
        return refused
    out = osv_ignores(source, "HEAD", proposed=True)[1] if proposed is not None else []
    ignores, invalid = osv_ignores(source, base)
    if invalid and proposed is None:
        raise Unverifiable("; ".join(invalid))
    if invalid:  # a contract-only change may be the repair: scan it with no exceptions at all
        print(f"::warning title=Invalid exceptions on the base::{'; '.join(invalid)}. Applying none.")
        ignores = ""
    scope = POLICY_DIR if proposed is not None else ""
    if scope:
        print(f"contract-only change: scanning {scope}/ only")
    merge_base, _ = changed_paths(source, base)
    with tempfile.TemporaryDirectory() as scratch:
        config = os.path.join(scratch, "osv-scanner.toml")
        with open(config, "w", encoding="utf-8") as f:
            f.write(ignores)
        export(source, "HEAD", os.path.join(scratch, "head"), scope)
        head, packages, sources = osv_scan(osv, os.path.join(scratch, "head"), config, scratch)
        print(f"head: {packages} packages in {len(sources)} files, {len(head)} vulnerabilities")
        links = linked(os.path.join(scratch, "head"))
        if links:
            raise Unverifiable(f"{', '.join(links[:10])} are symbolic links, which osv-scanner does not read. Commit the file itself")
        loose = unpinned(os.path.join(scratch, "head"))
        if loose:
            raise Unverifiable(f"requirements lines that are not exact `==` pins, which osv-scanner cannot check: {', '.join(loose[:10])}"
                               f"{' …' if len(loose) > 10 else ''}. Pin them (pip-compile writes pins); see the policy README for the accepted form")
        missing = uncovered(os.path.join(scratch, "head"), sources)
        if missing:
            raise Unverifiable(f"{', '.join(missing)} declare dependencies that no lockfile osv-scanner read covers "
                               "(npm: package-lock.json, pnpm-lock.yaml, yarn.lock, bun.lock; Python: uv.lock, poetry.lock, "
                               "pdm.lock, requirements*.txt or requirements*.lock; Go: go.mod itself). Commit or fix the lockfile")
        export(source, merge_base, os.path.join(scratch, "base"), scope)
        scoped = lambda found: {(os.path.join(scope, k[0]), *k[1:]): v for k, v in found.items()}  # noqa: E731
        try:
            before, packages, sources = osv_scan(osv, os.path.join(scratch, "base"), config, scratch)
            print(f"base {merge_base[:12]}: {packages} packages in {len(sources)} files, {len(before)} vulnerabilities")
        except (Unverifiable, subprocess.SubprocessError, OSError) as e:
            print(f"::warning title=No vulnerability baseline::the base {merge_base[:12]} could not be scanned ({e}). "
                  "Every finding counts as new.")
            before = {}
    head, before = scoped(head), scoped(before)
    order = lambda k: (-severity(head.get(k, before.get(k)))[0], k)  # noqa: E731
    existing = [k for k in sorted(head.keys() & before.keys(), key=order) if severity(head[k])[0] >= 7]
    if existing:
        print(f"::warning title=Existing vulnerabilities::{len(existing)} critical, high or unrated vulnerabilities are "
              "already on the base. Not this change's; Renovate's Dependency Dashboard tracks them.")
        for k in existing:
            print(f"  existing: {describe(k, head[k])}")
    for k in sorted(before.keys() - head.keys(), key=order):
        print(f"  fixed: {describe(k, before[k])}")
    return out + [f"adds {describe(k, head[k])}" for k in sorted(head.keys() - before.keys(), key=order)]


# --- quality -------------------------------------------------------------------------------------
def quality(source: str, base: str) -> list[str]:
    declared, proposed, out = contract(source, base)
    if out:
        return out
    out = quality_under(source, base, declared)
    if proposed is not None and not out:
        out = [f"under the proposed contract: {m}" for m in quality_under(source, "HEAD", proposed)]
    return out


def quality_under(source: str, ref: str, declared: dict) -> list[str]:
    """Runs the contract's commands, with `{policy}` the `.github/policy/` committed at `ref`."""
    spec, out = declared["quality"], []
    with tempfile.TemporaryDirectory() as scratch:
        tar = os.path.join(scratch, "policy.tar")
        git(source, "archive", "--format=tar", "-o", tar, ref, POLICY_DIR)
        subprocess.run(["tar", "-xf", tar, "-C", scratch], check=True)
        report = os.path.join(scratch, "tests.json")
        # LD_LIBRARY_PATH is the trusted job's own, set by setup-python: on a self-hosted runner its Python is
        # linked against a libpython that only that path finds. No credential travels in it.
        env = {k: os.environ[k] for k in ("PATH", "HOME", "LANG", "RUNNER_TEMP", "LD_LIBRARY_PATH")
               if k in os.environ} | {"CI": "true"}
        for command in spec["commands"]:
            argv = [a.replace("{policy}", os.path.join(scratch, POLICY_DIR)).replace("{report}", report) for a in command]
            if run(argv, source, env):
                return [f"quality command failed: {' '.join(command)}"]
        # Every test must pass whenever a command writes the report; the floor applies only if declared.
        if "min_tests" in spec or any("{report}" in a for c in spec["commands"] for a in c):
            out += check_report(report, spec.get("min_tests", 0))
    return out


def check_report(path: str, minimum: int) -> list[str]:
    try:
        with open(path, encoding="utf-8") as f:
            r = json.load(f)
        total, passed = r["numTotalTests"], r["numPassedTests"]
    except (OSError, ValueError, KeyError, TypeError) as e:
        raise Unverifiable(f"no readable test report: {e!r}") from e
    print(f"tests: {passed} passed of {total}" + (f", at least {minimum} required" if minimum else ""))
    out = []
    if passed != total:
        out.append(f"{total - passed} of {total} tests did not pass (skipped and todo tests count)")
    if passed < minimum:
        out.append(f"{passed} tests passed, fewer than the contract's {minimum}")
    return out


# --- profiles (policy-v3) ------------------------------------------------------------------------
# The stack quality profiles (glencoe-tech/.github quality-profiles/, owned by GECQ), run from this
# policy's own checkout inside the toolchain image those profiles are qualified in. The repository chooses
# nothing about them: which profiles apply is the census of its tree, their configuration is the
# profile's, and the image has no credential. Its contract (base branch) may name only how its
# dependencies are installed, Go build tags, and, while it cleans up, a no-regressions baseline.
CLEAN, NO_REGRESSIONS = "clean", "no-regressions"
PROFILE_KEYS = {"mode", "setup", "build_tags", "baseline"}
BASELINE_KEYS = {"inventory", "owner", "deadline"}
BUILD_TAG = re.compile(r"[A-Za-z0-9_.]+")
QP = "/policy/quality-profiles/qp.py"
VENV = "/qp-env"
GOMODCACHE = "/tmp/home/go/pkg/mod"  # the image's HOME is /tmp/home; Go modules setup downloads, read-only after


def profiles_spec(spec, where: str) -> dict:
    """The contract's `profiles`, refused unless complete. Absent means clean-only."""
    if not isinstance(spec, dict) or not set(spec) <= PROFILE_KEYS or spec.get("mode") not in (CLEAN, NO_REGRESSIONS):
        raise Unverifiable(f"{where}: `profiles` must be an object with `mode` \"{CLEAN}\" or \"{NO_REGRESSIONS}\" "
                           f"and, optionally, {sorted(PROFILE_KEYS - {'mode'})}")
    setup = spec.get("setup", [])
    if not isinstance(setup, list) or not all(isinstance(c, list) and c and all(isinstance(a, str) and a for a in c) for c in setup):
        raise Unverifiable(f"{where}: `profiles.setup` must be a list of commands, each a non-empty list of strings")
    tags = spec.get("build_tags", [])
    if not isinstance(tags, list) or not all(isinstance(t, list) and t and all(isinstance(x, str) and BUILD_TAG.fullmatch(x) for x in t) for t in tags):
        raise Unverifiable(f"{where}: `profiles.build_tags` must be a list of tag sets, each a non-empty list of Go build tags")
    baseline = spec.get("baseline")
    if spec["mode"] == CLEAN:
        if baseline is not None:
            raise Unverifiable(f"{where}: a clean-only repository has no `profiles.baseline`")
        return {"mode": CLEAN, "setup": setup, "build_tags": tags}
    if not isinstance(baseline, dict) or set(baseline) != BASELINE_KEYS:
        raise Unverifiable(f"{where}: `profiles.mode` \"{NO_REGRESSIONS}\" needs `profiles.baseline` with exactly {sorted(BASELINE_KEYS)}")
    inventory, owner, deadline = baseline["inventory"], baseline["owner"], baseline["deadline"]
    if not isinstance(inventory, str) or not re.fullmatch(r"[\w.-]+\.json", inventory):
        raise Unverifiable(f"{where}: `profiles.baseline.inventory` must be a file name in {POLICY_DIR}/")
    if not isinstance(owner, str) or not owner.strip():
        raise Unverifiable(f"{where}: `profiles.baseline.owner` must name who is cleaning up")
    try:
        deadline = date.fromisoformat(deadline)
    except (TypeError, ValueError):
        raise Unverifiable(f"{where}: `profiles.baseline.deadline` must be a date, YYYY-MM-DD") from None
    return {"mode": NO_REGRESSIONS, "setup": setup, "build_tags": tags,
            "baseline": {"inventory": f"{POLICY_DIR}/{inventory}", "owner": owner, "deadline": deadline}}


def baseline_fingerprints(source: str, ref: str, path: str) -> set[str]:
    try:
        inventory = json.loads(git(source, "show", f"{ref}:{path}"))
        return {f["fingerprint"] for f in inventory["findings"]}
    except (json.JSONDecodeError, KeyError, TypeError) as e:
        raise Unverifiable(f"{path} on {ref} is not a quality-profiles inventory: {e!r}") from e


def baseline_change(source: str, base: str, declared: dict, proposed: dict) -> list[str]:
    """A contract change may tighten the profiles, never loosen them."""
    before, after = declared["profiles"], proposed["profiles"]
    if before["mode"] == CLEAN and after["mode"] != CLEAN:
        return ["a clean-only repository cannot go back to no-regressions: fix the findings instead"]
    if after["mode"] != NO_REGRESSIONS:
        return []
    if before["mode"] == CLEAN:
        return []  # unreachable: refused above; kept so the rule reads in one place
    old, new = before["baseline"], after["baseline"]
    out = []
    if new["deadline"] > old["deadline"]:
        print(f"::warning title=Cleanup deadline moved::{old['deadline']} -> {new['deadline']}. Merging this extends the no-regressions period.")
    grown = baseline_fingerprints(source, "HEAD", new["inventory"]) - baseline_fingerprints(source, base, old["inventory"])
    if grown:
        out.append(f"the no-regressions baseline may only shrink; this adds {len(grown)} finding(s)")
    return out


def maturity(policy_root: str, name: str) -> tuple[str, bool]:
    """A profile's version, and whether it is mandatory (1.0.0 or later)."""
    with open(os.path.join(policy_root, "quality-profiles", name, "profile.json"), encoding="utf-8") as f:
        version = json.load(f)["version"]
    if not isinstance(version, str) or not re.fullmatch(r"\d+\.\d+\.\d+", version):
        raise Unverifiable(f"profile {name}: unreadable version {version!r}")
    return version, int(version.split(".")[0]) >= 1


class Toolchain:
    """Runs a command in the toolchain image. No variable of this process reaches the container (only the
    image's own environment), the policy is mounted read-only, and every check runs without a network."""

    def __init__(self, docker: str, image: str, source: str, policy_root: str, venv: str):
        self.docker, self.image, self.source, self.policy_root, self.venv = docker, image, source, policy_root, venv

    def argv(self, command: list[str], network: bool, mounts: tuple[tuple[str, str], ...] = ()) -> list[str]:
        gomod = os.path.join(os.path.dirname(os.path.abspath(self.venv)), "gomod")
        os.makedirs(gomod, exist_ok=True)
        argv = [self.docker, "run", "--rm", "--user", f"{os.getuid()}:{os.getgid()}", "--cap-drop=ALL",
                "--security-opt=no-new-privileges", "-v", f"{os.path.abspath(self.source)}:/src",
                # Read-only, so nothing run inside (setup above all) can set the Git configuration (a
                # core.fsmonitor or filter command) that the host's own `git status` would then run.
                "-v", f"{os.path.join(os.path.abspath(self.source), '.git')}:/src/.git:ro",
                "-v", f"{os.path.abspath(self.policy_root)}:/policy:ro", "-v", f"{os.path.abspath(self.venv)}:{VENV}",
                "-v", f"{gomod}:{GOMODCACHE}" + ("" if network else ":ro"), "-w", "/src"]
        for host, inside in mounts:
            argv += ["-v", f"{os.path.abspath(host)}:{inside}:ro"]
        if not network:
            argv += ["--network", "none"]
        return argv + [self.image, *command]

    def run(self, command: list[str], network: bool = False, mounts=(), capture: bool = True) -> subprocess.CompletedProcess:
        # Only the docker client's own settings; `docker run` passes none of them into the container.
        client = {k: os.environ[k] for k in ("PATH", "HOME", "DOCKER_HOST", "DOCKER_CONTEXT", "DOCKER_CONFIG") if k in os.environ}
        return subprocess.run(self.argv(command, network, mounts), env=client,
                              stdout=subprocess.PIPE if capture else None, text=True, timeout=1800)

    def qp(self, *args: str, mounts=()) -> subprocess.CompletedProcess:
        return self.run(["python3", "-I", "-S", QP, *args], mounts=mounts)


def listed(result: subprocess.CompletedProcess, what: str) -> list:
    if result.returncode != 0:
        raise Unverifiable(f"{what} exited {result.returncode}")
    try:
        value = json.loads(result.stdout)
    except json.JSONDecodeError as e:
        raise Unverifiable(f"{what} printed no JSON list: {e}") from e
    if not isinstance(value, list):
        raise Unverifiable(f"{what} printed no JSON list")
    return value


def show(findings: list, limit: int = 20) -> str:
    lines = [f"{f.get('path', '?')}:{f.get('line', '')} {f.get('rule', '?')} {f.get('message', '')}".rstrip()
             for f in findings[:limit] if isinstance(f, dict)]
    return "\n".join(lines) + (f"\n… and {len(findings) - limit} more" if len(findings) > limit else "")


def profiles(source: str, base: str, policy_root: str, image: str, docker: str = "docker", scratch: str = "") -> list[str]:
    declared, proposed, out = contract(source, base)
    if out:
        return out
    if proposed is not None:
        out = baseline_change(source, base, declared, proposed)
        if out:
            return out
    elif declared["profiles"]["mode"] == NO_REGRESSIONS:
        out = baseline_shrinks(source, base, declared["profiles"]["baseline"]["inventory"])
        if out:
            return out
    out = profiles_under(source, base, declared["profiles"], policy_root, image, docker, scratch)
    if proposed is not None and not out:
        # A contract change must also pass under the configuration it proposes.
        out = [f"under the proposed contract: {m}" for m in profiles_under(source, base, proposed["profiles"], policy_root, image, docker, scratch)]
    return out


def baseline_shrinks(source: str, base: str, path: str) -> list[str]:
    grown = baseline_fingerprints(source, "HEAD", path) - baseline_fingerprints(source, base, path)
    return [f"the no-regressions baseline may only shrink; this adds {len(grown)} finding(s)"] if grown else []


def profiles_under(source: str, base: str, spec: dict, policy_root: str, image: str, docker: str, scratch: str) -> list[str]:
    """Runs the profiles under one `profiles` configuration."""
    out: list[str] = []
    with tempfile.TemporaryDirectory(dir=scratch or None) as work:
        venv = os.path.join(work, "qp-env")
        os.mkdir(venv)
        # The profiles as the image qualifies them (quality-profiles/toolchain/qualify.sh): this policy
        # revision's copy, with the image's own Node tools beside qp. Mounted read-only.
        mounted = os.path.join(work, "policy")
        shutil.copytree(os.path.join(policy_root, "quality-profiles"), os.path.join(mounted, "quality-profiles"), symlinks=True)
        os.symlink("/opt/qp/node/node_modules", os.path.join(mounted, "quality-profiles", "node_modules"))
        # The containers get a clone of the pull request's commit, never the checkout itself, and the clone
        # goes with this directory: nothing setup writes (a repository planted in a gitlink's directory, say)
        # is ever met by a later git command on the runner, ours or the checkout action's cleanup.
        # The runner's own Git configuration stays out of the clone (its LFS filter above all, which would fetch
        # what the checkout deliberately left as pointers): the clone holds exactly the checkout's files.
        bare = {**os.environ, "GIT_CONFIG_NOSYSTEM": "1", "GIT_CONFIG_GLOBAL": os.devnull, "GIT_LFS_SKIP_SMUDGE": "1"}
        checked = os.path.join(work, "src")
        git(work, "clone", "--quiet", "--no-checkout", os.path.abspath(source), checked, env=bare)
        git(checked, "checkout", "--quiet", "--detach", git(source, "rev-parse", "HEAD"), env=bare)
        tools = Toolchain(docker, image, checked, mounted, venv)

        result = tools.qp("census", "/src")
        if result.returncode in (0, 2) and result.stdout.strip() == "[]":
            return ["no quality profile applies to this tree, so nothing would be checked"]
        census = listed(result, "qp census")
        if not census or not all(isinstance(p, str) for p in census):
            raise Unverifiable("qp census printed no list of profile names")
        # Source code in a language no profile covers: exit 1 with a list of {path, kind}.
        result = tools.qp("census", "--unchecked", "/src")
        if result.returncode == 1:
            unchecked = listed(subprocess.CompletedProcess([], 0, result.stdout), "qp census --unchecked")
            if unchecked and all(isinstance(u, dict) and "path" in u for u in unchecked):
                shown = ", ".join(f"{u['path']} ({u.get('kind', '?')})" for u in unchecked[:5])
                # Refused, but the profiles still run, so one run shows everything to fix.
                out.append(f"{len(unchecked)} source file(s) no profile checks: {shown}{' …' if len(unchecked) > 5 else ''}")
            else:
                raise Unverifiable("qp census --unchecked exited 1 without listing the files")
        elif listed(result, "qp census --unchecked"):
            raise Unverifiable("qp census --unchecked listed files but exited 0")
        print(f"profiles: {', '.join(census)} ({spec['mode']})")

        # Dependencies, with a network, from the base's contract. The repository's Python environment is a
        # venv outside the checkout; qp reads it and never runs it.
        python = "python" in census
        if python and tools.run(["python3", "-I", "-m", "venv", VENV]).returncode:
            raise Unverifiable("could not create the Python environment")
        for command in spec["setup"]:
            argv = [a.replace("{python_env}", VENV) for a in command]
            if tools.run(argv, network=True, capture=False).returncode:
                return out + [f"profiles setup failed: {' '.join(command)}"]
        # Setup could plant a repository (with a core.fsmonitor command) in a gitlink's writable directory:
        # submodules are not looked into, and no fsmonitor runs.
        if git(checked, "-c", "core.fsmonitor=false", "status", "--porcelain", "--untracked-files=no", "--ignore-submodules=all", env=bare):
            return out + ["profiles setup changed tracked files; it may only install dependencies"]
        target = ["--target-python", f"{VENV}/bin/python"] if python else []

        tags = [f"--build-tags={','.join(t)}" for t in spec["build_tags"]]
        if spec["mode"] == NO_REGRESSIONS and date.today() > spec["baseline"]["deadline"]:
            # The transition is over: held to clean-only, so the repository can still leave it through a pull
            # request (fix what is left, then move the contract to clean-only), never by waiting.
            print(f"::warning title=Cleanup deadline passed::{spec['baseline']['deadline']} (owner: "
                  f"{spec['baseline']['owner']}): every finding now blocks, as on a clean-only repository")
        elif spec["mode"] == NO_REGRESSIONS:
            return out + regressions(tools, checked, spec, target + tags, policy_root)
        for name in census:
            version, mandatory = maturity(policy_root, name)
            tags = [f"--build-tags={','.join(t)}" for t in spec["build_tags"]] if name == "go" else []
            result = tools.qp("run", name, "/src", *target, *tags)
            label = f"{name} {version} {'MANDATORY' if mandatory else 'ADVISORY, not enforced'}"
            if result.returncode == 0:
                print(f"{label}: clean")
                continue
            if result.returncode == 1:
                findings = listed(subprocess.CompletedProcess([], 0, result.stdout), f"qp run {name}")
                print(f"{label}: every finding\n{show(findings, len(findings))}")
                message = f"{label}: {len(findings)} finding(s)\n{show(findings)}"
            else:
                message = f"{label}: could not check (exit {result.returncode})"
            if mandatory:
                out.append(message)
            else:
                print(f"::warning title={name} (advisory)::{message}")
    return out


# Findings that are security defects, not style or maintainability debt (CTO, GECQ-001 enforcement directive
# 2026-12-23: "no grandfathering of blocking security findings"). A no-regressions baseline holding one is
# refused, so a repository cannot enroll with, or keep, a known security finding as accepted debt: ruff's
# flake8-bandit rules (S), gosec and the directives that silence it, and the eval family in TypeScript.
SECURITY_RULE = re.compile(r"ruff:S\d+|golangci-lint:gosec(:.+)?|gecq:suppression-(gosec-disable|nosec)"
                           r"|eslint:(@typescript-eslint/)?no-(implied-)?eval|eslint:no-new-func")


def security_debt(inventory: dict) -> list[str]:
    """The baseline entries that are security findings, as `path: rule`."""
    return sorted(f"{f.get('path', '?')}: {f['rule']}" for f in inventory.get("findings", [])
                  if isinstance(f, dict) and isinstance(f.get("rule"), str) and SECURITY_RULE.fullmatch(f["rule"]))


def regressions(tools: Toolchain, source: str, spec: dict, extra: list[str], policy_root: str) -> list[str]:
    """Transitional mode: nothing beyond the baseline, and the baseline only shrinks. The baseline read is the
    pull request's own, already checked to be a subset of the base's. No exception file is ever passed.
    A baseline that holds a security finding is refused whatever the ratchet says."""
    baseline = spec["baseline"]
    try:
        held_findings = json.loads(git(source, "show", f"HEAD:{baseline['inventory']}"))
    except json.JSONDecodeError as e:
        raise Unverifiable(f"{baseline['inventory']} is not JSON: {e}") from e
    if not isinstance(held_findings, dict):
        raise Unverifiable(f"{baseline['inventory']} is not a quality-profiles inventory")
    security = security_debt(held_findings)
    with tempfile.TemporaryDirectory(dir=os.path.dirname(tools.venv)) as held:
        with open(os.path.join(held, "baseline.json"), "w", encoding="utf-8") as f:
            f.write(git(source, "show", f"HEAD:{baseline['inventory']}"))
        result = tools.qp("ratchet", "/src", "--inventory", "/baseline/baseline.json", *extra, mounts=((held, "/baseline"),))
    if result.returncode not in (0, 1):
        raise Unverifiable(f"qp ratchet exited {result.returncode}")
    try:
        verdict = json.loads(result.stdout)
    except json.JSONDecodeError as e:
        raise Unverifiable(f"qp ratchet printed no verdict: {e}") from e
    # qp's verdict: result (str), new (list of findings), resolved (list of fingerprints), remaining (int).
    if not (isinstance(verdict, dict) and isinstance(verdict.get("result"), str) and isinstance(verdict.get("new"), list)
            and isinstance(verdict.get("resolved"), list) and type(verdict.get("remaining")) is int):
        raise Unverifiable("qp ratchet's verdict does not have the expected fields")
    new, resolved = verdict["new"], verdict["resolved"]
    print(f"no-regressions (owner {baseline['owner']}, clean by {baseline['deadline']}): "
          f"{verdict['remaining']} baseline finding(s) remain, {len(resolved)} resolved")
    # A 0.x profile is advisory in this mode too: its new findings are shown, never enforced. A finding with no
    # profile (the tree itself: a file no profile checks, a link) always counts.
    advisory = {name for name in {f.get("profile") for f in new if isinstance(f, dict)} - {None}
                if not maturity(policy_root, name)[1]}
    warned = [f for f in new if isinstance(f, dict) and f.get("profile") in advisory]
    new = [f for f in new if f not in warned]
    if warned:
        print(f"::warning title=advisory profiles::{len(warned)} new finding(s) from 0.x profiles "
              f"({', '.join(sorted(advisory))}), not enforced\n{show(warned)}")
    out = []
    if security:
        out.append(f"{len(security)} security finding(s) in {baseline['inventory']}: security findings are never "
                   f"baseline debt; fix them: {', '.join(security[:5])}{' …' if len(security) > 5 else ''}")
    # qp's FAIL means new findings or resolved entries, both handled here; anything but PASS/FAIL is unexpected.
    if new or verdict["result"] not in ("PASS", "FAIL"):
        out.append(f"qp ratchet: {verdict['result']}; {len(new)} finding(s) not in the baseline\n{show(new)}")
    if resolved:
        # A fixed finding left in the baseline could come back unnoticed: the same pull request removes it.
        out.append(f"{len(resolved)} baseline finding(s) are fixed: remove them from {baseline['inventory']} "
                   f"in this pull request: {', '.join(map(str, resolved[:5]))}{' …' if len(resolved) > 5 else ''}")
    return out



def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n", 1)[0])
    ap.add_argument("check", choices=["workflows", "secrets", "zizmor", "vulnerabilities", "quality", "profiles", "lock"])
    ap.add_argument("source")
    ap.add_argument("--base", default="")
    ap.add_argument("--gitleaks", default="")
    ap.add_argument("--zizmor", default="")
    ap.add_argument("--osv-scanner", default="")
    ap.add_argument("--policy-root", default="")
    ap.add_argument("--image", default="")
    ap.add_argument("--docker", default="docker")
    ap.add_argument("--scratch", default="")
    a = ap.parse_args(argv)
    try:
        if a.check == "lock":
            print(json.dumps({n: digest(c) for n, c in sorted(workflow_files(a.source).items())}, indent=2))
            return 0
        if a.check != "zizmor" and not re.fullmatch(r"[\w./-]+", a.base):
            raise Unverifiable(f"unreadable base ref {a.base!r}")
        refused = {"workflows": lambda: check_workflows(a.source, a.base),
                   "secrets": lambda: scan_secrets(a.source, a.base, a.gitleaks),
                   "zizmor": lambda: scan_zizmor(a.source, a.zizmor),
                   "vulnerabilities": lambda: scan_vulnerabilities(a.source, a.base, a.osv_scanner),
                   "quality": lambda: quality(a.source, a.base),
                   "profiles": lambda: profiles(a.source, a.base, a.policy_root, a.image, a.docker, a.scratch)}[a.check]()
    except (Unverifiable, OSError, subprocess.SubprocessError, KeyError, TypeError, AttributeError, ValueError) as e:
        print(f"::error::policy {a.check}: could not check: {e}")
        return 2
    for r in refused:
        print(f"::error::policy {a.check}: {r}")
    print(f"policy {a.check}: {'REFUSED' if refused else 'passed'}")
    return 1 if refused else 0


if __name__ == "__main__":
    sys.exit(main())
