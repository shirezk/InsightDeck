"""LLM 成本估算：配置、调用记录与页面展示测试。"""

from __future__ import annotations

import asyncio
import json
from datetime import datetime, timezone
from pathlib import Path

import httpx
import pytest
from fastapi.testclient import TestClient

from tests.conftest import make_runtime, make_settings
from xhs_insight.config import (
    FallbackModelConfig,
    LLMConfig,
    LLMPricingConfig,
    ModelEndpointConfig,
    ModelPriceConfig,
    StageMaxTokensConfig,
    TemperatureConfig,
)
from xhs_insight.llm.client import LLMClient
from xhs_insight.resilience.clock import FakeClock
from xhs_insight.web.app import create_app


def _llm_cfg(**overrides) -> LLMConfig:
    data = dict(
        primary=ModelEndpointConfig(
            model="fake-model", base_url="https://llm.local", api_key_env="TEST_LLM_KEY"
        ),
        fallback=FallbackModelConfig(
            enabled=False, model="fallback-model", base_url="", api_key_env="TEST_FB_KEY"
        ),
        timeout_s=5.0,
        max_retries=1,
        input_token_budget=10000,
        output_token_budget=1000,
        max_calls=3,
        max_repairs=1,
        temperature=TemperatureConfig(),
        stage_max_tokens=StageMaxTokensConfig(),
    )
    data.update(overrides)
    return LLMConfig(**data)


def _ok_response(content: str, prompt_tokens: int = 1000, completion_tokens: int = 500) -> httpx.Response:
    return httpx.Response(
        200,
        json={
            "choices": [{"message": {"content": content}}],
            "usage": {"prompt_tokens": prompt_tokens, "completion_tokens": completion_tokens},
        },
    )


def test_pricing_config_estimate_and_budget_upper_bound(tmp_path: Path) -> None:
    pricing = LLMPricingConfig(input_per_million=2.0, output_per_million=8.0)
    assert pricing.configured() is True
    assert pricing.estimate("deepseek-flash", 1_000_000, 500_000) == 6.0
    assert pricing.estimate("any-model", 1_000, 1_000) == pytest.approx(0.01)
    assert pricing.budget_upper_bound(60_000, 40_000, "deepseek-flash") == pytest.approx(0.44)

    override = LLMPricingConfig(
        currency="USD",
        models={"deepseek-flash": ModelPriceConfig(input_per_million=1, output_per_million=2)},
    )
    assert override.configured() is True
    assert override.estimate("deepseek-flash", 1_000_000, 1_000_000) == 3.0
    assert override.rate_for("other-model") is None
    assert override.estimate("other-model", 100, 100) is None
    assert LLMPricingConfig().configured() is False

    settings = make_settings(
        tmp_path,
        llm={"pricing": {"currency": "CNY", "input_per_million": 2.0, "output_per_million": 8.0}},
    )
    assert settings.llm.pricing is not None
    assert settings.llm.pricing.configured() is True
    assert settings.llm.pricing.estimate("fake-model", 1000, 500) == 0.006


