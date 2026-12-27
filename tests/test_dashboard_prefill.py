"""概览页参数模板预填测试：从历史任务与订阅规则载入平台、配额与采集上限。"""

from __future__ import annotations

import json
import re
from pathlib import Path

from fastapi.testclient import TestClient

from tests.conftest import make_settings
from xhs_insight.models import CollectRequest, PlatformQuota
from xhs_insight.web.app import create_app


def _checked(text: str, value: str) -> bool:
    return re.search(rf'value="{re.escape(value)}"[^>]*\bchecked\b', text, re.S) is not None


def _input_value(text: str, element_id: str) -> str | None:
    match = re.search(rf'id="{re.escape(element_id)}"[^>]*value="([^"]*)"', text, re.S)
    return match.group(1) if match else None


def _quota_value(text: str, platform: str, field: str) -> str | None:
    pattern = (
        rf'data-quota-platform="{re.escape(platform)}" data-quota-field="{re.escape(field)}"'
        rf'[^>]*value="([^"]*)"'
    )
    match = re.search(pattern, text, re.S)
    return match.group(1) if match else None


def test_dashboard_prefills_from_task_and_watch_rule(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.delenv("DEEPSEEK_API_KEY", raising=False)
    settings = make_settings(tmp_path)
    app = create_app(settings)
    repo = app.state.repo
    request = CollectRequest(
        keyword="宠物 出行",
        max_notes=45,
        max_total_comments=300,
        max_comments_per_note=20,
        refresh=False,
        demo_mode=False,
        platforms=["xiaohongshu", "bilibili"],
        platform_quotas={
            "xiaohongshu": PlatformQuota(
                max_notes=25, max_comments_per_note=12, min_quality_score=70
            ),
            "bilibili": PlatformQuota(max_notes=15),
        },
    )
    task = app.state.orchestrator.prepare_task(request, mode="run")
    rule = repo.create_watch_rule(
        rule_id="rule-template",
        name="露营观察",
        keyword="露营 装备",
        params_json=json.dumps(
            {
                "max_notes": 22,
                "max_total_comments": 120,
                "max_comments_per_note": 8,
                "platforms": ["weibo"],
                "platform_quotas": {
                    "weibo": {"max_notes": 11, "min_quality_score": 65}
                },
                "demo_mode": False,
                "mode": "run",
            },
            ensure_ascii=False,
        ),
        interval_minutes=1440,
        enabled=True,
        next_run_at="2099-01-01T00:00:00Z",
    )
    with TestClient(app) as client:
        default_page = client.get("/")
        assert default_page.status_code == 200
        assert not _checked(default_page.text, "bilibili")
        assert _checked(default_page.text, "xiaohongshu")
        assert _input_value(default_page.text, "maxNotes") == "30"
        assert 'id="templateHint"' in default_page.text
        assert "当前模板：" in default_page.text
        assert "data-template-prefill" not in default_page.text

        # 从历史任务载入参数模板
        task_page = client.get(f"/?template_task={task['id']}")
        assert task_page.status_code == 200
        assert 'id="templateHint"' in task_page.text
        assert "已载入 任务 " in task_page.text
        assert "的参数模板" in task_page.text
        assert 'value="宠物 出行"' in task_page.text
        assert _input_value(task_page.text, "maxNotes") == "45"
        assert _input_value(task_page.text, "maxTotalComments") == "300"
        assert _input_value(task_page.text, "maxCommentsPerNote") == "20"
        assert _checked(task_page.text, "xiaohongshu")
        assert _checked(task_page.text, "bilibili")
        assert not _checked(task_page.text, "weibo")
        assert _quota_value(task_page.text, "xiaohongshu", "max_notes") == "25"
        assert _quota_value(task_page.text, "xiaohongshu", "max_comments_per_note") == "12"
        assert _quota_value(task_page.text, "xiaohongshu", "min_quality_score") == "70.0"
        assert _quota_value(task_page.text, "bilibili", "max_notes") == "15"
        # 模板任务不是演示模式，即使未配置 LLM Key 也不应自动勾选演示模式
        assert re.search(r'id="demoMode"[^>]*checked', task_page.text) is None

        # 从订阅规则载入参数模板
        rule_page = client.get(f"/?template_rule={rule['id']}")
        assert rule_page.status_code == 200
        assert "已载入 订阅规则「露营观察」 的参数模板" in rule_page.text
        assert 'value="露营 装备"' in rule_page.text
        assert _input_value(rule_page.text, "maxNotes") == "22"
        assert _input_value(rule_page.text, "maxTotalComments") == "120"
        assert _input_value(rule_page.text, "maxCommentsPerNote") == "8"
        assert _checked(rule_page.text, "weibo")
        assert not _checked(rule_page.text, "bilibili")
        assert _quota_value(rule_page.text, "weibo", "max_notes") == "11"
        assert _quota_value(rule_page.text, "weibo", "min_quality_score") == "65"

        # 模板不存在时回退默认值并保留纯关键词预填
        fallback = client.get("/?template_task=missing", params={"keyword": "独立开发 推广"})
        assert fallback.status_code == 200
        assert 'id="templateHint"' in fallback.text
        assert "data-template-prefill" not in fallback.text
        assert 'value="独立开发 推广"' in fallback.text
        assert _input_value(fallback.text, "maxNotes") == "30"
        assert _checked(fallback.text, "xiaohongshu")

        # 其他页面提供模板入口
        assert f"/?template_task={task['id']}" in client.get(f"/tasks/{task['id']}").text
        assert f"/?template_rule={rule['id']}" in client.get("/watch").text
        keywords_page = client.get("/keywords")
        assert f"/?template_task={task['id']}" in keywords_page.text
        # 仅有订阅、没有任务的规则关键词保留纯关键词入口
        assert "/?keyword=" in keywords_page.text
