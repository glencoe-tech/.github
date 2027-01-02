#!/usr/bin/env python3
"""GECQ-001 quality profiles: run them, lock their effective configuration, and ratchet findings.

    python3 -I quality-profiles/qp.py census    DIR
    python3 -I quality-profiles/qp.py run       PROFILE DIR
    python3 -I quality-profiles/qp.py lock      PROFILE [--check | --write]
    python3 -I quality-profiles/qp.py selftest  [PROFILE ...]
    python3 -I quality-profiles/qp.py classify  OLD.lock.json NEW.lock.json
    python3 -I quality-profiles/qp.py inventory DIR -o INVENTORY.json
    python3 -I quality-profiles/qp.py ratchet   DIR --inventory INVENTORY.json [--exceptions FILE] [--write]
    python3 -I quality-profiles/qp.py qualify   [-o RECORD.json]     release qualification: nothing may be missing or skipped

A profile is a directory holding `profile.json`, the tool configuration, `effective.lock.json` and
fixtures. Every tool is an established one, run with the profile's configuration and never the
target's own. Standard library only; the tools themselves must be on PATH at the pinned version.

Fail closed: a missing tool, a tool at another version, an unexpected exit status or unparseable
output is an error, never "no findings".
"""

from __future__ import annotations

import argparse
import ast
import bisect
import collections
import configparser
import contextlib
import datetime as dt
from fnmatch import fnmatch, fnmatchcase
import hashlib
import json
import os
from pathlib import Path, PurePosixPath
import platform
import re
import shutil
import stat
import subprocess
import sys
import tempfile
import time
import tomllib
from typing import Any, Callable, Iterable, Iterator, Mapping, Sequence

ROOT = Path(__file__).resolve().parent
SEVERITY_ORDER = {"off": 0, "info": 1, "warn": 2, "warning": 2, "error": 3}
NOT_PROFILES = ("tests", "__pycache__")
NODE_PINS = ("package.json", "package-lock.json")
# Keys of a tool configuration whose lists switch rules on, and keys under which an entry switches
# checking off. Used to say which way a configuration change points.
STRENGTHENING_LISTS = ("select", "extend-select", "enable")
WEAKENING_KEYS = ("ignore", "extend-ignore", "per-file-ignores", "extend-per-file-ignores", "exclude", "extend-exclude",
                  "exclusions", "disable", "disable_error_code", "ignores", "ignore_errors", "ignore_missing_imports")
MAX_EXCEPTION_DAYS = 366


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


def census(paths: Iterable[str], root: Path = ROOT, directory: Path | None = None) -> list[str]:
    """Profiles a tree needs. A technology present with no profile selected is how a repository
    would drop a check, so the gate derives the list itself. With the tree's `directory`, the files a
    profile disowns (`disowned`) do not count for it."""
    listed = list(paths)
    needed = []
    for name in profile_names(root):
        profile = load_profile(name, root)
        if profile.get("applies") and claimed(profile, listed, directory):
            needed.append(name)
    return needed


def claimed(profile: Mapping[str, Any], paths: Sequence[str], directory: Path | None) -> list[str]:
    """The paths the profile's `applies` matches, less the ones it disowns in the tree at `directory`. A
    profile with `claims` takes only the files of those kinds, which only the tree can tell."""
    matched = [path for path in paths if any(fnmatch(path, pattern) for pattern in profile.get("applies") or ["*"])]
    if profile.get("claims") and matched:
        if directory is None:
            raise QualityError(f"{profile['name']}: claims files by what the tree declares; the tree is needed")
        own = _kind_files(profile, "claims", directory, paths)
        matched = [path for path in matched if path in own]
    foreign = disowned(profile, directory, paths) if directory is not None and matched else {}
    return [path for path in matched if path not in foreign]


WRANGLER_CONFIGS = ("wrangler.toml", "wrangler.json", "wrangler.jsonc")


def disowned(profile: Mapping[str, Any], directory: Path, paths: Sequence[str]) -> dict[str, str]:
    """Files the profile's `applies` matches but whose language it does not check, with what they are."""
    return _kind_files(profile, "disowns", directory, paths)


def _kind_files(profile: Mapping[str, Any], field: str, directory: Path, paths: Sequence[str]) -> dict[str, str]:
    """The files of each kind the profile's `field` names, with what they are. `d1-migrations`: the SQLite
    migrations of a Cloudflare D1 binding, the `*.sql` files directly in its `migrations_dir` (wrangler's
    default `migrations`) beside the wrangler configuration that declares it."""
    out: dict[str, str] = {}
    for kind in profile.get(field) or []:
        if kind != "d1-migrations":
            raise QualityError(f"{profile['name']}: {field} an unknown kind of file: {kind}")
        sql = [path for path in paths if path.endswith(".sql")]
        if not sql:
            continue  # no migration to tell apart, so no wrangler configuration is read
        dirs = {d for d, _table in _d1_bindings(directory, paths)}
        out.update({path: "sqlite (a Cloudflare D1 migration)" for path in sql if PurePosixPath(path).parent.as_posix() in dirs})
    return out


def _d1_bindings(directory: Path, paths: Sequence[str]) -> list[tuple[str, str]]:
    """Each D1 binding of every listed wrangler configuration: (its migrations directory from the repository
    root, the table wrangler records applied migrations in)."""
    return [binding for config in paths if PurePosixPath(config).name in WRANGLER_CONFIGS
            for binding in _d1_migration_dirs(directory, config)]


def _d1_migration_dirs(directory: Path, config: str) -> list[tuple[str, str]]:
    """Each D1 binding's migrations directory, from the repository root, and its migrations table. A
    configuration that cannot be read stops the run: guessing would claim SQLite as PostgreSQL, or drop
    PostgreSQL from the check."""
    try:
        text = (directory / config).read_text(encoding="utf-8-sig")
        data = tomllib.loads(text) if config.endswith(".toml") else _jsonc(text)
    except (OSError, UnicodeDecodeError, ValueError) as error:
        raise QualityError(f"{config}: cannot be read, so its D1 migrations cannot be told apart ({error})") from error
    environments = data.get("env", {}) if isinstance(data, dict) else {}
    if not isinstance(environments, dict) or not all(isinstance(e, dict) for e in environments.values()):
        raise QualityError(f"{config}: env is not a table of environments")
    scopes = [data, *environments.values()]
    out = []
    for scope in scopes:
        bindings = scope.get("d1_databases", []) if isinstance(scope, dict) else None
        if not isinstance(bindings, list) or not all(isinstance(b, dict) for b in bindings):
            raise QualityError(f"{config}: d1_databases is not a list of bindings")
        for binding in bindings:
            if "migrations_pattern" in binding:
                # wrangler then applies the files a glob matches, which qp does not read: refused, not guessed.
                raise QualityError(f"{config}: a D1 binding sets migrations_pattern, which qp does not read, so the "
                                   "migrations wrangler applies cannot be told apart")
            where = binding.get("migrations_dir", "migrations")
            if not isinstance(where, str) or not where.strip():
                raise QualityError(f"{config}: a D1 binding's migrations_dir is not a path")
            table = binding.get("migrations_table", "d1_migrations")
            if not isinstance(table, str) or not table:
                raise QualityError(f"{config}: a D1 binding's migrations_table is not a table name")
            joined = os.path.normpath(os.path.join(PurePosixPath(config).parent.as_posix(), where))
            out.append((PurePosixPath(joined).as_posix(), table))
    return out


# Code no profile checks. A file is listed when no profile's `applies` claims it and it is source in a
# language without a profile, a build file whose recipes are code, a shell start-up file, or a script
# named by its `#!` line. Data, documents, images, fonts, plain configuration and templates that render
# configuration (`.jinja`, `.tftpl`: a copier answers file, a cloud-init file) are not code. A suffix
# missing from this list is not seen: the list is the limit, stated in the README.
UNPROFILED_SUFFIXES = {
    ".rb": "ruby", ".rake": "ruby", ".erb": "ruby-template", ".rs": "rust", ".java": "java", ".kt": "kotlin",
    ".kts": "kotlin", ".scala": "scala", ".groovy": "groovy", ".gradle": "groovy", ".swift": "swift",
    ".m": "objective-c", ".mm": "objective-c", ".c": "c", ".h": "c", ".cc": "c++", ".cpp": "c++", ".cxx": "c++",
    ".hpp": "c++", ".hh": "c++", ".hxx": "c++", ".cu": "cuda", ".cs": "c#", ".fs": "f#", ".vb": "visual-basic",
    ".php": "php", ".pl": "perl", ".pm": "perl", ".lua": "lua", ".r": "r", ".dart": "dart", ".ex": "elixir",
    ".exs": "elixir", ".erl": "erlang", ".hs": "haskell", ".ml": "ocaml", ".clj": "clojure", ".cljs": "clojure",
    ".elm": "elm", ".jl": "julia", ".zig": "zig", ".nim": "nim", ".sol": "solidity", ".tcl": "tcl",
    ".coffee": "coffeescript", ".f90": "fortran", ".s": "assembly", ".asm": "assembly",
    ".vue": "vue", ".svelte": "svelte", ".mdx": "mdx", ".ipynb": "jupyter", ".less": "less", ".sass": "sass",
    ".styl": "stylus", ".ejs": "javascript-template", ".hbs": "handlebars", ".pug": "pug",
    ".pyi": "python-stub", ".pyx": "cython", ".pyw": "python", ".mako": "mako",
    ".zsh": "zsh", ".fish": "fish", ".ksh": "ksh", ".csh": "csh", ".command": "shell", ".ps1": "powershell",
    ".psm1": "powershell", ".bat": "batch", ".cmd": "batch", ".awk": "awk", ".jq": "jq",
    ".sql": "sql", ".hcl": "hcl", ".cmake": "cmake",
    ".bzl": "starlark", ".proto": "protobuf", ".rego": "rego", ".nix": "nix", ".jsonnet": "jsonnet",
    ".libsonnet": "jsonnet",
}
UNPROFILED_NAMES = {
    "CMakeLists.txt": "cmake", "Rakefile": "ruby",
    "Gemfile": "ruby", "Podfile": "ruby", "Vagrantfile": "ruby", "Brewfile": "ruby", "Jenkinsfile": "groovy",
    "Justfile": "just", "justfile": "just", "Tiltfile": "starlark", "BUILD": "starlark", "BUILD.bazel": "starlark",
    "WORKSPACE": "starlark", "WORKSPACE.bazel": "starlark", "Procfile": "procfile",
    ".envrc": "shell", ".bashrc": "shell", ".bash_profile": "shell", ".bash_aliases": "shell", ".bash_logout": "shell",
    ".profile": "shell", ".zshrc": "zsh", ".zprofile": "zsh", ".zshenv": "zsh",
}
# Git hooks run as shell scripts with or without a `#!` line (husky 9 writes none).
UNPROFILED_DIRECTORIES = {".husky": "shell", ".githooks": "shell"}
# A template is listed by what it renders: `run.py.j2` is Python, `cloud-init.yaml.tftpl` is configuration.
TEMPLATE_SUFFIXES = {".j2", ".jinja", ".jinja2", ".tpl", ".tftpl", ".tmpl"}
# The profiles whose files are code rather than configuration, for a template's rendered suffix.
CODE_PROFILES = ("go", "python", "shell", "typescript")
# Generated by a tool, never edited: OpenTofu's provider lock. Build configuration (CTO, 2026-12-17): a
# Makefile names the commands a repository's tools run, and those tools' code is what the profiles check.
NOT_CODE_NAMES = {".terraform.lock.hcl", "Makefile", "makefile", "GNUmakefile"}
NOT_CODE_SUFFIXES = {".mk"}
# Alembic writes each migration from `script.py.mako` beside its `env.py`; the migrations are Python, which the
# python profile checks (CTO, 2026-12-17: validate the generated migrations). The template is not listed.
ALEMBIC_TEMPLATE = "script.py.mako"
# HTML and SVG are markup, which no profile checks and nobody can rewrite as anything else. The code in
# them is listed: an inline script that a browser runs as JavaScript (no `src`, a JavaScript type or none,
# a body that is not empty), an event-handler attribute (`onclick=`, Alpine `x-on:`/`@click`, htmx
# `hx-on`), or a `javascript:` URL. A false positive errs towards listing.
# Linear time whatever a file holds: attributes are read only up to the next "<" or ">", a script body only up
# to "</script>" or the end, and no two quantifiers can match the same characters in a row (`\s*=\s*(?:["']\s*)?`,
# never `\s*["']?\s*`). The census tests time every way a match can start against every filler.
_SCRIPT = re.compile(r"<script\b([^<>]*?)(/?)>(.*?)(?:</script\s*>|\Z)", re.IGNORECASE | re.DOTALL)
_SCRIPT_TYPE = re.compile(r"(?:^|\s)type\s*=\s*[\"']?([^\"'\s>]*)", re.IGNORECASE)
_JAVASCRIPT_TYPES = {"", "module", "text/javascript", "application/javascript", "text/ecmascript",
                     "application/ecmascript", "text/babel", "text/jsx", "text/typescript", "application/x-javascript",
                     "text/x-javascript", "text/jscript", "application/x-ecmascript", "text/x-ecmascript",
                     "text/livescript", "text/javascript1.0", "text/javascript1.5"}
_MARKUP_CODE = re.compile(r"<[a-z][^<>]*[\s/\"'](?:on[a-z]+|x-on:[\w.:-]+|@[\w.:-]+|v-on:[\w.:-]+|hx-on(?:[:-][\w.:-]*)?)\s*=|"
                          r"<[a-z][^<>]*[\s/\"'](?:href|src|action|formaction|xlink:href)\s*=\s*(?:[\"']\s*)?javascript:|"
                          r"<meta(?=[^<>]*http-equiv\s*=\s*[\"']?refresh)[^<>]*javascript:", re.IGNORECASE)


def _markup_has_code(text: str) -> bool:
    for attributes, closed, body in _SCRIPT.findall(text):
        if closed:
            continue  # `<script href="a.js"/>`: an empty element, with no body
        kind = _SCRIPT_TYPE.search(attributes)
        if re.search(r"(?:^|\s)src\s*=", attributes, re.IGNORECASE) and not body.strip():
            continue
        if (kind.group(1).lower() if kind else "") in _JAVASCRIPT_TYPES and body.strip():
            return True
    return bool(_MARKUP_CODE.search(text))


def unchecked_code(directory: Path, root: Path = ROOT) -> list[dict[str, str]]:
    """Every listed file that is code no profile checks, with the kind of code it is, and every path Git
    lists that nothing can check (a submodule, a link out of the repository). A suffix whose case
    differs from what a profile claims (`deploy.SH`) is listed under that profile's name: the profile does
    not check it. A script without a suffix (`bin/deploy`) is found by its first line, after any byte-order
    mark and blank lines, so an unclaimed name cannot hide a language that has a profile."""
    if not directory.is_dir():
        raise QualityError(f"{directory}: not a directory; nothing can be checked")
    files, unchecked = listing(directory)
    listed = set(files)
    if not files and not unchecked:
        raise QualityError(f"{directory}: no file is listed; a census over nothing is not a pass")
    profiles = [load_profile(name, root) for name in profile_names(root)]
    claims = [(profile["name"], pattern) for profile in profiles for pattern in profile.get("applies") or []]
    owned = {path for profile in profiles if profile.get("applies") for path in claimed(profile, files, directory)}
    foreign = {path: kind for profile in profiles for path, kind in disowned(profile, directory, files).items()}
    out = [{"path": item["path"], "kind": "not checked (" + item["message"].split(";")[0] + ")"} for item in unchecked]
    for path in files:
        if path in owned:
            continue
        if path in foreign:
            out.append({"path": path, "kind": f"{foreign[path]}: no profile checks it"})
            continue
        name = Path(path).name
        if (name in NOT_CODE_NAMES or Path(path).suffix.lower() in NOT_CODE_SUFFIXES
                or (name == ALEMBIC_TEMPLATE and (Path(path).parent / "env.py").as_posix() in listed)):
            # Build configuration is not code, but a script named like it is a script: its first line decides.
            try:
                with open(directory / path, "rb") as handle:
                    kind = _script_kind(handle.read(65536))
            except OSError as error:
                raise QualityError(f"{path}: cannot be read; it cannot be classified ({error})") from error
            if kind:
                out.append({"path": path, "kind": kind})
            continue
        kind = next((f"{profile} (suffix in another case)" for profile, pattern in claims
                     if fnmatch(path.lower(), pattern.lower())), None)
        kind = kind or UNPROFILED_NAMES.get(name) or UNPROFILED_SUFFIXES.get(Path(path).suffix.lower())
        kind = kind or next((value for part, value in UNPROFILED_DIRECTORIES.items() if part in Path(path).parts[:-1]), None)
        suffix = Path(path).suffix.lower()
        rendered = path[: -len(suffix)] if suffix in TEMPLATE_SUFFIXES else None
        if rendered is not None:
            code = any(fnmatch(rendered.lower(), pattern.lower()) for profile, pattern in claims if profile in CODE_PROFILES)
            inner = UNPROFILED_NAMES.get(Path(rendered).name) or UNPROFILED_SUFFIXES.get(Path(rendered).suffix.lower())
            kind = f"template ({inner or 'code a profile checks'})" if (code or inner) else None
        try:
            markup_suffix = Path(rendered).suffix.lower() if rendered is not None else suffix
            if markup_suffix in (".html", ".htm", ".xhtml", ".svg"):
                markup = (directory / path).read_bytes().decode("utf-8", errors="replace")  # all of it: a script ends a page
                if _markup_has_code(markup):
                    kind = f"{markup_suffix[1:]} (inline code)" if rendered is None else f"template ({markup_suffix[1:]} with inline code)"
                elif rendered is None:
                    kind = None
                head = b""
            else:
                with open(directory / path, "rb") as handle:
                    head = handle.read(65536)
        except OSError as error:
            raise QualityError(f"{path}: cannot be read; it cannot be classified ({error})") from error
        if kind is None and head:
            kind = _script_kind(head)
        if kind:
            out.append({"path": path, "kind": kind})
    return out


