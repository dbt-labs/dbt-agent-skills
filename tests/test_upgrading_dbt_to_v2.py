"""The upgrading-dbt-to-v2 skill's script.

The VS Code extension reads the files this script writes: it renders the phases,
ends the run when `state` is `finished`, and sends telemetry from `outcome`. The
legacy part's files belong to upgrading-dbt; this script only reads them.
"""

import importlib.util
import json
import subprocess
from argparse import Namespace
from pathlib import Path

import pytest

TOOLS = (
    Path(__file__).resolve().parent.parent
    / "skills/dbt-migration/skills/upgrading-dbt-to-v2/scripts/tools.py"
)


@pytest.fixture(scope="module")
def tools():
    spec = importlib.util.spec_from_file_location("upgrading_dbt_to_v2_tools", TOOLS)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _status(project: Path) -> dict:
    return json.loads((project / "target/dbt_migration_v2_status.json").read_text())


def _init(tools, project: Path, version: str) -> int:
    return tools.cmd_status_init(Namespace(project_dir=str(project), starting_version=version))


def _set(tools, project: Path, step: str, status: str, note=None) -> int:
    return tools.cmd_status_set(
        Namespace(project_dir=str(project), step=step, status=status, note=note)
    )


def _record(tools, project: Path, rid: str, category: str, status: str, **kw) -> int:
    return tools.cmd_record(
        Namespace(
            project_dir=str(project),
            id=rid,
            category=category,
            status=status,
            code=kw.get("code"),
            files=kw.get("files"),
            note=kw.get("note"),
            link=kw.get("link"),
            flag=kw.get("flag"),
            closes=kw.get("closes"),
        )
    )


def _report(tools, project: Path) -> dict:
    assert tools.cmd_report(Namespace(project_dir=str(project))) == 0
    return _status(project)


def _write_v1(project: Path, *, parse: str, results: dict) -> None:
    """The files upgrading-dbt writes during the legacy part."""
    target = project / "target"
    target.mkdir(parents=True, exist_ok=True)
    (target / "dbt_migration_status.json").write_text(
        json.dumps({"version": 1, "steps": [{"id": "parse", "status": parse}]})
    )
    (target / "dbt_migration_results.json").write_text(json.dumps(results))


# --- status-init / status-set ----------------------------------------------


@pytest.mark.parametrize("version", ["1.3", "1.5", "1.7", "1.7.19"])
def test_legacy_versions_get_the_upgrade_phase(tools, tmp_path, version):
    _init(tools, tmp_path, version)
    status = _status(tmp_path)

    assert status["legacy"] is True
    assert [s["id"] for s in status["steps"]] == [
        "preflight",
        "upgrade-1-12",
        "v2-autofix",
        "v2-classify",
        "v2-fixes",
        "v2-verify",
        "report",
    ]


@pytest.mark.parametrize("version", ["1.8", "1.9.3", "1.12", "latest"])
def test_current_v1_versions_go_directly_to_v2(tools, tmp_path, version):
    _init(tools, tmp_path, version)
    status = _status(tmp_path)

    assert status["legacy"] is False
    assert "upgrade-1-12" not in [s["id"] for s in status["steps"]]


def test_a_new_run_starts_running_with_no_outcome(tools, tmp_path):
    _init(tools, tmp_path, "1.5")
    status = _status(tmp_path)

    assert status["state"] == "running"
    assert status["outcome"] is None
    assert all(s["status"] == "pending" for s in status["steps"])


def test_init_keeps_progress_from_a_resumed_run(tools, tmp_path):
    _init(tools, tmp_path, "1.9")
    _set(tools, tmp_path, "preflight", "complete", note="On branch x")
    _init(tools, tmp_path, "1.9")

    step = _status(tmp_path)["steps"][0]
    assert (step["status"], step["note"]) == ("complete", "On branch x")


def test_a_phase_not_in_this_run_is_refused(tools, tmp_path):
    _init(tools, tmp_path, "1.9")

    assert _set(tools, tmp_path, "upgrade-1-12", "in_progress") == 2


def test_status_set_needs_status_init(tools, tmp_path):
    assert _set(tools, tmp_path, "preflight", "complete") == 2


# --- record --------------------------------------------------------------------


def test_record_needs_status_init(tools, tmp_path):
    assert _record(tools, tmp_path, "x", "B", "detected") == 2


