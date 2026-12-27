"""模板工作台页面测试：新建研究页、任务详情、报告页、报告中心与采集原文页。"""

from __future__ import annotations

import json
import re
from pathlib import Path

from fastapi.testclient import TestClient

from tests.conftest import make_settings
from tests.test_template_reports import _seed_compare_report, _seed_pitfall_report
from xhs_insight.models import Comment, CorpusTag, Note
from xhs_insight.web.app import create_app

ROOT = Path(__file__).resolve().parents[1]


def _make_app(tmp_path: Path, monkeypatch):
    monkeypatch.delenv("DEEPSEEK_API_KEY", raising=False)
    settings = make_settings(tmp_path)
    app = create_app(settings)
    return app, app.state.repo, settings


def _seed_task(
    repo,
    task_id: str,
    *,
    keyword: str = "人体工学椅",
    template_id: str = "pain_point",
    status: str = "collected",
    notes: int = 12,
    comments: int = 40,
    quality: float | None = 80,
    corpus_task_id: str | None = None,
    template_params: dict | None = None,
    demo_mode: bool = True,
    platforms: list[str] | None = None,
) -> dict:
    params = {
        "keyword": keyword,
        "demo_mode": demo_mode,
        "platforms": platforms or ["xiaohongshu"],
    }
    task = repo.create_task(
        task_id=task_id,
        keyword=keyword,
        mode="run",
        status=status,
        params_json=json.dumps(params, ensure_ascii=False),
        template_id=template_id,
        template_version="1.0",
        template_params_json=json.dumps(template_params or {}, ensure_ascii=False),
        corpus_task_id=corpus_task_id,
    )
    repo.update_task(
        task_id,
        notes_count=notes,
        comments_count=comments,
        quality_score=quality,
    )
    return task


def _seed_report(
    repo,
    settings,
    task_id: str,
    *,
    keyword: str,
    template_id: str = "pain_point",
    report_status: str = "complete",
    created_at: str = "2026-12-21T00:00:00Z",
) -> None:
    doc = {
        "schema_version": "1.1",
        "task_id": task_id,
        "keyword": keyword,
        "status": report_status,
        "template_id": template_id,
        "template_version": "1.0",
        "template_params": {},
        "template_payload": {"sections": []},
        "pain_points": [],
        "opportunities": [],
    }
    repo.upsert_report(
        report_id=f"report-{task_id}",
        task_id=task_id,
        status=report_status,
        markdown=f"# {keyword}",
        json_text=json.dumps(doc, ensure_ascii=False),
        file_path_md=str(settings.reports_dir_path / f"{task_id}.md"),
        file_path_json=str(settings.reports_dir_path / f"{task_id}.json"),
        created_at=created_at,
        template_id=template_id,
        template_version="1.0",
        template_params_json="{}",
    )


