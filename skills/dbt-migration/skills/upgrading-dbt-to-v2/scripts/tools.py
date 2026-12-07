#!/usr/bin/env python3
"""Deterministic helpers for the upgrading-dbt-to-v2 skill.

The agent does the migration work. This script does the bookkeeping, so that the
files the VS Code extension reads have the same shape on every run. The agent
never writes these files directly.

Files (all relative to the project):
  target/dbt_migration_v2_status.json   Phases, run state and outcome. The VS Code
                                        extension renders the phases and ends the
                                        run when `state` is `finished`.
  target/dbt_migration_v2_results.json  One record for each dbt v2 finding.
  migration_report_v2.md                The report for the user.

The legacy part of a run (1.3-1.7 -> 1.12) is done by the upgrading-dbt skill,
which keeps its own files (target/dbt_migration_status.json,
target/dbt_migration_results.json, migration_report.md). This script only reads
them, for the report and the outcome.

Commands:
  status-init   Write the status file with every phase pending.
  status-set    Set one phase's status and note.
  preflight     Git safety check: not on main/master, no foreign uncommitted changes.
  record        Record or update one dbt v2 finding.
  report        Write the report, the outcome, and state=finished.

Run with: uv run --no-project python tools.py <command> --project-dir <dir> ...
Only the Python standard library is used.
"""
from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import sys
from datetime import datetime, timezone
from pathlib import Path

STATUS_REL = Path("target") / "dbt_migration_v2_status.json"
RESULTS_REL = Path("target") / "dbt_migration_v2_results.json"
REPORT_REL = Path("migration_report_v2.md")
STATUS_VERSION = 1

# Files the upgrading-dbt skill writes during the legacy part. Read only.
V1_STATUS_REL = Path("target") / "dbt_migration_status.json"
V1_RESULTS_REL = Path("target") / "dbt_migration_results.json"
V1_REPORT_REL = Path("migration_report.md")

# Starting versions that take the legacy part first: upgrading-dbt to 1.12.
LEGACY_MINORS = {"1.3", "1.4", "1.5", "1.6", "1.7"}

LEGACY_STEP = ("upgrade-1-12", "Upgrade to dbt 1.12")
STEPS: list[tuple[str, str]] = [
    ("preflight", "Check git"),
    LEGACY_STEP,
    ("v2-autofix", "Run dbt-autofix for dbt v2"),
    ("v2-classify", "Classify dbt v2 errors"),
    ("v2-fixes", "Fix dbt v2 errors"),
    ("v2-verify", "Validate with a strict dbt v2 compile"),
    ("report", "Write the report"),
]
ALL_STEP_IDS = [sid for sid, _ in STEPS]

STEP_STATUSES = ("pending", "in_progress", "waiting_input", "complete", "failed")

# `autofix` is a change dbt-autofix made; A-D are the categories of the
# migrating-dbt-core-to-v2 skill.
CATEGORIES = ("autofix", "A", "B", "C", "D")
FINDING_STATUSES = (
    "detected", "handled-by-autofix", "fixed", "applied", "manual-required", "blocked",
)
# A finding in one of these states still needs a person.
_V2_OPEN = {"detected", "manual-required", "blocked"}
# The same, for the issue records of upgrading-dbt. `advisory` is listed in its
# report but does not stop a run from counting as completed.
_V1_OPEN = {"manual-required", "failed", "detected"}
_V1_REVIEW = _V1_OPEN | {"advisory"}
_V1_CHANGED = {"fixed", "applied", "handled-by-autofix"}

# Files and folders that preflight does not count as the user's work: this
# migration's own artifacts, and output dbt regenerates.
OWN_ARTIFACTS = {
    "migration_jobs.json", "migration_report.md", "migration_report_v2.md",
}
GENERATED_DIRS = ("logs", "target", "dbt_packages", "dbt_internal_packages", "dbt_modules")