def test_autofix_category_and_status_go_together(tools, tmp_path):
    _init(tools, tmp_path, "1.9")

    assert _record(tools, tmp_path, "a", "autofix", "fixed") == 2
    assert _record(tools, tmp_path, "b", "B", "handled-by-autofix") == 2
    assert _record(tools, tmp_path, "c", "autofix", "handled-by-autofix") == 0


def test_the_same_id_updates_one_finding(tools, tmp_path):
    _init(tools, tmp_path, "1.9")
    _record(tools, tmp_path, "dbt1501:m.sql", "B", "detected", code="dbt1501", files="m.sql")
    _record(tools, tmp_path, "dbt1501:m.sql", "B", "applied", note="config.meta_require")

    data = json.loads((tmp_path / "target/dbt_migration_v2_results.json").read_text())
    assert data == {
        "dbt1501:m.sql": {
            "category": "B",
            "status": "applied",
            "code": "dbt1501",
            "files_changed": ["m.sql"],
            "notes": "config.meta_require",
        }
    }


# --- report and outcome ----------------------------------------------------


def test_report_finishes_the_run_in_one_write(tools, tmp_path):
    _init(tools, tmp_path, "1.9")
    _set(tools, tmp_path, "v2-verify", "complete")
    status = _report(tools, tmp_path)

    assert status["state"] == "finished"
    assert status["outcome"]["outcome"] == "completed"
    assert next(s for s in status["steps"] if s["id"] == "report")["status"] == "complete"


def test_current_v1_gate_is_the_strict_compile_only(tools, tmp_path):
    _init(tools, tmp_path, "1.9")
    _set(tools, tmp_path, "v2-verify", "complete")

    gate = _report(tools, tmp_path)["outcome"]["gate"]
    assert gate == {"parse": "not_run", "compile": "passed", "test": "not_run", "build": "not_run"}


def test_legacy_gate_reads_parse_from_upgrading_dbt(tools, tmp_path):
    _write_v1(tmp_path, parse="complete", results={})
    _init(tools, tmp_path, "1.5")
    _set(tools, tmp_path, "v2-verify", "complete")

    outcome = _report(tools, tmp_path)["outcome"]
    assert outcome["gate"]["parse"] == "passed"
    assert outcome["outcome"] == "completed"


def test_failed_when_the_strict_compile_fails(tools, tmp_path):
    _init(tools, tmp_path, "1.9")
    _set(tools, tmp_path, "v2-verify", "failed")

    assert _report(tools, tmp_path)["outcome"]["outcome"] == "failed"


def test_failed_when_the_compile_never_ran(tools, tmp_path):
    _init(tools, tmp_path, "1.9")

    assert _report(tools, tmp_path)["outcome"]["outcome"] == "failed"


def test_failed_when_the_legacy_parse_failed(tools, tmp_path):
    _write_v1(tmp_path, parse="failed", results={})
    _init(tools, tmp_path, "1.5")
    _set(tools, tmp_path, "v2-verify", "complete")

    assert _report(tools, tmp_path)["outcome"]["outcome"] == "failed"


@pytest.mark.parametrize("status", ["blocked", "manual-required", "detected"])
def test_partial_when_a_v2_finding_needs_a_person(tools, tmp_path, status):
    _init(tools, tmp_path, "1.9")
    _set(tools, tmp_path, "v2-verify", "complete")
    _record(tools, tmp_path, "f", "D", status)

    outcome = _report(tools, tmp_path)["outcome"]
    assert outcome["outcome"] == "completed_partial"
    assert outcome["manual_actions_count"] == 1


def test_partial_when_a_legacy_issue_needs_a_person(tools, tmp_path):
    _write_v1(tmp_path, parse="complete", results={"i": {"status": "manual-required"}})
    _init(tools, tmp_path, "1.5")
    _set(tools, tmp_path, "v2-verify", "complete")

    assert _report(tools, tmp_path)["outcome"]["outcome"] == "completed_partial"