def _script_kind(head: bytes) -> str | None:
    """`script (<interpreter>)` when a file's first line, after any byte-order mark and blank lines, is a `#!`."""
    first = head.removeprefix(b"\xef\xbb\xbf").lstrip().split(b"\n", 1)[0]
    if not first.startswith(b"#!"):
        return None
    words = first[2:].decode("utf-8", errors="replace").split()
    program = Path(words[0]).name if words else ""
    if program == "env":
        program = next((word for word in words[1:] if not word.startswith("-") and "=" not in word), "")
    return f"script ({program or 'unknown interpreter'})"


def tree(directory: Path) -> list[str]:
    """Every file to check: see `listing`."""
    return listing(directory)[0]


def listing(directory: Path) -> tuple[list[str], list[dict[str, Any]]]:
    """Every file to check (tracked, or untracked and not ignored) and a finding for every listed
    path that cannot be checked. Paths are read NUL-separated, so a name Git would quote (non-ASCII,
    a space, a quote) is never dropped. Nothing Git lists goes unchecked in silence:

    - a symbolic link to a directory inside the repository is skipped when Git lists files under
      its target, because those files are checked under their own names;
    - a link whose target is missing or outside the repository, a link to a directory with no
      listed file, a submodule, a nested repository and a special file are each reported as
      `gecq:path-not-checked`;
    - a regular file that cannot be read is an error."""
    try:
        listed = subprocess.run(["git", "-C", str(directory), "ls-files", "-z", "--cached", "--others", "--exclude-standard"],
                                capture_output=True, check=False)
    except OSError as error:
        raise QualityError(f"git could not be started: {error}") from error
    if listed.returncode != 0 or not listed.stdout.strip(b"\0"):
        skip = {".git", "node_modules", ".venv", "__pycache__", ".terraform"}
        return sorted(p.relative_to(directory).as_posix() for p in directory.rglob("*")
                      if p.is_file() and not skip & set(p.relative_to(directory).parts)), []
    paths = [os.fsdecode(raw).rstrip("/") for raw in listed.stdout.split(b"\0") if raw]
    base = Path(os.path.realpath(directory))
    out: list[str] = []
    unchecked: list[dict[str, Any]] = []

    def report(path: str, why: str) -> None:
        unchecked.append({**_finding("path-not-checked", path, 1, None, f"{why}; nothing under this path is checked"),
                          "rule": "gecq:path-not-checked", "check": "tree"})

    for path in paths:
        target = directory / path
        if not os.path.lexists(target):
            continue  # deleted in the working tree: there is no content to check
        if target.is_symlink():
            real = Path(os.path.realpath(target))
            if not real.exists():
                report(path, "a symbolic link whose target is missing")
                continue
            try:
                inside = real.relative_to(base).as_posix()
            except ValueError:
                report(path, "a symbolic link to a target outside the repository")
                continue
            if real.is_dir():
                if not any(other.startswith(inside + "/") for other in paths):
                    report(path, "a symbolic link to a directory in which Git lists no file")
                continue
        if target.is_dir():
            report(path, "a submodule or a nested repository")
        elif not target.is_file():
            report(path, "not a regular file")
        elif not os.access(target, os.R_OK):
            raise QualityError(f"{path}: cannot be read; it cannot be checked")
        else:
            out.append(path)
    return out, unchecked


# --------------------------------------------------------------------------- running tools
def _expand(argv: Sequence[str], profile: Mapping[str, Any], files: Sequence[str] = ()) -> list[str]:
    out: list[str] = []
    for arg in argv:
        if arg == "{files}":
            out.extend(files)
            continue
        if "{build_tags}" in arg:
            # The one build-tag set this run uses; the default build (no set) drops the argument entirely.
            if not profile.get("_tag_set"):
                continue
            arg = arg.replace("{build_tags}", profile["_tag_set"])
        if "{target_python}" in arg:
            if not profile.get("target_python"):
                raise QualityError(f"{profile['name']}: the repository's own Python environment is needed, so that its "
                                   "imports are checked: pass --target-python <its interpreter>")
            arg = arg.replace("{target_python}", profile["target_python"])
        out.append(arg.replace("{profile}", profile["dir"]).replace("{root}", profile.get("root", str(ROOT))))
    return out


# A Go build tag is letters, digits, `_` and `.` (go/build/constraint); a set joins tags with commas.
_TAG_SET = re.compile(r"[A-Za-z0-9_.]+(?:,[A-Za-z0-9_.]+)*")


def build_tag_sets(values: Iterable[str] | None) -> tuple[str, ...]:
    """The build-tag sets a Go repository is linted under besides its default build, each one run of the
    linter. Anything that is not a list of tags is refused, so a value can never become another flag."""
    sets: list[str] = []
    for value in values or ():
        if not isinstance(value, str) or not _TAG_SET.fullmatch(value):
            raise QualityError(f"--build-tags {value!r}: expected tags joined by commas (letters, digits, _ and .)")
        canonical = ",".join(sorted(set(value.split(","))))
        split_tag_set(canonical)  # refuses two systems in one set
        if canonical not in sets:
            sets.append(canonical)
    return tuple(sets)


# A tag set naming one of these builds for that system (GOOS) instead: `-tags` cannot turn `unix` off, so a
# `//go:build !unix` file is loaded only with GOOS set. Only systems Go builds for on amd64 and arm64 alike.
GOOS_TAGS = frozenset({"android", "darwin", "freebsd", "linux", "netbsd", "openbsd", "windows"})


def split_tag_set(tag_set: str | None) -> tuple[str | None, str | None]:
    """A tag set as (the tags for -tags, or None; the GOOS it names, or None)."""
    names = tag_set.split(",") if tag_set else []
    systems = [name for name in names if name in GOOS_TAGS]
    if len(systems) > 1:
        raise QualityError(f"--build-tags {tag_set!r}: names {len(systems)} operating systems; a build has one GOOS")
    return ",".join(name for name in names if name not in GOOS_TAGS) or None, (systems[0] if systems else None)


def _takes_build_tags(profile: Mapping[str, Any]) -> bool:
    return any("{build_tags}" in arg for check in profile["checks"] for arg in check.get("argv", []))


# The self-test's environment: its fixtures import nothing outside the standard library.
STDLIB_ONLY = object()


def target_environment(path: str | os.PathLike[str]) -> list[str]:
    """Where mypy finds the repository's installed packages, read from its virtual environment without running
    anything in it. Running the environment's interpreter would run its dependencies' code (a `.pth` file's
    `import` line runs at every start), which could change what is being checked. So the interpreter must
    belong to a virtual environment (a `pyvenv.cfg` beside its `bin` directory), its one `site-packages`
    directory is searched, and of each `.pth` file only the lines that name a directory are followed, as
    Python 3.12's `site` would add them (it skips a `.pth` whose name starts with a dot or that is marked
    hidden, and reads it as UTF-8); an `import` line is never run. A `.pth` that is not UTF-8 is not
    followed (Python would fall back to the locale's encoding): its imports then fail as coverage gaps."""
    given = os.path.abspath(path)
    if not os.path.isfile(given) or not os.access(given, os.X_OK):
        raise QualityError(f"--target-python {path}: not an executable file")
    root = Path(given).parent.parent
    if not (root / "pyvenv.cfg").is_file():
        raise QualityError(f"--target-python {path}: not the interpreter of a virtual environment (no pyvenv.cfg in {root})")
    sites = sorted(root.glob("lib/python3*/site-packages"))
    if len(sites) != 1:
        raise QualityError(f"--target-python {path}: expected one lib/python3.*/site-packages in {root}, found {len(sites)}")
    site_dir = sites[0]
    dirs = [str(site_dir)]
    for name in sorted(n for n in os.listdir(site_dir) if n.endswith(".pth") and not n.startswith(".")):
        pth = site_dir / name
        try:
            if getattr(os.lstat(pth), "st_flags", 0) & stat.UF_HIDDEN:
                continue
            text = pth.read_bytes().decode("utf-8-sig")
        except (OSError, UnicodeDecodeError):
            continue
        for line in text.splitlines():
            if line.startswith("#") or not line.strip() or line.startswith(("import ", "import\t")):
                continue
            entry = os.path.abspath(os.path.join(site_dir, line.rstrip()))
            if os.path.isdir(entry) and entry not in dirs:
                dirs.append(entry)
    return dirs


def _search_shim(directory: Path, dirs: Sequence[str]) -> str:
    """An interpreter for mypy's `--python-executable`. mypy starts it once, as `<it> pyinfo.py getsearchdirs`,
    and reads back `(sys_path, site_packages)`. The shim prints that answer, worked out here, and does nothing
    else: it is the toolchain's own Python, isolated (`-I`) and without `site` (`-S`), and it neither imports
    from nor puts on its path any directory of the repository's environment. (Running mypy's `pyinfo.py`
    with those directories on the path would import `sysconfig` from them, which is code the environment
    supplies.) Any other request is refused, so a change in how mypy asks fails loudly."""
    # What mypy's pyinfo reports for the environment's own interpreter: its path (site-packages, then the
    # `.pth` directories) and its site-packages. ASCII escapes, so no output encoding can change it.
    answer = ascii((list(dirs), list(dirs[:1])))
    shim = directory / "python"
    shim.write_text(f"#!{sys.executable} -IS\n"
                    "import sys\n"
                    "if sys.argv[-1] != 'getsearchdirs':\n"
                    "    sys.exit('qp: this interpreter only answers getsearchdirs for mypy')\n"
                    f"sys.stdout.write({answer!r} + '\\n')\n", encoding="utf-8")
    shim.chmod(0o700)
    return str(shim)


def overlay_env(profile: Mapping[str, Any], files: Sequence[str]) -> dict[str, str]:
    """Environment for the tools: the process environment plus each overlay whose files are present.
    An overlay turns on framework rules (for example Next.js) only where that framework is used; the
    profile decides from the tree, never from a setting in the repository."""
    env = dict(os.environ)
    for overlay in profile.get("overlays") or []:
        if any(fnmatch(path, pattern) for path in files for pattern in overlay["when"]):
            env.update(overlay["env"])
    return env


def tool_environment(env: Mapping[str, str] | None = None) -> dict[str, str]:
    """The environment a tool starts with: the given one (or the process's) without any `PYTHON*` variable.
    Those change what a Python tool imports at start (`PYTHONUSERBASE` pointed at the repository's
    environment made the toolchain's mypy run that environment's `.pth` code, in an independent review),
    and nothing a tool needs comes from them. User site-packages are off and no bytecode is written."""
    clean = {key: value for key, value in (os.environ if env is None else env).items() if not key.startswith("PYTHON")}
    clean.update(PYTHONNOUSERSITE="1", PYTHONDONTWRITEBYTECODE="1")
    return clean


def _run(argv: Sequence[str], **options: Any) -> subprocess.CompletedProcess[str]:
    """Run a tool. A tool that cannot be started (missing, or an argument or environment too large for the
    system) is an error exit (2), never a traceback that reads as findings (1). Every tool starts with
    `tool_environment`."""
    options["env"] = tool_environment(options.get("env"))
    try:
        return subprocess.run(list(argv), capture_output=True, text=True, check=False, **options)
    except OSError as error:
        raise QualityError(f"{Path(str(argv[0])).name} could not be started: {error}") from error


def tool_version(profile: Mapping[str, Any], tool: str) -> str:
    """The version the tool reports. It must contain the version the profile pins."""
    spec = profile["tools"][tool]
    argv = _expand(spec["version_argv"], profile)
    if shutil.which(argv[0]) is None and not Path(argv[0]).exists():
        raise QualityError(f"{profile['name']}: tool {tool!r} is not installed ({argv[0]})")
    done = _run(argv)
    reported = (done.stdout + done.stderr).strip()
    first = reported.splitlines()[0] if reported else "nothing"
    if done.returncode != 0:
        raise QualityError(f"{profile['name']}: {tool}: the version command exited {done.returncode}: {first}")
    # The pinned version as a whole token: 0.11.0 must not be satisfied by 0.11.00 or 10.11.0.
    # A pre-release or build suffix (0.11.0-rc1) is another version too.
    if not re.search(rf"(?<![0-9.]){re.escape(spec['version'])}(?![0-9A-Za-z]|\.[0-9]|[-+][0-9A-Za-z])", reported):
        raise QualityError(f"{profile['name']}: {tool} must be {spec['version']}, found: {first}")
    return spec["version"]


def _selected(check: Mapping[str, Any], files: Sequence[str]) -> list[str]:
    patterns, excluded = check.get("files"), check.get("not_files") or []
    chosen = list(files) if not patterns else [path for path in files if any(fnmatch(path, pattern) for pattern in patterns)]
    return [path for path in chosen if not any(fnmatch(path, pattern) for pattern in excluded)]


def run_check(profile: Mapping[str, Any], check: Mapping[str, Any], directory: Path, files: Sequence[str],
              env: Mapping[str, str] | None = None, report_root: Path | None = None) -> list[dict[str, Any]]:
    """Run one check in `directory`. Paths are reported from `report_root` (the repository) when the tool
    runs in a subdirectory of it, and a path outside the repository is an error."""
    selected = _selected(check, files)
    if check.get("files") and not selected:
        return []
    if check["parser"] == "scan":
        return _scan(check, directory, selected)
    if check["parser"] == "python-nesting":
        return _python_nesting(check, directory, selected)
    tool_version(profile, check["tool"])
    if check["parser"] == "d1-apply":
        return _d1_apply(profile, check, directory, selected)
    if check.get("per_module"):
        return _per_module(profile, check, directory, files, env, report_root)
    if profile.get("build_tags") and any("{build_tags}" in arg for arg in check.get("argv", [])):
        return _across_tag_sets(profile, check, directory, files, env, report_root)
    if check["parser"] == "tsc-coverage":
        return _tsc_coverage(profile, check, directory, selected, env)
    if check.get("per_project"):
        # A tool that checks one project at a time (tsc -p .): the repository's root project when it has one,
        # otherwise every tracked project file that holds a selected file (a monorepo's packages), each run
        # from its own directory and reported with paths from the repository root.
        # A file two projects both check (a sibling import) is reported once: a finding is dropped only
        # when an earlier project already reported it, never within one project's own report. A file
        # no project checks is the `tsc-coverage` check's finding.
        found: list[dict[str, Any]] = []
        earlier: set[tuple[Any, ...]] = set()
        for sub, project in _projects(directory, check["per_project"], selected):
            inner = {key: value for key, value in check.items() if key != "per_project"}
            inner["argv"] = _on_project(check["argv"], project)
            prefix = f"{sub}/" if sub else ""
            items = run_check(profile, inner, directory / sub if sub else directory,
                              [path.removeprefix(prefix) for path in selected if path.startswith(prefix)], env,
                              report_root=directory)
            keys = [(item["path"], item["line"], item["rule"], item["message"]) for item in items]
            found.extend(item for item, key in zip(items, keys) if key not in earlier)
            earlier.update(keys)
        return found
    base_env = dict(env if env is not None else os.environ)
    retry = check.get("untyped_retry")
    if retry:
        base_env.pop(retry["env"], None)  # the profile names the untyped files; a caller cannot
    found = _run_tool(profile, check, directory, selected, base_env)
    if retry:
        found = _untyped_retry(profile, check, directory, found, base_env, retry)
    for item in found:
        item["path"] = _relative(item["path"], directory)
        if report_root is not None and not Path(item["path"]).is_absolute():
            # A project in a subdirectory can report a file it imports from a sibling (`../domain/x.ts`):
            # it is named from the repository root, and only a path outside the repository is refused.
            item["path"] = Path(os.path.relpath(os.path.normpath(directory / item["path"]), report_root)).as_posix()
        if item["path"].startswith("../") or Path(item["path"]).is_absolute():
            raise QualityError(f"{profile['name']}/{check['id']}: {check['tool']} reported a file outside the directory "
                               f"being checked: {item['path']}")
        item["rule"] = f"{check['tool']}:{item['rule']}"
        item["check"] = check["id"]
    return found


