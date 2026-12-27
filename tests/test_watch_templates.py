"""订阅规则模板扩展测试：template_id/params 校验、调度运行记录、监控对比与 /watch 页面。"""

from __future__ import annotations

import asyncio
import json
import re
import time
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from tests.conftest import FIXTURE_SOURCES, make_runtime, make_settings
from tests.test_template_monitoring import (
    DEFAULT_MONITORING_PARAMS,
    _create_monitoring_rule,
    _create_monitoring_task,
    _install_fake_llm,
    _monitoring_payload_v1,
    _monitoring_payload_v2,
    _run_task,
)
from tests.test_watch_edit import MULTI_SOURCES
from xhs_insight.utils import dumps_json
from xhs_insight.web.app import create_app
from xhs_insight.web.scheduler import WatchScheduler

ROOT = Path(__file__).resolve().parents[1]


def _wait_for_task(client: TestClient, task_id: str, timeout: float = 15.0) -> dict:
    deadline = time.time() + timeout
    data: dict = {}
    while time.time() < deadline:
        data = client.get(f"/api/tasks/{task_id}").json()
        if data["task"]["status"] not in ("pending", "collecting", "analyzing"):
            return data
        time.sleep(0.05)
    return data


def test_watch_rule_template_validation_creation_inheritance_and_page_controls(
    tmp_path: Path, monkeypatch
) -> None:
    monkeypatch.delenv("DEEPSEEK_API_KEY", raising=False)
    settings = make_settings(tmp_path, sources=MULTI_SOURCES)
    app = create_app(settings)
    repo = app.state.repo
    with TestClient(app) as client:
        # 模板参数非法 → 422 字段级错误，不创建规则
        bad = client.post(
            "/api/watch-rules",
            json={
                "name": "非法监控",
                "keyword": "宠物 出行",
                "interval_minutes": 60,
                "platforms": ["xiaohongshu"],
                "template_id": "monitoring",
                "template_params": {"compare_mode": "latest"},
            },
        )
        assert bad.status_code == 422, bad.text
        bad_body = bad.json()
        assert bad_body["code"] == "TEMPLATE_PARAMS_INVALID"
        assert any(
            item.get("field") == "compare_mode" for item in bad_body.get("errors") or []
        )
        assert repo.list_watch_rules() == []

        # 未知模板 → 422 TEMPLATE_NOT_FOUND
        unknown = client.post(
            "/api/watch-rules",
            json={
                "name": "未知模板",
                "keyword": "宠物 出行",
                "template_id": "not-exists",
                "platforms": ["xiaohongshu"],
            },
        )
        assert unknown.status_code == 422, unknown.text
        assert unknown.json()["code"] == "TEMPLATE_NOT_FOUND"

        # 停用模板 → 422 TEMPLATE_DISABLED
        assert repo.set_report_template_enabled("monitoring", False) is True
        disabled = client.post(
            "/api/watch-rules",
            json={
                "name": "停用模板",
                "keyword": "宠物 出行",
                "template_id": "monitoring",
                "template_params": {},
                "platforms": ["xiaohongshu"],
            },
        )
        assert disabled.status_code == 422, disabled.text
        assert disabled.json()["code"] == "TEMPLATE_DISABLED"
        assert repo.set_report_template_enabled("monitoring", True) is True

        # 创建 monitoring 规则：校验并保存模板与参数
        created = client.post(
            "/api/watch-rules",
            json={
                "name": "舆情观察",
                "keyword": "宠物 出行",
                "interval_minutes": 60,
                "max_notes": 12,
                "platforms": ["xiaohongshu"],
                "template_id": "monitoring",
                "template_params": {
                    "compare_mode": "fixed_window",
                    "compare_window": 2,
                    "min_samples": 5,
                    "focus": " 售后 ",
                },
            },
        )
        assert created.status_code == 201, created.text
        rule = created.json()["rule"]
        rule_id = rule["id"]
        assert rule["template_id"] == "monitoring"
        assert rule["template_name"] == "舆情监控与异动预警"
        assert rule["template_version"] == "1.0"
        assert rule["template_params"] == {
            "compare_mode": "fixed_window",
            "compare_window": 2,
            "min_samples": 5,
            "focus": "售后",
        }
        assert rule["recent_runs"] == []
        stored = repo.get_watch_rule(rule_id)
        assert stored["template_id"] == "monitoring"
        assert json.loads(stored["template_params_json"])["compare_window"] == 2

        # 读取接口包含模板与运行历史字段
        rules = client.get("/api/watch-rules").json()["rules"]
        assert rules[0]["template_id"] == "monitoring"
        assert rules[0]["template_params"]["compare_mode"] == "fixed_window"
        assert "recent_runs" in rules[0]

        # /watch 页面：模板下拉、动态参数、模板目录与规则卡片模板标签
        page = client.get("/watch")
        assert page.status_code == 200
        html = page.text
        assert 'id="watchTemplateSelect"' in html
        assert 'id="watchTemplateParams"' in html
        select_match = re.search(
            r'id="watchTemplateSelect".*?</select>', html, re.S
        )
        assert select_match is not None
        select_html = select_match.group(0)
        assert 'value="pain_point"' in select_html
        assert 'value="monitoring"' in select_html
        assert "舆情监控与异动预警" in select_html
        assert re.search(r'value="pain_point"[^>]*selected', select_html)
        assert 'data-template-params-for="monitoring" hidden>' in html
        assert 'data-template-params-for="pain_point">' in html
        assert 'id="watch-monitoring-compare_mode"' in html
        assert 'id="watch-monitoring-compare_window"' in html
        assert 'id="watch-monitoring-min_samples"' in html
        assert 'id="watch-monitoring-focus"' in html
        assert 'data-template-field data-field-name="compare_mode" data-field-type="enum"' in html
        assert 'data-watch-template="monitoring"' in html
        assert "舆情监控与异动预警 v1.0" in html
        assert 'data-watch-template-id="monitoring"' in html
        assert "data-watch-template-params='" in html
        assert 'data-watch-runs="' + rule_id + '"' in html
        assert "运行历史" in html
        assert "暂无运行记录" in html
        catalog_match = re.search(
            r'<script type="application/json" id="templateCatalog">(.*?)</script>',
            html,
            re.S,
        )
        assert catalog_match is not None
        catalog = {item["template_id"]: item for item in json.loads(catalog_match.group(1))}
        assert {"pain_point", "monitoring"} <= set(catalog)
        assert catalog["monitoring"]["thresholds"]["min_samples"] == 10
        assert catalog["monitoring"]["input_schema"]["fields"][0]["name"] == "compare_mode"
        assert catalog["monitoring"]["threshold_hint"]

        # PUT 未提供模板字段：沿用旧模板与参数
        inherited = client.put(
            f"/api/watch-rules/{rule_id}",
            json={
                "name": "舆情观察-改",
                "keyword": "宠物 出行",
                "interval_minutes": 120,
                "max_notes": 8,
                "platforms": ["xiaohongshu"],
            },
        )
        assert inherited.status_code == 200, inherited.text
        updated = inherited.json()["rule"]
        assert updated["template_id"] == "monitoring"
        assert updated["template_params"] == {
            "compare_mode": "fixed_window",
            "compare_window": 2,
            "min_samples": 5,
            "focus": "售后",
        }
        assert json.loads(repo.get_watch_rule(rule_id)["template_params_json"]) == {
            "compare_mode": "fixed_window",
            "compare_window": 2,
            "min_samples": 5,
            "focus": "售后",
        }

        # PUT 显式提交空参数：按模板默认值重置
        cleared = client.put(
            f"/api/watch-rules/{rule_id}",
            json={
                "name": "舆情观察-清空",
                "keyword": "宠物 出行",
                "interval_minutes": 60,
                "platforms": ["xiaohongshu"],
                "template_id": "monitoring",
                "template_params": {},
            },
        )
        assert cleared.status_code == 200, cleared.text
        assert cleared.json()["rule"]["template_params"] == {
            "compare_mode": "previous_success",
            "compare_window": 1,
            "min_samples": 10,
        }

        # PUT 非法模板或停用模板被拒绝且不修改原规则
        bad_put = client.put(
            f"/api/watch-rules/{rule_id}",
            json={
                "keyword": "宠物 出行",
                "template_id": "monitoring",
                "template_params": {"compare_window": 99},
            },
        )
        assert bad_put.status_code == 422, bad_put.text
        assert bad_put.json()["code"] == "TEMPLATE_PARAMS_INVALID"
        assert json.loads(repo.get_watch_rule(rule_id)["template_params_json"])["compare_window"] == 1
        assert repo.set_report_template_enabled("monitoring", False) is True
        disabled_put = client.put(
            f"/api/watch-rules/{rule_id}",
            json={
                "keyword": "宠物 出行",
                "template_id": "monitoring",
                "template_params": {},
            },
        )
        assert disabled_put.status_code == 422, disabled_put.text
        assert disabled_put.json()["code"] == "TEMPLATE_DISABLED"
        assert repo.set_report_template_enabled("monitoring", True) is True

        # recent_runs 最多返回最近 5 条，并带任务短 ID 与中文状态
        for index in range(6):
            task_id = f"t{index}abcdef123"
            repo.create_task(
                task_id=task_id,
                keyword="宠物 出行",
                mode="run",
                status="report_ready",
                params_json="{}",
            )
            repo.insert_watch_rule_run(
                rule_id=rule_id,
                task_id=task_id,
                run_at=f"2026-12-2{index}T00:00:00Z",
                status="succeeded" if index % 2 else "degraded",
            )
        view = client.get("/api/watch-rules").json()["rules"][0]
        assert len(view["recent_runs"]) == 5
        assert view["recent_runs"][0]["task_id"] == "t5abcdef123"
        assert view["recent_runs"][0]["task_short_id"] == "t5abcdef"
        assert view["recent_runs"][0]["status"] == "succeeded"
        assert view["recent_runs"][0]["status_label"] == "成功"
        assert view["recent_runs"][1]["status_label"] == "降级完成"
        assert view["recent_runs"][0]["run_at_display"]
        page_after = client.get("/watch").text
        assert 'href="/tasks/t5abcdef123"' in page_after
        assert "t5abcdef" in page_after
        assert "成功" in page_after and "降级完成" in page_after

    js = (ROOT / "src" / "xhs_insight" / "web" / "static" / "app.js").read_text(
        encoding="utf-8"
    )
    for needle in (
        "watchTemplateSelect",
        "watchTemplateParams",
        "data-watch-template-id",
        "data-watch-template-params",
        "fillWatchTemplateParams",
        "updateTemplateGroups",
        "collectTemplateParams",
        "applyServerTemplateErrors",
    ):
        assert needle in js, f"app.js 缺少 {needle}"
    css = (ROOT / "src" / "xhs_insight" / "web" / "static" / "app.css").read_text(
        encoding="utf-8"
    )
    for needle in (".watch-template-select", ".watch-run-row"):
        assert needle in css, f"app.css 缺少 {needle}"