def test_counts_cover_both_parts(tools, tmp_path):
    _write_v1(
        tmp_path,
        parse="complete",
        results={
            "a": {"status": "fixed", "files_changed": ["models/a.sql"]},
            "b": {"status": "flag-set", "files_changed": ["dbt_project.yml"]},
            "c": {"status": "advisory"},
        },
    )
    _init(tools, tmp_path, "1.5")
    _set(tools, tmp_path, "v2-verify", "complete")
    _record(tools, tmp_path, "af", "autofix", "handled-by-autofix", files="dbt_project.yml")
    _record(tools, tmp_path, "x", "B", "applied", files="models/x.sql")

    outcome = _report(tools, tmp_path)["outcome"]
    assert outcome["files_changed_count"] == 3
    assert outcome["flags_pinned_count"] == 1
    assert outcome["manual_actions_count"] == 1
    assert outcome["outcome"] == "completed"


def test_legacy_files_are_ignored_for_a_current_v1_run(tools, tmp_path):
    # A file left by an earlier 1.12 run must not change a direct v2 run.
    _write_v1(tmp_path, parse="failed", results={"i": {"status": "manual-required"}})
    _init(tools, tmp_path, "1.9")
    _set(tools, tmp_path, "v2-verify", "complete")

    assert _report(tools, tmp_path)["outcome"]["outcome"] == "completed"


def test_report_sections(tools, tmp_path):
    _write_v1(tmp_path, parse="complete", results={"a": {"status": "fixed"}})
    _init(tools, tmp_path, "1.5")
    _set(tools, tmp_path, "v2-verify", "complete")
    _record(tools, tmp_path, "af", "autofix", "handled-by-autofix", note="moved keys to meta")
    _record(tools, tmp_path, "d", "D", "blocked", code="dbt1000", note="gap", link="https://x/1")
    _record(tools, tmp_path, "c", "C", "detected", note="open question")
    _report(tools, tmp_path)

    report = (tmp_path / "migration_report_v2.md").read_text()
    assert "migrated to dbt v2" in report
    assert "## Upgrade to dbt 1.12" in report
    assert "upgraded from dbt 1.5 to dbt 1.12: 1 change(s)" in report
    assert "- moved keys to meta" in report
    assert "- `dbt1000` gap — https://x/1" in report
    assert "- NOT RESOLVED: open question" in report


def test_current_v1_report_has_no_legacy_section(tools, tmp_path):
    _init(tools, tmp_path, "1.9")
    _set(tools, tmp_path, "v2-verify", "complete")
    _report(tools, tmp_path)

    assert "## Upgrade to dbt 1.12" not in (tmp_path / "migration_report_v2.md").read_text()


# --- preflight -----------------------------------------------------------------


def _git(repo: Path, *args: str) -> None:
    subprocess.run(["git", "-C", str(repo), *args], check=True, capture_output=True)


@pytest.fixture
def repo(tmp_path):
    _git(tmp_path, "init", "-q", "-b", "main")
    _git(tmp_path, "config", "user.email", "t@example.com")
    _git(tmp_path, "config", "user.name", "t")
    (tmp_path / "project").mkdir()
    (tmp_path / "project/dbt_project.yml").write_text("name: p\n")
    _git(tmp_path, "add", ".")
    _git(tmp_path, "commit", "-q", "-m", "init")
    return tmp_path


def _preflight(tools, project: Path, capsys) -> tuple[int, dict]:
    code = tools.cmd_preflight(Namespace(project_dir=str(project)))
    return code, json.loads(capsys.readouterr().out)


def test_preflight_refuses_main(tools, repo, capsys):
    code, out = _preflight(tools, repo / "project", capsys)

    assert code == 1
    assert out["is_main"] is True


def test_preflight_ignores_own_artifacts_and_dbt_output(tools, repo, capsys):
    _git(repo, "checkout", "-q", "-b", "upgrade/dbt-v2")
    project = repo / "project"
    (project / "target").mkdir()
    (project / "target/manifest.json").write_text("{}")
    (project / "migration_jobs.json").write_text("{}")

    code, out = _preflight(tools, project, capsys)
    assert (code, out["ok"]) == (0, True)


def test_preflight_refuses_the_users_uncommitted_work(tools, repo, capsys):
    _git(repo, "checkout", "-q", "-b", "upgrade/dbt-v2")
    (repo / "project/models.sql").write_text("select 1")

    code, out = _preflight(tools, repo / "project", capsys)
    assert code == 1
    assert out["dirty"] == ["project/models.sql"]


# --- checks of the project at report time ----------------------------------------

