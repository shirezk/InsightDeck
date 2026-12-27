"""健康页熔断、限流与采集预算配置测试。"""

from __future__ import annotations

from pathlib import Path

from fastapi.testclient import TestClient

from tests.conftest import make_settings
from xhs_insight.web.app import create_app

PAYLOAD = {
    "max_requests_per_minute": 30,
    "max_requests_per_hour": 300,
    "max_requests_per_day": 1000,
    "min_interval_ms": 500,
    "max_random_delay_ms": 200,
    "task_deadline_s": 600,
    "source_deadline_s": 300,
    "failure_threshold": 5,
    "failure_window": 10,
    "failure_window_s": 120,
    "open_duration_s": 60,
    "open_duration_rate_limit_s": 120,
    "open_duration_auth_s": 600,
    "success_threshold": 3,
}


def test_resilience_settings_update_and_persist(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.delenv("DEEPSEEK_API_KEY", raising=False)
    settings = make_settings(tmp_path)
    app = create_app(settings)
    with TestClient(app) as client:
        page = client.get("/health")
        assert page.status_code == 200
        assert 'id="resilienceForm"' in page.text
        assert "熔断、限流与采集预算" in page.text

        updated = client.post("/api/settings/resilience", json=PAYLOAD)
        assert updated.status_code == 200, updated.text
        assert updated.json()["settings"]["max_requests_per_minute"] == 30
        rate_cfg = settings.resilience.rate_limit.per_source
        assert rate_cfg.max_requests_per_minute == 30
        assert rate_cfg.max_requests_per_hour == 300
        assert rate_cfg.max_requests_per_day == 1000
        assert rate_cfg.min_interval_ms == 500
        assert rate_cfg.max_random_delay_ms == 200
        assert settings.resilience.task_deadline_s == 600.0
        assert settings.resilience.source_deadline_s == 300.0
        assert settings.resilience.breaker.failure_threshold == 5
        assert settings.resilience.breaker.open_duration_auth_s == 600
        assert settings.resilience.breaker.success_threshold == 3
        # 运行中的限流器与熔断器共享同一配置引用，应立即生效
        assert app.state.orchestrator.rate_limiter.cfg.max_requests_per_minute == 30
        assert app.state.orchestrator.breaker.cfg.failure_threshold == 5

        page_after = client.get("/health")
        assert 'value="30"' in page_after.text
        assert 'value="600"' in page_after.text

        invalid_deadline = client.post(
            "/api/settings/resilience", json={**PAYLOAD, "source_deadline_s": 9000}
        )
        assert invalid_deadline.status_code == 400
        assert "不能大于" in invalid_deadline.json()["detail"]
        out_of_range = client.post(
            "/api/settings/resilience", json={**PAYLOAD, "max_requests_per_minute": 0}
        )
        assert out_of_range.status_code == 422

    reloaded_settings = make_settings(tmp_path)
    create_app(reloaded_settings)
    rate_cfg = reloaded_settings.resilience.rate_limit.per_source
    assert rate_cfg.max_requests_per_minute == 30
    assert rate_cfg.max_requests_per_day == 1000
    assert rate_cfg.min_interval_ms == 500
    assert reloaded_settings.resilience.task_deadline_s == 600.0
    assert reloaded_settings.resilience.source_deadline_s == 300.0
    assert reloaded_settings.resilience.breaker.failure_threshold == 5
    assert reloaded_settings.resilience.breaker.open_duration_auth_s == 600
