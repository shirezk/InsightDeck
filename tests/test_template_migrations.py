"""0011 模板迁移与模板数据访问层测试（旧库升级、级联、回滚与扩展方法）。"""

from __future__ import annotations

import json
import sqlite3
from pathlib import Path

import pytest

from xhs_insight.analysis_templates import default_registry
from xhs_insight.models import Comment, CorpusTag, Evidence, Note, TemplateItem
from xhs_insight.storage.repository import Repository
from xhs_insight.storage.sqlite import MIGRATIONS_DIR, Database


def _apply_migrations_until(db: Database, max_version: int) -> None:
    """按文件顺序应用旧版本迁移，模拟已停留在 0010 的历史数据库。"""
    with db.connection() as conn:
        conn.execute("PRAGMA journal_mode = WAL")
        conn.execute(
            "CREATE TABLE IF NOT EXISTS schema_migrations ("
            "version INTEGER PRIMARY KEY, name TEXT NOT NULL, applied_at TEXT NOT NULL)"
        )
        for file in sorted(MIGRATIONS_DIR.glob("*.sql")):
            version = int(file.stem.split("_", 1)[0])
            if version > max_version:
                continue
            conn.executescript(file.read_text(encoding="utf-8"))
            conn.execute(
                "INSERT INTO schema_migrations(version, name, applied_at) VALUES (?, ?, ?)",
                (version, file.name, "2026-12-01T00:00:00Z"),
            )


def _seed_old_database(db: Database) -> None:
    with db.transaction() as conn:
        conn.execute(
            "INSERT INTO tasks (id, keyword, mode, status, params_json, source_used, "
            "notes_count, comments_count, created_at, updated_at, finished_at) "
            "VALUES ('old-task', '人体工学椅', 'run', 'report_ready', '{\"keyword\":\"人体工学椅\"}', "
            "'demo_xhs', 1, 1, '2026-12-01T00:00:00Z', '2026-12-01T00:05:00Z', '2026-12-01T00:05:00Z')",
        )
        conn.execute(
            "INSERT INTO notes (task_id, platform, note_id, source, title, content, content_hash, "
            "content_type, collected_at) VALUES ('old-task', 'xiaohongshu', 'n-old', 'demo_xhs', "
            "'旧笔记', '久坐腰疼', 'h1', 'note', '2026-12-01T00:00:00Z')",
        )
        conn.execute(
            "INSERT INTO comments (task_id, platform, comment_id, note_id, source, content, "
            "content_hash, collected_at) VALUES ('old-task', 'xiaohongshu', 'c-old', 'n-old', "
            "'demo_xhs', '腰托太硬', 'h2', '2026-12-01T00:00:00Z')",
        )
        conn.execute(
            "INSERT INTO pain_points (task_id, rank, title, description, frequency, intensity, "
            "solution_gap, opportunity_score, evidence_json, created_at) VALUES ('old-task', 1, "
            "'久坐腰疼', '旧报告痛点', 1, 4, 4, 82.5, '[]', '2026-12-01T00:00:00Z')",
        )
        old_doc = {
            "schema_version": "1.1",
            "report_id": "old-report",
            "task_id": "old-task",
            "keyword": "人体工学椅",
            "generated_at": "2026-12-01T00:05:00+08:00",
            "status": "complete",
            "pain_points": [{"rank": 1, "title": "久坐腰疼", "opportunity_score": 82.5}],
        }
        conn.execute(
            "INSERT INTO reports (id, task_id, status, markdown, json, file_path_md, "
            "file_path_json, created_at) VALUES ('old-report', 'old-task', 'complete', "
            "'# 旧报告', ?, 'reports/old.md', 'reports/old.json', '2026-12-01T00:05:00Z')",
            (json.dumps(old_doc, ensure_ascii=False),),
        )
        conn.execute(
            "INSERT INTO llm_calls (task_id, stage, chunk_index, model, is_fallback, attempt, "
            "prompt_tokens, completion_tokens, latency_ms, status, created_at) VALUES "
            "('old-task', 'extract', 1, 'fake-model', 0, 1, 10, 5, 100, 'ok', '2026-12-01T00:01:00Z')",
        )
        conn.execute(
            "INSERT INTO watch_rules (id, name, keyword, params_json, interval_minutes, enabled, "
            "next_run_at, created_at, updated_at) VALUES ('old-rule', '旧订阅', '人体工学椅', "
            "'{\"mode\":\"run\"}', 1440, 1, '2026-12-02T00:00:00Z', '2026-12-01T00:00:00Z', "
            "'2026-12-01T00:00:00Z')",
        )
        conn.execute(
            "INSERT INTO golden_pain_points (keyword, title, aliases_json, created_at) VALUES "
            "('人体工学椅', '久坐腰疼', '[]', '2026-12-01T00:00:00Z')",
        )