_PIN = {
    "status": "flag-set",
    "files_changed": ["dbt_project.yml"],
    "notes": "set flags.require_generic_test_arguments_property: false to preserve pre-change "
    "behavior on dbt 1.12",
}


def _legacy_run(tools, project: Path, *, dbt_project: str, results: dict | None = None) -> None:
    (project / "dbt_project.yml").write_text(dbt_project)
    _write_v1(project, parse="complete", results=results or {"pin": _PIN})
    _init(tools, project, "1.5")
    _set(tools, project, "v2-verify", "complete")


def test_record_stores_a_changed_flag(tools, tmp_path):
    _init(tools, tmp_path, "1.9")
    _record(tools, tmp_path, "af", "autofix", "handled-by-autofix", flag=["x_flag=true"])

    data = json.loads((tmp_path / "target/dbt_migration_v2_results.json").read_text())
    assert data["af"]["flags"] == {"x_flag": True}


def test_record_refuses_a_malformed_flag(tools, tmp_path):
    _init(tools, tmp_path, "1.9")

    assert _record(tools, tmp_path, "af", "autofix", "handled-by-autofix", flag=["x_flag"]) == 2
    assert _record(tools, tmp_path, "af", "autofix", "handled-by-autofix", flag=["x=yes"]) == 2


def test_a_pin_still_in_place_counts_as_pinned(tools, tmp_path):
    _legacy_run(
        tools,
        tmp_path,
        dbt_project="name: p\nflags:\n  require_generic_test_arguments_property: false\n",
    )

    outcome = _report(tools, tmp_path)["outcome"]
    assert outcome["flags_pinned_count"] == 1
    assert "pinned and the dbt v2 part changed" not in (tmp_path / "migration_report_v2.md").read_text()


def test_a_pin_the_v2_part_changed_is_not_counted_even_if_not_recorded(tools, tmp_path):
    # The agent forgot --flag: dbt_project.yml is the source of truth.
    _legacy_run(
        tools,
        tmp_path,
        dbt_project="name: p\nflags:\n  require_generic_test_arguments_property: true\n",
    )

    outcome = _report(tools, tmp_path)["outcome"]
    assert outcome["flags_pinned_count"] == 0
    report = (tmp_path / "migration_report_v2.md").read_text()
    assert "0 behavior flag(s) pinned" in report
    assert "`require_generic_test_arguments_property` was pinned to `false`" in report


def test_a_recorded_flag_change_wins(tools, tmp_path):
    _legacy_run(tools, tmp_path, dbt_project="name: p\n")
    _record(
        tools,
        tmp_path,
        "af",
        "autofix",
        "handled-by-autofix",
        flag=["require_generic_test_arguments_property=true"],
    )

    assert _report(tools, tmp_path)["outcome"]["flags_pinned_count"] == 0


@pytest.mark.parametrize(
    "line",
    [
        'require-dbt-version: [">=1.3.0", "<2.0.0"]\n',
        'require-dbt-version: ">=1.3.0,<2.0.0"\n',
        'require-dbt-version: "<=1.11.0"\n',
        'require-dbt-version:\n  - ">=1.3.0"\n  - "<2.0.0"\n',
    ],
)
def test_a_require_dbt_version_that_excludes_v2_needs_input(tools, tmp_path, line):
    _init(tools, tmp_path, "1.9")
    (tmp_path / "dbt_project.yml").write_text("name: p\n" + line)
    _set(tools, tmp_path, "v2-verify", "complete")

    outcome = _report(tools, tmp_path)["outcome"]
    # Listed and counted, but dbt v2 does not fail on it, so the run still completes.
    assert outcome["outcome"] == "completed"
    assert outcome["manual_actions_count"] == 1
    assert "excludes dbt v2" in (tmp_path / "migration_report_v2.md").read_text()


@pytest.mark.parametrize(
    "line", ['require-dbt-version: ">=1.3.0"\n', 'require-dbt-version: [">=1.3.0", "<3.0.0"]\n', ""]
)
def test_a_require_dbt_version_that_allows_v2_is_fine(tools, tmp_path, line):
    _init(tools, tmp_path, "1.9")
    (tmp_path / "dbt_project.yml").write_text("name: p\n" + line)
    _set(tools, tmp_path, "v2-verify", "complete")

    assert _report(tools, tmp_path)["outcome"]["manual_actions_count"] == 0