def is_legacy(starting_version: str | None) -> bool:
    match = re.match(r"^\s*(\d+)\.(\d+)", starting_version or "")
    return bool(match) and f"{match.group(1)}.{match.group(2)}" in LEGACY_MINORS


def steps_for(legacy: bool) -> list[tuple[str, str]]:
    return [s for s in STEPS if legacy or s != LEGACY_STEP]


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _read_json(path: Path) -> dict:
    if not path.exists():
        return {}
    try:
        data = json.loads(path.read_text())
    except (json.JSONDecodeError, OSError):
        return {}
    return data if isinstance(data, dict) else {}


def _write_json_atomic(path: Path, data: dict) -> None:
    """The extension watches these files, so it must never read a partial one."""
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(data, indent=2) + "\n")
    os.replace(tmp, path)


def _project(args) -> Path:
    return Path(args.project_dir).resolve()


# ---------------------------------------------------------------------------
# Status file
# ---------------------------------------------------------------------------

def cmd_status_init(args) -> int:
    project = _project(args)
    legacy = is_legacy(args.starting_version)
    prior = {s.get("id"): s for s in _read_json(project / STATUS_REL).get("steps", [])}
    steps = []
    for sid, label in steps_for(legacy):
        # Keep what a resumed run already reported, so the display does not go back
        # to all pending.
        old = prior.get(sid, {})
        steps.append({
            "id": sid,
            "label": label,
            "status": old.get("status", "pending"),
            "note": old.get("note", ""),
        })
    _write_json_atomic(project / STATUS_REL, {
        "version": STATUS_VERSION,
        "updated_at": _now(),
        "state": "running",
        "starting_version": args.starting_version,
        "legacy": legacy,
        "steps": steps,
        "outcome": None,
    })
    print(f"initialized {len(steps)} steps (legacy={legacy}) -> {project / STATUS_REL}")
    return 0


def cmd_status_set(args) -> int:
    project = _project(args)
    if args.status not in STEP_STATUSES:
        print(f"invalid status {args.status!r}; valid: {list(STEP_STATUSES)}", file=sys.stderr)
        return 2
    data = _read_json(project / STATUS_REL)
    if not data.get("steps"):
        print("no status file yet; run `status-init` first", file=sys.stderr)
        return 2
    for step in data["steps"]:
        if step.get("id") == args.step:
            step["status"] = args.status
            if args.note is not None:
                step["note"] = args.note
            data["updated_at"] = _now()
            _write_json_atomic(project / STATUS_REL, data)
            print(f"{args.step} -> {args.status}")
            return 0
    valid = [s.get("id") for s in data["steps"]]
    print(f"unknown step {args.step!r}; valid for this run: {valid}", file=sys.stderr)
    return 2


# ---------------------------------------------------------------------------
# Preflight
# ---------------------------------------------------------------------------

def _porcelain_paths(porcelain: str) -> list[str]:
    paths = []
    for line in porcelain.splitlines():
        if not line.strip():
            continue
        rest = line[3:].strip()
        if " -> " in rest:
            rest = rest.rsplit(" -> ", 1)[1]
        paths.append(rest.strip('"'))
    return paths


def foreign_dirty_paths(porcelain: str, prefix: str) -> list[str]:
    """Uncommitted paths that are the user's own work. `prefix` is the project's
    path inside the repository (`""` at the root), because git reports paths from
    the repository root."""
    own = {prefix + name for name in OWN_ARTIFACTS}
    dirs = tuple(f"{prefix}{d}/" for d in GENERATED_DIRS)
    return [
        p for p in _porcelain_paths(porcelain)
        if p not in own and not p.startswith(dirs) and p.rstrip("/") + "/" not in dirs
    ]