def test_llm_client_records_cost_estimate_when_pricing_configured(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setenv("TEST_LLM_KEY", "key")
    runtime = make_runtime(tmp_path)
    runtime.repo.create_task(
        task_id="task-cost", keyword="测试", mode="run", status="collected", params_json="{}"
    )
    clock = FakeClock(datetime(2026, 12, 16, 4, 0, tzinfo=timezone.utc))
    pricing = LLMPricingConfig(input_per_million=2.0, output_per_million=8.0)
    client = LLMClient(
        task_id="task-cost",
        cfg=_llm_cfg(pricing=pricing),
        repo=runtime.repo,
        clock=clock,
        http_transport=httpx.MockTransport(lambda request: _ok_response('{"ok": true}')),
    )

    async def run() -> None:
        await client.complete_json(stage="extract", system="sys json", user="user json")
        await client.aclose()

    asyncio.run(run())
    calls = runtime.repo.list_llm_calls("task-cost")
    assert len(calls) == 1
    # 1000 × 2/百万 + 500 × 8/百万 = 0.006
    assert calls[0]["cost_estimate"] == pytest.approx(0.006)
    usage = runtime.repo.llm_usage("task-cost")
    assert usage["cost_estimate"] == pytest.approx(0.006)

    # 未配置单价时只记录 token，不写费用
    runtime.repo.create_task(
        task_id="task-no-cost", keyword="测试", mode="run", status="collected", params_json="{}"
    )
    plain = LLMClient(
        task_id="task-no-cost",
        cfg=_llm_cfg(),
        repo=runtime.repo,
        clock=clock,
        http_transport=httpx.MockTransport(lambda request: _ok_response('{"ok": true}')),
    )

    async def run_plain() -> None:
        await plain.complete_json(stage="extract", system="sys", user="user")
        await plain.aclose()

    asyncio.run(run_plain())
    plain_calls = runtime.repo.list_llm_calls("task-no-cost")
    assert plain_calls[0]["cost_estimate"] is None
    assert runtime.repo.llm_usage("task-no-cost")["cost_estimate"] == 0


def test_tiered_pricing_period_and_cache_estimate() -> None:
    pricing = LLMPricingConfig(source="deepseek_official", currency="CNY")
    assert pricing.configured() is True
    # 2026-12-21 周一；09:00-12:00、14:00-18:00 为高峰，其余为空闲
    assert pricing.period_for("2026-12-21T09:00:00+08:00") == "peak"
    assert pricing.period_for("2026-12-21T11:59:00+08:00") == "peak"
    assert pricing.period_for("2026-12-21T12:00:00+08:00") == "off_peak"
    assert pricing.period_for("2026-12-21T14:00:00+08:00") == "peak"
    assert pricing.period_for("2026-12-21T18:00:00+08:00") == "off_peak"
    assert pricing.period_for("2026-12-26T10:00:00+08:00") == "off_peak"  # 周六
    holiday = LLMPricingConfig(source="deepseek_official", holidays=["2026-12-21"])
    assert holiday.period_for("2026-12-21T10:00:00+08:00") == "off_peak"

    peak = pricing.estimate_details(
        "deepseek-flash",
        cache_hit_tokens=1_000_000,
        cache_miss_tokens=1_000_000,
        completion_tokens=1_000_000,
        period="peak",
    )
    assert peak is not None
    assert peak["cost"] == pytest.approx(0.04 + 2.0 + 8.0)
    off = pricing.estimate_details(
        "deepseek-v4-pro",
        cache_hit_tokens=1_000_000,
        cache_miss_tokens=1_000_000,
        completion_tokens=1_000_000,
        period="off_peak",
    )
    assert off is not None
    assert off["cost"] == pytest.approx(0.15 + 4.5 + 13.5)


def test_llm_client_records_cache_tokens_period_and_tiered_cost(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setenv("TEST_LLM_KEY", "key")
    runtime = make_runtime(tmp_path)
    runtime.repo.create_task(
        task_id="task-tier", keyword="测试", mode="run", status="collected", params_json="{}"
    )
    clock = FakeClock(datetime(2026, 12, 21, 2, 0, tzinfo=timezone.utc))  # 北京 10:00 周一高峰
    pricing = LLMPricingConfig(source="deepseek_official")
    client = LLMClient(
        task_id="task-tier",
        cfg=_llm_cfg(
            primary=ModelEndpointConfig(
                model="deepseek-flash", base_url="https://llm.local", api_key_env="TEST_LLM_KEY"
            ),
            pricing=pricing,
        ),
        repo=runtime.repo,
        clock=clock,
        http_transport=httpx.MockTransport(
            lambda request: httpx.Response(
                200,
                json={
                    "choices": [{"message": {"content": '{"ok": true}'}}],
                    "usage": {
                        "prompt_tokens": 1000,
                        "completion_tokens": 500,
                        "prompt_cache_hit_tokens": 600,
                        "prompt_cache_miss_tokens": 400,
                    },
                },
            )
        ),
    )

    async def run() -> None:
        await client.complete_json(stage="extract", system="sys json", user="user json")
        await client.aclose()

    asyncio.run(run())
    call = runtime.repo.list_llm_calls("task-tier")[0]
    assert call["cache_hit_tokens"] == 600
    assert call["cache_miss_tokens"] == 400
    assert call["pricing_period"] == "peak"
    expected = (600 * 0.04 + 400 * 2.0 + 500 * 8.0) / 1_000_000
    assert call["cost_estimate"] == pytest.approx(expected)
    snapshot = json.loads(call["pricing_snapshot_json"])
    assert snapshot["period"] == "peak"
    assert snapshot["unit_prices"]["input_cache_hit"] == pytest.approx(0.04)
    usage = runtime.repo.llm_usage("task-tier")
    assert usage["cache_hit_tokens"] == 600
    assert usage["cache_miss_tokens"] == 400


def test_usage_and_task_pages_show_estimated_cost(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.delenv("DEEPSEEK_API_KEY", raising=False)
    clock = FakeClock(datetime(2026, 12, 17, 5, 0, tzinfo=timezone.utc))
    settings = make_settings(
        tmp_path,
        llm={"pricing": {"currency": "CNY", "input_per_million": 2.0, "output_per_million": 8.0}},
    )
    app = create_app(settings, clock=clock)
    app.state.repo.create_task(
        task_id="task-cost", keyword="宠物 出行", mode="run", status="collected", params_json="{}"
    )
    app.state.repo.insert_llm_call(
        task_id="task-cost",
        stage="extract",
        chunk_index=0,
        model="deepseek-flash",
        is_fallback=0,
        attempt=1,
        prompt_tokens=1000,
        completion_tokens=500,
        latency_ms=120,
        status="ok",
        cost_estimate=0.0123,
        created_at="2026-12-17T04:00:00Z",
    )
    usage = app.state.repo.usage_summary(14, clock.now())
    assert usage["totals"]["cost_estimate"] == pytest.approx(0.0123)
    assert usage["models"][0]["cost_estimate"] == pytest.approx(0.0123)
    assert usage["days"][0]["cost_estimate"] == pytest.approx(0.0123)

    with TestClient(app) as client:
        usage_page = client.get("/usage")
        assert usage_page.status_code == 200
        assert "预估费用" in usage_page.text
        assert "CNY 0.0123" in usage_page.text
        assert "费用按配置的模型单价" in usage_page.text

        detail = client.get("/tasks/task-cost")
        assert detail.status_code == 200
        assert "预估费用" in detail.text
        assert "CNY 0.0123" in detail.text

        data_page = client.get("/data")
        assert data_page.status_code == 200
        assert "模型单价（费用估算）" in data_page.text
        assert "CNY/百万 token" in data_page.text
        assert "统一单价 输入 2.0 / 输出 8.0" in data_page.text

        home = client.get("/")
        assert home.status_code == 200
        assert 'data-llm-cost-upper="CNY 0.6000"' in home.text


def test_usage_page_reports_pricing_not_configured(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.delenv("DEEPSEEK_API_KEY", raising=False)
    settings = make_settings(tmp_path)
    app = create_app(settings)
    app.state.repo.create_task(
        task_id="task-plain", keyword="宠物 出行", mode="run", status="collected", params_json="{}"
    )
    with TestClient(app) as client:
        usage_page = client.get("/usage")
        assert usage_page.status_code == 200
        assert "当前未配置模型单价" in usage_page.text
        detail = client.get("/tasks/task-plain")
        assert detail.status_code == 200
        assert "未配置模型单价" in detail.text
        data_page = client.get("/data")
        assert "未配置（仅统计 token，不计算费用）" in data_page.text
        home = client.get("/")
        assert 'data-llm-cost-upper=""' in home.text