def _save_report(
    repo: Repository,
    task_id: str,
    *,
    findings: list | None = None,
    tags: list | None = None,
    template_id: str = "pain_point",
    markdown: str = "# 报告",
) -> None:
    repo.save_report_bundle(
        report_id=f"report-{task_id}-{template_id}",
        task_id=task_id,
        status="complete",
        markdown=markdown,
        json_text=json.dumps({"task_id": task_id, "template_id": template_id}, ensure_ascii=False),
        file_path_md=f"/tmp/{task_id}.md",
        file_path_json=f"/tmp/{task_id}.json",
        created_at="2026-12-21T00:00:00Z",
        template_id=template_id,
        template_version="1.0",
        template_params_json="{}",
        prompt_version="2026.12-v1",
        findings=findings,
        tags=tags,
    )


def _sample_finding(key: str = "risk-1", title: str = "尺寸不适配") -> TemplateItem:
    return TemplateItem(
        item_key=key,
        item_type="pitfall",
        title=title,
        summary="多条评论提到尺寸偏小",
        entity="某品牌",
        category="尺寸/适配",
        severity="中",
        frequency=3,
        score=81.5,
        payload={"objects": ["某品牌"]},
        evidence=[
            Evidence(type="comment", id="c-1", quote="座深太浅", platform="xiaohongshu")
        ],
        tags=["尺寸/适配"],
    )


def test_upgrade_from_0010_keeps_old_data_and_defaults_pain_point(tmp_path: Path) -> None:
    db = Database(tmp_path / "old.db")
    _apply_migrations_until(db, 10)
    _seed_old_database(db)

    applied = db.migrate()
    assert 11 in applied

    repo = Repository(db)
    task = repo.get_task("old-task")
    assert task is not None
    assert task["template_id"] == "pain_point"
    assert task["template_version"] == "1.0"
    assert task["template_params_json"] == "{}"
    assert task["corpus_task_id"] is None
    assert task["keyword"] == "人体工学椅"

    report = repo.get_report("old-task")
    assert report is not None
    assert report["template_id"] == "pain_point"
    assert report["template_version"] == "1.0"
    assert report["template_params_json"] == "{}"
    assert report["prompt_version"] == ""
    assert report["markdown"] == "# 旧报告"

    # 旧报告 JSON 没有模板字段，仍可按 ReportDocument 默认值兼容读取
    from xhs_insight.models import ReportDocument

    old_document = ReportDocument.model_validate(json.loads(report["json"]))
    assert old_document.template_id == "pain_point"
    assert old_document.template_version == "1.0"
    assert old_document.template_payload.sections == []
    assert old_document.pain_points[0].title == "久坐腰疼"

    points = repo.list_pain_points("old-task")
    assert [point.title for point in points] == ["久坐腰疼"]
    assert points[0].opportunity_score == 82.5

    llm_calls = repo.list_llm_calls("old-task")
    assert llm_calls and llm_calls[0]["template_id"] == "pain_point"
    rule = repo.get_watch_rule("old-rule")
    assert rule is not None
    assert rule["template_id"] == "pain_point"
    assert rule["template_params_json"] == "{}"
    assert repo.list_golden_items("人体工学椅")[0]["title"] == "久坐腰疼"

    with db.connection() as conn:
        tables = {
            row["name"]
            for row in conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'").fetchall()
        }
        indexes = {
            row["name"]
            for row in conn.execute("SELECT name FROM sqlite_master WHERE type = 'index'").fetchall()
        }
    assert {
        "report_templates",
        "report_findings",
        "corpus_tags",
        "report_finding_feedback",
        "watch_rule_runs",
    } <= tables
    assert {
        "idx_tasks_template",
        "idx_tasks_corpus",
        "idx_reports_template",
        "idx_report_templates_current",
        "idx_findings_task_section_rank",
        "idx_findings_entity",
        "idx_corpus_tags_filter",
        "idx_corpus_tags_content",
        "idx_llm_task_template",
        "idx_watch_rule_runs_rule_time",
        "idx_finding_feedback_task",
    } <= indexes


