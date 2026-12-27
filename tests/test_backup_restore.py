"""数据库备份校验、安全恢复与 CLI backup/restore 测试。"""

from __future__ import annotations

import json
import shutil
import sqlite3
from datetime import datetime
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from typer.testing import CliRunner

from tests.conftest import make_runtime, make_settings
from xhs_insight.cli import cli
from xhs_insight.storage.backup import (
    BackupError,
    inspect_backup,
    latest_supported_migration,
    restore_database,
)
from xhs_insight.storage.repository import Repository
from xhs_insight.storage.sqlite import Database
from xhs_insight.web.app import create_app


def _write_cli_config(tmp_path: Path) -> Path:
    cfg_dir = tmp_path / "config"
    cfg_dir.mkdir(parents=True, exist_ok=True)
    cfg_path = cfg_dir / "config.yaml"
    cfg_path.write_text(
        "\n".join(
            [
                "app:",
                f"  data_dir: {json.dumps(str(tmp_path / 'data'))}",
                f"  reports_dir: {json.dumps(str(tmp_path / 'reports'))}",
                "storage:",
                f"  sqlite_path: {json.dumps(str(tmp_path / 'data' / 'xhs_insight.db'))}",
                "",
            ]
        ),
        encoding="utf-8",
    )
    return cfg_path


def test_inspect_backup_and_restore_database_with_safety_snapshot(tmp_path: Path) -> None:
    runtime = make_runtime(tmp_path)
    runtime.repo.create_task(
        task_id="task-before", keyword="宠物 出行", mode="run", status="collected", params_json="{}"
    )
    backup_path = tmp_path / "backup.db"
    runtime.db.backup_to(backup_path)

    info = inspect_backup(backup_path)
    assert info["size_bytes"] > 0
    assert info["migration_version"] == latest_supported_migration() == 17
    assert info["counts"] == {"tasks": 1, "reports": 0, "notes": 0, "comments": 0}
    assert info["tables"] >= 5

    # 备份后新增数据，再恢复回备份时点
    runtime.repo.create_task(
        task_id="task-after", keyword="小个子 穿搭", mode="run", status="collected", params_json="{}"
    )
    db_path = runtime.settings.sqlite_path
    result = restore_database(db_path, backup_path, now=datetime(2026, 12, 17, 8, 0, 0))
    assert result["restored"] is True
    assert result["migrations_applied"] == []
    safety = Path(result["safety_backup"])
    assert safety.exists()
    assert "pre-restore-20261217-080000" in safety.name

    restored_repo = Repository(Database(db_path))
    assert restored_repo.get_task("task-before") is not None
    assert restored_repo.get_task("task-after") is None
    safety_repo = Repository(Database(safety))
    assert safety_repo.get_task("task-before") is not None
    assert safety_repo.get_task("task-after") is not None

    # 同一秒再次恢复时回滚快照文件名不覆盖
    second = restore_database(db_path, backup_path, now=datetime(2026, 12, 17, 8, 0, 0))
    second_safety = Path(second["safety_backup"])
    assert second_safety != safety
    assert second_safety.exists()
    assert second_safety.name.endswith("-2.db")


def test_inspect_backup_rejects_invalid_or_incompatible_files(tmp_path: Path) -> None:
    with pytest.raises(BackupError, match="备份文件不存在"):
        inspect_backup(tmp_path / "missing.db")

    empty = tmp_path / "empty.db"
    empty.write_bytes(b"")
    with pytest.raises(BackupError, match="备份文件为空"):
        inspect_backup(empty)

    junk = tmp_path / "junk.db"
    junk.write_text("not a sqlite database", encoding="utf-8")
    with pytest.raises(BackupError, match="不是有效的 SQLite 数据库"):
        inspect_backup(junk)

    other = tmp_path / "other.db"
    conn = sqlite3.connect(str(other))
    try:
        conn.execute("CREATE TABLE foo (id INTEGER PRIMARY KEY)")
        conn.commit()
    finally:
        conn.close()
    with pytest.raises(BackupError, match="缺少必要数据表") as missing:
        inspect_backup(other)
    assert "tasks" in str(missing.value)

    runtime = make_runtime(tmp_path)
    runtime.repo.create_task(
        task_id="task-1", keyword="宠物 出行", mode="run", status="collected", params_json="{}"
    )
    backup_path = tmp_path / "backup.db"
    runtime.db.backup_to(backup_path)

    future = tmp_path / "future.db"
    shutil.copyfile(backup_path, future)
    conn = sqlite3.connect(str(future))
    try:
        conn.execute(
            "INSERT INTO schema_migrations(version, name, applied_at) VALUES (?, ?, ?)",
            (999, "9999_future.sql", "2026-12-17T00:00:00Z"),
        )
        conn.commit()
    finally:
        conn.close()
    with pytest.raises(BackupError, match="高于当前程序支持的版本"):
        inspect_backup(future)


def test_cli_backup_and_restore_commands(tmp_path: Path) -> None:
    cfg_path = _write_cli_config(tmp_path)
    runtime = make_runtime(tmp_path)
    runtime.repo.create_task(
        task_id="keep-me", keyword="宠物 出行", mode="run", status="collected", params_json="{}"
    )
    runner = CliRunner()
    backup_path = tmp_path / "manual-backup.db"

    backed_up = runner.invoke(
        cli, ["backup", "--config", str(cfg_path), "--output", str(backup_path)]
    )
    assert backed_up.exit_code == 0, backed_up.output
    assert "备份完成" in backed_up.output
    assert backup_path.exists()

    duplicate = runner.invoke(
        cli, ["backup", "--config", str(cfg_path), "--output", str(backup_path)]
    )
    assert duplicate.exit_code == 2
    assert "目标文件已存在" in duplicate.output

    default_backup = runner.invoke(cli, ["backup", "--config", str(cfg_path)])
    assert default_backup.exit_code == 0, default_backup.output
    assert list((tmp_path / "data" / "backups").glob("xhs_insight-*.db"))

    runtime.repo.create_task(
        task_id="added-later", keyword="小个子 穿搭", mode="run", status="collected", params_json="{}"
    )

    cancelled = runner.invoke(
        cli, ["restore", "--config", str(cfg_path), "--file", str(backup_path)], input="n\n"
    )
    assert cancelled.exit_code == 1
    assert "已取消恢复" in cancelled.output
    assert Repository(Database(runtime.settings.sqlite_path)).get_task("added-later") is not None

    restored = runner.invoke(
        cli, ["restore", "--config", str(cfg_path), "--file", str(backup_path), "--yes"]
    )
    assert restored.exit_code == 0, restored.output
    assert "恢复完成" in restored.output
    assert "回滚快照" in restored.output
    repo = Repository(Database(runtime.settings.sqlite_path))
    assert repo.get_task("keep-me") is not None
    assert repo.get_task("added-later") is None
    assert list((tmp_path / "data").glob("xhs_insight.pre-restore-*.db"))

    invalid = runner.invoke(
        cli,
        ["restore", "--config", str(cfg_path), "--file", str(tmp_path / "missing.db"), "--yes"],
    )
    assert invalid.exit_code == 2
    assert "备份校验失败" in invalid.output
    assert "备份文件不存在" in invalid.output


def test_data_page_describes_restore_command(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.delenv("XHS_ACCESS_TOKEN", raising=False)
    app = create_app(make_settings(tmp_path))
    with TestClient(app) as client:
        page = client.get("/data")
        assert page.status_code == 200
        assert "xhs-insight restore --file" in page.text
        assert "回滚快照" in page.text