def cmd_preflight(args) -> int:
    project = _project(args)

    def git(*a: str) -> subprocess.CompletedProcess:
        return subprocess.run(["git", "-C", str(project), *a], capture_output=True, text=True)

    head = git("rev-parse", "--abbrev-ref", "HEAD")
    if head.returncode != 0:
        print(json.dumps({"ok": False, "reason": "not a git repository"}))
        return 2
    branch = head.stdout.strip()
    top = git("rev-parse", "--show-toplevel").stdout.strip()
    rel = os.path.relpath(project, top) if top else "."
    prefix = "" if rel == "." else rel.replace(os.sep, "/") + "/"
    dirty = foreign_dirty_paths(git("status", "--porcelain").stdout, prefix)
    is_main = branch in ("main", "master")
    reason = ""
    if is_main:
        reason = f"on protected branch {branch!r}; create or check out a migration branch first"
    elif dirty:
        reason = "the working tree has uncommitted changes; commit or stash them first"
    ok = not reason
    print(json.dumps({"ok": ok, "branch": branch, "is_main": is_main,
                      "dirty": dirty[:20], "reason": reason}))
    return 0 if ok else 1


# ---------------------------------------------------------------------------
# Findings
# ---------------------------------------------------------------------------

def cmd_record(args) -> int:
    """Record or update one dbt v2 finding. `--id` is a key the agent chooses,
    `<error code>:<file>`, so classifying a finding and fixing it later update the
    same record."""
    project = _project(args)
    if not _read_json(project / STATUS_REL).get("steps"):
        print("no status file yet; run `status-init` first", file=sys.stderr)
        return 2
    if args.category not in CATEGORIES:
        print(f"invalid category {args.category!r}; valid: {list(CATEGORIES)}", file=sys.stderr)
        return 2
    if args.status not in FINDING_STATUSES:
        print(f"invalid status {args.status!r}; valid: {list(FINDING_STATUSES)}", file=sys.stderr)
        return 2
    if (args.category == "autofix") != (args.status == "handled-by-autofix"):
        print(
            "category `autofix` and status `handled-by-autofix` go together: use both for a "
            "change dbt-autofix made, and neither for anything else",
            file=sys.stderr,
        )
        return 2
    data = _read_json(project / RESULTS_REL)
    rec = data.get(args.id, {})
    rec.update({"category": args.category, "status": args.status})
    if args.code is not None:
        rec["code"] = args.code
    if args.files:
        rec["files_changed"] = [f for f in args.files.split(",") if f]
    if args.note is not None:
        rec["notes"] = args.note
    if args.link is not None:
        rec["link"] = args.link
    for spec in args.flag or []:
        name, sep, value = spec.partition("=")
        if not sep or not name.strip() or value.strip().lower() not in ("true", "false"):
            print(f"invalid --flag {spec!r}; use <name>=true or <name>=false", file=sys.stderr)
            return 2
        rec.setdefault("flags", {})[name.strip()] = value.strip().lower() == "true"
    if args.closes:
        # Checked against the legacy part's records, so a typo or a closed item cannot
        # silently drop an open item from the report.
        v1_results = _read_json(project / V1_RESULTS_REL)
        for issue_id in args.closes:
            status = (v1_results.get(issue_id) or {}).get("status")
            if status not in _V1_REVIEW:
                print(
                    f"--closes {issue_id!r}: not an open item of the dbt 1.12 part "
                    f"(status {status!r}); open items have a status in {sorted(_V1_REVIEW)}",
                    file=sys.stderr,
                )
                return 2
        rec["closes"] = sorted(set(rec.get("closes", [])) | set(args.closes))
    rec.setdefault("files_changed", [])
    data[args.id] = rec
    _write_json_atomic(project / RESULTS_REL, data)
    print(f"{args.id} -> {args.category}/{args.status}")
    return 0


# ---------------------------------------------------------------------------
# Report and outcome
# ---------------------------------------------------------------------------

_PIN_NOTE_RE = re.compile(r"flags\.([A-Za-z0-9_]+):\s*(true|false)", re.IGNORECASE)