def test_watch_scheduler_template_passthrough_refresh_and_run_tracking(tmp_path: Path) -> None:
    runtime = make_runtime(tmp_path)
    repo = runtime.repo
    mon_rule = repo.create_watch_rule(
        rule_id="rule-mon-sched",
        name="监控调度",
        keyword="某品牌",
        params_json=dumps_json({"mode": "run", "demo_mode": True, "max_notes": 10}),
        interval_minutes=60,
        enabled=True,
        next_run_at="2026-12-22T00:00:00Z",
        template_id="monitoring",
        template_params_json=dumps_json(
            {"compare_mode": "fixed_window", "compare_window": 2, "min_samples": 5}
        ),
    )
    pitfall_rule = repo.create_watch_rule(
        rule_id="rule-pitfall-sched",
        name="避雷调度",
        keyword="人体工学椅",
        params_json=dumps_json({"mode": "run", "demo_mode": True, "max_notes": 10}),
        interval_minutes=60,
        enabled=True,
        next_run_at="2026-12-22T00:00:00Z",
        template_id="pitfall",
        template_params_json=dumps_json({"brands": ["品牌A"], "scenario": []}),
    )

    class EagerRunner:
        def __init__(self) -> None:
            self.busy = False
            self.scheduled: list[str] = []
            self.factory = None
            self.allow = True

        def schedule(self, task_id, factory) -> bool:
            if not self.allow:
                return False
            self.scheduled.append(task_id)
            self.factory = factory
            return True

    runner = EagerRunner()
    scheduler = WatchScheduler(runtime.orchestrator, runner, repo, runtime.settings, runtime.clock)

    built, mode = scheduler._build_request(mon_rule)
    assert mode == "run"
    assert built.template_id == "monitoring"
    assert built.template_params == {
        "compare_mode": "fixed_window",
        "compare_window": 2,
        "min_samples": 5,
    }
    assert built.refresh is True  # 监控模板强制刷新，避免命中当天缓存
    built_pitfall, _mode = scheduler._build_request(pitfall_rule)
    assert built_pitfall.template_id == "pitfall"
    assert built_pitfall.template_params == {"brands": ["品牌A"], "scenario": []}
    assert built_pitfall.refresh is False

    observed: list[str] = []
    behavior: dict[str, object] = {"outcome": "report_ready"}

    async def fake_execute(task_id: str) -> str:
        runs = repo.list_watch_rule_runs(mon_rule["id"], limit=20)
        current = next(row for row in runs if row["task_id"] == task_id)
        observed.append(current["status"])
        outcome = behavior["outcome"]
        if isinstance(outcome, Exception):
            raise outcome
        repo.update_task(
            task_id,
            status=str(outcome),
            finished_at="2026-12-21T00:00:00Z",
        )
        return str(outcome)

    runtime.orchestrator.execute_task = fake_execute

    async def drive() -> str:
        task_id = await scheduler.run_rule(mon_rule["id"])
        assert runner.factory is not None
        await runner.factory()
        return task_id

    # report_ready → succeeded
    task1 = asyncio.run(drive())
    latest = repo.list_watch_rule_runs(mon_rule["id"], limit=1)[0]
    assert latest["task_id"] == task1
    assert latest["status"] == "succeeded"
    assert observed[-1] == "running"
    task_row = repo.get_task(task1)
    assert task_row["template_id"] == "monitoring"
    assert json.loads(task_row["template_params_json"])["compare_window"] == 2
    assert json.loads(task_row["params_json"])["refresh"] is True

    # partial_report → degraded
    behavior["outcome"] = "partial_report"
    task2 = asyncio.run(drive())
    assert task2 != task1
    assert repo.list_watch_rule_runs(mon_rule["id"], limit=1)[0]["status"] == "degraded"

    # failed → failed
    behavior["outcome"] = "failed"
    asyncio.run(drive())
    assert repo.list_watch_rule_runs(mon_rule["id"], limit=1)[0]["status"] == "failed"

    # 执行异常 → failed 并向上抛出
    behavior["outcome"] = RuntimeError("boom")
    with pytest.raises(RuntimeError):
        asyncio.run(drive())
    assert repo.list_watch_rule_runs(mon_rule["id"], limit=1)[0]["status"] == "failed"

    # 调度失败（任务已在运行）→ 记录 failed 并抛 RuntimeError
    runner.allow = False
    behavior["outcome"] = "report_ready"
    with pytest.raises(RuntimeError):
        asyncio.run(scheduler.run_rule(mon_rule["id"]))
    assert repo.list_watch_rule_runs(mon_rule["id"], limit=1)[0]["status"] == "failed"
    assert repo.list_watch_rule_runs(mon_rule["id"], limit=20)
    updated_rule = repo.get_watch_rule(mon_rule["id"])
    assert updated_rule["last_task_id"]

    # StubRunner 不执行协程时，run 记录至少创建为 created
    class StubRunner:
        busy = False

        def __init__(self) -> None:
            self.scheduled: list[str] = []

        def schedule(self, task_id, factory) -> bool:
            self.scheduled.append(task_id)
            return True

    created_rule = repo.create_watch_rule(
        rule_id="rule-created-only",
        name="仅创建记录",
        keyword="某品牌",
        params_json=dumps_json({"mode": "run", "demo_mode": True, "max_notes": 5}),
        interval_minutes=60,
        enabled=True,
        next_run_at="2026-12-22T00:00:00Z",
        template_id="monitoring",
        template_params_json=dumps_json(DEFAULT_MONITORING_PARAMS),
    )
    stub_scheduler = WatchScheduler(
        runtime.orchestrator, StubRunner(), repo, runtime.settings, runtime.clock
    )
    created_task_id = asyncio.run(stub_scheduler.run_rule(created_rule["id"]))
    runs = repo.list_watch_rule_runs(created_rule["id"], limit=5)
    assert len(runs) == 1
    assert runs[0]["task_id"] == created_task_id
    assert runs[0]["status"] == "created"
    assert repo.get_watch_rule(created_rule["id"])["last_task_id"] == created_task_id