def test_report_lists_new_files_to_commit(tools, repo):
    _git(repo, "checkout", "-q", "-b", "upgrade/dbt-v2")
    project = repo / "project"
    _init(tools, project, "1.9")
    _set(tools, project, "v2-verify", "complete")
    (project / "package-lock.yml").write_text("packages: []\n")
    (project / "target/run").mkdir(parents=True)
    (project / "target/run/x.sql").write_text("select 1")
    _report(tools, project)

    report = (project / "migration_report_v2.md").read_text()
    assert "## New files to commit" in report
    assert "- `package-lock.yml`" in report
    # Its own records and dbt's output are not the run's to commit.
    assert "target/" not in report.split("## New files to commit")[1]
    assert "migration_report_v2.md`" not in report.split("## New files to commit")[1]


# --- the dbt v2 part starts only after the dbt 1.12 part parses --------------------


def test_a_failed_legacy_part_stops_the_run_before_v2(tools, tmp_path):
    _write_v1(tmp_path, parse="failed", results={})
    _init(tools, tmp_path, "1.5")
    _set(tools, tmp_path, "upgrade-1-12", "failed", note="dbt parse on 1.12: unknown macro x")
    status = _report(tools, tmp_path)

    assert status["outcome"]["outcome"] == "failed"
    assert status["outcome"]["gate"]["compile"] == "not_run"
    report = (tmp_path / "migration_report_v2.md").read_text()
    assert "the dbt v2 part did not run" in report
    assert "- dbt parse on 1.12: unknown macro x" in report
    assert "## Changed by dbt-autofix" not in report
    assert "migrated to dbt v2 (the dbt Fusion engine)" not in report


# --- a dbt v2 finding closes an open dbt 1.12 item ------------------------------

_TARGET_PATH = {
    "automation_type": "human",
    "out_of_repo_risk": True,
    "status": "manual-required",
    "files_changed": [],
    "notes": "dbt_project.yml has target-path: target. Not edited.",
}


def _legacy_with_open_item(tools, project: Path) -> None:
    _write_v1(project, parse="complete", results={"1_4_004": _TARGET_PATH})
    _init(tools, project, "1.5")
    _set(tools, project, "v2-verify", "complete")


def test_closes_counts_the_item_as_resolved(tools, tmp_path):
    _legacy_with_open_item(tools, tmp_path)
    assert (
        _record(
            tools,
            tmp_path,
            "autofix:dbt_project.yml",
            "autofix",
            "handled-by-autofix",
            files="dbt_project.yml",
            closes=["1_4_004"],
        )
        == 0
    )

    outcome = _report(tools, tmp_path)["outcome"]
    assert outcome["outcome"] == "completed"
    assert outcome["manual_actions_count"] == 0
    report = (tmp_path / "migration_report_v2.md").read_text()
    assert "0 item(s) to review" in report
    assert "- `1_4_004`" in report


def test_without_closes_the_item_stays_open(tools, tmp_path):
    _legacy_with_open_item(tools, tmp_path)
    _record(tools, tmp_path, "autofix:dbt_project.yml", "autofix", "handled-by-autofix")

    outcome = _report(tools, tmp_path)["outcome"]
    assert outcome["outcome"] == "completed_partial"
    assert outcome["manual_actions_count"] == 1


def test_closes_refuses_an_unknown_or_resolved_item(tools, tmp_path):
    _write_v1(
        tmp_path,
        parse="complete",
        results={"1_4_004": _TARGET_PATH, "1_7_009": {"status": "handled-by-autofix"}},
    )
    _init(tools, tmp_path, "1.5")

    assert _record(tools, tmp_path, "x", "B", "applied", closes=["9_9_999"]) == 2
    assert _record(tools, tmp_path, "x", "B", "applied", closes=["1_7_009"]) == 2


def test_an_unresolved_finding_does_not_close_the_item(tools, tmp_path):
    # The user declined the change: the 1.12 item is still the user's to handle.
    _legacy_with_open_item(tools, tmp_path)
    _record(tools, tmp_path, "x", "B", "manual-required", closes=["1_4_004"])

    report = _report(tools, tmp_path)
    assert report["outcome"]["outcome"] == "completed_partial"
    assert report["outcome"]["manual_actions_count"] == 2