def _project_flag_value(dbt_project_text: str, name: str) -> bool | None:
    """The value of one behavior flag in dbt_project.yml, or None if it is not set.
    A line match, not a YAML parse: this script uses only the standard library, and
    flags are always `name: true|false` lines under `flags:`."""
    match = re.search(rf"^\s+{re.escape(name)}\s*:\s*(true|false)\s*(#.*)?$",
                      dbt_project_text, re.IGNORECASE | re.MULTILINE)
    return None if match is None else match.group(1).lower() == "true"


def flag_changes(v1_results: dict, v2_results: dict, dbt_project_text: str) -> tuple[int, list[str]]:
    """How many behavior flags the legacy part pinned are still pinned, and a line for
    each one that the dbt v2 part set to another value.

    upgrading-dbt records a pin as a `flag-set` issue; its default note names the flag
    and the pinned value (`set flags.<name>: false ...`). A flag counts as changed when
    a v2 finding records it with `--flag`, or when dbt_project.yml now has another
    value. The second check is what keeps the count right when the agent forgets the
    first."""
    recorded = {name: value for r in v2_results.values() for name, value in (r.get("flags") or {}).items()}
    pinned, changed = 0, []
    for rec in v1_results.values():
        if rec.get("status") != "flag-set":
            continue
        match = _PIN_NOTE_RE.search(rec.get("notes") or "")
        if not match:
            pinned += 1  # Name unknown: report it as pinned, which is what upgrading-dbt says.
            continue
        name, pin = match.group(1), match.group(2).lower() == "true"
        now = recorded.get(name, _project_flag_value(dbt_project_text, name))
        if now is None or now == pin:
            pinned += 1
        else:
            changed.append(
                f"- `{name}` was pinned to `{str(pin).lower()}` for dbt 1.12. It is now "
                f"`{str(now).lower()}`, which dbt v2 needs."
            )
    return pinned, changed


def require_dbt_version_problem(dbt_project_text: str) -> str | None:
    """A report line when `require-dbt-version` excludes dbt v2, else None. Reads the
    one-line form (`[">=1.3.0", "<2.0.0"]` or `">=1.3.0,<2.0.0"`) and the YAML list form."""
    lines = dbt_project_text.splitlines()
    for i, line in enumerate(lines):
        match = re.match(r"^require-dbt-version\s*:\s*(.*)$", line)
        if not match:
            continue
        value = match.group(1)
        for nxt in lines[i + 1:]:
            if not re.match(r"^\s+-\s*", nxt):
                break
            value += " " + nxt.strip()
        if re.search(r"<\s*=?\s*1\.|<\s*2(\.0)*\b", value):
            return (
                f"- `require-dbt-version` is `{value.strip()}`, which excludes dbt v2. Change "
                "its upper bound, for example to `<3.0.0`."
            )
    return None


def untracked_new_files(project: Path) -> list[str]:
    """Files the run created that git does not ignore, relative to the project.
    Preflight required a clean tree, so every untracked file of this kind is the run's
    own. This migration's records and dbt's generated folders are left out."""
    def git(*a: str) -> subprocess.CompletedProcess:
        return subprocess.run(["git", "-C", str(project), *a], capture_output=True, text=True)

    status = git("status", "--porcelain", "--untracked-files=all", "--", ".")
    top = git("rev-parse", "--show-toplevel").stdout.strip()
    if status.returncode != 0 or not top:
        return []
    rel = os.path.relpath(project, top)
    prefix = "" if rel == "." else rel.replace(os.sep, "/") + "/"
    untracked = "\n".join(l for l in status.stdout.splitlines() if l.startswith("??"))
    return [p[len(prefix):] for p in foreign_dirty_paths(untracked, prefix)]


def _phase_verdict(status: dict, step_id: str) -> str:
    step = next((s.get("status") for s in status.get("steps", []) if s.get("id") == step_id), None)
    return {"complete": "passed", "failed": "failed"}.get(step, "not_run")


_V2_RESOLVED = {"handled-by-autofix", "fixed", "applied"}