def _from_root(path: str, directory: Path, report_root: Path | None) -> str:
    """A path relative to `directory`, named from `report_root` when the tool ran in a subdirectory of it."""
    if report_root is None:
        return path
    return Path(os.path.relpath(os.path.normpath(directory / path), report_root)).as_posix()


def _per_module(profile: Mapping[str, Any], check: Mapping[str, Any], directory: Path, files: Sequence[str],
                env: Mapping[str, str] | None, report_root: Path | None) -> list[dict[str, Any]]:
    """Go's `./...` stops at a nested `go.mod`, so each module is its own run, from its own directory, over
    the files it holds and no deeper module does. The root is always one: a file in no module stays its
    coverage finding. A root go.work's `./...` does not reach a nested module either: one the workspace
    `use`s runs inside it (its siblings resolve as in its own builds); any other runs on its own go.mod."""
    marker = check["per_module"]
    inner = {key: value for key, value in check.items() if key != "per_module"}
    base_env = dict(env if env is not None else os.environ)
    used = _workspace_modules(directory, base_env)

    def module_of(path: str) -> str:
        for parent in PurePosixPath(path).parents:
            sub = "" if str(parent) == "." else str(parent)
            if sub and (directory / sub / marker).is_file():
                return sub
        return ""

    units: dict[str, list[str]] = {"": []}
    for path in files:
        units.setdefault(module_of(path), []).append(path)
    reads = {"files": inner.get("files") or inner.get("loads") or ["*"]}
    # A module with nothing to check is skipped; the root still runs when nothing else does, as it always did.
    chosen = [sub for sub in sorted(units) if _selected(reads, units[sub])] or [""]
    root = report_root or directory
    found: list[dict[str, Any]] = []
    for sub in chosen:
        prefix = f"{sub}/" if sub else ""
        found.extend(run_check(profile, inner, directory / sub if sub else directory,
                               [path.removeprefix(prefix) for path in units[sub]],
                               env if not sub or sub in used else {**base_env, "GOWORK": "off"},
                               report_root=root if sub else report_root))
    return found


def _workspace_modules(directory: Path, env: Mapping[str, str]) -> set[str]:
    """The module directories a go.work at `directory` uses, relative to it ("." for the root)."""
    if not (directory / "go.work").is_file():
        return set()
    done = _run(["go", "work", "edit", "-json"], cwd=directory, env=env)
    if done.returncode != 0:
        raise QualityError(f"go.work could not be read: {done.stderr.strip()[:300]}")
    try:
        return {PurePosixPath(os.path.normpath(use["DiskPath"])).as_posix() for use in json.loads(done.stdout).get("Use") or []}
    except (ValueError, TypeError, KeyError, AttributeError) as error:
        raise QualityError(f"go.work could not be read: {error}") from error


def _across_tag_sets(profile: Mapping[str, Any], check: Mapping[str, Any], directory: Path, files: Sequence[str],
                     env: Mapping[str, str] | None, report_root: Path | None) -> list[dict[str, Any]]:
    """Run the check once under the default build and once under each build-tag set, so a file a build
    constraint hides from the default build is still checked. The check says how the runs combine:
    `any` keeps every finding any run reports (lint: a problem in tagged code is a problem), `every`
    keeps a finding only when every run reports it (coverage: a file is unlinted only if no run loads it).

    A rule that judges the whole build (`whole_build`, such as `unused`) is the exception to `any`: a
    helper only tagged code calls is unused in the default build and used in the tagged one. Its finding
    stands only when every run that loads the file reports it, so code is never flagged for being used
    by a build the repository names. Which files a run loads is asked of the check named `loaded_by`."""
    mode = check.get("across_tag_sets")
    if mode not in ("any", "every"):
        raise QualityError(f"{profile['name']}/{check['id']}: a check that builds with tags must say how its runs "
                           "combine (across_tag_sets: any or every)")
    sets = (None, *profile["build_tags"])

    def one_build(tag_set: str | None) -> dict[str, Any]:
        tags, goos = split_tag_set(tag_set)
        return {**profile, "build_tags": (), "_tag_set": tags, "_goos": goos}

    runs = [run_check(one_build(tag_set), check, directory, files, env, report_root) for tag_set in sets]

    def key(item: Mapping[str, Any]) -> str:
        return json.dumps(item, sort_keys=True)

    if mode == "every":
        common = set.intersection(*({key(item) for item in run} for run in runs))
        return [item for item in runs[0] if key(item) in common]
    whole = check.get("whole_build") or {}
    rules = {f"{check['tool']}:{rule}" for rule in whole.get("rules", [])}
    loaded: list[set[str]] = []
    if rules:
        lister = next((c for c in profile["checks"] if c["id"] == whole.get("loaded_by")), None)
        if lister is None or lister.get("parser") != "go-list":
            raise QualityError(f"{profile['name']}/{check['id']}: whole_build needs loaded_by naming a go-list check")
        selected = _selected(lister, files)
        for tag_set in sets:
            unloaded = {item["path"] for item in _run_tool(one_build(tag_set), lister,
                                                           directory, selected, dict(env if env is not None else os.environ))}
            # Named as the runs name their findings: from the repository, when this is a nested module.
            loaded.append({_from_root(path, directory, report_root) for path in selected if path not in unloaded})
    # A finding is kept as many times as the one run that reports it most: two identical findings on one line
    # (two unchecked calls) stay two, as they are without tags, so no fingerprint changes when tags are added.
    counts = [collections.Counter(key(item) for item in run) for run in runs]
    seen: collections.Counter[str] = collections.Counter()
    out: list[dict[str, Any]] = []
    for run in runs:
        for item in run:
            name = key(item)
            if seen[name] >= max(count[name] for count in counts):
                continue
            seen[name] += 1
            if item["rule"] in rules and not all(counts[index][name]
                                                 for index in range(len(sets)) if item["path"] in loaded[index]):
                continue  # used by a build the repository names
            out.append(item)
    return out


def _untyped_retry(profile: Mapping[str, Any], check: Mapping[str, Any], directory: Path, found: list[dict[str, Any]],
                   env: Mapping[str, str], retry: Mapping[str, Any]) -> list[dict[str, Any]]:
    """Lint again, without type information, only the files the linter could not type.

    typescript-eslint answers a file no tsconfig it finds includes with one fatal message (`retry["fatal"]`)
    and lints nothing else in it. Those files, and only those, are linted a second time with every rule
    that needs no type information; the file naming them is passed in `retry["env"]`, never on the command
    line or in the environment, which have size limits. Every other file keeps its type-aware findings.
    Whether the type check reaches a file is the `tsc-coverage` check's question, not this one."""
    untyped = sorted({_relative(item["path"], directory) for item in found
                      if item["rule"] == "fatal" and retry["fatal"] in item["message"]})
    if not untyped:
        return found
    if "{files}" not in check["argv"]:
        raise QualityError(f"{profile['name']}/{check['id']}: untyped_retry needs a check that takes {{files}}")
    with tempfile.TemporaryDirectory(prefix="qp-untyped-") as scratch:
        listed = Path(scratch) / "untyped.json"
        listed.write_text(json.dumps(untyped), encoding="utf-8")
        again = _run_tool(profile, check, directory, untyped, {**env, retry["env"]: str(listed)})
    names = set(untyped)
    return [item for item in found if _relative(item["path"], directory) not in names] + again


def _run_tool(profile: Mapping[str, Any], check: Mapping[str, Any], directory: Path, selected: Sequence[str],
              env: Mapping[str, str]) -> list[dict[str, Any]]:
    """Run the check's tool on `selected` and read its findings, with paths as the tool wrote them."""
    argv = _expand(profile["tools"][check["tool"]]["argv"] + check["argv"], profile, selected)
    # A tool that caches results by content can answer with what it found in another directory.
    # Each variable named in `fresh_cache_env` points at a new, empty directory for this run only.
    with tempfile.TemporaryDirectory(prefix="qp-cache-") as cache:
        run_env = {**env, **{name: cache for name in check.get("fresh_cache_env", [])}}
        if profile.get("_goos"):
            run_env["GOOS"] = profile["_goos"]
        done = _run(argv, cwd=directory, env=run_env)
    empty = check.get("empty_build")
    if empty and done.returncode == empty["exit"] and empty["message"] in done.stdout + done.stderr:
        # Believed only when the same build's listing loads none of the files; the coverage check then
        # reports every one. Anything else is the tool failing, never an empty result.
        lister = next(c for c in profile["checks"] if c["id"] == empty["confirmed_by"])
        listed = _selected(lister, selected)
        if {item["path"] for item in _run_tool(profile, lister, directory, listed, env)} >= set(listed):
            return []
    if done.returncode not in check.get("ok_exit", [0, 1]):
        raise QualityError(f"{profile['name']}/{check['id']}: {check['tool']} exited {done.returncode}: "
                           f"{(done.stderr or done.stdout).strip()[:400]}")
    try:
        found = PARSERS[check["parser"]](done, {**check, "_files": selected, "_directory": directory})
    except (ValueError, KeyError, TypeError) as error:
        raise QualityError(f"{profile['name']}/{check['id']}: output of {check['tool']} could not be read ({error})") from error
    if done.returncode != 0 and not found and not check.get("exit_without_findings_ok"):
        raise QualityError(f"{profile['name']}/{check['id']}: {check['tool']} exited {done.returncode} but no finding "
                           f"was read: {(done.stderr or done.stdout).strip()[:300]}")
    return found


def _project_dirs(directory: Path, name: str, selected: Sequence[str]) -> list[str]:
    """The directories to run a per-project check in: "" when the root holds the project file, else every
    tracked directory holding one (never under node_modules) that contains a selected file. With no
    project file at all the root is returned, and the tool reports that itself."""
    tracked = listing(directory)[0]
    if name in tracked:
        return [""]
    dirs = sorted({str(Path(path).parent) for path in tracked
                   if Path(path).name == name and "node_modules" not in Path(path).parts})
    used = [sub for sub in dirs if any(path.startswith(f"{sub}/") for path in selected)]
    return used or [""]


def _jsonc(text: str) -> Any:
    """A tsconfig as tsc reads it: JSON with comments and trailing commas. Strings are kept whole."""
    out, i, n = [], 0, len(text)
    while i < n:
        c = text[i]
        if c == '"':
            j = i + 1
            while j < n and text[j] != '"':
                j += 2 if text[j] == "\\" else 1
            out.append(text[i:j + 1])
            i = j + 1
        elif text.startswith("//", i):
            i = text.find("\n", i) if "\n" in text[i:] else n
        elif text.startswith("/*", i):
            end = text.find("*/", i + 2)
            i = n if end < 0 else end + 2
        else:
            out.append(c)
            i += 1
    return json.loads(re.sub(r",(\s*[}\]])", r"\1", "".join(out)))


