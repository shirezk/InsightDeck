"""数据库备份校验与安全恢复：校验完整性/迁移版本，恢复前自动保存回滚快照。"""

from __future__ import annotations

import sqlite3
from datetime import datetime
from pathlib import Path
from typing import Any

from .sqlite import MIGRATIONS_DIR, Database

REQUIRED_TABLES = ("tasks", "reports", "notes", "comments", "schema_migrations")
SQLITE_HEADER = b"SQLite format 3\x00"


class BackupError(ValueError):
    """备份文件无效、版本不兼容或恢复失败。"""


def latest_supported_migration(migrations_dir: Path = MIGRATIONS_DIR) -> int:
    latest = 0
    for file in migrations_dir.glob("*.sql"):
        try:
            latest = max(latest, int(file.stem.split("_", 1)[0]))
        except ValueError:
            continue
    return latest


def inspect_backup(
    path: str | Path, *, migrations_dir: Path = MIGRATIONS_DIR
) -> dict[str, Any]:
    """校验备份文件是可恢复的 xhs-insight SQLite 数据库，并返回摘要。"""
    backup_path = Path(path)
    if not backup_path.exists():
        raise BackupError(f"备份文件不存在：{backup_path}")
    if not backup_path.is_file():
        raise BackupError(f"备份路径不是文件：{backup_path}")
    size = backup_path.stat().st_size
    if size <= 0:
        raise BackupError("备份文件为空，无法恢复")
    try:
        with backup_path.open("rb") as handle:
            header = handle.read(len(SQLITE_HEADER))
    except OSError as exc:
        raise BackupError(f"无法读取备份文件：{exc}") from exc
    if header != SQLITE_HEADER:
        raise BackupError("文件不是有效的 SQLite 数据库")

    conn: sqlite3.Connection | None = None
    try:
        conn = sqlite3.connect(str(backup_path))
        conn.row_factory = sqlite3.Row
        integrity_rows = conn.execute("PRAGMA integrity_check").fetchall()
        integrity = [str(row[0]) for row in integrity_rows]
        if integrity != ["ok"]:
            detail = "; ".join(integrity[:3]) or "未知错误"
            raise BackupError(f"备份数据库完整性校验失败：{detail[:200]}")
        tables = {
            str(row["name"])
            for row in conn.execute(
                "SELECT name FROM sqlite_master WHERE type = 'table'"
            ).fetchall()
        }
        missing = [table for table in REQUIRED_TABLES if table not in tables]
        if missing:
            raise BackupError(f"备份缺少必要数据表：{', '.join(missing)}")
        versions = [
            int(row["version"])
            for row in conn.execute("SELECT version FROM schema_migrations").fetchall()
        ]
        if not versions:
            raise BackupError("备份缺少 schema_migrations 版本记录")
        version = max(versions)
        latest = latest_supported_migration(migrations_dir)
        if version > latest:
            raise BackupError(
                f"备份数据库版本 {version} 高于当前程序支持的版本 {latest}，请升级程序后再恢复"
            )
        counts: dict[str, int] = {}
        for table in ("tasks", "reports", "notes", "comments"):
            counts[table] = int(conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0])
        return {
            "path": str(backup_path),
            "size_bytes": size,
            "migration_version": version,
            "latest_supported": latest,
            "tables": len(tables),
            "counts": counts,
        }
    except sqlite3.DatabaseError as exc:
        raise BackupError(f"无法读取备份数据库：{exc}") from exc
    finally:
        if conn is not None:
            conn.close()


def restore_database(
    db_path: str | Path,
    backup_path: str | Path,
    *,
    migrations_dir: Path = MIGRATIONS_DIR,
    now: datetime | None = None,
) -> dict[str, Any]:
    """用校验通过的备份覆盖当前数据库；覆盖前自动保存当前数据库回滚快照。"""
    info = inspect_backup(backup_path, migrations_dir=migrations_dir)
    target = Path(db_path)
    target.parent.mkdir(parents=True, exist_ok=True)

    safety_backup: Path | None = None
    if target.exists() and target.stat().st_size > 0:
        stamp = (now or datetime.now()).strftime("%Y%m%d-%H%M%S")
        suffix = target.suffix or ".db"
        safety_backup = target.with_name(f"{target.stem}.pre-restore-{stamp}{suffix}")
        counter = 1
        while safety_backup.exists():
            counter += 1
            safety_backup = target.with_name(f"{target.stem}.pre-restore-{stamp}-{counter}{suffix}")
        try:
            Database(target).backup_to(safety_backup)
        except sqlite3.Error as exc:
            raise BackupError(f"保存当前数据库回滚快照失败：{exc}") from exc

    source: sqlite3.Connection | None = None
    destination: sqlite3.Connection | None = None
    try:
        source = sqlite3.connect(str(backup_path))
        destination = sqlite3.connect(str(target), timeout=10.0)
        source.backup(destination)
    except sqlite3.Error as exc:
        raise BackupError(f"恢复写入失败（请先停止本地 Web 服务后重试）：{exc}") from exc
    finally:
        if source is not None:
            source.close()
        if destination is not None:
            destination.close()

    try:
        applied = Database(target).migrate()
    except sqlite3.Error as exc:
        raise BackupError(f"恢复后执行迁移失败：{exc}") from exc
    return {
        "restored": True,
        "db_path": str(target),
        "safety_backup": str(safety_backup) if safety_backup else None,
        "migrations_applied": applied,
        "backup": info,
    }