def closed_v1_items(v1_results: dict, v2_results: dict) -> list[str]:
    """Open items of the legacy part that a resolved dbt v2 finding closes with
    `--closes`. upgrading-dbt's own records keep them open, because the dbt v2 part
    does not write those records; the report and the outcome count them as closed."""
    closing = {
        issue_id
        for rec in v2_results.values()
        if rec.get("status") in _V2_RESOLVED
        for issue_id in rec.get("closes") or []
    }
    return sorted(
        issue_id for issue_id in closing
        if (v1_results.get(issue_id) or {}).get("status") in _V1_REVIEW
    )


def project_checks(project: Path, v1_results: dict, v2_results: dict) -> dict:
    """What `report` reads from the project itself, so the report and the outcome
    agree with the files as they are now, not only with what the agent recorded."""
    dbt_project = project / "dbt_project.yml"
    text = dbt_project.read_text() if dbt_project.exists() else ""
    pinned, flag_lines = flag_changes(v1_results, v2_results, text)
    return {
        "flags_pinned": pinned,
        "flag_lines": flag_lines,
        "closed": closed_v1_items(v1_results, v2_results),
        "require_dbt_version": require_dbt_version_problem(text),
        "new_files": untracked_new_files(project),
    }


def derive_outcome(
    status: dict, v1_status: dict, v1_results: dict, v2_results: dict, checks: dict | None = None
) -> dict:
    """The run's outcome, in the same shape upgrading-dbt writes, so the extension's
    telemetry reads it unchanged. The gate is `parse` (the legacy part, on dbt 1.12)
    and `compile` (the strict dbt v2 compile).

    A `require-dbt-version` that excludes dbt v2 counts as a manual action, but does not
    stop the run from counting as completed: dbt v2 does not fail on it."""
    checks = checks or {}
    legacy = bool(status.get("legacy"))
    parse = _phase_verdict(v1_status, "parse") if legacy else "not_run"
    compile_ = _phase_verdict(status, "v2-verify")
    files = {f for r in v1_results.values() for f in r.get("files_changed") or []}
    files |= {f for r in v2_results.values() for f in r.get("files_changed") or []}
    closed = set(checks.get("closed") or [])
    still_open = {k: r for k, r in v1_results.items() if k not in closed}
    v1_review = sum(1 for r in still_open.values() if r.get("status") in _V1_REVIEW)
    v2_open = sum(1 for r in v2_results.values() if r.get("status") in _V2_OPEN)
    blocked = v2_open > 0 or any(r.get("status") in _V1_OPEN for r in still_open.values())
    if compile_ != "passed" or parse == "failed":
        outcome = "failed"
    elif blocked:
        outcome = "completed_partial"
    else:
        outcome = "completed"
    return {
        "outcome": outcome,
        "reason": None,
        "gate": {"parse": parse, "compile": compile_, "test": "not_run", "build": "not_run"},
        "repair_attempts": None,
        "files_changed_count": len(files),
        "flags_pinned_count": checks.get(
            "flags_pinned",
            sum(1 for r in v1_results.values() if r.get("status") == "flag-set"),
        ),
        "manual_actions_count": v1_review + v2_open + (1 if checks.get("require_dbt_version") else 0),
        "jobs_to_flip_count": None,
    }


def _finding_line(key: str, rec: dict) -> str:
    code = f"`{rec['code']}` " if rec.get("code") else ""
    files = rec.get("files_changed") or []
    filepart = f" ({', '.join(files)})" if files else ""
    link = f" — {rec['link']}" if rec.get("link") else ""
    return f"{code}{rec.get('notes') or key}{filepart}{link}"


