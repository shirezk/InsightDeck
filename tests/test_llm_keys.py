"""页面配置大模型 API Key：写入本机 .env、即时生效与不回显测试。"""

from __future__ import annotations

import json
import os
from pathlib import Path

from fastapi.testclient import TestClient

from tests.conftest import make_settings
from xhs_insight.web.app import create_app


def test_llm_keys_update_clear_and_not_echoed(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.delenv("DEEPSEEK_API_KEY", raising=False)
    monkeypatch.delenv("MIMO_API_KEY", raising=False)
    env_path = tmp_path / ".env"
    env_path.write_text(
        "# 本机配置注释\nXHS_ACCESS_TOKEN=keep-token\nDEEPSEEK_API_KEY=old-key\n",
        encoding="utf-8",
    )
    settings = make_settings(tmp_path)
    app = create_app(settings)
    with TestClient(app) as client:
        page = client.get("/data")
        assert page.status_code == 200
        assert 'id="llmKeysForm"' in page.text
        assert "模型 API Key" in page.text
        assert 'id="llmKeyPrimary"' in page.text
        assert 'id="llmKeyFallback"' in page.text
        assert "old-key" not in page.text

        updated = client.post(
            "/api/settings/llm-keys",
            json={
                "primary_key": "sk-new-primary-secret",
                "fallback_key": "sk-new-fallback-secret",
                "clear_primary": False,
                "clear_fallback": False,
            },
        )
        assert updated.status_code == 200, updated.text
        assert "sk-new-primary-secret" not in updated.text
        assert "sk-new-fallback-secret" not in updated.text
        keys = {item["role"]: item for item in updated.json()["keys"]}
        assert keys["primary"]["configured"] is True
        assert keys["fallback"]["configured"] is True
        assert os.environ["DEEPSEEK_API_KEY"] == "sk-new-primary-secret"
        assert os.environ["MIMO_API_KEY"] == "sk-new-fallback-secret"
        # 立即生效：工作台状态与日志均不泄露明文
        home = client.get("/")
        assert home.status_code == 200
        assert "sk-new-primary-secret" not in home.text
        recent = json.dumps(app.state.orchestrator.logger.recent(50), ensure_ascii=False)
        assert "sk-new-primary-secret" not in recent
        assert "sk-new-fallback-secret" not in recent
        assert "llm_keys_updated" in recent
        content = env_path.read_text(encoding="utf-8")
        assert "# 本机配置注释" in content
        assert "XHS_ACCESS_TOKEN=keep-token" in content
        assert "DEEPSEEK_API_KEY=sk-new-primary-secret" in content
        assert "MIMO_API_KEY=sk-new-fallback-secret" in content

        page_after = client.get("/data")
        assert "sk-new-primary-secret" not in page_after.text
        assert "主模型 已配置" in page_after.text
        assert "备用模型 已配置" in page_after.text

        # 留空表示保持不变；只改备用 Key
        partial = client.post("/api/settings/llm-keys", json={"fallback_key": "sk-only-fallback"})
        assert partial.status_code == 200, partial.text
        assert os.environ["DEEPSEEK_API_KEY"] == "sk-new-primary-secret"
        assert os.environ["MIMO_API_KEY"] == "sk-only-fallback"

        # 清空主模型 Key，同时保留其他键
        cleared = client.post("/api/settings/llm-keys", json={"clear_primary": True})
        assert cleared.status_code == 200, cleared.text
        keys = {item["role"]: item for item in cleared.json()["keys"]}
        assert keys["primary"]["configured"] is False
        assert keys["fallback"]["configured"] is True
        assert "DEEPSEEK_API_KEY" not in os.environ
        content = env_path.read_text(encoding="utf-8")
        assert "DEEPSEEK_API_KEY" not in content
        assert "XHS_ACCESS_TOKEN=keep-token" in content
        assert "MIMO_API_KEY=sk-only-fallback" in content

        noop = client.post("/api/settings/llm-keys", json={})
        assert noop.status_code == 400
        assert "请填写新的 API Key" in noop.json()["detail"]
        bad = client.post(
            "/api/settings/llm-keys", json={"primary_key": "sk-bad\nINJECT=1"}
        )
        assert bad.status_code == 400
        assert "不能包含换行符" in bad.json()["detail"]


def test_update_env_file_quotes_special_values(tmp_path: Path) -> None:
    from xhs_insight.local_env import update_env_file

    env_path = tmp_path / "test.env"
    env_path.write_text("KEEP=1\n", encoding="utf-8")
    update_env_file(env_path, {"SPECIAL": "value with spaces#hash", "REMOVE": None, "KEEP": "2"})
    content = env_path.read_text(encoding="utf-8")
    assert "KEEP=2" in content
    assert 'SPECIAL="value with spaces#hash"' in content
    assert "REMOVE" not in content
