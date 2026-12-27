"""数据页模型与预算配置：即时生效、校验、持久化与密钥不回显。"""

from __future__ import annotations

from pathlib import Path

from fastapi.testclient import TestClient

from tests.conftest import make_settings
from xhs_insight.web.app import create_app

LLM_PAYLOAD = {
    "primary_model": "custom-model",
    "fallback_enabled": True,
    "fallback_model": "custom-fallback",
    "timeout_s": 45,
    "max_retries": 3,
    "input_token_budget": 80000,
    "output_token_budget": 50000,
    "max_calls": 16,
    "max_extract_chunks": 6,
    "chunk_token_budget": 5000,
    "max_note_chars": 6000,
    "corpus_max_comments_per_note": 12,
    "max_repairs": 1,
    "min_evidence_keep_ratio": 0.6,
    "temperature": {"extract": 0.1, "cluster": 0.25, "report": 0.4},
    "stage_max_tokens": {"extract": 9000, "cluster": 7000, "report": 3500, "repair": 4500},
    "pricing_currency": "USD",
    "pricing_input_per_million": 1.5,
    "pricing_output_per_million": 4.5,
}


def test_llm_settings_update_live_and_persist(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setenv("DEEPSEEK_API_KEY", "sk-secret-primary-value")
    monkeypatch.setenv("MIMO_API_KEY", "sk-secret-fallback-value")
    settings = make_settings(tmp_path)
    app = create_app(settings)
    with TestClient(app) as client:
        page = client.get("/data")
        assert page.status_code == 200
        assert 'id="llmForm"' in page.text
        assert "模型与预算配置" in page.text
        assert 'id="llmSubmit"' in page.text
        # 数字字段不能被 HTML5 step 校验拦截默认值（如 min=256 与 step=100 不兼容）
        assert 'id="llmMaxExtract" min="256" max="100000" step="1"' in page.text
        assert 'id="llmChunkBudget" min="500" max="200000" step="1"' in page.text
        assert 'id="llmMaxCommentsPerNote" min="0" max="2000" step="1"' in page.text
        assert "分块是怎么分的" in page.text and "分块后做什么" in page.text
        assert "每篇笔记最多带入多少条高赞有效评论" in page.text
        assert "单个任务最多调用模型的总次数" in page.text
        assert 'value="deepseek-flash"' in page.text
        assert "sk-secret-primary-value" not in page.text
        assert "sk-secret-fallback-value" not in page.text

        updated = client.post("/api/settings/llm", json=LLM_PAYLOAD)
        assert updated.status_code == 200, updated.text
        body = updated.json()
        assert body["settings"]["primary_model"] == "custom-model"
        assert body["pricing_configured"] is True
        assert "sk-secret" not in updated.text

        llm = settings.llm
        assert llm.primary.model == "custom-model"
        # 服务地址与 API Key 环境变量保持配置来源，不被页面覆盖
        assert llm.primary.base_url == "https://api.deepseek.com"
        assert llm.primary.api_key_env == "DEEPSEEK_API_KEY"
        assert llm.fallback.enabled is True
        assert llm.fallback.model == "custom-fallback"
        assert llm.fallback.api_key_env == "MIMO_API_KEY"
        assert llm.timeout_s == 45.0
        assert llm.max_retries == 3
        assert llm.input_token_budget == 80000
        assert llm.output_token_budget == 50000
        assert llm.max_calls == 16
        assert llm.max_extract_chunks == 6
        assert llm.chunk_token_budget == 5000
        assert llm.max_note_chars == 6000
        assert llm.corpus_max_comments_per_note == 12
        assert llm.max_repairs == 1
        assert llm.min_evidence_keep_ratio == 0.6
        assert llm.temperature.extract == 0.1
        assert llm.temperature.cluster == 0.25
        assert llm.temperature.report == 0.4
        assert llm.stage_max_tokens.extract == 9000
        assert llm.stage_max_tokens.cluster == 7000
        assert llm.stage_max_tokens.report == 3500
        assert llm.stage_max_tokens.repair == 4500
        assert llm.pricing is not None
        assert llm.pricing.currency == "USD"
        assert llm.pricing.estimate("custom-model", 1_000_000, 1_000_000) == 6.0
        # 运行中的 orchestrator 共享同一份 settings，后续分析立即使用新配置
        assert app.state.orchestrator.settings.llm.primary.model == "custom-model"
        assert app.state.orchestrator.settings.llm.max_calls == 16

        page_after = client.get("/data")
        assert 'value="custom-model"' in page_after.text
        assert 'value="custom-fallback"' in page_after.text
        assert 'value="USD"' in page_after.text
        assert 'id="llmMaxCommentsPerNote" min="0" max="2000" step="1" value="12"' in page_after.text
        assert 'value="1.5"' in page_after.text
        assert 'value="4.5"' in page_after.text

        # 校验失败不应污染运行中的配置
        blank_model = client.post("/api/settings/llm", json={**LLM_PAYLOAD, "primary_model": "   "})
        assert blank_model.status_code == 400
        assert "主模型名称不能为空" in blank_model.json()["detail"]
        no_fallback_model = client.post(
            "/api/settings/llm", json={**LLM_PAYLOAD, "fallback_enabled": True, "fallback_model": " "}
        )
        assert no_fallback_model.status_code == 400
        assert "备用模型名称" in no_fallback_model.json()["detail"]
        single_price = client.post(
            "/api/settings/llm",
            json={**LLM_PAYLOAD, "pricing_input_per_million": 2.0, "pricing_output_per_million": None},
        )
        assert single_price.status_code == 400
        assert "同时填写或同时留空" in single_price.json()["detail"]
        chunk_too_large = client.post(
            "/api/settings/llm",
            json={**LLM_PAYLOAD, "input_token_budget": 4000, "chunk_token_budget": 5000},
        )
        assert chunk_too_large.status_code == 400
        assert "单块 token 预算" in chunk_too_large.json()["detail"]
        out_of_range = client.post("/api/settings/llm", json={**LLM_PAYLOAD, "max_calls": 0})
        assert out_of_range.status_code == 422
        assert settings.llm.primary.model == "custom-model"
        assert settings.llm.max_calls == 16
        assert settings.llm.pricing is not None

    reloaded = make_settings(tmp_path)
    create_app(reloaded)
    llm = reloaded.llm
    assert llm.primary.model == "custom-model"
    assert llm.fallback.enabled is True
    assert llm.fallback.model == "custom-fallback"
    assert llm.input_token_budget == 80000
    assert llm.output_token_budget == 50000
    assert llm.max_calls == 16
    assert llm.stage_max_tokens.extract == 9000
    assert llm.pricing is not None
    assert llm.pricing.currency == "USD"
    assert llm.pricing.estimate("custom-model", 1_000_000, 1_000_000) == 6.0


def test_llm_settings_clear_pricing_and_keep_model_price_overrides(
    tmp_path: Path, monkeypatch
) -> None:
    monkeypatch.delenv("DEEPSEEK_API_KEY", raising=False)
    settings = make_settings(
        tmp_path,
        llm={
            "pricing": {
                "currency": "CNY",
                "input_per_million": 2.0,
                "output_per_million": 8.0,
                "models": {
                    "deepseek-flash": {
                        "input_per_million": 1.0,
                        "output_per_million": 2.0,
                    }
                },
            }
        },
    )
    app = create_app(settings)
    with TestClient(app) as client:
        page = client.get("/data")
        assert "按模型覆盖 deepseek-flash" in page.text
        assert 'value="2.0"' in page.text

        cleared = client.post(
            "/api/settings/llm",
            json={
                **LLM_PAYLOAD,
                "fallback_enabled": False,
                "pricing_currency": "USD",
                "pricing_input_per_million": None,
                "pricing_output_per_million": None,
            },
        )
        assert cleared.status_code == 200, cleared.text
        # 统一单价被清空，但文件中的按模型覆盖保留
        assert cleared.json()["pricing_configured"] is True
        assert settings.llm.pricing is not None
        assert settings.llm.pricing.currency == "USD"
        assert settings.llm.pricing.input_per_million is None
        assert settings.llm.pricing.estimate("deepseek-flash", 1_000_000, 1_000_000) == 3.0
        assert settings.llm.pricing.estimate("custom-model", 1000, 500) is None
        assert client.get("/usage").status_code == 200

    reloaded = make_settings(
        tmp_path,
        llm={
            "pricing": {
                "currency": "CNY",
                "input_per_million": 2.0,
                "output_per_million": 8.0,
                "models": {
                    "deepseek-flash": {
                        "input_per_million": 1.0,
                        "output_per_million": 2.0,
                    }
                },
            }
        },
    )
    create_app(reloaded)
    assert reloaded.llm.primary.model == "custom-model"
    assert reloaded.llm.pricing is not None
    assert reloaded.llm.pricing.currency == "USD"
    assert reloaded.llm.pricing.input_per_million is None
    assert reloaded.llm.pricing.estimate("deepseek-flash", 1_000_000, 1_000_000) == 3.0


def test_llm_settings_can_clear_pricing_entirely(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.delenv("DEEPSEEK_API_KEY", raising=False)
    settings = make_settings(
        tmp_path,
        llm={"pricing": {"currency": "CNY", "input_per_million": 2.0, "output_per_million": 8.0}},
    )
    app = create_app(settings)
    with TestClient(app) as client:
        cleared = client.post(
            "/api/settings/llm",
            json={
                **LLM_PAYLOAD,
                "pricing_input_per_million": None,
                "pricing_output_per_million": None,
            },
        )
        assert cleared.status_code == 200, cleared.text
        assert cleared.json()["pricing_configured"] is False
        assert settings.llm.pricing is None
        page = client.get("/data")
        assert "未配置（仅统计 token，不计算费用）" in page.text

    reloaded = make_settings(
        tmp_path,
        llm={"pricing": {"currency": "CNY", "input_per_million": 2.0, "output_per_million": 8.0}},
    )
    create_app(reloaded)
    assert reloaded.llm.pricing is None
