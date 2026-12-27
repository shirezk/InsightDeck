"""模板 API 测试：模板创建、语料复用子任务、关联报告、条目反馈、标签筛选与重跑替换。"""

from __future__ import annotations

import asyncio
import json
import time
from pathlib import Path

from fastapi.testclient import TestClient

from tests.conftest import make_runtime, make_settings
from xhs_insight.models import (
    Comment,
    CorpusTag,
    Evidence,
    Note,
    ReportLLMInfo,
    ReportStats,
    ReportStatus,
    TemplateItem,
)
from xhs_insight.pipeline.analyze import AnalysisOutcome
from xhs_insight.pipeline.report import build_document, render_markdown
from xhs_insight.pipeline.templates import TemplateReportResult, TemplateStrategy
from xhs_insight.web.app import create_app

RUNNING = ("pending", "collecting", "analyzing")


def _wait_terminal(client: TestClient, task_id: str, timeout: float = 12.0) -> dict:
    deadline = time.time() + timeout
    data: dict = {}
    while time.time() < deadline:
        data = client.get(f"/api/tasks/{task_id}").json()
        if data["task"]["status"] not in RUNNING:
            return data
        time.sleep(0.03)
    return data


def _seed_task(
    repo,
    task_id: str,
    *,
    keyword: str = "人体工学椅",
    status: str = "collected",
    template_id: str = "pain_point",
    template_params_json: str = "{}",
    note_ids: tuple[str, ...] = ("n1",),
    comment_ids: tuple[str, ...] = ("c1",),
) -> dict:
    task = repo.create_task(
        task_id=task_id,
        keyword=keyword,
        mode="run",
        status=status,
        params_json=json.dumps({"keyword": keyword, "demo_mode": True}, ensure_ascii=False),
        template_id=template_id,
        template_version="1.0",
        template_params_json=template_params_json,
    )
    notes = [
        Note(
            note_id=note_id,
            source="demo_xhs",
            platform="xiaohongshu",
            title=f"测试笔记 {note_id}",
            content=f"{keyword} 样本内容 {note_id}",
            content_hash=f"hash-{note_id}",
            collected_at="2026-12-21T00:00:00Z",
        )
        for note_id in note_ids
    ]
    comments = [
        Comment(
            comment_id=comment_id,
            note_id=note_ids[0],
            source="demo_xhs",
            platform="xiaohongshu",
            content=f"测试评论 {comment_id}",
            content_hash=f"hash-c-{comment_id}",
            collected_at="2026-12-21T00:00:00Z",
        )
        for comment_id in comment_ids
    ]
    repo.save_notes_comments(task_id, notes, comments)
    return task


