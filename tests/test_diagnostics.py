"""任务失败诊断建议与耗时分解测试。"""

from __future__ import annotations

from pathlib import Path

from fastapi.testclient import TestClient

from tests.conftest import make_settings
from xhs_insight.web.app import _diagnose_task, _format_duration_ms, _task_timings, create_app


def test_diagnose_task_maps_source_llm_and_status_findings() -> None:
    task = {
        "id": "task-1",
        "status": "partial_report",
        "llm_degraded": 1,
        "cancelled": False,
    }
    attempts = [
        {
            "outcome": "failed",
            "error_type": "AUTH_REQUIRED",
            "error_detail": "未登录",
        },
        {
            "outcome": "failed",
            "error_type": "AUTH_REQUIRED",
            "error_detail": "仍然未登录",
        },
        {
            "outcome": "skipped_breaker_open",
            "error_type": None,
            "error_detail": "熔断器处于 OPEN 状态",
        },
        {
            "outcome": "skipped_deadline",
            "error_type": "TIMEOUT",
            "error_detail": "预算不足",
        },
        {
            "outcome": "skipped_local_rate_limit",
            "error_type": "RATE_LIMITED",
            "error_detail": "本地限流",
        },
        {
            "outcome": "partial",
            "error_type": None,
            "error_detail": "insufficient; noise_high",
        },
    ]
    llm_calls = [
        {"status": "timeout", "error_detail": "模型响应超时"},
        {"status": "budget_exceeded", "error_detail": "输入 token 预算不足"},
        {"status": "invalid_output", "error_detail": "截断"},
        {"status": "ok", "error_detail": None},
    ]
    findings = _diagnose_task(task, attempts, llm_calls)
    codes = [item["code"] for item in findings]
    assert len(codes) == len(set(codes))
    assert codes == [
        "AUTH_REQUIRED",
        "BREAKER_OPEN",
        "DEADLINE",
        "RATE_LIMITED",
        "LOW_QUALITY",
        "LLM_DEGRADED",
        "LLM_FAILURE",
        "LLM_BUDGET",
        "LLM_INVALID_OUTPUT",
    ]
    by_code = {item["code"]: item for item in findings}
    assert "重新扫码登录" in by_code["AUTH_REQUIRED"]["detail"]
    assert by_code["AUTH_REQUIRED"]["link"] == "/health"
    assert "样本量未达门槛" in by_code["LOW_QUALITY"]["detail"]
    assert "噪声评论比例偏高" in by_code["LOW_QUALITY"]["detail"]
    assert by_code["LLM_DEGRADED"]["link"] == "/data"

    manual = _diagnose_task(
        {"id": "task-2", "status": "needs_manual_input", "llm_degraded": 0, "cancelled": False},
        [],
        [],
    )
    assert [item["code"] for item in manual] == ["MANUAL_IMPORT"]
    assert manual[0]["link"] == "/import?task_id=task-2"

    healthy = _diagnose_task(
        {"id": "task-3", "status": "report_ready", "llm_degraded": 0, "cancelled": False},
        [{"outcome": "success", "error_type": None, "error_detail": None}],
        [{"status": "ok"}],
    )
    assert healthy == []


def test_diagnose_task_maps_captcha_and_policy_blocked() -> None:
    attempts = [
        {
            "outcome": "failed",
            "error_type": "CAPTCHA_REQUIRED",
            "error_detail": "页面出现安全验证",
        },
        {
            "outcome": "failed",
            "error_type": "POLICY_BLOCKED",
            "error_detail": "访问限制 40362",
        },
    ]
    findings = _diagnose_task(
        {"id": "task-browser", "status": "collected", "llm_degraded": 0, "cancelled": False},
        attempts,
        [],
    )
    assert [item["code"] for item in findings] == ["CAPTCHA_REQUIRED", "POLICY_BLOCKED"]
    by_code = {item["code"]: item for item in findings}
    assert by_code["CAPTCHA_REQUIRED"]["title"] == "数据源触发验证码"
    assert by_code["CAPTCHA_REQUIRED"]["link"] == "/health"
    assert "手动重置" in by_code["CAPTCHA_REQUIRED"]["detail"]
    assert by_code["POLICY_BLOCKED"]["title"] == "平台策略拦截"
    assert by_code["POLICY_BLOCKED"]["link"] == "/health"


def test_format_duration_and_task_timings() -> None:
    assert _format_duration_ms(None) == "—"
    assert _format_duration_ms(250) == "0.25 秒"
    assert _format_duration_ms(2000) == "2 秒"
    assert _format_duration_ms(125_000) == "2 分 5 秒"

    timings = _task_timings(
        {"created_at": "2026-12-17T04:00:00Z", "finished_at": "2026-12-17T04:00:05Z"},
        [{"latency_ms": 1500}, {"latency_ms": 500}, {"latency_ms": None}],
        [{"latency_ms": 250}, {"latency_ms": 750}],
    )
    assert timings == {"total_ms": 5000, "collect_ms": 2000, "llm_ms": 1000}


