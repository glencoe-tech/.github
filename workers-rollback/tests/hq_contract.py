"""glencoe-hq-bot's deploy.rollback contract, as its validator enforces it (src/events/rollback.ts, glencoe-hq-bot#112).
A fact this refuses, HQ answers 400. hq-facts.json holds a fact from every producer path of rollback.py. The test suite
regenerates it, and glencoe-hq-bot's tests run the same file through the real validator."""
from __future__ import annotations

import datetime
import re

STAGES = ("revert_opened", "recovered", "escalated", "recovery_failed", "transient")
TIMELINE = ("failed_deploy_at", "detected_at", "revert_opened_at", "merged_at", "deployed_at", "recovered_at")
KEYS = ("event", "repository", "stage", "reason", "run_url", "commit", "restored_commit", "failed_version",
        "previous_version", "revert_pr", "revert_merge_commit", "auto_merge", "timeline", "recovery_seconds",
        "dependency_changes", "quarantine", "restored_vulnerabilities")
QUARANTINE_KEYS = ("datasource", "packageName", "versions", "reason", "evidence", "addedBy", "added", "expires")
SHA = re.compile(r"[0-9a-f]{40}")
UUID = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}")
PULL = re.compile(r"https://github\.com/([A-Za-z0-9_.-]{1,100}/[A-Za-z0-9_.-]{1,100})/pull/([1-9]\d{0,9})")
RUN = re.compile(r"https://github\.com/[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+/actions/runs/\d+(/attempts/\d+)?")
ADVISORY = re.compile(r"[A-Za-z0-9._-]{1,64}")
DATASOURCE = re.compile(r"[a-z][a-z0-9-]{0,39}")
DAY = re.compile(r"\d{4}-\d{2}-\d{2}")


def text(v, limit):
    return isinstance(v, str) and bool(v.strip()) and len(v) <= limit


def iso(v):
    try:
        datetime.datetime.fromisoformat(str(v).replace("Z", "+00:00"))
        return isinstance(v, str)
    except ValueError:
        return False


def problems(f: dict, repository: str) -> list[str]:
    """Every reason HQ would refuse `f`; empty when it accepts it."""
    out = []
    if not isinstance(f, dict) or set(f) != set(KEYS):
        return [f"keys must be exactly {KEYS}"]
    if f["event"] != "deploy.rollback" or f["repository"] != repository:
        out.append("event or repository")
    if f["stage"] not in STAGES:
        out.append(f"stage {f['stage']!r}")
    if not text(f["reason"], 1000):
        out.append("reason: 1-1000 characters")
    if not isinstance(f["run_url"], str) or not RUN.fullmatch(f["run_url"]):
        out.append("run_url")
    if not isinstance(f["commit"], str) or not SHA.fullmatch(f["commit"]):
        out.append("commit: a SHA")
    for k, pattern in (("restored_commit", SHA), ("failed_version", UUID), ("previous_version", UUID),
                       ("revert_merge_commit", SHA)):
        if f[k] is not None and not (isinstance(f[k], str) and pattern.fullmatch(f[k])):
            out.append(f"{k}: null or well-formed")
    pull = PULL.fullmatch(f["revert_pr"]) if isinstance(f["revert_pr"], str) else None
    if f["revert_pr"] is not None and (not pull or pull.group(1) != repository):
        out.append("revert_pr: null or a pull request URL of the repository")
    if f["auto_merge"] not in (None, "armed", "not_armed"):
        out.append("auto_merge")
    if (f["revert_pr"] is None) != (f["auto_merge"] is None):
        out.append("revert_pr and auto_merge come together, or neither")
    t = f["timeline"]
    if not isinstance(t, dict) or set(t) != set(TIMELINE) or any(t[k] is not None and not iso(t[k]) for k in t):
        out.append("timeline")
        t = {}
    seconds = f["recovery_seconds"]
    if seconds is not None and not (isinstance(seconds, int) and not isinstance(seconds, bool) and seconds >= 0):
        out.append("recovery_seconds")
    recovered = f["stage"] == "recovered"
    if recovered != (seconds is not None) or (recovered and (f["revert_pr"] is None or not t.get("recovered_at"))):
        out.append("a recovery time exactly at recovery, with its revert and recovered_at")
    if f["stage"] == "revert_opened" and f["revert_pr"] is None:
        out.append("revert_opened needs its revert PR")
    out += list_problems(f)
    return out


def list_problems(f: dict) -> list[str]:
    out = []
    changes, held, vulns = f["dependency_changes"], f["quarantine"], f["restored_vulnerabilities"]
    if not isinstance(changes, list) or len(changes) > 1000 or not all(
            isinstance(c, dict) and set(c) == {"path", "name", "from", "to", "direct"} and text(c["path"], 500)
            and text(c["name"], 214) and all(c[k] is None or text(c[k], 200) for k in ("from", "to"))
            and isinstance(c["direct"], bool) for c in changes):
        out.append("dependency_changes")
    if not isinstance(held, list) or len(held) > 100 or not all(
            isinstance(q, dict) and set(q) == set(QUARANTINE_KEYS) and isinstance(q["datasource"], str)
            and DATASOURCE.fullmatch(q["datasource"]) and text(q["packageName"], 214)
            and isinstance(q["versions"], list) and 1 <= len(q["versions"]) <= 20
            and all(text(v, 100) for v in q["versions"]) and text(q["reason"], 300)
            and str(q["evidence"]).startswith("https://") and text(q["addedBy"], 100)
            and all(isinstance(q[k], str) and DAY.fullmatch(q[k]) for k in ("added", "expires"))
            and q["expires"] >= q["added"] for q in held):
        out.append("quarantine")
    if not isinstance(vulns, list) or len(vulns) > 500 or not all(
            isinstance(x, dict) and set(x) == {"name", "version", "ids"} and text(x["name"], 214)
            and text(x["version"], 100) and isinstance(x["ids"], list) and 1 <= len(x["ids"]) <= 50
            and all(isinstance(i, str) and ADVISORY.fullmatch(i) for i in x["ids"]) for x in vulns):
        out.append("restored_vulnerabilities")
    return out