def render_report(
    status: dict, v1_results: dict, v2_results: dict, checks: dict | None = None
) -> list[str]:
    checks = checks or {}
    verify = _phase_verdict(status, "v2-verify")
    lines = ["# Migration summary", ""]
    stopped = (
        bool(status.get("legacy"))
        and _phase_verdict(status, LEGACY_STEP[0]) == "failed"
        and verify == "not_run"
    )
    if stopped:
        # The dbt v2 part starts only on a project that parses on dbt 1.12.
        legacy_note = next(
            (s.get("note") for s in status.get("steps", []) if s.get("id") == LEGACY_STEP[0]), ""
        )
        lines.append(
            "The migration stopped in the dbt 1.12 part, so the dbt v2 part did not run. "
            "Fix the problem below, then start the migration again."
        )
        if legacy_note:
            lines += ["", f"- {legacy_note}"]
    else:
        lines.append("This project was migrated to dbt v2 (the dbt Fusion engine).")
        lines.append({
            "passed": "It compiles on dbt v2 with `--static-analysis strict`.",
            "failed": "It does not yet compile on dbt v2 with `--static-analysis strict`.",
        }.get(verify, "The strict dbt v2 compile did not run."))
    lines.append("")

    if status.get("legacy"):
        lines += ["## Upgrade to dbt 1.12", ""]
        if v1_results:
            changed = sum(1 for r in v1_results.values() if r.get("status") in _V1_CHANGED)
            pinned = checks.get(
                "flags_pinned",
                sum(1 for r in v1_results.values() if r.get("status") == "flag-set"),
            )
            closed = checks.get("closed") or []
            review = sum(
                1 for k, r in v1_results.items()
                if r.get("status") in _V1_REVIEW and k not in closed
            )
            lines.append(
                f"The project was first upgraded from dbt {status.get('starting_version')} to "
                f"dbt 1.12: {changed} change(s), {pinned} behavior flag(s) pinned, {review} "
                f"item(s) to review. See [{V1_REPORT_REL}]({V1_REPORT_REL}) for the details."
            )
            if closed:
                lines += [
                    "",
                    "The dbt v2 part resolved these open items of the dbt 1.12 part. "
                    f"{V1_REPORT_REL} still lists them as open:",
                    "",
                ] + [f"- `{issue_id}`" for issue_id in closed]
        else:
            lines.append("The dbt 1.12 part recorded no results.")
        lines.append("")
        if checks.get("flag_lines"):
            lines += [
                "Behavior flags that the dbt 1.12 part pinned and the dbt v2 part changed. "
                f"{V1_REPORT_REL} still lists them as pinned:",
                "",
            ] + checks["flag_lines"] + [""]

    groups: dict[str, list[str]] = {"autofix": [], "fixed": [], "input": [], "blocked": []}
    for key, rec in sorted(v2_results.items()):
        st = rec.get("status")
        line = _finding_line(key, rec)
        if st == "handled-by-autofix":
            groups["autofix"].append(f"- {line}")
        elif st in ("fixed", "applied"):
            groups["fixed"].append(f"- {line}")
        elif st == "manual-required":
            groups["input"].append(f"- {line}")
        elif st == "blocked":
            groups["blocked"].append(f"- {line}")
        else:  # detected: classified and never resolved, so show it first
            groups["input"].insert(0, f"- NOT RESOLVED: {line}")
    if checks.get("require_dbt_version"):
        groups["input"].append(checks["require_dbt_version"])

    if not stopped:
        lines += ["## Changed by dbt-autofix", ""] + (groups["autofix"] or ["- No changes."]) + [""]
        lines += ["## Fixed for dbt v2", ""] + (groups["fixed"] or ["- Nothing else needed fixing."]) + [""]
    lines += ["## Needs your input", ""] + (groups["input"] or ["- Nothing outstanding."]) + [""]
    if groups["blocked"]:
        lines += [
            "## Blocked on dbt v2",
            "",
            "These need a change in dbt v2. You cannot fix them in this project:",
            "",
        ] + groups["blocked"] + [""]
    if checks.get("new_files"):
        lines += [
            "## New files to commit",
            "",
            "The run created these files. Commit them with the migration:",
            "",
        ] + [f"- `{f}`" for f in checks["new_files"]] + [""]
    return lines