def test_dashboard_template_cards_dynamic_params_and_reuse_entry(tmp_path, monkeypatch) -> None:
    app, repo, _ = _make_app(tmp_path, monkeypatch)
    _seed_task(
        repo,
        "task-reuse-source",
        keyword="人体工学椅",
        status="report_ready",
        notes=28,
        comments=120,
    )
    with TestClient(app) as client:
        page = client.get("/")
        assert page.status_code == 200
        html = page.text

        # 模板卡片与默认值
        assert 'name="template_id"' in html
        for template_id, name in (
            ("pain_point", "痛点与机会报告"),
            ("pitfall", "避雷与踩坑报告"),
            ("buying_compare", "选购对比报告"),
            ("recommendation", "好物与礼物推荐"),
        ):
            assert f'data-template-card data-template-id="{template_id}"' in html
            assert name in html
        assert re.search(r'value="pain_point"[^>]*checked', html)
        assert "≥10 篇笔记" in html

        # 模板提示与动态参数区（服务端预渲染全部字段组，JS 按模板显隐）
        assert 'id="templateHint"' in html and 'aria-live="polite"' in html
        assert "当前模板：" in html and "痛点与机会报告 v1.0" in html
        assert 'id="templateParams"' in html
        assert 'data-template-params-for="pain_point">' in html
        assert 'data-template-params-for="pitfall" hidden>' in html
        assert 'data-template-params-for="buying_compare" hidden>' in html
        assert 'data-template-params-for="recommendation" hidden>' in html
        assert 'data-template-field data-field-name="recipients" data-field-type="string_list"' in html
        assert 'data-template-field data-field-name="preferences" data-field-type="string_list"' in html
        assert 'data-template-field data-field-name="occasion" data-field-type="string"' in html
        assert "当前模板无需额外参数" in html
        assert 'data-template-field data-field-name="brands" data-field-type="string_list"' in html
        assert 'data-template-field data-field-name="scenario" data-field-type="string_list"' in html
        assert 'data-template-field data-field-name="targets" data-field-type="string_list"' in html
        assert 'data-template-field data-field-name="budget_min" data-field-type="number"' in html
        assert 'data-template-field data-field-name="budget_max" data-field-type="number"' in html
        assert 'id="templateDemoWarning"' in html
        assert "演示模式仅支持痛点与机会报告" in html

        # 复用入口
        assert 'id="sourceModeNew"' in html and 'id="sourceModeReuse"' in html
        assert 'id="reuseTaskSelect"' in html
        assert 'value="task-reuse-source"' in html
        assert "28 笔记 / 120 评论" in html

        # 原有表单控件保留
        assert 'id="launchBtn"' in html and 'id="launchError"' in html
        assert 'data-platform-check' in html
        assert 'id="platformQuotaGrid"' in html
        assert 'id="collectOnly"' in html
        assert 'id="demoMode"' in html
        assert 'id="launchEstimate"' in html

        # 页面内嵌模板目录 JSON（切换模板无需额外请求）
        match = re.search(
            r'<script type="application/json" id="templateCatalog">(.*?)</script>',
            html,
            re.S,
        )
        assert match is not None
        catalog = {item["template_id"]: item for item in json.loads(match.group(1))}
        assert {"pain_point", "pitfall", "buying_compare"} <= set(catalog)
        assert catalog["buying_compare"]["input_schema"]["fields"][0]["name"] == "targets"
        assert catalog["buying_compare"]["threshold_hint"]
        assert catalog["pain_point"]["supports_demo"] is True
        assert catalog["pitfall"]["supports_demo"] is False

        # ?template_id= 可预选模板并展示对应参数组
        page_pitfall = client.get("/", params={"template_id": "pitfall"})
        assert page_pitfall.status_code == 200
        assert re.search(r'value="pitfall"[^>]*checked', page_pitfall.text)
        assert 'data-template-params-for="pitfall">' in page_pitfall.text
        assert 'data-template-params-for="pain_point" hidden>' in page_pitfall.text

        # 非法的 template_id 回退默认 pain_point
        fallback = client.get("/", params={"template_id": "not-exists"})
        assert fallback.status_code == 200
        assert re.search(r'value="pain_point"[^>]*checked', fallback.text)


def test_dashboard_prefill_keeps_template_hint_and_existing_values(tmp_path, monkeypatch) -> None:
    app, repo, _ = _make_app(tmp_path, monkeypatch)
    _seed_task(repo, "task-prefill", keyword="露营 装备", notes=15, comments=60)
    with TestClient(app) as client:
        html = client.get("/", params={"template_task": "task-prefill"}).text
        assert 'id="templateHint"' in html
        assert "已载入 任务 " in html and "的参数模板" in html
        assert 'value="露营 装备"' in html
        assert 'data-template-card data-template-id="pain_point"' in html