def test_delete_task_cascades_template_data(tmp_path: Path) -> None:
    db = Database(tmp_path / "cascade.db")
    db.migrate()
    repo = Repository(db)
    task = repo.create_task(
        task_id="task-cascade", keyword="人体工学椅", mode="run", params_json="{}"
    )
    repo.save_notes_comments(
        task["id"],
        [
            Note(
                note_id="n-1",
                source="demo_xhs",
                title="标题",
                content="内容",
                content_hash="h1",
                collected_at="2026-12-21T00:00:00Z",
            )
        ],
        [
            Comment(
                comment_id="c-1",
                note_id="n-1",
                source="demo_xhs",
                content="座深太浅",
                content_hash="h2",
                collected_at="2026-12-21T00:00:00Z",
            )
        ],
    )
    finding = _sample_finding()
    tag = CorpusTag(
        platform="xiaohongshu",
        content_type="comment",
        content_id="c-1",
        template_id="pitfall",
        tag_type="risk_type",
        tag_value="尺寸/适配",
    )
    _save_report(
        repo,
        task["id"],
        template_id="pitfall",
        findings=[finding],
        tags=[tag],
        markdown="# 避雷",
    )
    feedback = repo.upsert_finding_feedback(
        task_id=task["id"], item_key="risk-1", verdict="useful", template_id="pitfall"
    )
    assert feedback["finding_id"] is not None

    repo.delete_task(task["id"])

    with db.connection() as conn:
        assert (
            conn.execute("SELECT COUNT(*) AS c FROM tasks WHERE id = ?", (task["id"],)).fetchone()["c"]
            == 0
        )
        for table in (
            "notes",
            "comments",
            "source_attempts",
            "reports",
            "report_findings",
            "corpus_tags",
            "report_finding_feedback",
        ):
            count = conn.execute(
                f"SELECT COUNT(*) AS c FROM {table} WHERE task_id = ?", (task["id"],)
            ).fetchone()["c"]
            assert count == 0, table


def test_delete_source_task_keeps_child_report_and_clears_corpus_task_id(tmp_path: Path) -> None:
    db = Database(tmp_path / "reuse.db")
    db.migrate()
    repo = Repository(db)
    default_registry().sync_to_repo(repo)
    parent = repo.create_task(
        task_id="parent-task", keyword="人体工学椅", mode="collect", status="collected", params_json="{}"
    )
    repo.save_notes_comments(
        parent["id"],
        [
            Note(
                note_id="n-parent",
                source="demo_xhs",
                title="父任务笔记",
                content="腰托太硬",
                content_hash="hp",
                collected_at="2026-12-21T00:00:00Z",
            )
        ],
        [
            Comment(
                comment_id="c-parent",
                note_id="n-parent",
                source="demo_xhs",
                content="坐久腰疼",
                content_hash="hc",
                collected_at="2026-12-21T00:00:00Z",
            )
        ],
    )
    repo.update_task(parent["id"], notes_count=1, comments_count=1)
    repo.insert_attempt(
        task_id=parent["id"],
        source_id="demo_xhs",
        platform="xiaohongshu",
        attempt_order=1,
        started_at="2026-12-21T00:00:00Z",
        finished_at="2026-12-21T00:00:01Z",
        outcome="success",
        notes_valid=1,
        comments_valid=1,
    )

    child = repo.create_reuse_analysis_task(
        task_id="child-task",
        source_task_id=parent["id"],
        keyword="人体工学椅",
        params_json="{}",
        template_id="pitfall",
        template_version="1.0",
        template_params_json='{"brands":[]}',
    )
    assert child["corpus_task_id"] == parent["id"]
    assert child["cache_key"] is None
    assert child["template_id"] == "pitfall"
    assert child["copied_notes"] == 1 and child["copied_comments"] == 1
    assert child["copied_attempts"] == 1
    assert child["notes_count"] == 1 and child["comments_count"] == 1
    assert len(repo.list_attempts(child["id"])) == 1

    _save_report(repo, child["id"], template_id="pitfall", markdown="# 子报告")
    linked = repo.list_linked_reports(parent["id"])
    assert {item["report_task_id"] for item in linked} == {child["id"]}
    assert linked[0]["template_name"] == "避雷与踩坑报告"
    assert linked[0]["is_self"] is False

    repo.delete_task(parent["id"])
    assert repo.get_task(parent["id"]) is None
    child_after = repo.get_task(child["id"])
    assert child_after is not None
    assert child_after["corpus_task_id"] is None
    assert len(repo.load_notes(child["id"])) == 1
    assert len(repo.load_comments(child["id"])) == 1
    assert repo.get_report(child["id"]) is not None

    # 删除子任务只清理自身数据
    repo.delete_task(child["id"])
    assert repo.get_report(child["id"]) is None
    assert repo.load_notes(child["id"]) == []