def test_watch_immediate_run_monitoring_task_and_history_page(
    tmp_path: Path, monkeypatch
) -> None:
    for env_name in ("DEEPSEEK_API_KEY", "MIMO_API_KEY", "MIMO_BASE_URL"):
        monkeypatch.delenv(env_name, raising=False)
    settings = make_settings(tmp_path, sources=MULTI_SOURCES)
    app = create_app(settings)
    repo = app.state.repo
    with TestClient(app) as client:
        created = client.post(
            "/api/watch-rules",
            json={
                "name": "舆情立即运行",
                "keyword": "宠物 出行",
                "interval_minutes": 60,
                "max_notes": 10,
                "platforms": ["xiaohongshu"],
                "template_id": "monitoring",
                "template_params": {
                    "compare_mode": "previous_success",
                    "compare_window": 1,
                    "min_samples": 10,
                },
            },
        )
        assert created.status_code == 201, created.text
        rule_id = created.json()["rule"]["id"]

        run = client.post(f"/api/watch-rules/{rule_id}/run")
        assert run.status_code == 201, run.text
        task_id = run.json()["task_id"]
        done = _wait_for_task(client, task_id)
        assert done["task"]["status"] in ("report_ready", "partial_report"), done["task"]
        assert done["task"]["template_id"] == "monitoring"
        stored_task = repo.get_task(task_id)
        assert stored_task["template_id"] == "monitoring"
        assert json.loads(stored_task["template_params_json"])["min_samples"] == 10
        assert json.loads(stored_task["params_json"])["refresh"] is True

        # 等待 run 状态从 running 流转到终态
        deadline = time.time() + 5
        run_rows: list[dict] = []
        while time.time() < deadline:
            run_rows = repo.list_watch_rule_runs(rule_id, limit=5)
            if run_rows and run_rows[0]["status"] in (
                "succeeded",
                "degraded",
                "failed",
            ):
                break
            time.sleep(0.03)
        assert run_rows and run_rows[0]["task_id"] == task_id
        assert run_rows[0]["status"] in ("succeeded", "degraded")
        run_by_task = repo.get_watch_rule_run_by_task(task_id)
        assert run_by_task and run_by_task["rule_id"] == rule_id
        rule_for_task = repo.get_watch_rule_for_task(task_id)
        assert rule_for_task and rule_for_task["rule_id"] == rule_id
        assert rule_for_task["template_id"] == "monitoring"
        expected_status = "succeeded" if done["task"]["status"] == "report_ready" else "degraded"
        assert run_rows[0]["status"] == expected_status

        rules_api = client.get("/api/watch-rules").json()["rules"]
        matched = next(rule for rule in rules_api if rule["id"] == rule_id)
        assert matched["template_id"] == "monitoring"
        assert matched["recent_runs"][0]["task_id"] == task_id
        assert matched["recent_runs"][0]["status"] == expected_status
        assert matched["last_task"]["id"] == task_id

        page = client.get("/watch")
        assert page.status_code == 200
        html = page.text
        assert "舆情立即运行" in html
        assert 'data-watch-template="monitoring"' in html
        assert f'href="/tasks/{task_id}"' in html
        assert str(task_id)[:8] in html
        assert "运行历史" in html
        assert TASK_STATUS_RUN_LABELS[expected_status] in html

        # 停用模板后立即运行返回 422 TEMPLATE_DISABLED
        assert repo.set_report_template_enabled("monitoring", False) is True
        disabled_run = client.post(f"/api/watch-rules/{rule_id}/run")
        assert disabled_run.status_code == 422, disabled_run.text
        assert disabled_run.json()["code"] == "TEMPLATE_DISABLED"
        assert repo.set_report_template_enabled("monitoring", True) is True