def test_task_detail_template_info_modal_linked_reports_and_corpus_source(
    tmp_path, monkeypatch
) -> None:
    app, repo, settings = _make_app(tmp_path, monkeypatch)
    _seed_task(
        repo,
        "src-task",
        keyword="洗地机",
        template_id="pain_point",
        status="report_ready",
        notes=20,
        comments=80,
        quality=82,
    )
    _seed_report(repo, settings, "src-task", keyword="洗地机", template_id="pain_point")
    _seed_task(
        repo,
        "child-task",
        keyword="洗地机",
        template_id="pitfall",
        status="report_ready",
        notes=20,
        comments=80,
        quality=78,
        corpus_task_id="src-task",
        template_params={"brands": ["品牌A"], "scenario": []},
        demo_mode=False,
        platforms=["xiaohongshu"],
    )
    _seed_report(
        repo,
        settings,
        "child-task",
        keyword="洗地机",
        template_id="pitfall",
        report_status="partial",
        created_at="2026-12-22T00:00:00Z",
    )
    with TestClient(app) as client:
        child_html = client.get("/tasks/child-task").text
        # 模板标签与动态结果计数
        assert 'data-task-template="pitfall"' in child_html
        assert "避雷与踩坑报告 v1.0" in child_html
        assert 'data-result-label="识别雷点"' in child_html
        assert "识别痛点" not in child_html
        # 复用来源链接
        assert 'data-corpus-source="src-task"' in child_html
        assert 'href="/tasks/src-task"' in child_html
        assert "语料来自任务" in child_html
        # 复用子任务不显示补采按钮及提示
        assert 'data-action="supplement"' not in child_html
        assert "补采缺失平台" not in child_html

        # “用其他模板分析”按钮与弹窗
        assert 'data-action="reanalyze-template"' in child_html
        assert 'id="reanalyzeModal"' in child_html
        assert 'id="reanalyzeTemplateSelect"' in child_html
        assert 'id="reanalyzeParams"' in child_html
        assert 'id="reanalyzeError"' in child_html
        assert 'data-action="submit-reanalyze"' in child_html
        assert 'data-action="cancel-reanalyze"' in child_html
        select_match = re.search(
            r'id="reanalyzeTemplateSelect".*?</select>', child_html, re.S
        )
        assert select_match is not None
        select_html = select_match.group(0)
        assert 'value="pain_point"' in select_html
        assert 'value="buying_compare"' in select_html
        assert 'value="recommendation"' in select_html
        assert 'value="pitfall"' not in select_html
        assert re.search(r'value="pain_point"[^>]*selected', select_html)
        # 弹窗内动态参数字段（排除当前模板）
        assert 'id="reanalyze-buying_compare-targets"' in child_html
        assert 'data-template-field data-field-name="targets"' in child_html
        assert 'id="reanalyze-pitfall-brands"' not in child_html

        # 源任务的关联报告区域包含自身与子分析报告
        src_html = client.get("/tasks/src-task").text
        assert 'id="linkedReports"' in src_html
        assert src_html.count("data-linked-report") == 2
        assert 'data-report-task-id="src-task"' in src_html
        assert 'data-report-task-id="child-task"' in src_html
        assert "避雷与踩坑报告 v1.0" in src_html
        assert "部分结果" in src_html
        assert "78" in src_html
        assert "查看报告" in src_html and "下载" in src_html
        assert "/reports/child-task" in src_html
        assert "/reports/child-task/download/md" in src_html
        # 源任务非复用任务仍保留正常采集按钮
        assert "补采" not in src_html or 'data-action="supplement"' in src_html

        # 子任务自身的关联报告只包含自己
        assert 'id="linkedReports"' in child_html
        assert 'data-report-task-id="child-task"' in child_html
        assert 'data-report-task-id="src-task"' not in child_html

        # URL 自动打开与预选模板
        modal_html = client.get(
            "/tasks/child-task",
            params={"reanalyze": "1", "template_id": "buying_compare"},
        ).text
        modal_tag = re.search(r'<div class="modal-backdrop" id="reanalyzeModal"[^>]*>', modal_html)
        assert modal_tag is not None and 'data-auto-open="1"' in modal_tag.group(0)
        assert re.search(r'value="buying_compare"[^>]*selected', modal_html)
        assert 'data-template-params-for="buying_compare">' in modal_html
        assert 'data-template-params-for="pain_point" hidden>' in modal_html


def test_task_detail_reanalyze_button_visibility_and_pain_point_label(
    tmp_path, monkeypatch
) -> None:
    app, repo, _ = _make_app(tmp_path, monkeypatch)
    _seed_task(repo, "task-empty", keyword="空任务", notes=0, comments=0, status="collected")
    _seed_task(repo, "task-running", keyword="运行中任务", notes=5, comments=10, status="analyzing")
    _seed_task(repo, "task-ready", keyword="可复用任务", notes=5, comments=10, status="report_ready")
    with TestClient(app) as client:
        empty_html = client.get("/tasks/task-empty").text
        assert 'data-action="reanalyze-template"' not in empty_html
        running_html = client.get("/tasks/task-running").text
        assert 'data-action="reanalyze-template"' not in running_html
        ready_html = client.get("/tasks/task-ready").text
        assert 'data-action="reanalyze-template"' in ready_html

        pain_html = client.get("/tasks/task-ready").text
        assert 'data-task-template="pain_point"' in pain_html
        assert 'data-result-label="识别痛点"' in pain_html
        assert "痛点与机会报告 v1.0" in pain_html
        assert 'id="reanalyzeModal"' in pain_html


def test_report_page_template_dom_and_feedback_targets(tmp_path, monkeypatch) -> None:
    app, repo, status = _seed_pitfall_report(tmp_path, monkeypatch)
    assert status == "report_ready"
    with TestClient(app) as client:
        html = client.get("/reports/rep-pitfall").text
        assert 'id="templateReportBody"' in html
        assert 'data-template-id="pitfall"' in html
        assert 'data-report-template="pitfall"' in html
        assert 'data-report-reanalyze' in html
        assert 'href="/tasks/rep-pitfall?reanalyze=1"' in html
        assert 'data-evidence-toggle="' in html
        assert 'data-evidence-panel="' in html
        assert 'aria-expanded="false"' in html
        assert 'aria-controls="evidence-' in html
        assert 'data-feedback-verdict="useful"' in html
        assert 'data-feedback-verdict="useless"' in html
        assert 'data-task-id="rep-pitfall"' in html
        assert 'data-template-id="pitfall"' in html
        assert 'data-item-key="' in html
        assert re.search(r'data-evidence-panel="[^"]+"\s+hidden', html)
        partial = (
            ROOT
            / "src"
            / "xhs_insight"
            / "web"
            / "templates"
            / "report_partials"
            / "_finding_controls.html"
        ).read_text(encoding="utf-8")
        assert "证据不足" in partial