def test_create_reuse_analysis_task_rolls_back_on_failure(tmp_path: Path) -> None:
    db = Database(tmp_path / "reuse-fail.db")
    db.migrate()
    repo = Repository(db)
    parent = repo.create_task(
        task_id="parent-2", keyword="关键词", mode="collect", status="collected", params_json="{}"
    )
    repo.save_notes_comments(
        parent["id"],
        [
            Note(
                note_id="n-1",
                source="demo_xhs",
                title="标题",
                content="内容",
                content_hash="h1",
                collected_at="2026-12-21T00:00:00Z",
            )
        ],
        [],
    )
    with pytest.raises(sqlite3.IntegrityError):
        # 子任务 ID 与已有任务冲突，整个事务回滚，不产生半份语料
        repo.create_reuse_analysis_task(
            task_id=parent["id"],
            source_task_id=parent["id"],
            keyword="关键词",
            params_json="{}",
        )
    assert len(repo.load_notes(parent["id"])) == 1

    with pytest.raises(ValueError):
        repo.create_reuse_analysis_task(
            task_id="child-missing-source",
            source_task_id="not-exist",
            keyword="关键词",
            params_json="{}",
        )
    assert repo.get_task("child-missing-source") is None

    empty = repo.create_task(
        task_id="empty-source", keyword="空语料", mode="collect", status="collected", params_json="{}"
    )
    with pytest.raises(ValueError):
        repo.create_reuse_analysis_task(
            task_id="child-empty",
            source_task_id=empty["id"],
            keyword="空语料",
            params_json="{}",
        )
    assert repo.get_task("child-empty") is None


