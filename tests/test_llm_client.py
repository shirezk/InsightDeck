import asyncio
import json
from datetime import datetime, timezone

import httpx
import pytest

from tests.conftest import make_runtime
from xhs_insight.config import (
    FallbackModelConfig,
    LLMConfig,
    ModelEndpointConfig,
    StageMaxTokensConfig,
    TemperatureConfig,
)
from xhs_insight.llm.client import (
    BudgetExhausted,
    LLMClient,
    LLMOutputError,
    LLMUnavailableError,
)
from xhs_insight.resilience.clock import FakeClock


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


def _repo_and_task(tmp_path):
    runtime = make_runtime(tmp_path)
    task = runtime.repo.create_task(
        task_id="task-llm", keyword="测试", mode="run", status="collected", params_json="{}"
    )
    return runtime.repo, task, runtime.clock


def _ok_response(content: str, prompt_tokens: int = 12, completion_tokens: int = 6) -> httpx.Response:
    return httpx.Response(
        200,
        json={
            "choices": [{"message": {"content": content}}],
            "usage": {"prompt_tokens": prompt_tokens, "completion_tokens": completion_tokens},
        },
    )


def test_complete_json_records_usage(tmp_path, monkeypatch) -> None:
    monkeypatch.setenv("TEST_LLM_KEY", "key")
    repo, _task, _clock = _repo_and_task(tmp_path)
    captured: list[dict] = []

    def handler(request: httpx.Request) -> httpx.Response:
        payload = json.loads(request.content)
        captured.append(payload)
        assert payload["response_format"] == {"type": "json_object"}
        return _ok_response('{"ok": true, "items": []}')

    client = LLMClient(
        task_id="task-llm",
        cfg=_llm_cfg(),
        repo=repo,
        clock=FakeClock(datetime(2026, 12, 16, 4, 0, tzinfo=timezone.utc)),
        http_transport=httpx.MockTransport(handler),
    )

    async def run():
        result = await client.complete_json(stage="extract", system="sys json", user="user json")
        await client.aclose()
        return result

    result = asyncio.run(run())
    assert result == {"ok": True, "items": []}
    calls = repo.list_llm_calls("task-llm")
    assert len(calls) == 1
    assert calls[0]["status"] == "ok"
    assert calls[0]["model"] == "fake-model"
    assert calls[0]["prompt_tokens"] == 12
    assert calls[0]["completion_tokens"] == 6
    assert client.budget.calls == 1 and client.budget.prompt_tokens == 12


def test_invalid_json_records_invalid_output(tmp_path, monkeypatch) -> None:
    monkeypatch.setenv("TEST_LLM_KEY", "key")
    repo, _task, _clock = _repo_and_task(tmp_path)
    transport = httpx.MockTransport(lambda request: _ok_response("this is not json"))
    client = LLMClient(
        task_id="task-llm",
        cfg=_llm_cfg(),
        repo=repo,
        clock=FakeClock(),
        http_transport=transport,
    )

    async def run():
        with pytest.raises(LLMOutputError):
            await client.complete_json(stage="extract", system="s", user="u json")
        await client.aclose()

    asyncio.run(run())
    calls = repo.list_llm_calls("task-llm")
    assert calls[-1]["status"] == "invalid_output"
    assert client.budget.completion_tokens == 6


def test_finish_reason_length_marks_output_truncated(tmp_path, monkeypatch) -> None:
    monkeypatch.setenv("TEST_LLM_KEY", "key")
    repo, _task, _clock = _repo_and_task(tmp_path)

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json={
                "choices": [
                    {"message": {"content": '{"partial": '}, "finish_reason": "length"}
                ],
                "usage": {"prompt_tokens": 20, "completion_tokens": 100},
            },
        )

    client = LLMClient(
        task_id="task-llm",
        cfg=_llm_cfg(),
        repo=repo,
        clock=FakeClock(),
        http_transport=httpx.MockTransport(handler),
    )

    async def run():
        with pytest.raises(LLMOutputError) as exc_info:
            await client.complete_json(stage="cluster", system="s", user="u json")
        await client.aclose()
        return exc_info.value

    error = asyncio.run(run())
    assert error.truncated is True
    assert "finish_reason=length" in error.message