TASK_STATUS_RUN_LABELS = {
    "succeeded": "成功",
    "degraded": "降级完成",
    "failed": "失败",
}


def test_watch_rule_two_period_monitoring_comparison_and_baseline(
    tmp_path: Path, monkeypatch
) -> None:
    runtime = make_runtime(tmp_path, sources=FIXTURE_SOURCES)
    repo = runtime.repo
    rule = _create_monitoring_rule(repo, rule_id="rule-two-period")

    # 首期：无上期快照，仅输出基线统计
    _create_monitoring_task(runtime, "task-watch-mon-1", period=1)
    repo.insert_watch_rule_run(
        rule_id=rule["id"],
        task_id="task-watch-mon-1",
        run_at="2026-12-20T00:00:00Z",
        status="running",
    )
    _install_fake_llm(monkeypatch, [_monitoring_payload_v1()])
    status1, doc1, _md1 = _run_task(runtime, "task-watch-mon-1")
    assert status1 == "partial_report"
    metrics1 = doc1["template_payload"]["metrics"]
    assert metrics1["comparable"] is False
    assert metrics1["baseline"] is True
    assert metrics1["watch_rule_id"] == "rule-two-period"
    assert metrics1["snapshot"]["sample_count"] == 12
    sections1 = {section["key"]: section for section in doc1["template_payload"]["sections"]}
    assert sections1["new_topics"]["items"] == []
    assert sections1["rising_negative"]["items"] == []
    assert sections1["platform_changes"]["items"] == []

    repo.update_watch_rule_run_status(
        task_id="task-watch-mon-1", rule_id=rule["id"], status="succeeded"
    )

    # 第二期：读取首期快照做确定性对比
    _create_monitoring_task(runtime, "task-watch-mon-2", period=2)
    repo.insert_watch_rule_run(
        rule_id=rule["id"],
        task_id="task-watch-mon-2",
        run_at="2026-12-21T00:00:00Z",
        status="running",
    )
    _install_fake_llm(monkeypatch, [_monitoring_payload_v2()])
    status2, doc2, markdown = _run_task(runtime, "task-watch-mon-2")
    assert status2 == "report_ready"
    metrics2 = doc2["template_payload"]["metrics"]
    assert metrics2["comparable"] is True
    assert metrics2["watch_rule_id"] == "rule-two-period"
    assert metrics2["previous_task_id"] == "task-watch-mon-1"
    assert metrics2["new_topic_count"] == 2
    assert metrics2["rising_negative_count"] == 2
    assert metrics2["platform_change_count"] == 2
    sections2 = {section["key"]: section for section in doc2["template_payload"]["sections"]}
    assert {item["title"] for item in sections2["new_topics"]["items"]} == {
        "价格与性价比",
        "安全与风险",
    }
    assert {item["title"] for item in sections2["rising_negative"]["items"]} == {
        "售后服务",
        "价格与性价比",
    }
    assert {item["payload"]["platform"] for item in sections2["platform_changes"]["items"]} == {
        "xiaohongshu",
        "bilibili",
    }
    assert "新增主题「价格与性价比」" in markdown

    repo.update_watch_rule_run_status(
        task_id="task-watch-mon-2", rule_id=rule["id"], status="succeeded"
    )
    app = create_app(runtime.settings)
    with TestClient(app) as client:
        page = client.get("/watch")
        assert page.status_code == 200
        html = page.text
        assert "舆情监控规则" in html
        assert 'data-watch-template="monitoring"' in html
        assert 'href="/tasks/task-watch-mon-1"' in html or "task-wat" in html
        assert "运行历史" in html
        assert "成功" in html
        report_page = client.get("/reports/task-watch-mon-2")
        assert report_page.status_code == 200
        assert "本期概览与变化" in report_page.text
        assert "新增主题" in report_page.text
        assert "负面上升主题" in report_page.text