def test_save_report_bundle_rolls_back_on_error_and_replaces_on_rerun(tmp_path: Path) -> None:
    db = Database(tmp_path / "rollback.db")
    db.migrate()
    repo = Repository(db)
    task = repo.create_task(
        task_id="task-rollback", keyword="人体工学椅", mode="run", params_json="{}"
    )
    first_tag = CorpusTag(
        platform="xiaohongshu",
        content_type="comment",
        content_id="c-1",
        template_id="pitfall",
        tag_type="risk_type",
        tag_value="尺寸/适配",
    )
    _save_report(
        repo,
        task["id"],
        template_id="pitfall",
        findings=[_sample_finding("risk-1", "旧雷点")],
        tags=[first_tag],
        markdown="# 旧版报告",
    )

    bad_tag = {
        "platform": "xiaohongshu",
        "content_type": "invalid-type",
        "content_id": "c-2",
        "tag_type": "risk_type",
        "tag_value": "售后困难",
    }
    with pytest.raises(sqlite3.IntegrityError):
        _save_report(
            repo,
            task["id"],
            template_id="pitfall",
            findings=[_sample_finding("risk-2", "新雷点")],
            tags=[bad_tag],
            markdown="# 损坏报告",
        )

    report = repo.get_report(task["id"])
    assert report is not None and report["markdown"] == "# 旧版报告"
    findings = repo.list_report_findings(task["id"], template_id="pitfall")
    assert [item["title"] for item in findings] == ["旧雷点"]
    tags = repo.list_corpus_tags(task["id"], template_id="pitfall")
    assert [(tag["tag_type"], tag["tag_value"], tag["count"]) for tag in tags] == [
        ("risk_type", "尺寸/适配", 1)
    ]

    # 重跑同一模板时先删旧 findings / tags 再写新结果
    new_tag = dict(bad_tag, content_type="note", content_id="n-1")
    _save_report(
        repo,
        task["id"],
        template_id="pitfall",
        findings=[_sample_finding("risk-2", "新雷点")],
        tags=[new_tag],
        markdown="# 新版报告",
    )
    report = repo.get_report(task["id"])
    assert report is not None and report["markdown"] == "# 新版报告"
    findings = repo.list_report_findings(task["id"], template_id="pitfall")
    assert [item["title"] for item in findings] == ["新雷点"]
    assert findings[0]["item_key"] == "risk-2"
    assert findings[0]["payload"] == {"objects": ["某品牌"]}
    assert findings[0]["evidence"][0]["id"] == "c-1"
    tags = repo.list_corpus_tags(task["id"], template_id="pitfall")
    assert [(tag["tag_value"], tag["count"]) for tag in tags] == [("售后困难", 1)]

    # 首次保存失败时不产生报告或半份结果
    task2 = repo.create_task(
        task_id="task-rollback-new", keyword="新任务", mode="run", params_json="{}"
    )
    with pytest.raises(sqlite3.IntegrityError):
        _save_report(
            repo,
            task2["id"],
            template_id="pitfall",
            findings=[_sample_finding("risk-9", "半份结果")],
            tags=[bad_tag],
        )
    assert repo.get_report(task2["id"]) is None
    assert repo.list_report_findings(task2["id"]) == []
    assert repo.list_corpus_tags(task2["id"]) == []


