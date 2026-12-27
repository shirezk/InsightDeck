"""数据源页面启停、优先级覆盖与持久化测试。"""

from __future__ import annotations

from pathlib import Path

from fastapi.testclient import TestClient

from tests.conftest import make_settings
from xhs_insight.web.app import create_app


def test_health_source_toggle_and_priority_persist(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.delenv("DEEPSEEK_API_KEY", raising=False)
    settings = make_settings(tmp_path)
    app = create_app(settings)
    with TestClient(app) as client:
        page = client.get("/health")
        assert page.status_code == 200
        assert 'data-toggle-source="bilibili_free"' in page.text
        assert 'data-source-priority="weibo_free"' in page.text
        assert "付费数据源 · 第一阶段保持关闭" in page.text

        # 启用中的源优先级冲突被拒绝（bilibili_free 默认优先级 2）
        conflict = client.post("/api/sources/weibo_free/settings", json={"priority": 2})
        assert conflict.status_code == 400
        assert "优先级 2" in conflict.json()["detail"]

        disabled = client.post("/api/sources/bilibili_free/settings", json={"enabled": False})
        assert disabled.status_code == 200, disabled.text
        assert disabled.json()["source"]["enabled"] is False
        platforms = {row["id"]: row for row in client.get("/api/platforms").json()["platforms"]}
        assert platforms["bilibili"]["available"] is False
        assert platforms["bilibili"]["mode"] == "unavailable"
        assert platforms["xiaohongshu"]["available"] is True

        # 停用后其优先级可被其他启用源复用
        reprioritized = client.post("/api/sources/weibo_free/settings", json={"priority": 2})
        assert reprioritized.status_code == 200, reprioritized.text
        assert reprioritized.json()["source"]["priority"] == 2

        paid = client.post("/api/sources/openany_xhs/settings", json={"enabled": True})
        assert paid.status_code == 400
        assert "付费数据源" in paid.json()["detail"]
        manual = client.post("/api/sources/manual_import/settings", json={"enabled": False})
        assert manual.status_code == 400
        demo = client.post("/api/sources/demo_xhs/settings", json={"enabled": True})
        assert demo.status_code == 400
        missing = client.post("/api/sources/not_exist/settings", json={"enabled": True})
        assert missing.status_code == 404
        empty = client.post("/api/sources/weibo_free/settings", json={})
        assert empty.status_code == 400

        health_rows = {
            row["source_id"]: row for row in client.get("/api/health").json()["sources"]
        }
        assert health_rows["bilibili_free"]["enabled"] is False
        assert health_rows["weibo_free"]["priority"] == 2

    # 重启（重新加载 YAML 并创建应用）后仍应用数据库覆盖
    reloaded_settings = make_settings(tmp_path)
    reloaded_app = create_app(reloaded_settings)
    assert reloaded_settings.source("bilibili_free").enabled is False
    assert reloaded_settings.source("weibo_free").priority == 2
    with TestClient(reloaded_app) as client:
        rows = {
            row["source_id"]: row for row in client.get("/api/health").json()["sources"]
        }
        assert rows["bilibili_free"]["enabled"] is False
        assert rows["weibo_free"]["priority"] == 2
        assert rows["openany_xhs"]["enabled"] is False