def _projects(directory: Path, name: str, selected: Sequence[str]) -> list[tuple[str, str]]:
    """The tsc projects to check, as (directory, project file in it). The directories are `_project_dirs`'s. A
    solution-style tsconfig (`"files": []`, no `include`, and `references`) checks nothing itself and `tsc -p`
    does not follow its references, so it is replaced by the projects it references, recursively: Vite's
    `tsconfig.json` -> `tsconfig.app.json` + `tsconfig.node.json`, or a monorepo root -> its packages. A
    reference outside the repository, or one that does not exist, is dropped: its files stay unchecked and
    are reported by the coverage check. A tsconfig that cannot be parsed is run as it is, and tsc reports it."""
    root = directory.resolve()
    out: list[tuple[str, str]] = []
    seen: set[Path] = set()

    def expand(config: Path) -> None:
        if config in seen:
            return
        seen.add(config)
        try:
            data = _jsonc(config.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            data = None
        references = data.get("references") if isinstance(data, dict) else None
        if isinstance(data, dict) and data.get("files") == [] and "include" not in data and isinstance(references, list) and references:
            for ref in references:
                target = (config.parent / ref["path"]).resolve() if isinstance(ref, dict) and isinstance(ref.get("path"), str) else None
                if target is None:
                    continue
                if target.is_dir():
                    target = target / "tsconfig.json"
                try:
                    target.relative_to(root)
                except ValueError:
                    continue
                if target.is_file():
                    expand(target)
            return
        sub = config.parent.relative_to(root).as_posix()
        out.append(("" if sub == "." else sub, config.name))

    for sub in _project_dirs(directory, name, selected):
        expand(((directory / sub) if sub else directory).resolve() / name)
    return out


def _on_project(argv: Sequence[str], project: str) -> list[str]:
    """The check's arguments with `-p .` aimed at one project file."""
    args = list(argv)
    for i in range(len(args) - 1):
        if args[i] == "-p" and args[i + 1] == ".":
            args[i + 1] = project
    return args


# A declaration file as tsc names one: .d.ts, .d.mts, .d.cts, and .d.<ext>.ts (allowArbitraryExtensions).
DECLARATION = re.compile(r"\.d\.(?:[^/.]+\.)?[cm]?ts$")


LINE_BREAK = re.compile("[\n\r\u2028\u2029]")


def _declares_nothing(path: Path) -> bool:
    """A declaration file of comments and whitespace only, such as Vite's `/// <reference types="vite/client" />`
    (a triple-slash directive is a comment): skipLibCheck skips no declaration in it. What a reference brings in
    is listed by tsc and judged as its own file."""
    try:
        text = path.read_bytes().decode("utf-8").removeprefix("\ufeff")
    except (OSError, UnicodeDecodeError):
        return False
    i = 0
    while i < len(text):
        if text[i] in " \t\n\r\v\f":
            i += 1
        elif text.startswith("//", i):
            # tsc ends a line comment at any of its four line breaks, not only at "\n".
            end = LINE_BREAK.search(text, i)
            i = end.start() if end else len(text)
        elif text.startswith("/*", i):
            end = text.find("*/", i + 2)
            if end < 0:
                return False
            i = end + 2
        else:
            return False
    return True


def _tsc_output(profile: Mapping[str, Any], check: Mapping[str, Any], argv: Sequence[str], where: Path,
                env: Mapping[str, str] | None, sub: str) -> str:
    done = _run(_expand(profile["tools"][check["tool"]]["argv"] + list(argv), profile), cwd=where, env=env)
    if done.returncode != 0:
        raise QualityError(f"{profile['name']}/{check['id']}: {check['tool']} could not read the project in "
                           f"{sub or '.'}: {(done.stdout + done.stderr).strip()[:300]}")
    return done.stdout


def _tsc_covered(profile: Mapping[str, Any], check: Mapping[str, Any], directory: Path, files: Sequence[str],
                 env: Mapping[str, str] | None) -> set[str]:
    """The selected files the type check really checks. The projects are the ones the `types` check runs
    (`_projects`); each lists its files (`tsc --listFilesOnly`, which follows `files`, `include`,
    `exclude`, `extends` and imports) and shows its effective options (`tsc --showConfig`). Under
    `skipLibCheck` tsc checks no declaration file, so a listed `.d.ts` is not counted unless it declares nothing."""
    root = directory.resolve()
    covered: set[str] = set()
    for sub, project in _projects(directory, check["project"], files):
        where = directory / sub if sub else directory
        try:
            options = json.loads(_tsc_output(profile, check, _on_project(check["config_argv"], project), where, env, sub)).get("compilerOptions", {})
        except ValueError as error:
            raise QualityError(f"{profile['name']}/{check['id']}: the options of {sub or '.'} could not be read ({error})") from error
        skip_declarations = bool(options.get("skipLibCheck"))
        for line in _tsc_output(profile, check, _on_project(check["argv"], project), where, env, sub).splitlines():
            text = line.strip()
            if not text:
                continue
            if not Path(text).is_absolute():
                raise QualityError(f"{profile['name']}/{check['id']}: unexpected output from {check['tool']}: {text[:160]}")
            try:
                path = Path(text).resolve().relative_to(root).as_posix()
            except ValueError:
                continue  # the standard library and packages outside the repository
            if not (skip_declarations and DECLARATION.search(path)) or _declares_nothing(root / path):
                covered.add(path)
    return covered


def _tsc_coverage(profile: Mapping[str, Any], check: Mapping[str, Any], directory: Path, files: Sequence[str],
                  env: Mapping[str, str] | None) -> list[dict[str, Any]]:
    """Every selected file must be one the type check actually checks (`_tsc_covered`).

    A file it does not check is a finding: outside every package, excluded, in a directory whose
    tsconfig holds no file of its own, left out by every project a solution-style tsconfig references
    (`_projects`), or a declaration file under `skipLibCheck` that declares something. Narrowing
    a tsconfig therefore produces new findings. The linter types files on its own (`_untyped_retry`)."""
    covered = _tsc_covered(profile, check, directory, files, env)
    out = []
    for path in files:
        if path in covered:
            continue
        message = check["declaration_message"] if DECLARATION.search(path) else check["message"]
        out.append({**_finding(check["rule"], path, 1, None, message), "rule": f"gecq:{check['rule']}", "check": check["id"]})
    return out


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


def _go_list(done, check):
    """Every listed Go file must belong to a package the linter loads. `go list ./...` names the files
    of each package of the main module under the default build; a file left out (a build constraint,
    a nested module, a `testdata` directory, an underscore or dot prefix) is not linted, so it is a
    finding instead of a silence."""
    directory = Path(check["_directory"]).resolve()
    covered: set[str] = set()
    text = done.stdout.strip()
    decoder = json.JSONDecoder()
    while text:
        package, end = decoder.raw_decode(text)
        text = text[end:].lstrip()
        if not isinstance(package, dict) or not isinstance(package.get("Dir"), str):
            raise ValueError("go list printed something that is not a package")
        try:
            base = Path(package["Dir"]).resolve().relative_to(directory)
        except ValueError:
            continue
        for key in ("GoFiles", "CgoFiles", "TestGoFiles", "XTestGoFiles"):
            covered.update((base / name).as_posix() for name in package.get(key) or [])
    return [_finding(check["rule"], path, 1, None, check["message"]) for path in check["_files"] if path not in covered]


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


# Where `str.splitlines` ends a line.
_LINE_BREAK = re.compile("\r\n|[\n\r\v\f\x1c\x1d\x1e\x85\u2028\u2029]")


def _names_file(path: str, pattern: str) -> bool:
    """`name/*` is a directory of that name anywhere above the file; any other pattern is the file's own name,
    so `*.test.*` never matches a directory (`src/api.test.v2/client.ts` is not a test file)."""
    parts = PurePosixPath(path).parts
    if pattern.endswith("/*"):
        return pattern[:-2] in parts[:-1]
    return fnmatch(parts[-1], pattern)


def _scan(check: Mapping[str, Any], directory: Path, files: Sequence[str]) -> list[dict[str, Any]]:
    """Directives that silence a tool are findings themselves: nothing is suppressed to get green."""
    patterned = [rule for rule in check["rules"] if rule.get("pattern")]
    out = []
    for path in files:
        try:
            # Bytes, decoded here: `read_text` would turn each "\r" into a line end before anything else.
            text = (directory / path).read_bytes().decode("utf-8", errors="replace")
        except OSError as error:
            raise QualityError(f"{check['id']}: cannot read {path} ({error.strerror})") from error
        # A rule can leave out files where its directive is necessary rather than a suppression
        # (`except_files`: `@ts-expect-error` in a test asserts a type error).
        rules = [(rule["rule"], re.compile(rule["pattern"]), rule["message"]) for rule in patterned
                 if not any(_names_file(path, pattern) for pattern in rule.get("except_files", []))]
        for item in check["rules"]:
            # A file the profile's tools cannot check at all is reported once, whatever it contains.
            if item.get("every_file") and any(fnmatch(path, pattern) for pattern in item["every_file"]):
                out.append({**_finding(item["rule"], path, 1, None, item["message"]), "rule": f"gecq:{item['rule']}", "check": check["id"]})
        # Each file is read two ways, and a match in either is reported. `splitlines` ends a line wherever
        # Python's `str.splitlines` does, which covers where Python, JavaScript and YAML end one (a lone "\r"
        # among them), so a pattern anchored at a line start or a word boundary sees their lines. Go ends a
        # line only at "\n" and deletes "\r" inside a comment, and a Go linter reads \f, \v, U+0085, U+2028
        # and U+2029 as spaces inside a directive (`//gocyclo:<form feed>ignore` is obeyed), so the second
        # reading drops every "\r" and splits at "\n" alone. Independent reviews found a directive that each
        # reading alone hid. Every match is reported in `splitlines` numbering (the numbering fingerprints
        # read) over every line its text touches, from where it starts to where it ends. A finding's
        # fingerprint hashes the text of those lines, so a directive added inside another match's span (a
        # pattern with a greedy prefix such as `#.*noqa` can reach across a lone "\r") changes the text a
        # finding covers and is a new finding, never merged into the old one.
        starts = [0, *(m.end() for m in _LINE_BREAK.finditer(text))]
        if "\r" in text:
            kept: Sequence[int] = [index for index, char in enumerate(text) if char != "\r"]
            go_text = "".join(text[index] for index in kept)
        else:  # nothing is deleted, so a Go position is a position in the file
            kept, go_text = range(len(text)), text
        hits = [(rule, number, number, message) for number, line in enumerate(text.splitlines(), start=1)
                for rule, pattern, message in rules if pattern.search(line)]
        offset = 0
        for line in go_text.split("\n"):
            for rule, pattern, message in rules:
                for match in pattern.finditer(line):
                    # A zero-width match at the very end has no character of its own: it is on the last one.
                    first = kept[min(offset + match.start(), len(kept) - 1)] if kept else 0
                    last = kept[min(offset + max(match.end() - 1, match.start()), len(kept) - 1)] if kept else 0
                    hits.append((rule, bisect.bisect_right(starts, first), bisect.bisect_right(starts, last), message))
            offset += len(line) + 1
        reported: set[tuple[str, int, int]] = set()
        for rule, number, end, message in hits:
            if (rule, number, end) not in reported:
                reported.add((rule, number, end))
                out.append({**_finding(rule, path, number, end, message), "rule": f"gecq:{rule}", "check": check["id"]})
    return out


_BLOCKS = (ast.If, ast.For, ast.AsyncFor, ast.While, ast.With, ast.AsyncWith, ast.Try, ast.TryStar, ast.Match)
_DEFINITIONS = (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)


def _python_nesting(check: Mapping[str, Any], directory: Path, files: Sequence[str]) -> list[dict[str, Any]]:
    """Every block nested deeper than `max_depth` is a finding of its own, at its line, so a new deep
    block is a new finding even in a function that already has one.

    Counting: if, for, while, with, try and match each add a level; an `elif` (read from the source
    line) does not. A `def` or `class` adds no level and does not reset the count: blocks around a
    nested function count inside it, as in ruff's PLR1702. Differences from PLR1702, all stricter:
    `match` adds a level, and blocks at module or class level are checked on their own.
    A file Python cannot parse is left to the linter, which reports it."""
    limit = int(check["max_depth"])
    out: list[dict[str, Any]] = []

    def visit(nodes: Iterable[ast.AST], depth: int, scope: str, path: str, source: Sequence[str]) -> None:
        for node in nodes:
            if isinstance(node, _DEFINITIONS):
                visit(node.body, depth, node.name, path, source)
                continue
            if not isinstance(node, _BLOCKS):
                continue
            level = depth + 1
            if level > limit:
                out.append({**_finding("nesting-depth", path, node.lineno, None,
                                       f"a block in {scope} is nested {level} deep; the ceiling is {limit}"),
                            "rule": "gecq:nesting-depth", "check": check["id"]})
            children: list[ast.AST] = [*getattr(node, "body", []), *getattr(node, "finalbody", [])]
            for handler in getattr(node, "handlers", []):
                children.extend(handler.body)
            for case in getattr(node, "cases", []):
                children.extend(case.body)
            orelse = getattr(node, "orelse", [])
            if (isinstance(node, ast.If) and len(orelse) == 1 and isinstance(orelse[0], ast.If)
                    and source[orelse[0].lineno - 1].lstrip().startswith("elif")):
                visit(orelse, depth, scope, path, source)  # an elif is at its if's level; read from the text,
                # not from columns, which a form feed or tab can make equal for an `else:` + `if`
            else:
                children.extend(orelse)
            visit(children, level, scope, path, source)

    for path in files:
        try:
            text = (directory / path).read_text(encoding="utf-8", errors="replace")
            tree = ast.parse(text, filename=path)
        except SyntaxError:
            continue
        except OSError as error:
            raise QualityError(f"{check['id']}: cannot read {path} ({error.strerror})") from error
        # The parser's own line breaks (\r\n, \r, \n), so a node's lineno indexes the right line.
        visit(tree.body, 0, "<module>", path, re.split(r"\r\n|\r|\n", text))
    return out


# --------------------------------------------------------------------------- SQLite: Cloudflare D1 migrations
# What JavaScript's parseInt skips before a number: its white space and line terminators.
_JS_SPACE = "\t\n\v\f\r \xa0\u1680\u2000-\u200a\u2028\u2029\u202f\u205f\u3000\ufeff"
_D1_NUMBER = re.compile(f"[{_JS_SPACE}]*([+-]?[0-9]+)")
_D1_TRANSACTION = ("D1 refuses transaction control (BEGIN, COMMIT, END, ROLLBACK, SAVEPOINT, RELEASE): it runs each "
                   "migration in a transaction of its own")
_D1_MIGRATIONS_TABLE = ('CREATE TABLE IF NOT EXISTS {table}(\n\t\tid         INTEGER PRIMARY KEY AUTOINCREMENT,\n'
                        '\t\tname       TEXT UNIQUE,\n\t\tapplied_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP NOT NULL\n);')
# The most one run spends applying migrations, so a directory of slow queries cannot hold the gate.
_D1_RUN_SECONDS = 300.0
_D1_HEAP_BYTES = 1 << 30
# Syntax or a function newer than the local SQLite: refused here, though D1 may accept it.
_NEWER_SQLITE = re.compile(r"syntax error|no such function|no such module|unrecognized token|incomplete input")


def _utf16(name: str) -> bytes:
    """A name as JavaScript compares strings: by UTF-16 code unit."""
    return name.encode("utf-16-be", "surrogatepass")


def _d1_order(name: str) -> tuple[int, float, bytes]:
    """wrangler's `compareMigrationPaths` for a file directly in the directory: by the number `parseInt` reads
    before the first `_`, numbered names first, then by name."""
    match = _D1_NUMBER.match(name.split("_")[0])
    try:
        number = float(int(match.group(1))) if match else None
    except OverflowError:
        number = None  # Infinity to JavaScript, which is not finite: unnumbered
    return (0, number, _utf16(name)) if number is not None else (1, 0.0, _utf16(name))


def _ascii_lower(text: str) -> bytes:
    return text.encode("utf-8", "surrogatepass").lower()  # bytes.lower changes ASCII letters only, as SQLite does


def _d1_refusal(sqlite3: Any, policy: Mapping[str, Any], action: int, arg1: str | None, arg2: str | None,
                database: str | None) -> tuple[str, str] | None:
    """Why D1 refuses an action SQLite asks its authorizer about, as (rule, reason), or None. Mirrors workerd's
    `SqliteDatabase::isAuthorized` under the `SqlStorageRegulator` (no transactions, no `_cf_` names)."""
    prefix = _ascii_lower(policy["reserved_prefix"])

    def named(value: str | None) -> bool:
        raw = (value or "").encode("utf-8", "surrogatepass")
        return len(raw) < len(prefix) or raw[:len(prefix)].lower() != prefix

    reserved = ("d1-refused", f"a name starting with {policy['reserved_prefix']} is reserved for D1")
    if action in (sqlite3.SQLITE_ALTER_TABLE, sqlite3.SQLITE_DETACH):
        arg1, arg2, database = arg2, database, arg1  # SQLite passes these two in another order; workerd swaps them
    if database is not None and _ascii_lower(database) == b"temp":
        if action in (sqlite3.SQLITE_READ, sqlite3.SQLITE_UPDATE):
            return None if named(arg1) else reserved
        return ("d1-refused", "D1 has no temporary tables, indexes, triggers or views")
    if database is not None and _ascii_lower(database) != b"main":
        return ("d1-refused", f"D1 has one database; {database!r} is another")
    if action in (sqlite3.SQLITE_SELECT, sqlite3.SQLITE_RECURSIVE, sqlite3.SQLITE_ANALYZE):
        return None
    if action in (sqlite3.SQLITE_CREATE_TABLE, sqlite3.SQLITE_DELETE, sqlite3.SQLITE_DROP_TABLE, sqlite3.SQLITE_INSERT,
                  sqlite3.SQLITE_CREATE_VIEW, sqlite3.SQLITE_DROP_VIEW, sqlite3.SQLITE_REINDEX, sqlite3.SQLITE_READ,
                  sqlite3.SQLITE_UPDATE):
        return None if named(arg1) else reserved
    if action == sqlite3.SQLITE_ALTER_TABLE:
        return None if named(arg1) and (arg2 is None or named(arg2)) else reserved
    if action in (sqlite3.SQLITE_CREATE_INDEX, sqlite3.SQLITE_DROP_INDEX, sqlite3.SQLITE_CREATE_TRIGGER,
                  sqlite3.SQLITE_DROP_TRIGGER):
        return None if named(arg1) and named(arg2) else reserved
    if action in (sqlite3.SQLITE_TRANSACTION, sqlite3.SQLITE_SAVEPOINT):
        return ("d1-transaction", _D1_TRANSACTION)
    if action == sqlite3.SQLITE_PRAGMA:
        return _d1_pragma(policy, arg1 or "", arg2, named)
    if action == sqlite3.SQLITE_FUNCTION:
        allowed = _ascii_lower(arg2 or "").decode("utf-8", "surrogatepass") in policy["functions"]
        return None if allowed else ("d1-refused", f"D1 does not allow the function {arg2}()")
    if action in (sqlite3.SQLITE_CREATE_VTABLE, sqlite3.SQLITE_DROP_VTABLE):
        if _ascii_lower(arg2 or "").decode("utf-8", "surrogatepass") not in policy["modules"]:
            return ("d1-refused", f"D1 does not allow the virtual table module {arg2}")
        return None if named(arg1) else reserved
    if action in (sqlite3.SQLITE_ATTACH, sqlite3.SQLITE_DETACH):
        return ("d1-refused", "D1 does not attach databases")
    return ("d1-refused", f"D1 refuses this kind of statement (SQLite authorizer action {action})")


def _d1_pragma(policy: Mapping[str, Any], name: str, value: str | None,
               named: Callable[[str | None], bool]) -> tuple[str, str] | None:
    """A PRAGMA as workerd's allowlist reads it: by name, and its argument by the pragma's signature."""
    signature = policy["pragmas"].get(_ascii_lower(name).decode("utf-8", "surrogatepass"))
    refused = ("d1-refused", f"D1 does not allow PRAGMA {name}" + (f" = {value}" if value is not None else ""))
    if signature is None:
        return refused
    if signature == "any" or value is None and signature != "object name":
        return None
    if signature == "no argument" or value is None:
        return refused
    if signature == "boolean":
        text = value[1:-1] if len(value) >= 2 and value[0] in "'\"" and value[-1] == value[0] else value
        return None if any(_ascii_lower(text).startswith(word.encode()) for word in policy["booleans"]) else refused
    if signature in ("object name", "optional object name", "optional number or object name"):
        return None if named(value) else refused  # a value that is not a number is read as a name
    # "optional number": only a plain decimal in int32 range is certain to parse in workerd; anything else is refused.
    return None if re.fullmatch(r"[+-]?[0-9]+", value) and -2**31 <= int(value) < 2**31 else refused


def _sql_start(text: str, at: int) -> int:
    """Where the statement from `at` starts: after white space and comments."""
    while at < len(text):
        if text[at] in " \t\n\v\f\r":
            at += 1
        elif text.startswith("--", at):
            end = text.find("\n", at)
            at = len(text) if end < 0 else end + 1
        elif text.startswith("/*", at):
            end = text.find("*/", at + 2)
            at = len(text) if end < 0 else end + 2
        else:
            break
    return at


# sqlite3_complete's state machine (SQLite src/complete.c), which wrangler's splitter ports too. Tokens: 0 `;`,
# 1 space or comment, 2 other, 3 EXPLAIN, 4 CREATE, 5 TEMP or TEMPORARY, 6 TRIGGER, 7 END. State 1 is "between
# statements"; a trigger's body ends only at `; END ;`.
_COMPLETE = ((1, 0, 2, 3, 4, 2, 2, 2), (1, 1, 2, 3, 4, 2, 2, 2), (1, 2, 2, 2, 2, 2, 2, 2), (1, 3, 3, 2, 4, 2, 2, 2),
             (1, 4, 2, 2, 2, 4, 5, 2), (6, 5, 5, 5, 5, 5, 5, 5), (6, 6, 5, 5, 5, 5, 5, 7), (1, 7, 5, 5, 5, 5, 5, 5))
_COMPLETE_WORDS = {"create": 4, "temp": 5, "temporary": 5, "trigger": 6, "end": 7, "explain": 3}
_CLOSES = {"'": "'", '"': '"', "`": "`", "[": "]"}


def _id_char(c: str) -> bool:
    return c.isascii() and (c.isalnum() or c in "_$") or not c.isascii()


def _statements(text: str) -> Iterator[tuple[int, int]]:
    """(start, end) of each statement, ending where `sqlite3_complete` would, in one pass: how D1 and wrangler
    split a migration. What follows the last complete statement, if anything but space, is one more."""
    state, start, i, n = 0, 0, 0, len(text)
    while i < n:
        c, token, step = text[i], 2, 1
        if c == ";":
            token = 0
        elif c in " \r\t\n\f":
            token = 1
        elif text.startswith("/*", i) or text.startswith("--", i):
            end = text.find("*/", i + 2) if c == "/" else text.find("\n", i)
            if end < 0:
                break  # open to the end: nothing after it can complete a statement
            token, step = 1, end - i + (2 if c == "/" else 1)
        elif c in _CLOSES:
            end = text.find(_CLOSES[c], i + 1)
            if end < 0:
                break
            step = end - i + 1
        elif _id_char(c):
            j = i + 1
            while j < n and _id_char(text[j]):
                j += 1
            token, step = _COMPLETE_WORDS.get(text[i:j].lower() if text[i:j].isascii() else "", 2), j - i
        state = _COMPLETE[state][token]
        i += step
        if token == 0 and state == 1:
            yield start, i
            start = i
    if text[start:].strip():
        yield start, n


def _d1_apply(profile: Mapping[str, Any], check: Mapping[str, Any], directory: Path, files: Sequence[str]) -> list[dict[str, Any]]:
    """Apply each D1 migrations directory, as `wrangler d1 migrations apply` does, to an empty database that
    refuses what D1 refuses. The first statement that fails is a finding, and the directory stops there."""
    try:
        import sqlite3  # noqa: PLC0415 - only this check needs it
    except ImportError as error:
        raise QualityError(f"{profile['name']}: Python's sqlite3 module is missing ({error})") from error
    pinned = profile["tools"][check["tool"]]["version"]
    if sqlite3.sqlite_version != pinned:
        raise QualityError(f"{profile['name']}: this Python's SQLite is {sqlite3.sqlite_version}; the profile pins {pinned}")
    if not hasattr(sqlite3.Connection, "setconfig"):
        raise QualityError(f"{profile['name']}: Python {platform.python_version()} cannot set SQLite's defensive mode (3.12 or later can)")
    try:
        policy = json.loads((Path(profile["dir"]) / check["policy"]).read_text(encoding="utf-8"))
    except (OSError, ValueError) as error:
        raise QualityError(f"{profile['name']}: {check['policy']} cannot be read ({error})") from error
    folders: dict[str, list[str]] = collections.defaultdict(list)
    for path in files:
        folders[PurePosixPath(path).parent.as_posix()].append(path)
    tables: dict[str, set[str]] = collections.defaultdict(set)
    for folder, table in _d1_bindings(directory, listing(directory)[0]):
        tables[folder].add(table)
    until = time.monotonic() + _D1_RUN_SECONDS
    out: list[dict[str, Any]] = []
    for folder in sorted(folders):
        # Bindings that share a directory but record in different tables are different runs.
        for table in sorted(tables.get(folder) or {"d1_migrations"}):
            out.extend(item for item in _d1_folder(sqlite3, policy, directory, folders[folder], table, until) if item not in out)
    return [{**item, "rule": f"{check['tool']}:{item['rule']}", "check": check["id"]} for item in out]


def _d1_folder(sqlite3: Any, policy: Mapping[str, Any], directory: Path, paths: Sequence[str], table: str,
               until: float) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    names: dict[str, str] = {}
    for path in paths:
        name = PurePosixPath(path).name
        if name.startswith("."):
            out.append(_finding("d1-not-applied", path, 1, None, "wrangler does not apply a file whose name starts with a dot "
                                "(its `*.sql` pattern skips dot files), so this SQL never runs"))
        elif (directory / path).is_symlink():
            out.append(_finding("d1-not-applied", path, 1, None, "wrangler applies regular files only, not a symbolic "
                                "link, so this SQL never runs"))
        else:
            names[name] = path
    order = sorted(names, key=_d1_order)
    lexical = sorted(names, key=_utf16)
    if order != lexical:
        first = next(index for index, (a, b) in enumerate(zip(order, lexical, strict=True)) if a != b)
        out.append(_finding("d1-order", names[order[first]], 1, None,
                            f"wrangler applies migrations by their leading number ({order[first]} before {lexical[first]}) and "
                            "releases from 2026-03-31 to 2026-09-21 applied them by name, the other way; give every name "
                            "a number of the same width"))
    if not names:
        return out
    db = sqlite3.connect(":memory:", isolation_level=None)
    try:
        # Process-wide and only ever lowered; in qp only this check uses SQLite. Far above any migration's need.
        db.execute(f"PRAGMA hard_heap_limit = {_D1_HEAP_BYTES}")
        out.extend(_d1_run(sqlite3, db, policy, directory, [names[name] for name in order], table, until))
    finally:
        db.set_authorizer(None)
        db.set_progress_handler(None, 0)
        db.close()
    return out


def _d1_run(sqlite3: Any, db: Any, policy: Mapping[str, Any], directory: Path, paths: Sequence[str], table: str,
            until: float) -> list[dict[str, Any]]:
    """Each migration in order, in one transaction (as D1 runs one), followed by wrangler's own record of it."""
    # workerd's setupSecurity: defensive mode, D1's limits, foreign keys on (its build's default), an authorizer.
    db.setconfig(sqlite3.SQLITE_DBCONFIG_DEFENSIVE, True)
    for name, value in policy["limits"].items():
        db.setlimit(getattr(sqlite3, f"SQLITE_LIMIT_{name}"), value)
    db.execute(f"PRAGMA foreign_keys = {'ON' if policy['foreign_keys'] else 'OFF'}")
    state: dict[str, Any] = {"trusted": True, "refused": None, "deadline": 0.0}

    def authorize(action: int, arg1: str | None, arg2: str | None, database: str | None, _trigger: str | None) -> int:
        if state["trusted"]:
            return sqlite3.SQLITE_OK
        refusal = _d1_refusal(sqlite3, policy, action, arg1, arg2, database)
        if refusal is None:
            return sqlite3.SQLITE_OK
        state["refused"] = state["refused"] or refusal
        return sqlite3.SQLITE_DENY

    db.set_authorizer(authorize)
    db.set_progress_handler(lambda: int(time.monotonic() > state["deadline"]), 10000)
    seconds = float(policy["statement_seconds"])
    quoted = '"' + table.replace('"', '""') + '"'  # wrangler's escapeIdentifier
    prefix = policy["reserved_prefix"].lower()
    # wrangler creates its table through D1 too, so D1's rules apply to it.
    state.update(trusted=False, refused=None, deadline=min(time.monotonic() + seconds, until))
    try:
        db.execute(_D1_MIGRATIONS_TABLE.format(table=quoted))
    except sqlite3.Error as error:
        rule, reason = state["refused"] or ("error", str(error))
        return [_finding(rule, paths[0], 1, None, f"wrangler cannot create its migrations table {quoted}, so no "
                         f"migration in this directory applies: {reason}")]
    out: list[dict[str, Any]] = []
    for number, path in enumerate(paths):
        name = PurePosixPath(path).name
        try:
            source = (directory / path).read_bytes().decode("utf-8", errors="replace")  # as Node reads it: "utf8"
        except OSError as error:
            raise QualityError(f"{path}: cannot be read ({error.strerror})") from error
        text = source + f"\nINSERT INTO {quoted} (name)\nvalues ('{name.replace(chr(39), chr(39) * 2)}');"
        starts = [0, *(m.end() for m in _LINE_BREAK.finditer(source))]
        later = "; the migrations after it in this directory were not applied" if number + 1 < len(paths) else ""

        def line(at: int, starts: list[int] = starts, size: int = len(source)) -> int:
            return bisect.bisect_right(starts, min(at, max(size - 1, 0)))

        # wrangler's local apply (trimSqlQuery) drops one `BEGIN TRANSACTION;` and one `COMMIT;`, then refuses
        # any text still saying BEGIN TRANSACTION, even in a comment.
        if "BEGIN TRANSACTION" in text.replace("BEGIN TRANSACTION;", "", 1).replace("COMMIT;", "", 1):
            kept = text.find("BEGIN TRANSACTION;")
            at = next((m.start() for m in re.finditer("BEGIN TRANSACTION", text) if m.start() != kept), 0)
            return [*out, _finding("d1-transaction", path, line(at), None, "wrangler's local apply refuses a migration that "
                                   f"still says BEGIN TRANSACTION once one BEGIN TRANSACTION; is removed, even in a comment{later}")]
        state["trusted"] = True
        db.execute("BEGIN")
        for start, end in _statements(text):
            state.update(trusted=False, refused=None, deadline=min(time.monotonic() + seconds, until))
            try:
                for _ in db.execute(text[start:end]):
                    pass
                state["trusted"] = True
                # workerd's SQLite also asks about the new name of ALTER TABLE ... RENAME TO; this one does not.
                if db.execute("SELECT 1 FROM sqlite_schema WHERE lower(substr(name, 1, ?)) = ? LIMIT 1",
                              (len(prefix), prefix)).fetchone():
                    state["refused"] = ("d1-refused", f"a name starting with {policy['reserved_prefix']} is reserved for D1")
                    raise sqlite3.DatabaseError("reserved name")
            except (sqlite3.Error, sqlite3.Warning, ValueError, OverflowError, MemoryError) as error:
                first = _sql_start(text, start)
                where = "" if first < len(source) else "wrangler's record of this migration after the file: "
                if state["refused"]:
                    rule, reason = state["refused"]
                    message = f"{where}{reason}{later}"
                elif isinstance(error, sqlite3.OperationalError) and str(error) == "interrupted" and time.monotonic() > until:
                    rule, message = "error", f"{where}qp stopped here: applying migrations took longer than its " \
                                             f"{_D1_RUN_SECONDS:g} seconds for one run{later}"
                elif isinstance(error, sqlite3.OperationalError) and str(error) == "interrupted":
                    rule, message = "error", f"{where}ran longer than D1's {seconds:g} seconds for one query{later}"
                elif isinstance(error, MemoryError):
                    rule, message = "error", f"{where}needed more than the {_D1_HEAP_BYTES >> 20} MiB qp allows SQLite{later}"
                else:
                    caveat = (f" (SQLite {sqlite3.sqlite_version} refused it; D1 runs SQLite {policy['d1_sqlite']}, which "
                              "may accept syntax or a function added since)") if _NEWER_SQLITE.search(str(error)) else ""
                    rule, message = "error", f"{where}SQLite refused this statement: {error}{caveat}{later}"
                return [*out, _finding(rule, path, line(first), line(end - 1), message)]
        state.update(trusted=True, deadline=min(time.monotonic() + seconds, until))
        try:
            db.execute("COMMIT")
        except (sqlite3.Error, MemoryError) as error:
            return [*out, _finding("error", path, line(len(source)), None, f"the migration's transaction cannot commit: "
                                   f"{error} (D1 runs each migration as one transaction){later}")]
        try:
            recorded = db.execute(f"SELECT count(*) FROM {quoted} WHERE name = ?", (name,)).fetchone()[0]
        except sqlite3.Error:
            recorded = 0  # the migration dropped or changed wrangler's table
        if not recorded:
            # Applied, so the migrations after it still are: this finding hides nothing.
            out.append(_finding("d1-unrecorded", path, line(len(source)), None,
                                f"wrangler's record of this migration is not in {table} after it runs (the file ends "
                                "inside a comment, or deletes the record), so wrangler would apply it again"))
    return out


PARSERS = {
    "ruff-json": _ruff_json, "eslint-json": _eslint_json, "shellcheck-json": _shellcheck_json,
    "golangci-json": _golangci_json, "tflint-json": _tflint_json, "squawk-json": _squawk_json,
    "actionlint-json": _actionlint_json, "zizmor-json": _zizmor_json, "regex-lines": _regex_lines,
    "stylelint-json": _stylelint_json, "hadolint-json": _hadolint_json, "go-list": _go_list,
}


def run_profile(name: str, directory: Path, root: Path = ROOT, files: Sequence[str] | None = None,
                target_python: str | object | None = None, build_tags: Iterable[str] | None = None) -> list[dict[str, Any]]:
    profile = load_profile(name, root)
    tag_sets = build_tag_sets(build_tags)
    if tag_sets and not _takes_build_tags(profile):
        raise QualityError(f"{name}: --build-tags is for a profile whose tools build with tags (go); {name} takes none")
    profile["build_tags"] = tag_sets
    if target_python is None or not any("{target_python}" in arg for check in profile["checks"] for arg in check.get("argv", [])):
        # Without an environment, `_expand` refuses any check that needs one, once there are files to check.
        return _run_profile({**profile, "target_python": None}, name, directory, files)
    dirs = [] if target_python is STDLIB_ONLY else target_environment(str(target_python))
    with tempfile.TemporaryDirectory(prefix="qp-python-") as shim_dir:
        return _run_profile({**profile, "target_python": _search_shim(Path(shim_dir), dirs)}, name, directory, files)


def _run_profile(profile: Mapping[str, Any], name: str, directory: Path, files: Sequence[str] | None) -> list[dict[str, Any]]:
    # When this function lists the tree itself, the paths Git lists but that cannot be checked are
    # part of the result: a run that left them out would report a clean tree it never read.
    everything, unchecked = (list(files), []) if files is not None else listing(directory)
    listed = claimed(profile, everything, directory)
    if not listed:
        raise QualityError(f"{name}: no file in {directory} matches the profile; a check over nothing is not a pass")
    # Every tool the profile names, not only the one a check starts: a tool can call another (actionlint
    # runs ShellCheck), and a missing or different helper silently removes its findings.
    for tool in profile["tools"]:
        tool_version(profile, tool)
    findings: list[dict[str, Any]] = list(unchecked)
    env = overlay_env(profile, files if files is not None else listed)
    with contextlib.ExitStack() as stack:
        for check in profile["checks"]:
            rewrite = _reader(check)
            # golangci-lint loads Go files by itself (`./...`), including ones the listing leaves out
            # (`node_modules/` when Git cannot list the tree), so those are rewritten too, listed or not.
            reads = sorted(set(_selected(check, listed)) | set(_tree_files(directory, check.get("loads") or [])))
            where = stack.enter_context(_tool_tree(directory, reads, rewrite)) if rewrite else directory
            found = run_check(profile, check, where, listed, env)
            if where != directory:
                for item in found:
                    item["message"] = item["message"].replace(str(where), str(directory))
            findings.extend(found)
    return sorted(findings, key=lambda f: (f["path"], f["line"], f["rule"]))


def _go_comments(text: str) -> list[tuple[int, int]]:
    """Where Go's scanner finds comments: `//` to the end of the line and `/*` to the first `*/`, never inside a
    string, raw string or rune literal. Only adjacent characters open one: `a /\r*p` is a division."""
    spans: list[tuple[int, int]] = []
    i, n = 0, len(text)
    while i < n:
        c = text[i]
        if c == "/" and text.startswith("//", i):
            end = text.find("\n", i)
            end = n if end < 0 else end
        elif c == "/" and text.startswith("/*", i):
            end = text.find("*/", i + 2)
            end = n if end < 0 else end + 2
        elif c in "\"'":
            j = i + 1
            while j < n and text[j] not in (c, "\n"):
                j += 2 if text[j] == "\\" else 1
            i = min(j + 1, n)
            continue
        elif c == "`":
            end = text.find("`", i + 1)
            i = n if end < 0 else end + 1
            continue
        else:
            i += 1
            continue
        spans.append((i, end))
        i = end
    return spans


def hide_generated_header(text: str, markers: Sequence[str]) -> str | None:
    """The Go source with no generated-code header left for a linter to read, or None when it has none.

    A generated-code header is free text, so anyone can write it on a hand-written file. Some linters skip
    such a file by their own design, with no setting to stop them (revive, ineffassign, unused and some
    staticcheck checks). So no linter is shown one. In a comment that holds a marker as Go reads it (Go drops
    every carriage return inside a comment, so `// Code gen\rerated ...` is a header), exactly one byte per
    marker changes: the last letter of its second word changes case (`// Code generateD `), which every
    reader of the header compares exactly. Nothing else moves or changes: no carriage return, comment boundary
    or directive (`//line\r...` stays an ordinary comment), no code or string, no line or column, and a comment
    still starts with the same word, so a rule that reads a doc comment's form (revive's `exported`) reports
    what it would on the repository itself.

    staticcheck also reads raw lines, strings included. A line still starting with a marker after this can
    only be inside a raw string; qp refuses the file rather than change what the string holds."""
    if not any(marker in text.replace("\r", "") for marker in markers):
        return None
    out = list(text)
    for start, end in _go_comments(text):
        raw = [i for i in range(start, end) if text[i] != "\r"]  # where each character Go reads sits
        view = [text[i] for i in raw]
        for marker in markers:
            first = marker.index(" ", 3)
            flip = marker.index(" ", first + 1) - 1  # the last letter of the marker's second word
            at = "".join(view).find(marker)
            while at >= 0:
                view[at + flip] = view[at + flip].swapcase()
                out[raw[at + flip]] = view[at + flip]
                at = "".join(view).find(marker, at + 1)
    hidden = "".join(out)
    for number, line in enumerate(hidden.split("\n"), start=1):
        if any(line.removesuffix("\r").startswith(marker) for marker in markers):
            raise QualityError(f"line {number} reads as a generated-code header to staticcheck but is not a comment "
                               "(a raw string); qp cannot hide it without changing the string, so the file cannot be checked")
    return hidden if hidden != text else None


# psql runs a script's meta-commands itself and sends the server only SQL, with its variables already
# substituted. The `\g` family ends the statement before it; every other meta-command sends nothing.
_PSQL_ENDS_STATEMENT = {"g", "gx", "gset", "gdesc", "crosstabview", "watch"}
# The meta-commands qp reads; any other stops the run, so nothing psql runs is left unread. They print, set
# display options or variables, branch, send the statement, include SQL, or copy a table from the script.
_PSQL_INCLUDES = {"i", "include", "ir", "include_relative"}
_PSQL_READ = {"echo", "qecho", "warn", "pset", "timing", "t", "x", "a", "q", "quit", "if", "elif", "else", "endif",
              "set", "unset", "gset", "g", "gx", "gdesc"} | _PSQL_INCLUDES
_PSQL_VARIABLE = re.compile(r":(?:'([A-Za-z_]\w*)'|\"([A-Za-z_]\w*)\"|\{\?([A-Za-z_]\w*)\}|([A-Za-z_]\w*))")
# PostgreSQL: a tag, like an identifier, takes ASCII letters, `_` and any non-ASCII character, then digits too.
_DOLLAR_QUOTE = re.compile("\\$(?:[A-Za-z_\u0080-\U0010ffff][A-Za-z0-9_\u0080-\U0010ffff]*)?\\$")
_PSQL_NAME = re.compile(r"[A-Za-z_][^\s\\]*|[^A-Za-z_\s]")  # psql: a name runs to whitespace or a backslash
_COPY_FROM_STDIN = re.compile(r"(?:^|;)\s*copy\b[^;]*\bstdin\b", re.IGNORECASE)
_IDENTIFIER = re.compile(r"[A-Za-z_][A-Za-z0-9_]*\Z")
_ANY_VARIABLE = re.compile(r":(\w+)")  # psql's names also start with a digit or a non-ASCII letter
# A variable inside a value: psql expands it when the value is sent as SQL (`::` is a cast).
_HOLDS_VARIABLE = re.compile(r"(?<!:):(?!:)(?:['\"]?[A-Za-z_]|\{\?)")
_SQL_FILES = (".sql", ".psql", ".pgsql")
# psql reads a variable's value as a buffer of its own: no token crosses its edge, while the server reads the joined
# text. A bare `:v` is read only when its value is one token (a word, a number or a plain string) and the characters
# on each side cannot join it (`:m-` with m `-` is `--` to the server, `E:q` with q `'x'` an escape string).
_ONE_TOKEN = re.compile(r"[A-Za-z0-9_]+|'(?:[^'\\]|'')*'")
_APART = set(" \t\n\r\f,;()[]=<>+-*/%^|~!:")
# The variables psql sets itself while a script runs, so a `\\set` of one says nothing about its later value
# (psql's documentation, "Variables", devel as of 2026-12-18; a later psql may add more).
_PSQL_SETS = {"DBNAME", "ENCODING", "ERROR", "HOST", "LASTOID", "LAST_ERROR_MESSAGE", "LAST_ERROR_SQLSTATE",
              "PIPELINE_COMMAND_COUNT", "PIPELINE_RESULT_COUNT", "PIPELINE_SYNC_COUNT", "PORT", "ROW_COUNT",
              "SERVER_VERSION_NAME", "SERVER_VERSION_NUM", "SERVICE", "SHELL_ERROR", "SHELL_EXIT_CODE", "SQLSTATE",
              "USER", "VERSION", "VERSION_NAME", "VERSION_NUM"}
_PSQL_ESCAPES = {"n": "\n", "t": "\t", "b": "\b", "r": "\r", "f": "\f"}


def _psql_arguments(text: str, start: int, end: int, line: int) -> tuple[list[str], int, bool, bool]:
    """A meta-command's arguments as psql reads them, where they end, and whether they use a variable. They end
    at a backslash outside quotes (the next meta-command, or SQL after `\\`) or at the end of the line. Single
    quotes are removed (`''` is a quote, `\n` and the like are escapes); double quotes are kept, as psql keeps
    them. A backtick runs a shell command: refused. The last value says whether a quoted backslash escape was used."""
    words: list[str] = []
    word, quote, i, variable, escaped = None, "", start, False, False
    while i < end:
        c = text[i]
        if quote == "'":
            if c == "'" and text.startswith("''", i):
                word += "'"
                i += 2
                continue
            if c == "'":
                quote = ""
            elif c == "\\" and i + 1 < end:
                word += _PSQL_ESCAPES.get(text[i + 1], text[i + 1])
                escaped = True
                i += 1
            else:
                word += c
        elif quote == '"':
            word += c
            quote = "" if c == '"' else quote
        elif c == "`":
            raise QualityError(f"line {line}: a backtick runs a shell command from psql, which no profile checks")
        elif c == "\\":
            break
        elif c.isspace():
            if word is not None:
                words.append(word)
            word = None
        else:
            variable = variable or (c == ":" and _PSQL_VARIABLE.match(text, i, end) is not None)
            word = (word or "") + ("" if c == "'" else c)
            quote = c if c in "'\"" else ""
        i += 1
    if word is not None:
        words.append(word)
    return words, i, variable, escaped


def _strings_read_one_way(text: str) -> None:
    """Nothing, or QualityError when a quote in a standard string follows a backslash. That is the one place
    where the server's two ways of reading strings (standard_conforming_strings on or off) disagree on where
    a string ends, and the setting can come from anywhere (a SET in any spelling, a variable, the role or the
    database), so qp refuses the text instead of guessing: SQL the server runs would otherwise read as a string."""
    alone = re.search(r"\r(?!\n)", text)
    if alone:  # psql ends a `--` comment there, squawk does not: what follows could run unread
        raise QualityError(f"line {text.count(chr(10), 0, alone.start()) + 1}: a carriage return not followed by a "
                           "line feed ends a comment for psql but not for squawk")
    i, n, state, depth, dollar = 0, len(text), "", 0, ""
    closed = -1  # where a dollar-quoted string just ended: a `$` there opens the next one
    while i < n:
        c = text[i]
        if state == "":
            if text.startswith("--", i):
                end = text.find("\n", i)
                i = n if end < 0 else end
                continue
            if text.startswith("/*", i):
                state, depth, i = "block", 1, i + 2
                continue
            if c == "'":
                escaped = i > 0 and text[i - 1] in "eE" and not (i > 1 and _in_word(text[i - 2]))
                state = "escape" if escaped else "single"
            elif c == '"':
                state = "double"
            elif c == "$" and not (i > 0 and i != closed and _in_word(text[i - 1])):
                found = _DOLLAR_QUOTE.match(text, i)
                if found:
                    state, dollar, i = "dollar", found.group(0), found.end()
                    continue
        elif state == "block":
            if text.startswith("/*", i):
                depth, i = depth + 1, i + 2
                continue
            if text.startswith("*/", i):
                depth, i = depth - 1, i + 2
                state = "block" if depth else ""
                continue
        elif state == "dollar":
            if text.startswith(dollar, i):
                state, i = "", i + len(dollar)
                closed = i
                continue
        elif state == "escape":
            if c == "\\":
                i += 2
                continue
            if c == "'":
                if text.startswith("''", i):
                    i += 2
                    continue
                state = ""
        elif state == "single":
            if c == "'":
                if text[i - 1] == "\\":
                    line = text.count("\n", 0, i) + 1
                    raise QualityError(f"line {line}: a quote after a backslash in a string ends the string only "
                                       "when standard_conforming_strings is on, which qp cannot know")
                if text.startswith("''", i):
                    i += 2
                    continue
                state = ""
        elif state == "double" and c == '"':
            state = ""
        i += 1


def _gset_names(statement: str) -> set[str] | None:
    """The names a `\\gset` of `statement` (outside quotes, as `psql_as_sql` keeps it) gives variables, when they
    are certain: one SELECT list whose every item ends in an explicit `AS <name>`. Otherwise None: the server
    derives a column's name (`btrim` for TRIM, `int4` for a cast, any column of a `*`), so qp cannot tell it."""
    head = re.match(r"\s*select\s", statement, re.IGNORECASE)
    if not head:
        return None
    items, depth, start, i = [], 0, head.end(), head.end()
    while i < len(statement):
        c = statement[i]
        depth += 1 if c == "(" else -1 if c == ")" else 0
        at_word = depth == 0 and (i == 0 or not (statement[i - 1].isalnum() or statement[i - 1] in "_$"))
        if at_word and re.match(r"(?:union|intersect|except)\b", statement[i:], re.IGNORECASE):
            return None
        if depth == 0 and (c == "," or (at_word and re.match(r"from\b", statement[i:], re.IGNORECASE))):
            items.append(statement[start:i])
            if c != ",":
                break
            start = i + 1
        i += 1
    else:
        items.append(statement[start:])
    names = [re.search(r"\sas\s+([A-Za-z_][A-Za-z0-9_$]*)\s*$", item, re.IGNORECASE) for item in items]
    return None if not all(names) else {name.group(1).lower() for name in names}


def plain_sql(text: str) -> str | None:
    """Migrations are read as they are, once their strings read one way (see `_strings_read_one_way`)."""
    _strings_read_one_way(text)
    return None


def psql_as_sql(text: str) -> str | None:
    """A psql script as the SQL the server receives, or None when it is already plain SQL.

    Outside quotes, comments and dollar-quoted bodies, a backslash starts a meta-command, and qp reads only the
    ones in `_PSQL_READ`. A meta-command's arguments end at any backslash outside quotes, as in psql: the next
    meta-command is read, and after `\\\\` SQL resumes. Meta-commands become spaces; the `\\g` family becomes `;`,
    which ends the statement before it. `\\;` and `\\:` are SQL. A bare `:v` becomes the value a `\\set` in
    the script gave it (psql reads it as SQL); `:'v'`, `:"v"` and `:{?v}` become a string, an identifier and a
    boolean, whatever their value (`::type` is a cast). Every line stays where it was.

    A value stays known only until psql may change it: an included file or a `\\gset` makes qp forget the
    variables it could set (a `\\gset` names them for certain only when every column ends in `AS <name>`), and
    psql sets some variables itself (`_PSQL_SETS`: LAST_ERROR_MESSAGE, ROW_COUNT, ...), so no `\\set` makes
    those known.

    Whatever psql would run that qp cannot read stops the run (QualityError), never a guess: any other
    meta-command (a shell command, `\\gexec`, `\\o`, `\\g` with a target), an included file that is not SQL
    or lies outside the repository (an absolute path or one through `..`), any `\\copy` (psql opens its file from
    its own working directory, or reads its own input),
    COPY data in the script (psql reads it as data only if the server accepts the COPY), a `\\set` value holding
    a variable, a bare `:v` whose value qp does not know (psql -v, a `\\gset`, psql itself, or an `\\if`
    branch), a bare `:v` whose value is more than one token or touches what is next to it (psql reads a value
    apart from its neighbours, the server joined: `:m-` with m `-` is a comment to the server only), a `\\gset`
    after `\\;` (psql keeps the last query's result), and a string whose end depends on
    standard_conforming_strings."""
    _strings_read_one_way(text)
    original, out, branches = text, [], 0
    undecided: set[str] = set()  # variables set inside a `\\if` branch
    queried = False  # a `\\gset` ran: psql may have set a variable of any name, digits first included
    i, n, state, dollar, depth = 0, len(text), "", "", 0
    statement = ""  # the statement so far, outside quotes; NUL marks where a variable was sent
    closed = -1  # where a dollar-quoted string just ended: a `$` there opens the next one
    variables: dict[str, str] = {}
    plain_until = 0  # psql does not expand a variable inside its own value; values holding one are refused
    counted = [0, 1]  # a position and its line: a substituted value holds no line break, so lines never move
    while i < n:
        c = text[i]
        if c in "\\:":
            counted[:] = [i, counted[1] + text.count("\n", counted[0], i)]
        line = counted[1]
        if state == "":
            if text.startswith("--", i):
                end = text.find("\n", i)
                end = n if end < 0 else end
                out.append(text[i:end])
                statement += " "  # a comment separates words, as in SQL
                i = end
                continue
            if text.startswith("/*", i):
                state, depth = "block", 1
                out.append("/*")
                statement += " "
                i += 2
                continue
            if c == ";":
                _no_copy_data(statement, line)
                statement = ""
                out.append(c)
                i += 1
                continue
            if c == "'":
                escaped = i > 0 and text[i - 1] in "eE" and not (i > 1 and _in_word(text[i - 2]))
                state = "escape" if escaped else "single"
                statement += "''"
            elif c == '"':
                state = "double"
                statement += '"q"'
            elif c == "$" and not (i > 0 and i != closed and _in_word(text[i - 1])):
                found = _DOLLAR_QUOTE.match(text, i)
                if found:
                    state, dollar = "dollar", found.group(0)
                    out.append(dollar)
                    statement += "''"
                    i = found.end()
                    continue
            elif c == "\\" and i + 1 < n and text[i + 1] in ";:":  # SQL: psql sends the character itself
                out.append(text[i + 1] + " ")
                statement += text[i + 1]
                i += 2
                continue
            elif c == "\\":
                end = text.find("\n", i)
                end = n if end < 0 else end
                named = _PSQL_NAME.match(text, i + 1, end)
                name = named.group(0) if named else ""
                after = named.end() if named else i + 1
                if name in ("", "\\"):  # no command: only the backslashes go, and what follows is read as SQL
                    out.append(" " * (after - i))
                    i = after
                    continue
                if name == "!":
                    raise QualityError(f"line {line}: psql runs a shell command here, which no profile checks")
                if name == "gexec":
                    raise QualityError(f"line {line}: \\gexec runs each result row as SQL, which no profile can read")
                if name == "copy":  # psql opens its file from its own working directory, or reads its own input
                    raise QualityError(f"line {line}: \\copy reads a file psql opens from its working directory (or "
                                       "the script itself, as /dev/fd/0), which qp cannot tell; load the data another way")
                if name not in _PSQL_READ:
                    raise QualityError(f"line {line}: qp does not read psql's \\{name}, so the script cannot be checked")
                words, stop, variable, escaped = _psql_arguments(text, after, end, line)
                if name in ("set", "unset", "gset") and words and not _IDENTIFIER.match(words[0]):
                    raise QualityError(f"line {line}: qp reads only variable names of ASCII letters, digits and `_` "
                                       "starting with a letter or `_`")
                if name in ("g", "gx") and words:
                    raise QualityError(f"line {line}: \\{name} with arguments sends output elsewhere, which qp does not read")
                if name in _PSQL_INCLUDES and (variable or not (words and words[0].lower().endswith(_SQL_FILES))):
                    raise QualityError(f"line {line}: psql runs an included file that is not SQL, which no profile checks")
                if name in _PSQL_INCLUDES and (words[0].startswith(("/", "~", "\\"))
                                               or re.search(r"(?:^|[/\\])\.\.(?:[/\\]|$)", words[0])):
                    # A file outside the repository is not checked, and the script may have written it (COPY ... TO).
                    raise QualityError(f"line {line}: psql runs a file outside the repository, which no profile checks")
                if name == "set" and words and (variable or escaped or _HOLDS_VARIABLE.search("".join(words[1:]))
                                                or any("\n" in word or "\r" in word for word in words[1:])):
                    raise QualityError(f"line {line}: a \\set value holding a variable, an escape or a line break "
                                       "cannot be read in place")
                if name in _PSQL_INCLUDES:  # the included file may set any variable, so none holds a known value
                    variables.clear()
                    queried = True
                if name in ("set", "unset") and words:
                    variables.pop(words[0], None)
                    if branches:  # set on one branch only: its value is psql's choice (see the variable below)
                        undecided.add(words[0])
                    else:
                        undecided.discard(words[0])
                        if name == "set" and words[0] not in _PSQL_SETS:  # psql changes these itself
                            variables[words[0]] = "".join(words[1:])
                if name == "gset":
                    # The query may set any of these (and sets none when it fails or returns no row), so none of
                    # them holds a value qp knows any more.
                    # `\\;` sends several queries and psql keeps the last result; a variable may build a column's name.
                    names = None if ";" in statement else _gset_names(statement)
                    prefix, queried = (words[0] if words else ""), True
                    for known in [known for known in variables if known.startswith(prefix)
                                  and (names is None or known[len(prefix):].lower() in names)]:
                        del variables[known]
                branches += 1 if name == "if" else -1 if name == "endif" and branches else 0
                # `\\` is part of the meta-command and SQL resumes after it; a single backslash starts the next one.
                stop = stop + 2 if text.startswith("\\\\", stop) else stop
                ends = name in _PSQL_ENDS_STATEMENT
                out.append((";" if ends else " ") + " " * (stop - i - 1))
                if ends:
                    _no_copy_data(statement, line)
                    statement = ""
                i = stop
                continue
            elif c == ":" and text.startswith("::", i):  # a cast, read as psql reads it: `:::a` is `::` then `:a`
                out.append("::")
                statement += "::"
                i += 2
                continue
            elif c == ":" and i >= plain_until:
                other = _ANY_VARIABLE.match(text, i)
                if other and queried and not _PSQL_VARIABLE.match(text, i):
                    raise QualityError(f"line {line}: :{other.group(1)} may be a variable a \\gset query set, sent as SQL")
                found = _PSQL_VARIABLE.match(text, i)
                bare = found.group(4) if found else None
                if bare in undecided:
                    raise QualityError(f"line {line}: :{bare} is sent as SQL, and its value depends on an \\if "
                                       "branch qp cannot tell; the script cannot be checked")
                if found:
                    statement += "\0"  # a variable inside a column name makes the name one qp cannot tell
                if bare in variables:
                    value = variables[bare]
                    before, after = text[i - 1] if i else " ", text[found.end()] if found.end() < n else " "
                    if not (_ONE_TOKEN.fullmatch(value) and before in _APART and after in _APART):
                        raise QualityError(f"line {line}: :{bare} is sent as SQL, and psql reads its value apart from "
                                           "what is next to it while the server reads them joined; send one word, "
                                           "number or plain string, set off by spaces or punctuation")
                    text = text[:i] + value + text[found.end():]  # psql reads the value as SQL
                    n, plain_until = len(text), i + len(value)
                    continue
                if bare:
                    raise QualityError(f"line {line}: :{bare} is sent as SQL, but its value is not one a \\set in this "
                                       "script gives it (it may come from psql -v, a \\gset query or psql itself, such as "
                                       "LAST_ERROR_MESSAGE); send it quoted, :'" + bare + "', or set it with \\set")
                if found:
                    value = "'x'" if found.group(1) else '"x"' if found.group(2) else "true"
                    out.append(value)
                    statement += value
                    i = found.end()
                    continue
            out.append(c)
            statement += c
            i += 1
            continue
        if state == "block":
            if text.startswith("/*", i):
                depth += 1
            elif text.startswith("*/", i):
                depth -= 1
                state = "block" if depth else ""
            else:
                out.append(c)
                i += 1
                continue
            out.append(text[i:i + 2])
            i += 2
            continue
        if state == "dollar":
            if text.startswith(dollar, i):
                out.append(dollar)
                i += len(dollar)
                state, closed = "", i
                continue
        elif state == "escape" and c == "\\" and i + 1 < n:
            out.append(text[i:i + 2])
            i += 2
            continue
        elif state in ("single", "escape", "double"):
            quote = '"' if state == "double" else "'"
            if text.startswith(quote * 2, i):
                out.append(quote * 2)
                i += 2
                continue
            if c == quote:
                state = ""
        out.append(c)
        i += 1
    result = "".join(out)
    if result.count("\n") != original.count("\n"):
        raise QualityError("reading the psql script moved its lines")  # a defect in this reader, never a pass
    return None if result == original else result


def _in_word(c: str) -> bool:
    """Whether `c` continues an identifier for PostgreSQL: letters, digits, `_`, `$` and any non-ASCII character
    (so `x$$$` is one identifier, and `$` after it opens no string)."""
    return c.isalnum() or c in "_$" or ord(c) >= 0x80


def _no_copy_data(statement: str, line: int) -> None:
    """COPY ... FROM STDIN takes the script's next lines as data only when the server accepts it; otherwise psql
    runs them as SQL. qp cannot tell which, so COPY data in a script stops the run."""
    if _COPY_FROM_STDIN.search(statement.replace("\0", " ")):  # NUL marks a variable: it separates words
        raise QualityError(f"line {line}: COPY ... FROM STDIN: its data is SQL if the server refuses the COPY, which "
                           "qp cannot tell; load data from a file")


def _reader(check: Mapping[str, Any]) -> Callable[[str], str | None] | None:
    """How a check's tool must read its files when it cannot read them as they are."""
    markers = check.get("generated_header_markers")
    if markers:
        return lambda text: hide_generated_header(text, markers)
    if check.get("reader") == "psql":
        return psql_as_sql
    if check.get("reader") == "sql":
        return plain_sql
    return None


def _tree_files(directory: Path, patterns: Sequence[str]) -> list[str]:
    """Every file under `directory` matching a name pattern, whatever the listing kept out; `.git` is skipped
    and symbolic links to directories are not followed (Go does not follow them either)."""
    found: list[str] = []
    for top, dirs, names in os.walk(directory) if patterns else []:
        dirs[:] = [name for name in dirs if name != ".git"]
        for name in names:
            if any(fnmatch(name, pattern) for pattern in patterns):
                found.append(Path(os.path.relpath(os.path.join(top, name), directory)).as_posix())
    return found


@contextlib.contextmanager
def _tool_tree(directory: Path, files: Sequence[str], rewrite: Callable[[str], str | None]) -> Iterator[Path]:
    """The tree a check's tool runs in: the repository itself when `rewrite` changes none of the check's files,
    otherwise a copy (without `.git`) holding the rewritten files. A rewrite keeps every line where it was.
    Paths in the copy are the repository's, so findings need no translation; the repository is never written."""
    hidden: dict[str, str] = {}
    for path in files:
        try:
            # Bytes, never `read_text`: its newline translation turns a lone carriage return into a line break,
            # which moves every line after it and breaks a marker Go would still read.
            text = (directory / path).read_bytes().decode("utf-8", errors="surrogateescape")
        except OSError:
            continue  # a file that cannot be read is the tools' own error to report
        try:
            rewritten = rewrite(text)
        except QualityError as error:
            raise QualityError(f"{path}: {error}") from error
        if rewritten is not None:
            hidden[path] = rewritten
    if not hidden:
        yield directory
        return
    with tempfile.TemporaryDirectory(prefix="qp-tree-") as scratch:
        copy = Path(scratch) / "tree"
        shutil.copytree(directory, copy, symlinks=True, ignore=shutil.ignore_patterns(".git"))
        root = copy.resolve()
        for path, text in hidden.items():
            target = copy / path
            if not target.parent.resolve().is_relative_to(root):
                raise QualityError(f"{path}: its directory leads outside the repository; it cannot be checked")
            if target.is_symlink():
                target.unlink()  # write the copy's own file, never the link's target
            target.write_bytes(text.encode("utf-8", errors="surrogateescape"))
        yield copy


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
        done = _run(argv, cwd=base / source.get("cwd", "."), env={**os.environ, **(source.get("env") or {})})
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
        elif kind == "stylelint-print-config":
            config = json.loads(done.stdout)
            label = source["label"]
            for rule, value in (config.get("rules") or {}).items():
                if value is None or value == [None]:
                    continue  # switched off
                rules[f"{tool}:{rule}@{label}"] = {"severity": "error", "options": value if isinstance(value, list) else [value]}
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
        # Only where declared, so a profile that disowns nothing keeps the lock it had.
        **({"disowns": sorted(profile["disowns"])} if profile.get("disowns") else {}),
        **({"claims": sorted(profile["claims"])} if profile.get("claims") else {}),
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
        # The rest of profile.json, so that every field of it is in the lock by value.
        "always_on_tools": sorted(profile.get("always_on_tools", [])),
        "effective_sources": profile["effective"],
        "not_analysed": sorted(profile.get("not_analysed", []), key=_entry_key),
        # Only where declared, so a profile without coverage gaps keeps the lock it had.
        **({"coverage_gaps": sorted(profile["coverage_gaps"], key=_entry_key)} if profile.get("coverage_gaps") else {}),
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
    # A profile whose tools come from the shared Node toolchain depends on what that toolchain pins:
    # a different version of a shared configuration package is a different rule set.
    if "{root}/node_modules" in (base / "profile.json").read_text(encoding="utf-8"):
        for name in NODE_PINS:
            pin = base.parent / name
            if not pin.is_file():
                raise QualityError(f"{base.name}: {name} is missing beside the profiles; the Node toolchain is not pinned")
            out[f"../{name}"] = hashlib.sha256(pin.read_bytes()).hexdigest()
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
        before, after = old.get("settings", {}).get(key, _MISSING), new.get("settings", {}).get(key, _MISSING)
        if before == after:
            continue
        if key.endswith(NODE_PINS):
            add("tool", f"dependency pins changed: {key}")
        else:
            _setting_changes(key, before, after, add)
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
    # A rule meaning "this file was not analysed" can never be carried as debt: declaring one more is a
    # strengthening, dropping one lets that gap into an inventory again.
    before_gaps = {_entry_key(entry) for entry in old.get("not_analysed", [])}
    after_gaps = {_entry_key(entry) for entry in new.get("not_analysed", [])}
    for entry in sorted(after_gaps - before_gaps):
        add("strengthening", f"not-analysed rule added: {entry}")
    for entry in sorted(before_gaps - after_gaps):
        add("weakening", f"not-analysed rule removed: {entry}")
    # A coverage gap can never be inventoried: declaring one is a strengthening, dropping one a weakening.
    before_cover = {_entry_key(entry) for entry in old.get("coverage_gaps", [])}
    after_cover = {_entry_key(entry) for entry in new.get("coverage_gaps", [])}
    for entry in sorted(after_cover - before_cover):
        add("strengthening", f"coverage-gap rule added: {entry}")
    for entry in sorted(before_cover - after_cover):
        add("weakening", f"coverage-gap rule removed: {entry}")
    if old.get("always_on_tools", []) != new.get("always_on_tools", []):
        add("review", "always-on tools changed: which tools need no rule entry")
    if old.get("effective_sources", []) != new.get("effective_sources", []):
        add("review", "effective sources changed: what the lock asks the tools")
    if old.get("applies", []) != new.get("applies", []):
        add("review", "applies changed: which files the profile covers")
    if old.get("disowns", []) != new.get("disowns", []):
        add("review", "disowns changed: which files the profile leaves to no profile")
    if old.get("claims", []) != new.get("claims", []):
        add("review", "claims changed: which of the files it applies to the profile takes")
    if old.get("tool_commands", {}) != new.get("tool_commands", {}):
        add("review", "tool command changed: how a tool is found or started")
    before, after = old.get("configuration", {}), new.get("configuration", {})
    parsed = set(old.get("settings", {})) | set(new.get("settings", {}))
    for path in sorted(set(before) | set(after)):
        if before.get(path) == after.get(path):
            continue
        if path.startswith("../") and path.endswith(NODE_PINS):
            add("tool", f"dependency pins changed: {path}")
        elif path == "profile.json" or path in parsed:
            # Every field of profile.json, and the parsed content of this file, is in the lock by value
            # and is compared above. The hash adds nothing but comments and layout.
            add("note", f"configuration file changed: {path} (its content is compared entry by entry)")
        else:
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


_MISSING = object()


def _setting_changes(key: str, before: Any, after: Any, add: Any) -> None:
    """Compare one parsed configuration entry by entry and say which way each difference points.
    An entry added to a list that switches rules on is a strengthening; an entry added under a key
    that switches checking off (or to an ignore file) is a weakening; the reverse for removals.
    Anything whose direction cannot be told (a changed value, an unknown key) needs review."""
    ignore_file = "ignore" in key.rsplit("/", 1)[-1].lower() and not key.endswith((".toml", ".json", ".ini", ".mjs"))

    def direction(path: Sequence[str], added: bool) -> str:
        if ignore_file or any(name in WEAKENING_KEYS for name in path):
            return "weakening" if added else "strengthening"
        if path and path[-1] in STRENGTHENING_LISTS:
            return "strengthening" if added else "weakening"
        return "review"

    def show(value: Any) -> str:
        return json.dumps(value, sort_keys=True)[:120]

    def walk(path: list[str], old: Any, new: Any) -> None:
        if old == new:
            return
        where = f"{key}: {'.'.join(path)}" if path else key
        if isinstance(old, dict) and isinstance(new, dict):
            for name in sorted(set(old) | set(new)):
                walk([*path, str(name)], old.get(name, _MISSING), new.get(name, _MISSING))
        elif isinstance(old, list) and isinstance(new, list):
            added = [item for item in new if item not in old]
            removed = [item for item in old if item not in new]
            if not added and not removed:
                add("review", f"setting reordered: {where}")
            for item in added:
                add(direction(path, True), f"setting {where}: added {show(item)}")
            for item in removed:
                add(direction(path, False), f"setting {where}: removed {show(item)}")
        elif old is _MISSING:
            add(direction(path, True), f"setting {where}: added {show(new)}")
        elif new is _MISSING:
            add(direction(path, False), f"setting {where}: removed {show(old)}")
        else:
            add("review", f"setting changed: {where} {show(old)} -> {show(new)}")

    walk([], before, after)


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
        found = run_profile(name, fixture, root, target_python=STDLIB_ONLY)
        if found:
            failures.append(f"pass/{fixture.name}: expected no finding, got {sorted({f['rule'] for f in found})}")
    covered: set[str] = set()
    produced: list[dict[str, Any]] = []
    for item in profile.get("material_rules", []):
        fixture = fixtures / "fail" / item["fixture"]
        if not fixture.is_dir():
            failures.append(f"material rule {item['rule']}: fixture fail/{item['fixture']} is missing")
            continue
        found = run_profile(name, fixture, root, target_python=STDLIB_ONLY)
        produced.extend(found)
        rules = {f["rule"] for f in found}
        if item["rule"] not in rules:
            failures.append(f"material rule {item['rule']}: fail/{item['fixture']} did not fail with it (got {sorted(rules) or 'nothing'})")
        covered.add(item["fixture"])
    extra = sorted(p.name for p in (fixtures / "fail").iterdir() if p.is_dir() and p.name not in covered) if (fixtures / "fail").is_dir() else []
    for fixture in extra:
        found = run_profile(name, fixtures / "fail" / fixture, root, target_python=STDLIB_ONLY)
        produced.extend(found)
        if not found:
            failures.append(f"fail/{fixture}: expected a finding, got none")
    for entry in [*profile.get("not_analysed", []), *profile.get("coverage_gaps", [])]:
        matcher = _gap_matchers([entry])
        if matcher[0][0].split(":", 1)[0] not in {*profile["tools"], "gecq"}:
            failures.append(f"not-analysed rule {_entry_key(entry)}: names neither a tool of this profile nor gecq")
        elif not any(is_not_analysed(item, matcher) for item in produced):
            failures.append(f"not-analysed rule {_entry_key(entry)}: no fail fixture produces it, "
                            "so the tool may report the gap another way")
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
    record["qp_sha256"] = hashlib.sha256(Path(__file__).read_bytes()).hexdigest()
    record["tree_sha256"] = tree_digest(root)
    # Set by qualify.sh from outside the container; absent when qualify is run by hand.
    record["commit"] = os.environ.get("QP_COMMIT") or "not recorded"
    record["image"] = os.environ.get("QP_IMAGE_ID") or "not recorded"
    ok = bool(profile_names(root))  # qualifying nothing is not a qualification
    record["node_toolchain"] = node_toolchain(root)
    if record["node_toolchain"]["mismatches"]:
        ok = False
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
    done = _run([sys.executable, "-I", "-m", "unittest", "discover", "-s", str(root / "tests")],
                env={**os.environ, "QP_LIVE": "1", "QP_REQUIRE_LIVE": "1"})
    tail = done.stderr.strip().splitlines()[-4:]
    ran = re.search(r"Ran (\d+) tests?", done.stderr)
    count = lambda label: int(found.group(1)) if (found := re.search(rf"{label}=(\d+)", done.stderr)) else 0  # noqa: E731
    record["tests"] = {"ran": int(ran.group(1)) if ran else 0, "skipped": count("skipped"),
                       "expected_failures": count("expected failures"), "unexpected_successes": count("unexpected successes"),
                       "exit": done.returncode, "summary": tail[-1] if tail else ""}
    tests = record["tests"]
    # A test that is skipped, or marked as expected to fail, did not show what it claims to show.
    if done.returncode != 0 or tests["skipped"] or tests["expected_failures"] or tests["unexpected_successes"] or not tests["ran"]:
        ok = False
    record["result"] = "QUALIFIED" if ok else "NOT QUALIFIED"
    return record


def tree_digest(root: Path) -> str:
    """One hash over every file of the profiles (not installed packages or bytecode): what was qualified."""
    body = hashlib.sha256()
    for path in sorted(root.rglob("*")):
        relative = path.relative_to(root).as_posix()
        if not path.is_file() or path.is_symlink() or {"node_modules", "__pycache__"} & set(relative.split("/")):
            continue
        body.update(relative.encode() + b"\0" + hashlib.sha256(path.read_bytes()).hexdigest().encode() + b"\n")
    return body.hexdigest()


def node_toolchain(root: Path) -> dict[str, Any]:
    """Compare every installed Node package with package-lock.json. A package at another version, or
    missing, means the tools that ran are not the tools that are pinned."""
    lock_file = root / "package-lock.json"
    if not lock_file.is_file():
        return {"packages": 0, "mismatches": []}
    packages = json.loads(lock_file.read_text(encoding="utf-8")).get("packages") or {}
    mismatches: list[str] = []
    checked = 0
    for key, entry in sorted(packages.items()):
        if not key.startswith("node_modules/"):
            continue
        manifest = root / key / "package.json"
        if not manifest.is_file():
            if not entry.get("optional"):  # an optional package for another platform is legitimately absent
                mismatches.append(f"{key}: not installed")
            continue
        checked += 1
        installed = json.loads(manifest.read_text(encoding="utf-8")).get("version")
        if installed != entry.get("version"):
            mismatches.append(f"{key}: installed {installed}, locked {entry.get('version')}")
    if not checked:
        mismatches.append("node_modules: nothing installed")
    return {"packages": checked, "mismatches": mismatches}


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
        if finding["path"] not in cache and finding.get("check") == "tree":
            cache[finding["path"]] = []  # the path itself is the finding: there is no text to read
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


def _entry_key(entry: str | Mapping[str, str]) -> str:
    """One `not_analysed` entry as text: the rule pattern, and ` ~ message pattern` when it has one."""
    if isinstance(entry, str):
        return entry
    return f"{entry['rule']} ~ {entry['message']}" if entry.get("message") else entry["rule"]


def _gap_matchers(entries: Iterable[str | Mapping[str, str]]) -> list[tuple[str, re.Pattern[str] | None]]:
    """Each entry is a rule (`eslint:fatal`), or `{"rule": <pattern>, "message": <regex>}` for a tool that says
    it stopped only in its message (ShellCheck's parse errors share codes with ordinary findings, and reach
    the profiles under several rules)."""
    out = []
    for entry in entries:
        rule, message = (entry, None) if isinstance(entry, str) else (entry["rule"], entry.get("message"))
        out.append((rule, re.compile(message) if message else None))
    return out


def is_not_analysed(finding: Mapping[str, Any], matchers: Sequence[tuple[str, re.Pattern[str] | None]]) -> bool:
    """True if the finding says its tool did not analyse the file, or stopped part way through it. A finding
    without a message (an inventory entry) can only match an entry that names no message."""
    rule, message = str(finding.get("rule", "")), finding.get("message")
    return any(fnmatchcase(rule, pattern) and (check is None or (isinstance(message, str) and bool(check.search(message))))
               for pattern, check in matchers)


# A coverage gap qp reports for every profile: a path Git lists that no check can read (`listing`).
TREE_GAPS = ("gecq:path-not-checked",)


def not_analysed_entries(root: Path = ROOT) -> list[tuple[str, re.Pattern[str] | None]]:
    """What, across every profile, says a tool did not analyse a file (a parse error, a package that does not
    type-check, a shell the linter refuses). Each profile declares its own in `not_analysed`."""
    return _gap_matchers(entry for name in profile_names(root) for entry in load_profile(name, root).get("not_analysed", []))


def coverage_gap_entries(root: Path = ROOT) -> list[tuple[str, re.Pattern[str] | None]]:
    """What says a file was checked by nothing because the repository's configuration or a tool's limit leaves
    it out (outside every tsconfig, a build tag, a `.tofu` file, a submodule). Each profile declares its own
    in `coverage_gaps`; `TREE_GAPS` hold for every profile."""
    return _gap_matchers([*TREE_GAPS, *(entry for name in profile_names(root)
                                       for entry in load_profile(name, root).get("coverage_gaps", []))])


def refuse_not_analysed(findings: Iterable[Mapping[str, Any]], where: str, root: Path = ROOT) -> None:
    """A file a tool could not analyse, or that nothing checked, is a gap, never debt to carry: no inventory
    may hold one."""
    analysed, covered = not_analysed_entries(root), coverage_gap_entries(root)
    refused = [item for item in findings if is_not_analysed(item, analysed) or is_not_analysed(item, covered)]
    gaps = sorted({f"{item.get('rule', '?')} {item.get('path', '?')}" for item in refused})
    route = (" (a coverage gap a tool's limit causes may instead be named by a dated, approved exception, given with "
             "--exceptions)" if any(not is_not_analysed(item, analysed) for item in refused) else "")
    if gaps:
        shown = "; ".join(gaps[:10]) + (f"; and {len(gaps) - 10} more" if len(gaps) > 10 else "")
        raise QualityError(f"{where}: {len(gaps)} file(s) were not analysed or not checked and cannot be inventoried as debt; "
                           f"fix them first{route}: {shown}")


def ratchet(current: Sequence[Mapping[str, Any]], inventory: Mapping[str, Any], exceptions: Mapping[str, Any] | None = None,
            today: dt.date | None = None, not_analysed: Iterable[str | Mapping[str, str]] | None = None,
            coverage_gaps: Iterable[str | Mapping[str, str]] | None = None) -> dict[str, Any]:
    """Compare findings with the remediation inventory by fingerprint, never by count.

    new: in neither the inventory nor a live exception; a finding that says the file was not analysed
    (`not_analysed_entries`), which neither the inventory nor an exception can cover; or a coverage gap
    (`coverage_gap_entries`) that no live exception names. These fail. An inventory entry never covers a
    gap of either kind: a gap is never historical debt. A coverage gap can come from a tool's limit the
    repository cannot change (a build tag, a `.tofu` file, a submodule), so a dated, approved exception
    may name one, and the run then reports PASS WITH EXCEPTIONS, never PASS.
    resolved: inventory entries no longer found. These fail too (`stale` names each one): an entry
    left in the inventory after its finding is fixed would let the same finding come back unnoticed, so
    the change that fixes a finding removes its entry (`shrink`, the CLI's `ratchet --write`), and the
    inventory can only shrink.
    """
    today = today or dt.date.today()
    matchers = not_analysed_entries() if not_analysed is None else _gap_matchers(not_analysed)
    uncovered = coverage_gap_entries() if coverage_gaps is None else _gap_matchers([*TREE_GAPS, *coverage_gaps])
    known = {entry["fingerprint"] for entry in inventory.get("findings", [])}
    entries = exception_entries(exceptions, today)
    live = {entry["fingerprint"] for entry in entries if entry["_expires"] >= today}
    gaps: list[Mapping[str, Any]] = []
    unchecked: list[Mapping[str, Any]] = []
    counted: list[Mapping[str, Any]] = []
    for finding in current:
        (gaps if is_not_analysed(finding, matchers) else unchecked if is_not_analysed(finding, uncovered) else counted).append(finding)
    # Still found, whatever it says: an inventory entry naming a gap is not resolved.
    found = {finding["fingerprint"] for finding in current}
    present = {finding["fingerprint"] for finding in counted}
    excepted_gaps = {finding["fingerprint"] for finding in unchecked}
    new = (gaps + [finding for finding in unchecked if finding["fingerprint"] not in live]
           + [finding for finding in counted if finding["fingerprint"] not in known and finding["fingerprint"] not in live])
    used = [entry for entry in entries
            if entry["fingerprint"] in excepted_gaps or (entry["fingerprint"] in present and entry["fingerprint"] not in known)]
    used_live = [entry for entry in used if entry["_expires"] >= today]
    # A finding let through by an exception is an override, attributable to whoever approved it. It
    # is reported as such and never as a clean pass.
    resolved = sorted(known - found)
    result = "FAIL" if new or resolved else "PASS WITH EXCEPTIONS" if used_live else "PASS"
    return {
        "result": result,
        "new": new,
        "resolved": resolved,
        "stale": [{"fingerprint": entry["fingerprint"], "rule": entry.get("rule"), "path": entry.get("path")}
                  for entry in sorted(inventory.get("findings", []), key=lambda entry: entry["fingerprint"])
                  if entry["fingerprint"] in set(resolved)],
        "remaining": len(known & found),
        "excepted": len(live & (present | excepted_gaps)),
        "exceptions_used": [{key: entry[key] for key in EXCEPTION_FIELDS} for entry in used_live],
        "expired_exceptions_in_use": [entry["id"] for entry in used if entry["_expires"] < today],
    }


EXCEPTION_FIELDS = ("id", "fingerprint", "reason", "owner", "approved_by", "expires")


def exception_entries(exceptions: Mapping[str, Any] | None, today: dt.date) -> list[dict[str, Any]]:
    """Each exception names one finding, why, who owns it, who approved it and when it ends. An entry
    without those, with a date that is not a date, or running more than a year ahead, is an error."""
    out: list[dict[str, Any]] = []
    listed = (exceptions or {}).get("exceptions", [])
    if not isinstance(listed, list):
        raise QualityError("exceptions: `exceptions` must be a list")
    for entry in listed:
        label = entry.get("id", "?") if isinstance(entry, dict) else "?"
        missing = [key for key in EXCEPTION_FIELDS if not (isinstance(entry, dict) and isinstance(entry.get(key), str) and entry[key].strip())]
        if missing:
            raise QualityError(f"exception {label}: {', '.join(missing)} must be given")
        try:
            expires = dt.date.fromisoformat(entry["expires"])
        except ValueError as error:
            raise QualityError(f"exception {label}: expires must be a date (YYYY-MM-DD)") from error
        if (expires - today).days > MAX_EXCEPTION_DAYS:
            raise QualityError(f"exception {label}: expires more than {MAX_EXCEPTION_DAYS} days ahead; an exception is dated, not permanent")
        out.append({**entry, "_expires": expires})
    return out


def shrink(inventory: Mapping[str, Any], current: Sequence[Mapping[str, Any]]) -> dict[str, Any]:
    """The inventory after this run. It only loses entries: a finding not in it is never added."""
    present = {finding["fingerprint"] for finding in current}
    return {**inventory, "findings": [entry for entry in inventory.get("findings", []) if entry["fingerprint"] in present]}


def collect(directory: Path, root: Path = ROOT, target_python: str | None = None,
            build_tags: Iterable[str] | None = None) -> list[dict[str, Any]]:
    files, findings = listing(directory)
    names = census(files, root, directory)
    if not names:
        raise QualityError(f"{directory}: no profile applies; nothing was checked")
    tag_sets = build_tag_sets(build_tags)
    taking = [name for name in names if _takes_build_tags(load_profile(name, root))]
    if tag_sets and not taking:
        # The tags were meant for code this tree does not have: a configuration that checks nothing it names.
        raise QualityError(f"{directory}: --build-tags given, but no profile the tree needs builds with tags")
    for name in names:
        # Each finding names its profile, so a gate can tell a mandatory profile's from an advisory one's
        # (the fingerprint does not include it: inventories are unchanged).
        findings.extend({**finding, "profile": name} for finding in
                        run_profile(name, directory, root, files, target_python, tag_sets if name in taking else None))
    return fingerprints(findings, directory)


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("command", choices=("census", "run", "lock", "selftest", "classify", "inventory", "ratchet", "qualify"))
    parser.add_argument("args", nargs="*")
    parser.add_argument("--check", action="store_true")
    parser.add_argument("--write", action="store_true")
    # census: list the code no profile checks instead of the profiles the tree needs.
    parser.add_argument("--unchecked", action="store_true")
    parser.add_argument("-o", "--output", type=Path)
    parser.add_argument("--inventory", type=Path)
    parser.add_argument("--exceptions", type=Path)
    # The repository's own Python environment (outside the checkout), for the python profile's mypy.
    parser.add_argument("--target-python")
    # A build-tag set (tags joined by commas) to lint Go code under as well as the default build; repeatable.
    parser.add_argument("--build-tags", action="append", default=[])
    options = parser.parse_intermixed_args(argv)  # an option may come before the command's arguments
    try:
        return _dispatch(options)
    except QualityError as error:
        print(f"quality-profiles: ERROR: {error}", file=sys.stderr)
        return 2


def _dispatch(options: argparse.Namespace) -> int:
    args = options.args
    if options.target_python:
        target_environment(options.target_python)  # refused before anything runs, whatever the tree holds
    build_tag_sets(options.build_tags)  # likewise
    if options.command == "qualify":
        record = qualify()
        text = json.dumps(record, indent=2)
        if options.output:
            options.output.write_text(text + "\n", encoding="utf-8")
        print(text)
        return int(record["result"] != "QUALIFIED")
    if options.command == "census":
        if len(args) != 1:
            raise QualityError("census takes one directory")
        directory = Path(args[0])
        if options.unchecked:
            # Code no profile checks: listed, and a failure, so it is never shown as passing.
            found = unchecked_code(directory)
            print(json.dumps(found, indent=2))
            return int(bool(found))
        needed = census(tree(directory), directory=directory)
        print(json.dumps(needed))
        if not needed:
            # A census over nothing is not a pass: the caller would run no profile and report success.
            raise QualityError(f"{directory}: no profile applies; nothing would be checked")
        return 0
    if options.command == "run":
        found = run_profile(args[0], Path(args[1]).resolve(), target_python=options.target_python,
                            build_tags=options.build_tags)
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
    current = collect(directory, target_python=options.target_python, build_tags=options.build_tags)
    if options.command == "inventory":
        # A coverage gap a live, approved exception names stays out of the inventory (the exception, not the
        # inventory, lets it through). Every other gap is refused: it is never historical debt.
        today = dt.date.today()
        exceptions = json.loads(options.exceptions.read_text()) if options.exceptions else None
        live = {entry["fingerprint"] for entry in exception_entries(exceptions, today) if entry["_expires"] >= today}
        uncovered = coverage_gap_entries()
        current = [f for f in current if not (f["fingerprint"] in live and is_not_analysed(f, uncovered))]
        refuse_not_analysed(current, "inventory")
        inventory = {"kind": "gecq-remediation-inventory", "created": today.isoformat(),
                     "findings": [{"fingerprint": f["fingerprint"], "rule": f["rule"], "path": f["path"]} for f in current]}
        (options.output or Path("inventory.json")).write_text(json.dumps(inventory, indent=2) + "\n", encoding="utf-8")
        print(f"inventory: {len(current)} findings")
        return 0
    inventory = json.loads(options.inventory.read_text()) if options.inventory else {"findings": []}
    refuse_not_analysed(inventory.get("findings", []), f"inventory {options.inventory}")
    exceptions = json.loads(options.exceptions.read_text()) if options.exceptions else None
    if options.write:
        # The inventory after this run: it only loses entries. Committing it with the fix is what stops a
        # resolved finding from returning; the verdict is then the shrunk inventory's.
        if not options.inventory:
            raise QualityError("ratchet --write needs --inventory")
        inventory = shrink(inventory, current)
        options.inventory.write_text(json.dumps(inventory, indent=2) + "\n", encoding="utf-8")
    verdict = ratchet(current, inventory, exceptions)
    if options.write:
        verdict["inventory_written"] = str(options.inventory)
    if verdict["stale"]:
        sys.stderr.write(f"ratchet: remove {len(verdict['stale'])} resolved inventory entries (their findings are fixed): "
                         + ", ".join(entry["fingerprint"] for entry in verdict["stale"]) + "\n")
    print(json.dumps(verdict, indent=2))
    return int(verdict["result"] == "FAIL")


if __name__ == "__main__":
    raise SystemExit(main())