def test_primary_retry_then_fallback_is_sticky(tmp_path, monkeypatch) -> None:
    monkeypatch.setenv("TEST_LLM_KEY", "key")
    monkeypatch.setenv("TEST_FB_KEY", "fb-key")
    repo, _task, _clock = _repo_and_task(tmp_path)
    seen_models: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        payload = json.loads(request.content)
        seen_models.append(payload["model"])
        if payload["model"] == "fake-model":
            return httpx.Response(500, text="upstream error")
        return _ok_response('{"ok": true}')

    cfg = _llm_cfg(
        max_calls=6,
        fallback=FallbackModelConfig(
            enabled=True, model="fallback-model", base_url="https://fb.local", api_key_env="TEST_FB_KEY"
        ),
    )
    client = LLMClient(
        task_id="task-llm",
        cfg=cfg,
        repo=repo,
        clock=FakeClock(),
        http_transport=httpx.MockTransport(handler),
    )

    async def run():
        first = await client.complete_json(stage="extract", system="s", user="u json")
        second = await client.complete_json(stage="cluster", system="s", user="u json")
        await client.aclose()
        return first, second

    first, second = asyncio.run(run())
    assert first == {"ok": True} and second == {"ok": True}
    # 主模型首次 + 1 次重试，然后切换备用并保持
    assert seen_models == ["fake-model", "fake-model", "fallback-model", "fallback-model"]
    assert client.budget.fallback_used is True
    calls = repo.list_llm_calls("task-llm")
    assert [c["status"] for c in calls] == ["http_error", "http_error", "ok", "ok"]
    assert calls[2]["is_fallback"] == 1 and calls[3]["is_fallback"] == 1


def test_missing_api_key_raises_unavailable(tmp_path, monkeypatch) -> None:
    monkeypatch.delenv("TEST_LLM_KEY", raising=False)
    repo, _task, _clock = _repo_and_task(tmp_path)
    client = LLMClient(
        task_id="task-llm",
        cfg=_llm_cfg(),
        repo=repo,
        clock=FakeClock(),
        http_transport=httpx.MockTransport(lambda request: _ok_response('{"ok": true}')),
    )

    async def run():
        with pytest.raises(LLMUnavailableError):
            await client.complete_json(stage="extract", system="s", user="u json")
        await client.aclose()

    asyncio.run(run())
    assert repo.list_llm_calls("task-llm") == []


def test_budget_caps_calls_and_hydrates_from_database(tmp_path, monkeypatch) -> None:
    monkeypatch.setenv("TEST_LLM_KEY", "key")
    repo, _task, _clock = _repo_and_task(tmp_path)
    cfg = _llm_cfg(max_calls=1)
    transport = httpx.MockTransport(lambda request: _ok_response('{"ok": true}'))
    client = LLMClient(task_id="task-llm", cfg=cfg, repo=repo, clock=FakeClock(), http_transport=transport)

    async def run_first():
        await client.complete_json(stage="extract", system="s", user="u json")
        with pytest.raises(BudgetExhausted):
            await client.complete_json(stage="cluster", system="s", user="u json")
        await client.aclose()

    asyncio.run(run_first())
    statuses = [c["status"] for c in repo.list_llm_calls("task-llm")]
    assert statuses == ["ok", "budget_exceeded"]

    # 新客户端恢复本任务累计调用次数后，第一次调用即被拦截
    client2 = LLMClient(task_id="task-llm", cfg=cfg, repo=repo, clock=FakeClock(), http_transport=transport)

    async def run_second():
        with pytest.raises(BudgetExhausted):
            await client2.complete_json(stage="report", system="s", user="u json")
        await client2.aclose()

    asyncio.run(run_second())
    assert client2.budget.calls == 1