def test_task_detail_renders_diagnostics_and_timing(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.delenv("DEEPSEEK_API_KEY", raising=False)
    settings = make_settings(tmp_path)
    app = create_app(settings)
    repo = app.state.repo
    repo.create_task(
        task_id="task-diag",
        keyword="宠物 出行",
        mode="run",
        status="failed",
        params_json="{}",
    )
    with app.state.db.transaction() as conn:
        conn.execute(
            "UPDATE tasks SET created_at = '2026-12-17T04:00:00Z' WHERE id = 'task-diag'"
        )
    repo.update_task(
        "task-diag",
        status="failed",
        error_summary="所有自动数据源均不可用",
        finished_at="2026-12-17T04:00:05Z",
    )
    repo.insert_attempt(
        task_id="task-diag",
        source_id="xpzouying_xhs",
        attempt_order=1,
        started_at="2026-12-17T04:00:00Z",
        finished_at="2026-12-17T04:00:01Z",
        outcome="failed",
        platform="xiaohongshu",
        error_type="AUTH_REQUIRED",
        error_detail="登录已失效",
        latency_ms=1500,
    )
    repo.insert_attempt(
        task_id="task-diag",
        source_id="weibo_free",
        attempt_order=2,
        started_at="2026-12-17T04:00:01Z",
        finished_at="2026-12-17T04:00:02Z",
        outcome="skipped_local_rate_limit",
        platform="weibo",
        error_type="RATE_LIMITED",
        error_detail="本地限流",
        latency_ms=500,
    )
    repo.insert_llm_call(
        task_id="task-diag",
        stage="extract",
        chunk_index=0,
        model="deepseek-flash",
        is_fallback=0,
        attempt=1,
        prompt_tokens=100,
        completion_tokens=0,
        latency_ms=250,
        status="timeout",
        error_detail="模型响应超时",
        created_at="2026-12-17T04:00:03Z",
    )

    with TestClient(app) as client:
        detail = client.get("/tasks/task-diag")
        assert detail.status_code == 200
        html = detail.text
        assert "失败原因诊断建议" in html
        assert "数据源需要登录" in html
        assert "触发限流" in html
        assert "LLM 调用存在失败" in html
        assert "重置限流" in html
        assert "任务总耗时" in html and "5 秒" in html
        assert "数据源尝试累计" in html and "2 秒" in html
        assert "LLM 调用累计" in html and "0.25 秒" in html

    healthy = repo.create_task(
        task_id="task-ok",
        keyword="宠物 出行",
        mode="run",
        status="report_ready",
        params_json="{}",
    )
    assert healthy["status"] == "report_ready"
    with TestClient(app) as client:
        ok_detail = client.get("/tasks/task-ok")
        assert ok_detail.status_code == 200
        assert "失败原因诊断建议" not in ok_detail.text
        assert "任务总耗时" in ok_detail.text


def test_task_detail_renders_browser_source_diagnostics(tmp_path, monkeypatch) -> None:
    monkeypatch.delenv("DEEPSEEK_API_KEY", raising=False)
    settings = make_settings(tmp_path)
    app = create_app(settings)
    repo = app.state.repo
    repo.create_task(
        task_id="task-browser-diag",
        keyword="人体工学椅",
        mode="collect",
        status="failed",
        params_json="{}",
    )
    repo.insert_attempt(
        task_id="task-browser-diag",
        source_id="douyin_free",
        attempt_order=1,
        started_at="2026-12-17T04:00:00Z",
        finished_at="2026-12-17T04:00:01Z",
        outcome="failed",
        platform="douyin",
        error_type="CAPTCHA_REQUIRED",
        error_detail="页面出现安全验证",
        latency_ms=1000,
    )
    repo.insert_attempt(
        task_id="task-browser-diag",
        source_id="zhihu_free",
        attempt_order=2,
        started_at="2026-12-17T04:00:01Z",
        finished_at="2026-12-17T04:00:02Z",
        outcome="failed",
        platform="zhihu",
        error_type="POLICY_BLOCKED",
        error_detail="访问限制 40362",
        latency_ms=1000,
    )
    with TestClient(app) as client:
        detail = client.get("/tasks/task-browser-diag")
        assert detail.status_code == 200
        html = detail.text
        assert "数据源触发验证码" in html
        assert "平台策略拦截" in html
        assert "/health" in html