def test_compare_report_page_compare_table_marker(tmp_path, monkeypatch) -> None:
    sub = tmp_path / "compare"
    sub.mkdir()
    app, repo, status = _seed_compare_report(sub, monkeypatch)
    assert status == "report_ready"
    with TestClient(app) as client:
        html = client.get("/reports/rep-compare").text
        assert 'id="templateReportBody"' in html
        assert 'data-template-id="buying_compare"' in html
        assert "data-compare-table" in html
        assert "总览对比表" in html
        assert 'data-report-reanalyze' in html
        assert 'href="/tasks/rep-compare?reanalyze=1"' in html


def test_reports_center_template_filter_and_related_task_links(tmp_path, monkeypatch) -> None:
    app, repo, settings = _make_app(tmp_path, monkeypatch)
    _seed_task(repo, "rep-pain", keyword="宠物 出行", template_id="pain_point", status="report_ready")
    _seed_report(repo, settings, "rep-pain", keyword="宠物 出行", template_id="pain_point")
    _seed_task(repo, "rep-pitfall", keyword="人体工学椅", template_id="pitfall", status="report_ready")
    _seed_report(repo, settings, "rep-pitfall", keyword="人体工学椅", template_id="pitfall")
    _seed_task(repo, "rep-compare", keyword="洗地机", template_id="buying_compare", status="report_ready")
    _seed_report(repo, settings, "rep-compare", keyword="洗地机", template_id="buying_compare")
    with TestClient(app) as client:
        all_html = client.get("/reports").text
        assert 'id="reportTemplateFilter"' in all_html
        for template_id in ("pain_point", "pitfall", "buying_compare", "recommendation"):
            assert f'value="{template_id}"' in all_html
        assert "全部模板" in all_html
        for keyword in ("宠物 出行", "人体工学椅", "洗地机"):
            assert keyword in all_html
        assert 'data-report-template="pitfall"' in all_html
        assert "避雷与踩坑报告 v1.0" in all_html
        assert "关联任务" in all_html
        assert 'href="/tasks/rep-pitfall"' in all_html

        pitfall_html = client.get("/reports", params={"template_id": "pitfall"}).text
        assert "人体工学椅" in pitfall_html
        assert "宠物 出行" not in pitfall_html
        assert "洗地机" not in pitfall_html
        assert 'id="reportTemplateFilter"' in pitfall_html
        assert re.search(r'value="pitfall"[^>]*selected', pitfall_html)
        assert "template_id=pitfall" in pitfall_html

        empty_html = client.get(
            "/reports", params={"template_id": "pitfall", "q": "完全不存在的关键词"}
        ).text
        assert 'id="reportTemplateFilter"' in empty_html
        assert "当前筛选条件下没有报告" in empty_html

        invalid_html = client.get("/reports", params={"template_id": "not-exists"}).text
        assert "宠物 出行" in invalid_html
        assert "人体工学椅" in invalid_html
        assert "洗地机" in invalid_html

        keyword_html = client.get("/reports", params={"q": "宠物"}).text
        assert "宠物 出行" in keyword_html
        assert "人体工学椅" not in keyword_html


