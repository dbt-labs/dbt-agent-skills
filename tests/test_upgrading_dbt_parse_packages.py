"""The `parse` gate of upgrading-dbt installs a project's packages first.

Without them, `dbt parse` fails with "dbt expects N package(s) ... but found only 0",
which says nothing about the project. A fake `dbt` program stands in for dbt 1.12, so
these tests need no network and no virtualenv.
"""

import importlib.util
import json
import os
import stat
from argparse import Namespace
from pathlib import Path

import pytest

TOOLS = (
    Path(__file__).resolve().parent.parent
    / "skills/dbt-migration/skills/upgrading-dbt/scripts/tools.py"
)

FAKE_DBT = """#!/bin/sh
echo "$@" >> "$FAKE_DBT_LOG"
case "$1" in
  deps)
    [ "$FAKE_DEPS_FAIL" = "1" ] && { echo "deps failed: 404"; exit 1; }
    mkdir -p dbt_packages/dbt_utils
    echo "packages: []" > package-lock.yml
    ;;
  parse)
    [ -d dbt_packages/dbt_utils ] || { echo "found only 0"; exit 1; }
    ;;
esac
exit 0
"""


@pytest.fixture(scope="module")
def tools():
    pytest.importorskip("yaml")
    spec = importlib.util.spec_from_file_location("upgrading_dbt_tools_parse", TOOLS)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.fixture
def fake_dbt(tmp_path, monkeypatch):
    dbt = tmp_path / "bin" / "dbt"
    dbt.parent.mkdir()
    dbt.write_text(FAKE_DBT)
    dbt.chmod(dbt.stat().st_mode | stat.S_IEXEC)
    log = tmp_path / "dbt.log"
    monkeypatch.setenv("DBT_TARGET_BIN", str(dbt))
    monkeypatch.setenv("FAKE_DBT_LOG", str(log))
    monkeypatch.delenv("DBT_PROFILES_DIR", raising=False)
    return log


def _project(tmp_path: Path, *, packages: bool) -> Path:
    project = tmp_path / "project"
    project.mkdir()
    (project / "dbt_project.yml").write_text("name: p\nprofile: p\n")
    if packages:
        (project / "packages.yml").write_text("packages:\n  - package: dbt-labs/dbt_utils\n")
    return project


def _parse(tools, project: Path, capsys) -> tuple[int, dict]:
    code = tools.cmd_parse(
        Namespace(project_dir=str(project), adapter="snowflake", warn_error=False, no_build=True)
    )
    return code, json.loads(capsys.readouterr().out)


def _commands(log: Path) -> list[str]:
    return [line.split()[0] for line in log.read_text().splitlines()] if log.exists() else []


def test_packages_are_installed_before_parse(tools, tmp_path, fake_dbt, capsys):
    project = _project(tmp_path, packages=True)

    code, out = _parse(tools, project, capsys)

    assert (code, out["ok"]) == (0, True)
    assert _commands(fake_dbt) == ["deps", "parse"]


def test_a_lock_file_the_gate_created_is_removed(tools, tmp_path, fake_dbt, capsys):
    project = _project(tmp_path, packages=True)

    _parse(tools, project, capsys)

    assert not (project / "package-lock.yml").exists()


def test_the_projects_own_lock_file_is_kept(tools, tmp_path, fake_dbt, capsys):
    project = _project(tmp_path, packages=True)
    (project / "package-lock.yml").write_text("packages: [mine]\n")

    _parse(tools, project, capsys)

    assert (project / "package-lock.yml").exists()


def test_no_install_without_packages_or_when_installed(tools, tmp_path, fake_dbt, capsys):
    project = _project(tmp_path, packages=False)
    _parse(tools, project, capsys)
    assert _commands(fake_dbt) == ["parse"]

    fake_dbt.unlink()
    (project / "packages.yml").write_text("packages: []\n")
    (project / "dbt_packages/dbt_utils").mkdir(parents=True)
    _parse(tools, project, capsys)
    assert _commands(fake_dbt) == ["parse"]


def test_a_failed_install_is_not_a_parse_failure(tools, tmp_path, fake_dbt, capsys, monkeypatch):
    monkeypatch.setenv("FAKE_DEPS_FAIL", "1")
    project = _project(tmp_path, packages=True)

    code, out = _parse(tools, project, capsys)

    assert code == 2
    assert out["ok"] is None
    assert out["stage"] == "deps"
    assert "deps failed: 404" in out["output"]
    assert _commands(fake_dbt) == ["deps"]
