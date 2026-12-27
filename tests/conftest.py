"""测试公共夹具与小工具。"""

from __future__ import annotations

import copy
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
import yaml

from xhs_insight.config import Settings, load_settings
from xhs_insight.models import CollectRequest
from xhs_insight.orchestrator import Orchestrator
from xhs_insight.resilience.clock import FakeClock
from xhs_insight.storage.repository import Repository
from xhs_insight.storage.sqlite import Database

ROOT = Path(__file__).resolve().parents[1]
EXAMPLE = ROOT / "config" / "config.example.yaml"


def deep_merge(base: dict[str, Any], patch: dict[str, Any]) -> dict[str, Any]:
    result = copy.deepcopy(base)
    for key, value in patch.items():
        if isinstance(value, dict) and isinstance(result.get(key), dict):
            result[key] = deep_merge(result[key], value)
        else:
            result[key] = value
    return result


def make_settings(tmp_path: Path, **overrides: Any) -> Settings:
    raw = yaml.safe_load(EXAMPLE.read_text(encoding="utf-8"))
    raw["app"]["data_dir"] = str(tmp_path / "data")
    raw["app"]["reports_dir"] = str(tmp_path / "reports")
    raw["storage"]["sqlite_path"] = str(tmp_path / "data" / "xhs_insight.db")
    raw = deep_merge(raw, overrides)
    settings = Settings.model_validate(raw)
    settings.base_dir = tmp_path
    return settings


def make_runtime(
    tmp_path: Path,
    *,
    clock: Any = None,
    **overrides: Any,
) -> SimpleNamespace:
    settings = make_settings(tmp_path, **overrides)
    settings.ensure_dirs()
    db = Database(settings.sqlite_path)
    db.migrate()
    repo = Repository(db)
    clock = clock or FakeClock(datetime(2026, 12, 16, 4, 0, 0, tzinfo=timezone.utc))
    orchestrator = Orchestrator(settings, db, repo, clock)
    return SimpleNamespace(
        settings=settings,
        db=db,
        repo=repo,
        orchestrator=orchestrator,
        clock=clock,
    )


FIXTURE_SOURCES = [
    {"id": "fixture_src", "type": "fixture", "enabled": True, "priority": 0},
    {"id": "manual_import", "type": "manual", "enabled": True, "priority": 9, "transport": "manual"},
]


def default_request(settings: Settings, keyword: str = "宠物 出行", **extra: Any) -> CollectRequest:
    data: dict[str, Any] = {
        "keyword": keyword,
        "quality_gate": settings.quality_gate,
    }
    data.update(extra)
    return CollectRequest(**data)


@pytest.fixture
def runtime(tmp_path: Path) -> SimpleNamespace:
    return make_runtime(tmp_path)