def _seed_tagged_task(repo) -> str:
    task_id = "task-tagged"
    _seed_task(
        repo,
        task_id,
        keyword="人体工学椅",
        template_id="pitfall",
        status="report_ready",
        notes=2,
        comments=2,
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
    repo.replace_corpus_tags(
        task_id,
        "pitfall",
        [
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
                tag_type="entity",
                tag_value="品牌A",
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
        ],
    )
    return task_id


def test_data_view_tag_filter_controls_and_preserved_selection(tmp_path, monkeypatch) -> None:
    app, repo, _ = _make_app(tmp_path, monkeypatch)
    task_id = _seed_tagged_task(repo)
    _seed_task(repo, "task-untagged", keyword="无标签任务", notes=1, comments=1)
    with TestClient(app) as client:
        html = client.get(f"/tasks/{task_id}/data").text
        assert 'id="dataTagFilter"' in html
        assert "全部标签" in html
        assert 'data-tag-type="risk_type"' in html
        assert 'data-tag-value="尺寸不适配"' in html
        assert 'data-tag-value="品牌A"' in html
        assert "避雷与踩坑报告 · 风险类型" in html
        assert "避雷与踩坑报告 · 涉及对象" in html
        assert 'id="dataTagType"' in html and 'id="dataTagValue"' in html

        filtered = client.get(
            f"/tasks/{task_id}/data",
            params={"tag_type": "risk_type", "tag_value": "尺寸不适配"},
        ).text
        assert "命中笔记一" in filtered
        assert "命中评论一 尺寸不适配" in filtered
        assert "未命中笔记二" not in filtered
        assert "未命中评论二" not in filtered
        assert 'id="dataTagType" value="risk_type"' in filtered
        assert 'id="dataTagValue" value="尺寸不适配"' in filtered
        assert re.search(
            r'data-tag-type="risk_type" data-tag-value="尺寸不适配"[^>]*selected',
            filtered,
            re.S,
        )
        assert f'href="/tasks/{task_id}/data"' in filtered

        unknown = client.get(
            f"/tasks/{task_id}/data", params={"tag_type": "unknown", "tag_value": "x"}
        )
        assert unknown.status_code == 200
        assert "命中笔记一" in unknown.text
        assert "未命中笔记二" in unknown.text
        assert 'id="dataTagType" value=""' in unknown.text

        untagged = client.get("/tasks/task-untagged/data").text
        assert 'id="dataTagFilter"' not in untagged


def test_static_assets_bind_template_and_report_interactions() -> None:
    js = (ROOT / "src" / "xhs_insight" / "web" / "static" / "app.js").read_text(
        encoding="utf-8"
    )
    for needle in (
        '"/api/tasks"',
        "/analyses",
        "templateCatalog",
        "templateParams",
        "data-template-field",
        "sourceModeReuse",
        "reuseTaskSelect",
        "提交中…",
        "reanalyzeModal",
        "reanalyzeTemplateSelect",
        "reanalyzeParams",
        "data-action",
        "reanalyze-template",
        "data-evidence-toggle",
        "data-feedback-verdict",
        "finding-feedback",
        "dataTagFilter",
        "data-tag-type",
        "watchTemplateSelect",
        "watchTemplateParams",
        "data-watch-template-id",
        "data-watch-template-params",
        "fillWatchTemplateParams",
    ):
        assert needle in js, f"app.js 缺少 {needle}"
    css = (ROOT / "src" / "xhs_insight" / "web" / "static" / "app.css").read_text(
        encoding="utf-8"
    )
    for needle in (
        ".template-card",
        ".template-param-group",
        ".modal-backdrop",
        ".linked-report-row",
        ".watch-template-select",
        ".watch-run-row",
    ):
        assert needle in css, f"app.css 缺少 {needle}"


def test_watch_page_exposes_template_controls_and_run_history(tmp_path, monkeypatch) -> None:
    app, repo, _ = _make_app(tmp_path, monkeypatch)
    with TestClient(app) as client:
        html = client.get("/watch").text
        assert 'id="watchTemplateSelect"' in html
        assert 'id="watchTemplateParams"' in html
        assert 'data-template-params-for="pain_point">' in html
        assert 'data-template-params-for="monitoring" hidden>' in html
        assert 'id="watch-monitoring-compare_mode"' in html
        assert 'id="watch-monitoring-min_samples"' in html
        assert 'id="templateCatalog"' in html
        assert 'data-watch-runs' not in html  # 尚无规则
        created = client.post(
            "/api/watch-rules",
            json={
                "name": "页面监控规则",
                "keyword": "某品牌",
                "interval_minutes": 1440,
                "template_id": "monitoring",
                "template_params": {"compare_mode": "previous_success"},
            },
        )
        assert created.status_code == 201, created.text
        rule_id = created.json()["rule"]["id"]
        _seed_task(repo, "watch-page-task", keyword="某品牌", template_id="monitoring", status="report_ready")
        repo.insert_watch_rule_run(
            rule_id=rule_id,
            task_id="watch-page-task",
            run_at="2026-12-21T08:00:00Z",
            status="succeeded",
        )
        page = client.get("/watch").text
        assert 'data-watch-template="monitoring"' in page
        assert "舆情监控与异动预警 v1.0" in page
        assert f'data-watch-runs="{rule_id}"' in page
        assert "运行历史" in page
        assert 'href="/tasks/watch-page-task"' in page
        assert "成功" in page
        assert "data-watch-template-id=\"monitoring\"" in page