def test_templates_and_create_task_with_template_params(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.delenv("DEEPSEEK_API_KEY", raising=False)
    settings = make_settings(tmp_path)
    app = create_app(settings)
    repo = app.state.repo
    with TestClient(app) as client:
        listed = client.get("/api/templates")
        assert listed.status_code == 200
        templates = {item["template_id"]: item for item in listed.json()["templates"]}
        assert {"pain_point", "pitfall", "buying_compare"} <= set(templates)
        assert templates["pitfall"]["result_label"] == "识别雷点"
        assert templates["pitfall"]["version"] == "1.0"
        assert templates["pitfall"]["input_schema"]["fields"][0]["name"] == "brands"
        assert templates["pitfall"]["thresholds"]["min_evidence_per_item"] == 2
        assert templates["buying_compare"]["input_schema"]["fields"][0]["required"] is True
        assert templates["pain_point"]["supports_demo"] is True

        # 旧请求不传模板字段仍按 pain_point 兼容
        legacy = client.post("/api/tasks", json={"keyword": "宠物 出行", "demo": True})
        assert legacy.status_code == 201, legacy.text
        legacy_id = legacy.json()["task_id"]
        assert legacy.json()["template_id"] == "pain_point"
        legacy_data = _wait_terminal(client, legacy_id)
        assert legacy_data["task"]["status"] == "report_ready", legacy_data
        legacy_row = repo.get_task(legacy_id)
        assert legacy_row["template_id"] == "pain_point"
        assert legacy_row["template_version"] == "1.0"
        assert json.loads(legacy_row["template_params_json"]) == {}
        assert legacy_data["template_name"] == "痛点与机会报告"
        assert legacy_data["result_label"] == "识别痛点"

        # 新模板任务保存模板、版本与规范化参数
        created = client.post(
            "/api/tasks",
            json={
                "keyword": "人体工学椅",
                "demo": True,
                "mode": "collect",
                "template_id": "pitfall",
                "template_params": {
                    "brands": ["某品牌", " 另一品牌 "],
                    "scenario": ["久坐"],
                },
            },
        )
        assert created.status_code == 201, created.text
        task_id = created.json()["task_id"]
        row = repo.get_task(task_id)
        assert row["template_id"] == "pitfall"
        assert row["template_version"] == "1.0"
        assert json.loads(row["template_params_json"]) == {
            "brands": ["某品牌", "另一品牌"],
            "scenario": ["久坐"],
        }
        created_data = _wait_terminal(client, task_id)
        assert created_data["task"]["template_name"] == "避雷与踩坑报告"
        assert created_data["task"]["result_label"] == "识别雷点"
        assert created_data["task"]["template_params"] == {
            "brands": ["某品牌", "另一品牌"],
            "scenario": ["久坐"],
        }

        # 非法模板参数返回 422 字段级错误，不创建任务
        before = len(repo.list_tasks())
        too_few = client.post(
            "/api/tasks",
            json={
                "keyword": "人体工学椅",
                "demo": True,
                "mode": "collect",
                "template_id": "buying_compare",
                "template_params": {"targets": ["A"]},
            },
        )
        assert too_few.status_code == 422, too_few.text
        body = too_few.json()
        assert body["code"] == "TEMPLATE_PARAMS_INVALID"
        assert body["template_id"] == "buying_compare"
        assert ("targets", "min_items") in {
            (err["field"], err["code"]) for err in body["errors"]
        }
        assert isinstance(body["detail"], str) and body["detail"]
        assert len(repo.list_tasks()) == before

        duplicate = client.post(
            "/api/tasks",
            json={
                "keyword": "人体工学椅",
                "demo": True,
                "mode": "collect",
                "template_id": "buying_compare",
                "template_params": {"targets": ["品牌A", "品牌A "]},
            },
        )
        assert duplicate.status_code == 422
        assert duplicate.json()["code"] == "TEMPLATE_PARAMS_INVALID"
        assert any(
            err["field"] == "targets" and err["code"] == "duplicate"
            for err in duplicate.json()["errors"]
        )

        unknown_field = client.post(
            "/api/tasks",
            json={
                "keyword": "人体工学椅",
                "demo": True,
                "mode": "collect",
                "template_id": "pitfall",
                "template_params": {"foo": "bar"},
            },
        )
        assert unknown_field.status_code == 422
        assert unknown_field.json()["code"] == "TEMPLATE_PARAMS_INVALID"
        assert unknown_field.json()["errors"][0]["field"] == "foo"
        assert unknown_field.json()["errors"][0]["code"] == "unknown_field"

        wrong_type = client.post(
            "/api/tasks",
            json={
                "keyword": "人体工学椅",
                "demo": True,
                "mode": "collect",
                "template_id": "buying_compare",
                "template_params": ["A", "B"],
            },
        )
        assert wrong_type.status_code == 422
        assert wrong_type.json()["code"] == "TEMPLATE_PARAMS_INVALID"
        assert wrong_type.json()["errors"][0]["code"] == "type"

        not_found = client.post(
            "/api/tasks",
            json={
                "keyword": "人体工学椅",
                "demo": True,
                "template_id": "not-exists",
            },
        )
        assert not_found.status_code == 422
        assert not_found.json()["code"] == "TEMPLATE_NOT_FOUND"

        assert repo.set_report_template_enabled("pitfall", False) is True
        disabled = client.post(
            "/api/tasks",
            json={"keyword": "人体工学椅", "demo": True, "template_id": "pitfall"},
        )
        assert disabled.status_code == 422
        assert disabled.json()["code"] == "TEMPLATE_DISABLED"
        assert repo.set_report_template_enabled("pitfall", True, version="1.0") is True

        blank = client.post("/api/tasks", json={"keyword": "   ", "demo": True})
        assert blank.status_code == 422
        assert blank.json()["code"] == "INVALID_REQUEST"


def test_reuse_analysis_zero_platform_calls_and_linked_reports(
    tmp_path: Path, monkeypatch
) -> None:
    monkeypatch.delenv("DEEPSEEK_API_KEY", raising=False)
    monkeypatch.delenv("MIMO_API_KEY", raising=False)
    settings = make_settings(tmp_path)
    app = create_app(settings)
    repo = app.state.repo
    orchestrator = app.state.orchestrator
    with TestClient(app) as client:
        source = client.post("/api/tasks", json={"keyword": "宠物 出行", "demo": True})
        assert source.status_code == 201, source.text
        source_id = source.json()["task_id"]
        source_data = _wait_terminal(client, source_id)
        assert source_data["task"]["status"] == "report_ready", source_data
        source_notes, source_comments = repo.count_task_data(source_id)
        assert source_notes > 0
        source_attempts = repo.list_attempts(source_id)

        platform_calls = {"adapter": 0, "collect": 0}

        def _forbidden_adapter(*args, **kwargs):
            platform_calls["adapter"] += 1
            raise AssertionError("复用分析不应创建平台适配器")

        async def _forbidden_collect(*args, **kwargs):
            platform_calls["collect"] += 1
            raise AssertionError("复用分析不应进入采集流程")

        monkeypatch.setattr(orchestrator, "_create_adapter", _forbidden_adapter)
        monkeypatch.setattr(orchestrator, "_collect_task", _forbidden_collect)

        reused = client.post(
            f"/api/tasks/{source_id}/analyses",
            json={
                "template_id": "pitfall",
                "template_params": {"brands": ["某品牌"], "scenario": ["久坐"]},
            },
        )
        assert reused.status_code == 202, reused.text
        reused_body = reused.json()
        child_id = reused_body["task_id"]
        assert child_id != source_id
        assert reused_body["parent_task_id"] == source_id
        assert reused_body["template_id"] == "pitfall"
        assert reused_body["status"] == "pending"

        child_row = repo.get_task(child_id)
        assert child_row["mode"] == "run"
        assert child_row["template_id"] == "pitfall"
        assert child_row["template_version"] == "1.0"
        assert child_row["corpus_task_id"] == source_id
        assert child_row["cache_key"] is None
        assert json.loads(child_row["template_params_json"]) == {
            "brands": ["某品牌"],
            "scenario": ["久坐"],
        }
        assert repo.count_task_data(child_id) == (source_notes, source_comments)
        assert len(repo.list_attempts(child_id)) == len(source_attempts)

        child_data = _wait_terminal(client, child_id)
        assert child_data["task"]["status"] in ("report_ready", "partial_report"), child_data
        assert child_data["task"]["status"] != "failed"
        child_report = repo.get_report(child_id)
        assert child_report is not None
        assert child_report["template_id"] == "pitfall"
        assert child_report["template_version"] == "1.0"
        child_doc = json.loads(child_report["json"])
        assert child_doc["template_id"] == "pitfall"
        assert child_doc["template_params"] == {"brands": ["某品牌"], "scenario": ["久坐"]}
        assert platform_calls == {"adapter": 0, "collect": 0}

        # POST /api/tasks 携带 reuse_task_id 等价于复用分析接口，可省略 keyword
        delegated = client.post(
            "/api/tasks",
            json={"reuse_task_id": source_id, "template_id": "pain_point"},
        )
        assert delegated.status_code == 202, delegated.text
        delegated_body = delegated.json()
        pain_child_id = delegated_body["task_id"]
        assert delegated_body["parent_task_id"] == source_id
        assert delegated_body["template_id"] == "pain_point"
        assert delegated_body["status"] == "pending"
        pain_row = repo.get_task(pain_child_id)
        assert pain_row["corpus_task_id"] == source_id
        assert pain_row["cache_key"] is None
        pain_data = _wait_terminal(client, pain_child_id)
        assert pain_data["task"]["status"] in ("report_ready", "partial_report"), pain_data
        assert repo.count_task_data(pain_child_id) == (source_notes, source_comments)
        assert platform_calls == {"adapter": 0, "collect": 0}

        # 关联报告：自身 + 直接子分析报告
        linked = client.get(f"/api/tasks/{source_id}/reports")
        assert linked.status_code == 200, linked.text
        reports = linked.json()["reports"]
        assert linked.json()["task_id"] == source_id
        assert reports[0]["report_task_id"] == source_id
        assert reports[0]["is_self"] is True
        assert reports[0]["template_id"] == "pain_point"
        assert reports[0]["template_name"] == "痛点与机会报告"
        assert reports[0]["template_version"] == "1.0"
        assert reports[0]["status"] == "complete"
        assert reports[0]["quality_score"] is not None
        assert reports[0]["generated_at"]
        by_task = {row["report_task_id"]: row for row in reports}
        assert child_id in by_task and pain_child_id in by_task
        assert by_task[child_id]["is_self"] is False
        assert by_task[child_id]["template_id"] == "pitfall"
        assert by_task[child_id]["template_name"] == "避雷与踩坑报告"
        assert by_task[child_id]["template_version"] == "1.0"
        assert by_task[child_id]["status"] in ("complete", "partial")
        assert by_task[child_id]["generated_at"]

        # 任务详情扩展字段
        detail = client.get(f"/api/tasks/{child_id}")
        assert detail.status_code == 200
        detail_body = detail.json()
        assert detail_body["template_id"] == "pitfall"
        assert detail_body["template_name"] == "避雷与踩坑报告"
        assert detail_body["template_version"] == "1.0"
        assert detail_body["template_params"] == {"brands": ["某品牌"], "scenario": ["久坐"]}
        assert detail_body["result_label"] == "识别雷点"
        assert detail_body["corpus_task_id"] == source_id
        assert detail_body["linked_reports"][0]["report_task_id"] == child_id
        assert detail_body["linked_reports"][0]["is_self"] is True
        assert detail_body["task"]["template_id"] == "pitfall"
        assert detail_body["task"]["template_name"] == "避雷与踩坑报告"
        for old_key in (
            "task",
            "attempts",
            "report_status",
            "pain_points_count",
            "live",
            "runner_busy",
            "queue_position",
        ):
            assert old_key in detail_body

        # 任务详情 HTML 路由仍可渲染（模板控件留给后续任务）
        detail_page = client.get(f"/tasks/{child_id}")
        assert detail_page.status_code == 200

        # 无报告任务返回空列表；不存在任务返回 404
        repo.create_task(
            task_id="bare-task",
            keyword="无报告",
            mode="run",
            status="collected",
            params_json=json.dumps({"keyword": "无报告"}),
        )
        bare = client.get("/api/tasks/bare-task/reports")
        assert bare.status_code == 200
        assert bare.json() == {"task_id": "bare-task", "reports": []}
        missing = client.get("/api/tasks/not-exist/reports")
        assert missing.status_code == 404
        assert missing.json()["code"] == "TASK_NOT_FOUND"


def test_reuse_analysis_error_codes(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.delenv("DEEPSEEK_API_KEY", raising=False)
    settings = make_settings(tmp_path)
    app = create_app(settings)
    repo = app.state.repo
    runner = app.state.runner
    with TestClient(app) as client:
        missing = client.post("/api/tasks/not-exist/analyses", json={"template_id": "pitfall"})
        assert missing.status_code == 404
        assert missing.json()["code"] == "TASK_NOT_FOUND"

        repo.create_task(
            task_id="empty-source",
            keyword="空语料",
            mode="run",
            status="collected",
            params_json=json.dumps({"keyword": "空语料"}),
        )
        empty = client.post("/api/tasks/empty-source/analyses", json={"template_id": "pitfall"})
        assert empty.status_code == 409
        assert empty.json()["code"] == "CORPUS_EMPTY"
        assert repo.list_child_tasks("empty-source") == []

        _seed_task(repo, "source-with-notes", note_ids=("n1",), comment_ids=("c1",))

        bad_params = client.post(
            "/api/tasks/source-with-notes/analyses",
            json={"template_id": "buying_compare", "template_params": {"targets": ["A"]}},
        )
        assert bad_params.status_code == 422
        assert bad_params.json()["code"] == "TEMPLATE_PARAMS_INVALID"
        assert bad_params.json()["template_id"] == "buying_compare"
        assert bad_params.json()["errors"][0]["field"] == "targets"

        bad_template = client.post(
            "/api/tasks/source-with-notes/analyses",
            json={"template_id": "not-exists", "template_params": {}},
        )
        assert bad_template.status_code == 422
        assert bad_template.json()["code"] == "TEMPLATE_NOT_FOUND"

        assert repo.set_report_template_enabled("pitfall", False) is True
        disabled = client.post(
            "/api/tasks/source-with-notes/analyses", json={"template_id": "pitfall"}
        )
        assert disabled.status_code == 422
        assert disabled.json()["code"] == "TEMPLATE_DISABLED"
        assert repo.set_report_template_enabled("pitfall", True, version="1.0") is True

        # 当前存在运行中的任务时拒绝创建子任务
        repo.create_task(
            task_id="busy-task",
            keyword="运行中",
            mode="run",
            status="analyzing",
            params_json=json.dumps({"keyword": "运行中"}),
        )
        running = client.post(
            "/api/tasks/source-with-notes/analyses", json={"template_id": "pain_point"}
        )
        assert running.status_code == 409
        assert running.json()["code"] == "TASK_RUNNING"
        assert repo.list_child_tasks("source-with-notes") == []
        repo.update_task("busy-task", status="failed")

        # 运行器忙态同样触发冲突
        runner.current_task_id = "manual-running"
        try:
            runner_busy = client.post(
                "/api/tasks/source-with-notes/analyses", json={"template_id": "pain_point"}
            )
            assert runner_busy.status_code == 409
            assert runner_busy.json()["code"] == "TASK_RUNNING"
        finally:
            runner.current_task_id = None
        assert repo.list_child_tasks("source-with-notes") == []

        # POST /api/tasks 复用分支沿用来源/空语料错误码
        delegated_missing = client.post(
            "/api/tasks", json={"reuse_task_id": "not-exist", "template_id": "pitfall"}
        )
        assert delegated_missing.status_code == 404
        assert delegated_missing.json()["code"] == "CORPUS_TASK_NOT_FOUND"
        delegated_empty = client.post(
            "/api/tasks", json={"reuse_task_id": "empty-source", "template_id": "pitfall"}
        )
        assert delegated_empty.status_code == 409
        assert delegated_empty.json()["code"] == "CORPUS_EMPTY"


def test_finding_feedback_tags_api_and_data_page_filter(
    tmp_path: Path, monkeypatch
) -> None:
    monkeypatch.delenv("DEEPSEEK_API_KEY", raising=False)
    settings = make_settings(tmp_path)
    app = create_app(settings)
    repo = app.state.repo
    task_id = "task-pitfall"
    repo.create_task(
        task_id=task_id,
        keyword="人体工学椅",
        mode="run",
        status="report_ready",
        params_json=json.dumps({"keyword": "人体工学椅"}, ensure_ascii=False),
        template_id="pitfall",
        template_version="1.0",
        template_params_json=json.dumps({"brands": [], "scenario": []}),
    )
    repo.save_notes_comments(
        task_id,
        [
            Note(
                note_id="n1",
                source="demo_xhs",
                platform="xiaohongshu",
                title="命中笔记一 久坐腰疼",
                content="命中笔记一内容",
                content_hash="h-n1",
                collected_at="2026-12-21T00:00:00Z",
            ),
            Note(
                note_id="n2",
                source="demo_xhs",
                platform="xiaohongshu",
                title="未命中笔记二",
                content="未命中笔记二内容",
                content_hash="h-n2",
                collected_at="2026-12-21T00:00:00Z",
            ),
        ],
        [
            Comment(
                comment_id="c1",
                note_id="n1",
                source="demo_xhs",
                platform="xiaohongshu",
                content="命中评论一 尺寸不适配",
                content_hash="h-c1",
                collected_at="2026-12-21T00:00:00Z",
            ),
            Comment(
                comment_id="c2",
                note_id="n2",
                source="demo_xhs",
                platform="xiaohongshu",
                content="未命中评论二 气味",
                content_hash="h-c2",
                collected_at="2026-12-21T00:00:00Z",
            ),
        ],
    )
    findings = [
        TemplateItem(
            item_key="risk-1",
            item_type="pitfall",
            title="尺寸不适配",
            summary="占地方",
            frequency=3,
            evidence=[
                Evidence(
                    type="note",
                    id="n1",
                    quote="命中笔记一",
                    platform="xiaohongshu",
                )
            ],
        ),
        TemplateItem(
            item_key="risk-2",
            item_type="pitfall",
            title="气味刺鼻",
            summary="开箱有味",
            frequency=1,
        ),
    ]
    repo.replace_report_findings(task_id, "pitfall", findings, template_version="1.0")
    stored_findings = repo.list_report_findings(task_id)
    assert [row["item_key"] for row in stored_findings] == ["risk-1", "risk-2"]

    tags = [
        CorpusTag(
            platform="xiaohongshu",
            content_type="note",
            content_id="n1",
            template_id="pitfall",
            tag_type="risk_type",
            tag_value="尺寸不适配",
        ),
        CorpusTag(
            platform="xiaohongshu",
            content_type="note",
            content_id="n1",
            template_id="pitfall",
            tag_type="object",
            tag_value="品牌A",
        ),
        CorpusTag(
            platform="xiaohongshu",
            content_type="note",
            content_id="n2",
            template_id="pitfall",
            tag_type="object",
            tag_value="品牌B",
        ),
        CorpusTag(
            platform="xiaohongshu",
            content_type="comment",
            content_id="c1",
            template_id="pitfall",
            tag_type="risk_type",
            tag_value="尺寸不适配",
        ),
        CorpusTag(
            platform="xiaohongshu",
            content_type="comment",
            content_id="c2",
            template_id="pitfall",
            tag_type="risk_type",
            tag_value="气味",
        ),
    ]
    assert repo.replace_corpus_tags(task_id, "pitfall", tags) == 5

    with TestClient(app) as client:
        # 条目反馈：提交、覆盖、finding_id 定位、错误码
        submit = client.post(
            f"/api/tasks/{task_id}/finding-feedback",
            json={"item_key": "risk-1", "verdict": "useful"},
        )
        assert submit.status_code == 200, submit.text
        assert submit.json()["task_id"] == task_id
        assert submit.json()["item_key"] == "risk-1"
        assert submit.json()["verdict"] == "useful"
        feedback_rows = repo.list_finding_feedback(task_id)
        assert len(feedback_rows) == 1
        assert feedback_rows[0]["verdict"] == "useful"
        assert feedback_rows[0]["template_id"] == "pitfall"
        assert feedback_rows[0]["finding_id"] == stored_findings[0]["id"]
        assert feedback_rows[0]["prompt_version"] == "pitfall-2026.12-v1"

        overwrite = client.post(
            f"/api/tasks/{task_id}/finding-feedback",
            json={"item_key": "risk-1", "verdict": "useless"},
        )
        assert overwrite.status_code == 200, overwrite.text
        assert overwrite.json()["verdict"] == "useless"
        feedback_rows = repo.list_finding_feedback(task_id)
        assert len(feedback_rows) == 1
        assert feedback_rows[0]["verdict"] == "useless"

        by_id = client.post(
            f"/api/tasks/{task_id}/finding-feedback",
            json={"finding_id": stored_findings[1]["id"], "verdict": "useful"},
        )
        assert by_id.status_code == 200, by_id.text
        assert by_id.json()["item_key"] == "risk-2"
        assert by_id.json()["verdict"] == "useful"
        assert {row["item_key"]: row["verdict"] for row in repo.list_finding_feedback(task_id)} == {
            "risk-1": "useless",
            "risk-2": "useful",
        }

        missing_finding = client.post(
            f"/api/tasks/{task_id}/finding-feedback",
            json={"item_key": "missing", "verdict": "useful"},
        )
        assert missing_finding.status_code == 404
        assert missing_finding.json()["code"] == "FINDING_NOT_FOUND"

        bad_verdict = client.post(
            f"/api/tasks/{task_id}/finding-feedback",
            json={"item_key": "risk-1", "verdict": "maybe"},
        )
        assert bad_verdict.status_code == 422
        assert bad_verdict.json()["code"] == "INVALID_VERDICT"

        missing_key = client.post(
            f"/api/tasks/{task_id}/finding-feedback",
            json={"verdict": "useful"},
        )
        assert missing_key.status_code == 422
        assert missing_key.json()["code"] == "INVALID_REQUEST"

        missing_task = client.post(
            "/api/tasks/not-exist/finding-feedback",
            json={"item_key": "risk-1", "verdict": "useful"},
        )
        assert missing_task.status_code == 404
        assert missing_task.json()["code"] == "TASK_NOT_FOUND"

        deleted = client.delete(f"/api/tasks/{task_id}/finding-feedback/risk-1")
        assert deleted.status_code == 200, deleted.text
        assert deleted.json()["deleted"] is True
        assert [row["item_key"] for row in repo.list_finding_feedback(task_id)] == ["risk-2"]
        deleted_again = client.delete(f"/api/tasks/{task_id}/finding-feedback/risk-1")
        assert deleted_again.status_code == 404
        assert deleted_again.json()["code"] == "FEEDBACK_NOT_FOUND"

        # 标签查询接口及过滤
        all_tags = client.get(f"/api/tasks/{task_id}/tags")
        assert all_tags.status_code == 200, all_tags.text
        tag_counts = {
            (row["template_id"], row["tag_type"], row["tag_value"]): row["count"]
            for row in all_tags.json()["tags"]
        }
        assert tag_counts[("pitfall", "risk_type", "尺寸不适配")] == 2
        assert tag_counts[("pitfall", "risk_type", "气味")] == 1
        assert tag_counts[("pitfall", "object", "品牌A")] == 1
        assert tag_counts[("pitfall", "object", "品牌B")] == 1

        risk_tags = client.get(
            f"/api/tasks/{task_id}/tags", params={"template_id": "pitfall", "tag_type": "risk_type"}
        )
        assert risk_tags.status_code == 200
        risk_rows = risk_tags.json()["tags"]
        assert {row["tag_type"] for row in risk_rows} == {"risk_type"}
        assert {row["tag_value"]: row["count"] for row in risk_rows} == {
            "尺寸不适配": 2,
            "气味": 1,
        }
        other_template = client.get(
            f"/api/tasks/{task_id}/tags", params={"template_id": "buying_compare"}
        )
        assert other_template.status_code == 200
        assert other_template.json()["tags"] == []
        missing_tags = client.get("/api/tasks/not-exist/tags")
        assert missing_tags.status_code == 404
        assert missing_tags.json()["code"] == "TASK_NOT_FOUND"

        # 采集原文页标签过滤：只保留匹配项
        filtered = client.get(
            f"/tasks/{task_id}/data",
            params={"tag_type": "risk_type", "tag_value": "尺寸不适配"},
        )
        assert filtered.status_code == 200
        assert "命中笔记一" in filtered.text
        assert "命中评论一 尺寸不适配" in filtered.text
        assert "未命中笔记二" not in filtered.text
        assert "未命中评论二" not in filtered.text

        by_value = client.get(f"/tasks/{task_id}/data", params={"tag_value": "气味"})
        assert by_value.status_code == 200
        assert "未命中评论二 气味" in by_value.text
        assert "命中笔记一" not in by_value.text

        # 非法/未知标签忽略，退回全部内容
        unknown_type = client.get(f"/tasks/{task_id}/data", params={"tag_type": "unknown"})
        assert unknown_type.status_code == 200
        assert "命中笔记一" in unknown_type.text
        assert "未命中笔记二" in unknown_type.text
        unknown_value = client.get(
            f"/tasks/{task_id}/data",
            params={"tag_type": "risk_type", "tag_value": "不存在"},
        )
        assert unknown_value.status_code == 200
        assert "命中笔记一" in unknown_value.text
        assert "未命中笔记二" in unknown_value.text
        assert "未命中评论二" in unknown_value.text


def test_repeated_analysis_replaces_findings_and_tags(tmp_path: Path) -> None:
    runtime = make_runtime(tmp_path)
    repo = runtime.repo
    orchestrator = runtime.orchestrator
    task_id = "task-reuse-rerun"
    _seed_task(
        repo,
        task_id,
        template_id="pitfall",
        template_params_json=json.dumps({"brands": [], "scenario": []}),
    )
    finding_a = {
        "item_key": "risk-1",
        "item_type": "pitfall",
        "section_key": "pitfalls",
        "title": "尺寸不适配",
        "summary": "占地方",
        "frequency": 2,
        "evidence": [],
    }
    finding_b = {
        "item_key": "risk-2",
        "item_type": "pitfall",
        "section_key": "pitfalls",
        "title": "气味刺鼻",
        "summary": "开箱有味",
        "frequency": 1,
        "evidence": [],
    }
    tag_a = CorpusTag(
        platform="xiaohongshu",
        content_type="comment",
        content_id="c1",
        template_id="pitfall",
        tag_type="risk_type",
        tag_value="尺寸不适配",
    )
    tag_b = CorpusTag(
        platform="xiaohongshu",
        content_type="note",
        content_id="n1",
        template_id="pitfall",
        tag_type="risk_type",
        tag_value="气味",
    )
    current: dict = {"findings": [finding_a, finding_b], "tags": [tag_a, tag_b]}

    class FakePitfallStrategy(TemplateStrategy):
        template_id = "pitfall"

        async def analyze(self, ctx):
            return AnalysisOutcome(
                findings=[dict(item) for item in current["findings"]],
                tags=[tag.model_copy() for tag in current["tags"]],
                models_used=["fake-strategy"],
                notes_used=len(ctx.notes),
                comments_used=len(ctx.comments),
                demo_mode=True,
            )

        async def build_report(self, ctx):
            doc = build_document(
                task=ctx.task,
                status=ReportStatus.COMPLETE,
                pain_points=[],
                opportunities=[],
                summary="假模板摘要",
                stats=ReportStats(notes=len(ctx.notes), comments=len(ctx.comments)),
                attempts=[],
                limitations=[],
                llm=ReportLLMInfo(models_used=["fake-strategy"]),
                generated_at="2026-12-21T12:00:00+08:00",
                prompt_version=self.definition.prompt_version,
                template_id=self.definition.template_id,
                template_name=self.definition.name,
                template_version=self.definition.version,
                template_params=ctx.params,
            )
            return TemplateReportResult(doc=doc, markdown=render_markdown(doc))

    import xhs_insight.orchestrator as orchestrator_module

    def _fake_get_strategy(template_id, definition=None):
        return FakePitfallStrategy(definition or orchestrator.templates.require("pitfall"))

    # 复用分析任务路径不触发平台适配器
    def _forbidden_adapter(*args, **kwargs):
        raise AssertionError("不应触发平台适配器")

    runtime.orchestrator._create_adapter = _forbidden_adapter
    original = orchestrator_module.get_strategy
    orchestrator_module.get_strategy = _fake_get_strategy
    try:
        status = asyncio.run(orchestrator.execute_task(task_id))
        assert status == "report_ready"
        findings = repo.list_report_findings(task_id)
        assert [row["title"] for row in findings] == ["尺寸不适配", "气味刺鼻"]
        assert {row["item_key"] for row in findings} == {"risk-1", "risk-2"}
        tag_counts = {
            (row["tag_type"], row["tag_value"]): row["count"]
            for row in repo.list_corpus_tags(task_id)
        }
        assert tag_counts == {("risk_type", "尺寸不适配"): 1, ("risk_type", "气味"): 1}

        # 重跑：旧 findings/tags 被事务替换，不累积
        current["findings"] = [{**finding_b, "title": "气味刺鼻（更新）"}]
        current["tags"] = [
            CorpusTag(
                platform="xiaohongshu",
                content_type="note",
                content_id="n1",
                template_id="pitfall",
                tag_type="risk_type",
                tag_value="刺鼻",
            )
        ]
        status = asyncio.run(orchestrator.analyze_and_report(task_id, force=True))
        assert status == "report_ready"
        findings = repo.list_report_findings(task_id)
        assert [row["title"] for row in findings] == ["气味刺鼻（更新）"]
        assert [row["tag_value"] for row in repo.list_corpus_tags(task_id)] == ["刺鼻"]

        # 重跑结果为空时同样清空旧数据
        current["findings"] = []
        current["tags"] = []
        status = asyncio.run(orchestrator.analyze_and_report(task_id, force=True))
        assert status == "report_ready"
        assert repo.list_report_findings(task_id) == []
        assert repo.list_corpus_tags(task_id) == []
        report = repo.get_report(task_id)
        assert report is not None
        assert report["template_id"] == "pitfall"
        assert report["template_version"] == "1.0"
    finally:
        orchestrator_module.get_strategy = original