def test_repository_template_feedback_tags_and_watch_runs(tmp_path: Path) -> None:
    db = Database(tmp_path / "repo.db")
    db.migrate()
    repo = Repository(db)
    registry = default_registry()
    registry.sync_to_repo(repo)

    # 模板同步：十一个内置模板均为当前版本
    rows = repo.list_report_templates()
    assert {row["template_id"] for row in rows} == {
        "pain_point",
        "pitfall",
        "buying_compare",
        "reputation",
        "company_reputation",
        "faq",
        "persona_journey",
        "content_insight",
        "recommendation",
        "voc",
        "category_landscape",
        "monitoring",
    }
    assert repo.get_current_report_template("pitfall")["name"] == "避雷与踩坑报告"
    assert repo.set_report_template_enabled("pitfall", False) is True
    assert repo.get_report_template("pitfall", "1.0")["enabled"] == 0
    # 重复同步保留既有停用状态
    registry.sync_to_repo(repo)
    assert repo.get_report_template("pitfall", "1.0")["enabled"] == 0
    assert [row["template_id"] for row in repo.list_report_templates()] == [
        "buying_compare",
        "pain_point",
        "company_reputation",
        "content_insight",
        "faq",
        "persona_journey",
        "recommendation",
        "reputation",
        "category_landscape",
        "monitoring",
        "voc",
    ]
    assert len(repo.list_report_templates(include_disabled=True)) == 12

    task = repo.create_task(
        task_id="task-repo",
        keyword="人体工学椅",
        mode="run",
        params_json="{}",
        template_id="pitfall",
        template_params_json='{"brands":["某品牌"]}',
    )
    assert task["template_id"] == "pitfall"
    assert task["template_params_json"] == '{"brands":["某品牌"]}'
    repo.save_notes_comments(
        task["id"],
        [
            Note(
                note_id="n-repo",
                source="demo_xhs",
                title="标题",
                content="腰托太硬",
                content_hash="h-repo",
                collected_at="2026-12-21T00:00:00Z",
            )
        ],
        [
            Comment(
                comment_id="c-1",
                note_id="n-repo",
                source="demo_xhs",
                content="座深太浅",
                content_hash="hc-repo",
                collected_at="2026-12-21T00:00:00Z",
            )
        ],
    )
    _save_report(
        repo,
        task["id"],
        template_id="pitfall",
        findings=[_sample_finding()],
        tags=[
            CorpusTag(
                platform="xiaohongshu",
                content_type="comment",
                content_id="c-1",
                template_id="pitfall",
                tag_type="risk_type",
                tag_value="尺寸/适配",
            ),
            CorpusTag(
                platform="xiaohongshu",
                content_type="comment",
                content_id="c-2",
                template_id="pitfall",
                tag_type="risk_type",
                tag_value="尺寸/适配",
            ),
            CorpusTag(
                platform="bilibili",
                content_type="note",
                content_id="n-1",
                template_id="pitfall",
                tag_type="object",
                tag_value="某品牌",
            ),
        ],
    )
    tags = repo.list_corpus_tags(task["id"], template_id="pitfall", tag_type="risk_type")
    assert tags == [
        {"template_id": "pitfall", "tag_type": "risk_type", "tag_value": "尺寸/适配", "count": 2}
    ]
    content_tags = repo.list_content_tags(
        task["id"], template_id="pitfall", tag_type="object"
    )
    assert [(row["platform"], row["content_type"], row["content_id"]) for row in content_tags] == [
        ("bilibili", "note", "n-1")
    ]

    # 条目反馈：自动关联 finding_id，重复提交覆盖，删除返回布尔值
    created = repo.upsert_finding_feedback(
        task_id=task["id"], item_key="risk-1", verdict="useful", template_id="pitfall"
    )
    assert created["verdict"] == "useful" and created["finding_id"] is not None
    updated = repo.upsert_finding_feedback(
        task_id=task["id"], item_key="risk-1", verdict="useless", template_id="pitfall"
    )
    assert updated["verdict"] == "useless"
    assert len(repo.list_finding_feedback(task["id"], template_id="pitfall")) == 1
    assert repo.delete_finding_feedback(task["id"], "risk-1", template_id="pitfall") is True
    assert repo.delete_finding_feedback(task["id"], "risk-1", template_id="pitfall") is False

    # 关联报告列表：自身报告 + 子分析报告
    child = repo.create_reuse_analysis_task(
        task_id="task-repo-child",
        source_task_id=task["id"],
        keyword="人体工学椅",
        params_json="{}",
        template_id="pain_point",
    )
    assert child["corpus_task_id"] == task["id"]
    _save_report(repo, child["id"], template_id="pain_point", markdown="# 痛点")
    linked = repo.list_linked_reports(task["id"])
    assert [(item["report_task_id"], item["is_self"]) for item in linked] == [
        (task["id"], True),
        (child["id"], False),
    ]
    assert {item["template_name"] for item in linked} == {"避雷与踩坑报告", "痛点与机会报告"}

    # 订阅运行记录
    rule = repo.create_watch_rule(
        rule_id="rule-1",
        name="订阅",
        keyword="人体工学椅",
        params_json="{}",
        interval_minutes=1440,
        enabled=True,
        next_run_at="2026-12-22T00:00:00Z",
    )
    run_id = repo.insert_watch_rule_run(
        rule_id=rule["id"], task_id=task["id"], run_at="2026-12-21T00:00:00Z", status="created"
    )
    assert run_id > 0
    assert repo.get_latest_successful_watch_run(rule["id"]) is None
    assert repo.update_watch_rule_run_status(task_id=task["id"], status="succeeded") is True
    success = repo.get_latest_successful_watch_run(rule["id"])
    assert success is not None and success["task_id"] == task["id"]
    assert repo.get_latest_successful_watch_run(rule["id"], exclude_task_id=task["id"]) is None
    runs = repo.list_watch_rule_runs(rule["id"], limit=5)
    assert len(runs) == 1 and runs[0]["status"] == "succeeded"
