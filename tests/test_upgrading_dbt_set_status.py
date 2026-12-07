"""`set-status` of upgrading-dbt with a list of issue ids.

The detection sweep marks most issues `skipped-not-present`. One call per issue cost
about 40 tool calls in one run, so a comma-separated `--issue-id` sets one status on
many issues. A refused id must leave the whole call undone.
"""

import importlib.util
import json
from argparse import Namespace
from pathlib import Path

import pytest

TOOLS = (
    Path(__file__).resolve().parent.parent
    / "skills/dbt-migration/skills/upgrading-dbt/scripts/tools.py"
)


@pytest.fixture(scope="module")
def tools():
    pytest.importorskip("yaml")
    spec = importlib.util.spec_from_file_location("upgrading_dbt_tools_set_status", TOOLS)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _results(tools, project: Path, **statuses: str) -> None:
    tools._write_results(
        project,
        {iid: {"status": st, "files_changed": [], "notes": ""} for iid, st in statuses.items()},
    )


def _set(tools, project: Path, issue_id: str, status: str, files=None, note=None) -> int:
    return tools.cmd_set_status(
        Namespace(project_dir=str(project), issue_id=issue_id, status=status, files=files, note=note)
    )


def _read(project: Path) -> dict:
    return json.loads((project / "target/dbt_migration_results.json").read_text())


def test_one_id_works_as_before(tools, tmp_path):
    _results(tools, tmp_path, a="pending")

    assert _set(tools, tmp_path, "a", "detected", files="m.sql", note="n") == 0
    assert _read(tmp_path)["a"] == {"status": "detected", "files_changed": ["m.sql"], "notes": "n"}


def test_a_list_sets_one_status_on_every_issue(tools, tmp_path):
    _results(tools, tmp_path, a="pending", b="pending", c="pending")

    assert _set(tools, tmp_path, "a, b,c", "skipped-not-present") == 0
    assert {k: v["status"] for k, v in _read(tmp_path).items()} == {
        "a": "skipped-not-present",
        "b": "skipped-not-present",
        "c": "skipped-not-present",
    }


def test_a_list_takes_no_files(tools, tmp_path):
    _results(tools, tmp_path, a="pending", b="pending")

    assert _set(tools, tmp_path, "a,b", "fixed", files="m.sql") == 2
    assert _read(tmp_path)["a"]["status"] == "pending"


def test_an_unknown_id_leaves_the_whole_list_undone(tools, tmp_path):
    _results(tools, tmp_path, a="pending", b="pending")

    assert _set(tools, tmp_path, "a,nope,b", "skipped-not-present") == 2
    assert {v["status"] for v in _read(tmp_path).values()} == {"pending"}


def test_a_resolved_issue_in_the_list_leaves_the_whole_list_undone(tools, tmp_path):
    _results(tools, tmp_path, a="pending", b="fixed")

    assert _set(tools, tmp_path, "a,b", "skipped-not-present") == 2
    assert _read(tmp_path)["a"]["status"] == "pending"
    assert _read(tmp_path)["b"]["status"] == "fixed"


def test_an_empty_list_is_refused(tools, tmp_path):
    _results(tools, tmp_path, a="pending")

    assert _set(tools, tmp_path, " , ", "skipped-not-present") == 2