def cmd_report(args) -> int:
    project = _project(args)
    status = _read_json(project / STATUS_REL)
    if not status.get("steps"):
        print("no status file yet; run `status-init` first", file=sys.stderr)
        return 2
    v2_results = _read_json(project / RESULTS_REL)
    legacy = bool(status.get("legacy"))
    v1_results = _read_json(project / V1_RESULTS_REL) if legacy else {}
    v1_status = _read_json(project / V1_STATUS_REL) if legacy else {}

    checks = project_checks(project, v1_results, v2_results)
    report = project / REPORT_REL
    report.write_text("\n".join(render_report(status, v1_results, v2_results, checks)))
    print(f"wrote {report}")

    outcome = derive_outcome(status, v1_status, v1_results, v2_results, checks)
    # One write: the extension ends the run on `finished`, and must find the outcome
    # and a completed `report` phase in the same read.
    for step in status["steps"]:
        if step.get("id") == "report":
            step["status"] = "complete"
            step["note"] = f"{REPORT_REL} written"
    status["outcome"] = outcome
    status["state"] = "finished"
    status["updated_at"] = _now()
    _write_json_atomic(project / STATUS_REL, status)
    print(f"recorded outcome {outcome['outcome']}, state finished -> {project / STATUS_REL}")
    if outcome["gate"]["compile"] == "not_run":
        print(
            "warning: the v2-verify phase is neither complete nor failed, so the outcome is "
            "`failed`. Run `status-set --step v2-verify`, then `report` again.",
            file=sys.stderr,
        )
    return 0


def main() -> int:
    p = argparse.ArgumentParser(description="Deterministic helpers for upgrading-dbt-to-v2")
    sub = p.add_subparsers(dest="cmd", required=True)

    si = sub.add_parser("status-init", help="write the status file with every phase pending")
    si.add_argument("--project-dir", required=True)
    si.add_argument("--starting-version", required=True,
                    help="the project's dbt version; 1.3-1.7 adds the upgrade-1-12 phase")
    si.set_defaults(func=cmd_status_init)

    st = sub.add_parser("status-set", help="set one phase's status and note")
    st.add_argument("--project-dir", required=True)
    st.add_argument("--step", required=True, choices=ALL_STEP_IDS)
    st.add_argument("--status", required=True, choices=list(STEP_STATUSES))
    st.add_argument("--note", default=None, help="short line shown to the user")
    st.set_defaults(func=cmd_status_set)

    pf = sub.add_parser("preflight", help="check that git is safe to work in")
    pf.add_argument("--project-dir", required=True)
    pf.set_defaults(func=cmd_preflight)

    rc = sub.add_parser("record", help="record or update one dbt v2 finding")
    rc.add_argument("--project-dir", required=True)
    rc.add_argument("--id", required=True, help="<error code>:<file>, e.g. dbt1501:macros/x.sql")
    rc.add_argument("--category", required=True, choices=list(CATEGORIES))
    rc.add_argument("--status", required=True, choices=list(FINDING_STATUSES))
    rc.add_argument("--code", default=None, help="dbt error code, e.g. dbt1501")
    rc.add_argument("--files", default=None, help="comma-separated paths, relative to the project")
    rc.add_argument("--note", default=None)
    rc.add_argument("--link", default=None, help="dbt-fusion GitHub issue, for category D")
    rc.add_argument("--closes", action="append", default=None,
                    help="<issue_id>: an open dbt 1.12 item this change resolves; repeatable")
    rc.add_argument("--flag", action="append", default=None,
                    help="<name>=<true|false>: a behavior flag this change set; repeatable")
    rc.set_defaults(func=cmd_record)

    rp = sub.add_parser("report", help="write the report and the outcome; set state=finished")
    rp.add_argument("--project-dir", required=True)
    rp.set_defaults(func=cmd_report)

    args = p.parse_args()
    return args.func(args)


if __name__ == "__main__":
    raise SystemExit(main())
