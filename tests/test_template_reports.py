"""模板化报告测试：避雷 / 选购对比报告页、Markdown/HTML/JSON/CSV/ZIP/分享页、旧痛点兼容与降级提示。"""

from __future__ import annotations

import asyncio
import csv
import io
import json
import time
import zipfile
from pathlib import Path

from fastapi.testclient import TestClient

from tests.conftest import make_settings
from tests.test_template_buying_compare import _compare_corpus, _compare_payload
from tests.test_template_category_landscape import _category_corpus, _category_payload
from tests.test_template_content_insight import _content_corpus, _content_payload
from tests.test_template_faq import _faq_corpus, _faq_payload
from tests.test_template_persona_journey import _persona_corpus, _persona_payload
from tests.test_template_pitfall import (
    _install_fake_llm,
    _make_pitfall_corpus,
    _pitfall_payload,
)
from tests.test_template_recommendation import (
    _recommendation_corpus,
    _recommendation_payload,
)
from tests.test_template_reputation import _reputation_corpus, _reputation_payload
from tests.test_template_voc import _voc_corpus, _voc_payload
from xhs_insight.models import CollectRequest
from xhs_insight.pipeline.report import render_csv
from xhs_insight.web.app import create_app


def _make_app(tmp_path: Path):
    settings = make_settings(tmp_path)
    app = create_app(settings)
    return app, app.state.repo, app.state.orchestrator


def _seed_task(
    repo,
    orchestrator,
    task_id: str,
    *,
    keyword: str,
    template_id: str,
    params: dict,
    notes,
    comments,
):
    request = CollectRequest(
        keyword=keyword,
        template_id=template_id,
        template_params=params,
    )
    repo.create_task(
        task_id=task_id,
        keyword=keyword,
        mode="run",
        status="collected",
        params_json=json.dumps(request.model_dump(mode="json"), ensure_ascii=False),
        template_id=template_id,
        template_version="1.0",
        template_params_json=json.dumps(params, ensure_ascii=False),
    )
    repo.save_notes_comments(task_id, notes, comments)
    orchestrator._recompute_task_stats(task_id, request, True)
    return request


def _seed_pitfall_report(tmp_path: Path, monkeypatch, *, task_id: str = "rep-pitfall", notes=None, comments=None):
    _install_fake_llm(monkeypatch, [_pitfall_payload()])
    app, repo, orchestrator = _make_app(tmp_path)
    corpus_notes, corpus_comments = _make_pitfall_corpus()
    _seed_task(
        repo,
        orchestrator,
        task_id,
        keyword="人体工学椅",
        template_id="pitfall",
        params={"brands": [], "scenario": []},
        notes=corpus_notes if notes is None else notes,
        comments=corpus_comments if comments is None else comments,
    )
    status = asyncio.run(orchestrator.analyze_and_report(task_id))
    return app, repo, status


def _seed_compare_report(
    tmp_path: Path,
    monkeypatch,
    *,
    task_id: str = "rep-compare",
    targets=None,
    payload=None,
    notes=None,
    comments=None,
):
    _install_fake_llm(monkeypatch, [payload or _compare_payload()])
    app, repo, orchestrator = _make_app(tmp_path)
    corpus_notes, corpus_comments = _compare_corpus()
    params = {
        "targets": targets or ["品牌A", "品牌B"],
        "scenario": ["小户型"],
    }
    _seed_task(
        repo,
        orchestrator,
        task_id,
        keyword="洗地机",
        template_id="buying_compare",
        params=params,
        notes=corpus_notes if notes is None else notes,
        comments=corpus_comments if comments is None else comments,
    )
    status = asyncio.run(orchestrator.analyze_and_report(task_id))
    return app, repo, status


def test_pitfall_report_page_share_and_exports(tmp_path, monkeypatch) -> None:
    app, repo, status = _seed_pitfall_report(tmp_path, monkeypatch)
    assert status == "report_ready"
    task_id = "rep-pitfall"
    doc = json.loads(repo.get_report(task_id)["json"])
    first_key = doc["template_payload"]["sections"][0]["items"][0]["item_key"]

    with TestClient(app) as client:
        page = client.get(f"/reports/{task_id}")
        assert page.status_code == 200
        html = page.text
        assert 'id="templateReportBody"' in html
        assert 'data-template-id="pitfall"' in html
        assert 'data-report-template="pitfall"' in html
        assert "避雷与踩坑报告" in html and "v1.0" in html
        assert "雷点排行" in html
        assert "个别提及" in html
        assert "反向样本" in html
        assert "购前确认项" in html
        assert "样本与来源" in html
        assert "平台分解" in html
        assert "局限性与声明" in html
        assert "data-evidence-toggle" in html
        assert 'data-feedback-verdict="useful"' in html
        assert 'data-feedback-verdict="useless"' in html
        assert "data-evidence-panel" in html
        assert "data-report-reanalyze" in html
        assert f"/reports/{task_id}/download/md" in html
        assert f"/reports/{task_id}/download/package" in html

        # 条目反馈：接口写入后报告页反馈按钮带选中态，再次取消
        feedback = client.post(
            f"/api/tasks/{task_id}/finding-feedback",
            json={"item_key": first_key, "verdict": "useful"},
        )
        assert feedback.status_code == 200, feedback.text
        page_after = client.get(f"/reports/{task_id}").text
        assert "is-active" in page_after
        assert f'data-item-key="{first_key}"' in page_after
        deleted = client.delete(f"/api/tasks/{task_id}/finding-feedback/{first_key}")
        assert deleted.status_code == 200, deleted.text

        share = client.get(f"/reports/{task_id}/share")
        assert share.status_code == 200
        assert share.headers.get("x-robots-tag") == "noindex"
        assert "避雷与踩坑报告" in share.text
        assert "TEMPLATE REPORT" in share.text
        assert "雷点排行" in share.text
        assert "个别提及" in share.text

        md_resp = client.get(f"/reports/{task_id}/download/md")
        assert md_resp.status_code == 200
        md = md_resp.text
        assert "# 人体工学椅 避雷与踩坑报告" in md
        assert "模板：避雷与踩坑报告 v1.0" in md
        assert "雷点排行" in md
        assert "个别提及" in md
        assert "购前确认项" in md
        assert "局限性与声明" in md

        json_resp = client.get(f"/reports/{task_id}/download/json")
        assert json_resp.status_code == 200
        payload = json.loads(json_resp.text)
        assert payload["template_id"] == "pitfall"
        assert payload["template_name"] == "避雷与踩坑报告"
        assert payload["template_version"] == "1.0"
        assert payload["template_params"] == {"brands": [], "scenario": []}
        assert payload["prompt_version"] == "pitfall-2026.12-v1"
        section_keys = {section["key"] for section in payload["template_payload"]["sections"]}
        assert section_keys == {"pitfalls", "objects", "conditions", "checks"}
        assert payload["schema_version"] == "1.2"

        csv_resp = client.get(f"/reports/{task_id}/download/csv")
        assert csv_resp.status_code == 200
        csv_text = csv_resp.content.decode("utf-8-sig")
        rows = list(csv.reader(io.StringIO(csv_text)))
        header = rows[0]
        for column in ("risk_type", "title", "tier", "severity_max", "frequency", "evidence_count"):
            assert column in header
        title_index = header.index("title")
        tier_index = header.index("tier")
        by_title = {row[title_index]: row[tier_index] for row in rows[1:]}
        assert by_title["座深太浅"] == "main"
        assert by_title["椅脚断裂"] == "individual"
        assert any(row[tier_index] == "reverse" for row in rows[1:])

        html_resp = client.get(f"/reports/{task_id}/download/html")
        assert html_resp.status_code == 200
        exported_html = html_resp.text
        assert exported_html.startswith("<!DOCTYPE html>")
        assert "人体工学椅 避雷与踩坑报告" in exported_html
        assert "雷点排行" in exported_html
        assert "购前确认项" in exported_html
        assert "TEMPLATE REPORT · PITFALL" in exported_html

        package = client.get(f"/reports/{task_id}/download/package")
        assert package.status_code == 200
        with zipfile.ZipFile(io.BytesIO(package.content)) as archive:
            names = set(archive.namelist())
            assert names == {"report.md", "report.json", "pitfalls.csv", "report.html"}
            assert "避雷与踩坑报告" in archive.read("report.md").decode("utf-8")
            packaged = json.loads(archive.read("report.json").decode("utf-8"))
            assert packaged["template_id"] == "pitfall"
            assert packaged["template_payload"]["sections"]
            assert archive.read("pitfalls.csv").decode("utf-8-sig").startswith(
                "risk_type,title,tier"
            )
            assert archive.read("report.html").decode("utf-8").startswith("<!DOCTYPE html>")


def test_buying_compare_report_page_share_and_exports(tmp_path, monkeypatch) -> None:
    app, repo, status = _seed_compare_report(tmp_path, monkeypatch)
    assert status == "report_ready"
    task_id = "rep-compare"

    with TestClient(app) as client:
        page = client.get(f"/reports/{task_id}")
        assert page.status_code == 200
        html = page.text
        assert 'id="templateReportBody"' in html
        assert 'data-template-id="buying_compare"' in html
        assert 'data-report-template="buying_compare"' in html
        assert "选购对比报告" in html
        assert "总览对比表" in html
        assert "逐维度对比" in html
        assert "场景建议" in html
        assert "购前问题" in html
        assert "data-compare-table" in html
        assert "data-evidence-toggle" in html
        assert 'data-feedback-verdict="useful"' in html
        assert 'data-feedback-verdict="useless"' in html
        assert "999999" not in html
        assert "888888" not in html
        assert "样本与来源" in html and "局限性与声明" in html

        share = client.get(f"/reports/{task_id}/share")
        assert share.status_code == 200
        assert "选购对比报告" in share.text
        assert "总览对比表" in share.text
        assert "逐维度对比" in share.text

        md = client.get(f"/reports/{task_id}/download/md").text
        assert "# 洗地机 选购对比报告" in md
        assert "| 对象 | 样本 |" in md
        assert "逐维度对比" in md
        assert "购前问题" in md

        payload = json.loads(client.get(f"/reports/{task_id}/download/json").text)
        assert payload["template_id"] == "buying_compare"
        assert payload["template_name"] == "选购对比报告"
        assert payload["template_version"] == "1.0"
        assert payload["template_params"]["targets"] == ["品牌A", "品牌B"]
        assert payload["prompt_version"] == "buying_compare-2026.12-v1"
        section_keys = {section["key"] for section in payload["template_payload"]["sections"]}
        assert section_keys == {"overview", "dimensions", "scenarios", "decisions"}
        assert payload["template_payload"]["metrics"]["cross_platform_raw_interaction_summed"] is False

        csv_resp = client.get(f"/reports/{task_id}/download/csv")
        assert csv_resp.status_code == 200
        rows = list(csv.reader(io.StringIO(csv_resp.content.decode("utf-8-sig"))))
        header = rows[0]
        assert header[:4] == ["target", "dimension", "tendency", "tendency_label"]
        target_index = header.index("target")
        dimension_index = header.index("dimension")
        row_pairs = {(row[target_index], row[dimension_index]) for row in rows[1:]}
        assert ("品牌A", "价格") in row_pairs
        assert ("品牌B", "易用性") in row_pairs
        assert all("999999" not in ",".join(row) for row in rows)

        exported_html = client.get(f"/reports/{task_id}/download/html").text
        assert exported_html.startswith("<!DOCTYPE html>")
        assert "洗地机 选购对比报告" in exported_html
        assert "总览对比表" in exported_html
        assert "999999" not in exported_html

        package = client.get(f"/reports/{task_id}/download/package")
        with zipfile.ZipFile(io.BytesIO(package.content)) as archive:
            assert set(archive.namelist()) == {
                "report.md",
                "report.json",
                "comparison.csv",
                "report.html",
            }
            assert "选购对比报告" in archive.read("report.md").decode("utf-8")


def test_pain_point_report_compatibility(tmp_path, monkeypatch) -> None:
    monkeypatch.delenv("DEEPSEEK_API_KEY", raising=False)
    monkeypatch.delenv("MIMO_API_KEY", raising=False)
    monkeypatch.delenv("MIMO_BASE_URL", raising=False)
    settings = make_settings(tmp_path)
    app = create_app(settings)
    with TestClient(app) as client:
        created = client.post("/api/tasks", json={"keyword": "宠物 出行", "demo": True})
        assert created.status_code == 201, created.text
        task_id = created.json()["task_id"]
        deadline = time.time() + 10
        status = ""
        while time.time() < deadline:
            data = client.get(f"/api/tasks/{task_id}").json()
            status = data["task"]["status"]
            if status not in ("pending", "collecting", "analyzing"):
                break
            time.sleep(0.05)
        assert status == "report_ready", status

        page = client.get(f"/reports/{task_id}")
        assert page.status_code == 200
        assert "痛点排行榜" in page.text
        assert "机会与内容选题建议" in page.text
        assert "痛点机会报告" in page.text
        assert 'id="templateReportBody"' in page.text
        assert 'data-template-id="pain_point"' in page.text

        payload = json.loads(client.get(f"/reports/{task_id}/download/json").text)
        assert payload["template_id"] == "pain_point"
        assert payload["schema_version"] == "1.1"
        assert payload["template_payload"]["sections"] == []
        assert payload["pain_points"]

        csv_text = client.get(f"/reports/{task_id}/download/csv").content.decode("utf-8-sig")
        rows = list(csv.reader(io.StringIO(csv_text)))
        assert rows[0][:4] == ["rank", "title", "description", "persona"]

        share = client.get(f"/reports/{task_id}/share")
        assert share.status_code == 200
        assert "宠物 出行 痛点机会报告" in share.text
        assert "痛点排行榜" in share.text

        # 迁移前的旧报告 JSON 缺少模板字段时仍可打开页面、导出 CSV / HTML
        report = app.state.repo.get_report(task_id)
        legacy_doc = json.loads(report["json"])
        for key in (
            "template_id",
            "template_name",
            "template_version",
            "template_params",
            "template_payload",
            "prompt_version",
        ):
            legacy_doc.pop(key, None)
        legacy_doc["schema_version"] = "1.1"
        app.state.repo.upsert_report(
            report_id=legacy_doc["report_id"],
            task_id=task_id,
            status=report["status"],
            markdown=report["markdown"],
            json_text=json.dumps(legacy_doc, ensure_ascii=False),
            file_path_md=report["file_path_md"],
            file_path_json=report["file_path_json"],
            created_at=report["created_at"],
        )
        legacy_page = client.get(f"/reports/{task_id}")
        assert legacy_page.status_code == 200
        assert "痛点机会报告" in legacy_page.text
        assert "痛点排行榜" in legacy_page.text
        assert 'data-template-id="pain_point"' in legacy_page.text
        legacy_csv = client.get(f"/reports/{task_id}/download/csv")
        assert legacy_csv.status_code == 200
        assert legacy_csv.content.decode("utf-8-sig").splitlines()[0].startswith("rank,title")
        legacy_html = client.get(f"/reports/{task_id}/download/html")
        assert legacy_html.status_code == 200
        assert "痛点机会报告" in legacy_html.text
        assert legacy_html.text.startswith("<!DOCTYPE html>")


def test_template_report_degradation_warnings_and_partial_dom(tmp_path, monkeypatch) -> None:
    notes, _comments = _make_pitfall_corpus()
    app, repo, status = _seed_pitfall_report(
        tmp_path, monkeypatch, task_id="rep-partial", notes=notes[:2], comments=[]
    )
    assert status == "partial_report"
    with TestClient(app) as client:
        page = client.get("/reports/rep-partial")
        assert page.status_code == 200
        html = page.text
        assert "report-warning" in html
        assert "有效笔记数未达门槛" in html
        assert "部分结果" in html
        assert "样本观察" in html
        assert "data-evidence-toggle" in html
        assert "data-feedback-verdict" in html
        md = client.get("/reports/rep-partial/download/md").text
        assert "## 降级与提示" in md
        assert "有效笔记数未达门槛" in md
        assert "样本观察" in md
        share = client.get("/reports/rep-partial/share").text
        assert "有效笔记数未达门槛" in share
        payload = json.loads(client.get("/reports/rep-partial/download/json").text)
        assert payload["status"] == "partial"
        assert payload["template_payload"]["metrics"]["threshold_met"] is False


def test_compare_report_insufficient_object_dom(tmp_path, monkeypatch) -> None:
    app, _repo, status = _seed_compare_report(
        tmp_path,
        monkeypatch,
        task_id="rep-compare-insufficient",
        targets=["品牌A", "品牌C"],
    )
    assert status == "partial_report"
    with TestClient(app) as client:
        html = client.get("/reports/rep-compare-insufficient").text
        assert "样本不足" in html
        assert "对比对象「品牌C」样本不足" in html
        assert "证据不足" in html
        assert "data-evidence-toggle" in html
        md = client.get("/reports/rep-compare-insufficient/download/md").text
        assert "样本不足" in md
        assert "降级与提示" in md


def test_template_report_llm_unavailable_fallback_rendering(tmp_path, monkeypatch) -> None:
    # 未配置模型 Key 时模板报告使用规则降级并显示降级提示
    monkeypatch.delenv("DEEPSEEK_API_KEY", raising=False)
    monkeypatch.delenv("MIMO_API_KEY", raising=False)
    monkeypatch.delenv("MIMO_BASE_URL", raising=False)
    app, repo, orchestrator = _make_app(tmp_path)
    corpus_notes, corpus_comments = _make_pitfall_corpus()
    _seed_task(
        repo,
        orchestrator,
        "rep-fallback",
        keyword="人体工学椅",
        template_id="pitfall",
        params={"brands": [], "scenario": []},
        notes=corpus_notes,
        comments=corpus_comments,
    )
    fallback_status = asyncio.run(orchestrator.analyze_and_report("rep-fallback"))
    assert fallback_status == "partial_report"
    with TestClient(app) as client:
        html = client.get("/reports/rep-fallback").text
        assert "规则降级抽取" in html
        assert "降级" in html
        payload = json.loads(client.get("/reports/rep-fallback/download/json").text)
        assert payload["status"] == "partial"
        assert payload["template_payload"]["metrics"]["fallback_used"] is True
        md = client.get("/reports/rep-fallback/download/md").text
        assert "规则降级抽取" in md
        share = client.get("/reports/rep-fallback/share").text
        assert "规则降级抽取" in share


def test_stage2_templates_report_page_share_and_exports(tmp_path, monkeypatch) -> None:
    cases = [
        {
            "template_id": "reputation",
            "task_id": "rep-reputation",
            "keyword": "人体工学椅",
            "params": {
                "brands": ["某品牌A（小A）", "某品牌Z"],
                "dimensions": ["外观", "争议话题"],
            },
            "corpus": _reputation_corpus,
            "payload": _reputation_payload,
            "template_name": "品牌与单品口碑体检",
            "headings": ["口碑概览", "正向主题排行", "负向主题排行", "争议点", "平台分布"],
            "page_texts": ["正向证据", "负向证据", "某品牌Z"],
            "csv_name": "reputation.csv",
            "prompt_version": "reputation-2026.12-v1",
        },
        {
            "template_id": "faq",
            "task_id": "rep-faq",
            "keyword": "洗地机",
            "params": {"product": "某品牌A洗地机", "topics": ["安装", "小户型"]},
            "corpus": _faq_corpus,
            "payload": _faq_payload,
            "template_name": "FAQ 与购前问题库",
            "headings": ["购前问题", "使用问题", "售后问题", "主要异议"],
            "page_texts": ["回答要点", "以官方信息为准", "怎么安装？需要什么工具吗？"],
            "csv_name": "faq.csv",
            "prompt_version": "faq-2026.12-v1",
        },
        {
            "template_id": "persona_journey",
            "task_id": "rep-persona",
            "keyword": "人体工学椅",
            "params": {
                "category": "人体工学椅",
                "scenarios": ["办公久坐", "小户型", "不存在的场景"],
            },
            "corpus": _persona_corpus,
            "payload": _persona_payload,
            "template_name": "用户画像与购买路径",
            "headings": ["人群画像", "使用场景", "购买动机", "决策因素", "替代方案", "主要障碍"],
            "page_texts": ["未标注人群", "关联场景", "样本观察", "不存在的场景"],
            "csv_name": "persona_journey.csv",
            "prompt_version": "persona_journey-2026.12-v1",
        },
    ]
    for index, case in enumerate(cases):
        sub = tmp_path / f"case-{index}"
        sub.mkdir()
        app, repo, orchestrator = _make_app(sub)
        corpus_notes, corpus_comments = case["corpus"]()
        _install_fake_llm(monkeypatch, [case["payload"]()])
        _seed_task(
            repo,
            orchestrator,
            case["task_id"],
            keyword=case["keyword"],
            template_id=case["template_id"],
            params=case["params"],
            notes=corpus_notes,
            comments=corpus_comments,
        )
        status = asyncio.run(orchestrator.analyze_and_report(case["task_id"]))
        assert status == "report_ready", case["template_id"]
        doc = json.loads(repo.get_report(case["task_id"])["json"])
        usage = doc.get("corpus_usage") or {}
        assert usage.get("recorded") is True, case["template_id"]
        assert usage["collected_notes"] == len(corpus_notes)
        assert usage["analyzed_notes"] == len(corpus_notes)
        assert usage["collected_comments"] == len(corpus_comments)
        assert 0 <= usage["analyzed_comments"] <= usage["collected_comments"]
        assert usage["chunks"] >= 1
        first_key = next(
            item["item_key"]
            for section in doc["template_payload"]["sections"]
            for item in section["items"]
        )
        with TestClient(app) as client:
            page = client.get(f"/reports/{case['task_id']}")
            assert page.status_code == 200
            html = page.text
            assert 'id="templateReportBody"' in html
            assert f'data-template-id="{case["template_id"]}"' in html
            assert f'data-report-template="{case["template_id"]}"' in html
            assert case["template_name"] in html and "v1.0" in html
            assert case.get("kicker", "TEMPLATE REPORT ·") in html
            for heading in case["headings"]:
                assert heading in html, (case["template_id"], heading)
            for text in case["page_texts"]:
                assert text in html, (case["template_id"], text)
            assert "data-evidence-toggle" in html
            assert 'data-feedback-verdict="useful"' in html
            assert 'data-feedback-verdict="useless"' in html
            assert "data-evidence-panel" in html
            assert f'data-item-key="{first_key}"' in html
            assert "局限性与声明" in html
            assert "实际进入分析语料" in html
            assert "旧版本报告未记录实际进入分析的笔记/评论数" not in html
            if case["template_id"] == "reputation":
                assert "跨平台共识与平台特有主题" in html
                assert "跨平台共识 · 0 个" not in html
                assert "平台差异矩阵" in html
            if case["template_id"] == "persona_journey":
                assert "25岁" not in html and "女性" not in html

            feedback = client.post(
                f"/api/tasks/{case['task_id']}/finding-feedback",
                json={"item_key": first_key, "verdict": "useful"},
            )
            assert feedback.status_code == 200, feedback.text
            assert "is-active" in client.get(f"/reports/{case['task_id']}").text

            share = client.get(f"/reports/{case['task_id']}/share")
            assert share.status_code == 200
            assert share.headers.get("x-robots-tag") == "noindex"
            assert case["template_name"] in share.text
            assert "TEMPLATE REPORT" in share.text
            for heading in case["headings"]:
                assert heading in share.text, (case["template_id"], heading)
            for text in case["page_texts"][:2]:
                assert text in share.text, (case["template_id"], text)

            md = client.get(f"/reports/{case['task_id']}/download/md").text
            assert f"# {case['keyword']} {case['template_name']}" in md
            assert f"模板：{case['template_name']} v1.0" in md
            for heading in case["headings"]:
                assert f"## {heading}" in md, (case["template_id"], heading)
            assert "原文证据" in md
            assert "局限性与声明" in md
            for text in case["page_texts"][:2]:
                assert text in md, (case["template_id"], text)

            payload = json.loads(
                client.get(f"/reports/{case['task_id']}/download/json").text
            )
            assert payload["template_id"] == case["template_id"]
            assert payload["template_name"] == case["template_name"]
            assert payload["template_version"] == "1.0"
            assert payload["prompt_version"] == case["prompt_version"]
            assert payload["template_params"] == case["params"]
            section_keys = {
                section["key"] for section in payload["template_payload"]["sections"]
            }
            assert section_keys
            assert payload["template_payload"]["metrics"]["invalid_evidence_count"] >= 2

            csv_resp = client.get(f"/reports/{case['task_id']}/download/csv")
            assert csv_resp.status_code == 200
            rows = list(csv.reader(io.StringIO(csv_resp.content.decode("utf-8-sig"))))
            assert rows[0][:4] == ["section", "item_type", "item_key", "title"]
            assert {row[0] for row in rows[1:]} & section_keys
            assert all(row[-1] for row in rows[1:])  # 每行条目都带证据文本

            exported_html = client.get(
                f"/reports/{case['task_id']}/download/html"
            ).text
            assert exported_html.startswith("<!DOCTYPE html>")
            assert case["template_name"] in exported_html
            for heading in case["headings"]:
                assert f"<h2>{heading}</h2>" in exported_html, (
                    case["template_id"],
                    heading,
                )
            for text in case["page_texts"][:2]:
                assert text in exported_html, (case["template_id"], text)

            package = client.get(f"/reports/{case['task_id']}/download/package")
            assert package.status_code == 200
            with zipfile.ZipFile(io.BytesIO(package.content)) as archive:
                names = set(archive.namelist())
                assert names == {
                    "report.md",
                    "report.json",
                    case["csv_name"],
                    "report.html",
                }
                assert case["template_name"] in archive.read("report.md").decode("utf-8")
                packaged = json.loads(archive.read("report.json").decode("utf-8"))
                assert packaged["template_id"] == case["template_id"]


def test_stage3_templates_report_page_share_and_exports(tmp_path, monkeypatch) -> None:
    cases = [
        {
            "template_id": "content_insight",
            "task_id": "rep-content",
            "keyword": "人体工学椅",
            "params": {
                "content_types": ["图文", "视频", "测评", "不存在类型"],
                "focus": "小户型",
            },
            "corpus": _content_corpus,
            "payload": _content_payload,
            "template_name": "内容选题与爆款拆解",
            "headings": ["选题角度", "标题模式", "内容结构", "评论区问题", "平台差异"],
            "page_texts": ["同平台互动", "缺字幕", "避雷劝退"],
            "csv_name": "content_insight.csv",
            "prompt_version": "content_insight-2026.12-v1",
            "kicker": "CONTENT INSIGHT REPORT",
        },
        {
            "template_id": "voc",
            "task_id": "rep-voc",
            "keyword": "洗地机",
            "params": {
                "product": "某型号洗地机",
                "need_topics": ["快充", "烘干", "噪音", "不存在的主题"],
            },
            "corpus": _voc_corpus,
            "payload": _voc_payload,
            "template_name": "功能需求与 VOC 报告",
            "headings": ["必须具备", "加分项", "小众需求", "抱怨但无明确请求"],
            "page_texts": ["意愿强度", "需求优先级", "必须支持快充", "未明确表达"],
            "csv_name": "voc.csv",
            "prompt_version": "voc-2026.12-v1",
            "kicker": "VOC REPORT",
        },
        {
            "template_id": "category_landscape",
            "task_id": "rep-category",
            "keyword": "人体工学椅",
            "params": {
                "category": "人体工学椅",
                "brands": ["某品牌A（小A）", "某品牌B（小B）", "某品牌Z"],
            },
            "corpus": _category_corpus,
            "payload": _category_payload,
            "template_name": "品类与竞品格局",
            "headings": ["品牌提及分布", "价位带", "卖点矩阵", "常见对比组合"],
            "page_texts": ["不代表市场份额", "原文价格表达", "某品牌A × 某品牌B", "小A"],
            "csv_name": "category_landscape.csv",
            "prompt_version": "category_landscape-2026.12-v1",
            "kicker": "CATEGORY LANDSCAPE REPORT",
        },
    ]
    for index, case in enumerate(cases):
        sub = tmp_path / f"stage3-case-{index}"
        sub.mkdir()
        app, repo, orchestrator = _make_app(sub)
        corpus_notes, corpus_comments = case["corpus"]()
        _install_fake_llm(monkeypatch, [case["payload"]()])
        _seed_task(
            repo,
            orchestrator,
            case["task_id"],
            keyword=case["keyword"],
            template_id=case["template_id"],
            params=case["params"],
            notes=corpus_notes,
            comments=corpus_comments,
        )
        status = asyncio.run(orchestrator.analyze_and_report(case["task_id"]))
        assert status == "report_ready", case["template_id"]
        doc = json.loads(repo.get_report(case["task_id"])["json"])
        usage = doc.get("corpus_usage") or {}
        assert usage.get("recorded") is True, case["template_id"]
        assert usage["collected_notes"] == len(corpus_notes)
        assert usage["analyzed_notes"] == len(corpus_notes)
        assert usage["collected_comments"] == len(corpus_comments)
        assert 0 <= usage["analyzed_comments"] <= usage["collected_comments"]
        assert usage["chunks"] >= 1
        first_key = next(
            item["item_key"]
            for section in doc["template_payload"]["sections"]
            for item in section["items"]
        )
        with TestClient(app) as client:
            page = client.get(f"/reports/{case['task_id']}")
            assert page.status_code == 200
            html = page.text
            assert 'id="templateReportBody"' in html
            assert f'data-template-id="{case["template_id"]}"' in html
            assert f'data-report-template="{case["template_id"]}"' in html
            assert case["template_name"] in html and "v1.0" in html
            assert case.get("kicker", "TEMPLATE REPORT ·") in html
            for heading in case["headings"]:
                assert heading in html, (case["template_id"], heading)
            for text in case["page_texts"]:
                assert text in html, (case["template_id"], text)
            assert "data-evidence-toggle" in html
            assert 'data-feedback-verdict="useful"' in html
            assert 'data-feedback-verdict="useless"' in html
            assert "data-evidence-panel" in html
            assert f'data-item-key="{first_key}"' in html
            assert "局限性与声明" in html

            feedback = client.post(
                f"/api/tasks/{case['task_id']}/finding-feedback",
                json={"item_key": first_key, "verdict": "useful"},
            )
            assert feedback.status_code == 200, feedback.text
            assert "is-active" in client.get(f"/reports/{case['task_id']}").text

            share = client.get(f"/reports/{case['task_id']}/share")
            assert share.status_code == 200
            assert share.headers.get("x-robots-tag") == "noindex"
            assert case["template_name"] in share.text
            assert "TEMPLATE REPORT" in share.text
            for heading in case["headings"]:
                assert heading in share.text, (case["template_id"], heading)
            for text in case["page_texts"][:2]:
                assert text in share.text, (case["template_id"], text)

            md = client.get(f"/reports/{case['task_id']}/download/md").text
            assert f"# {case['keyword']} {case['template_name']}" in md
            assert f"模板：{case['template_name']} v1.0" in md
            for heading in case["headings"]:
                assert f"## {heading}" in md, (case["template_id"], heading)
            assert "原文证据" in md
            assert "局限性与声明" in md
            for text in case["page_texts"]:
                assert text in md, (case["template_id"], text)

            payload = json.loads(
                client.get(f"/reports/{case['task_id']}/download/json").text
            )
            assert payload["template_id"] == case["template_id"]
            assert payload["template_name"] == case["template_name"]
            assert payload["template_version"] == "1.0"
            assert payload["prompt_version"] == case["prompt_version"]
            assert payload["template_params"] == case["params"]
            section_keys = {
                section["key"] for section in payload["template_payload"]["sections"]
            }
            assert section_keys
            assert payload["template_payload"]["metrics"]["invalid_evidence_count"] >= 2

            csv_resp = client.get(f"/reports/{case['task_id']}/download/csv")
            assert csv_resp.status_code == 200
            rows = list(csv.reader(io.StringIO(csv_resp.content.decode("utf-8-sig"))))
            assert rows[0][:4] == ["section", "item_type", "item_key", "title"]
            assert {row[0] for row in rows[1:]} & section_keys
            assert all(row[-1] for row in rows[1:])

            exported_html = client.get(
                f"/reports/{case['task_id']}/download/html"
            ).text
            assert exported_html.startswith("<!DOCTYPE html>")
            assert case["template_name"] in exported_html
            for heading in case["headings"]:
                assert f"<h2>{heading}</h2>" in exported_html, (
                    case["template_id"],
                    heading,
                )
            for text in case["page_texts"]:
                assert text in exported_html, (case["template_id"], text)

            package = client.get(f"/reports/{case['task_id']}/download/package")
            assert package.status_code == 200
            with zipfile.ZipFile(io.BytesIO(package.content)) as archive:
                names = set(archive.namelist())
                assert names == {
                    "report.md",
                    "report.json",
                    case["csv_name"],
                    "report.html",
                }
                assert case["template_name"] in archive.read("report.md").decode("utf-8")
                packaged = json.loads(archive.read("report.json").decode("utf-8"))
                assert packaged["template_id"] == case["template_id"]


def test_recommendation_report_page_share_and_exports(tmp_path, monkeypatch) -> None:
    _install_fake_llm(monkeypatch, [_recommendation_payload()])
    app, repo, orchestrator = _make_app(tmp_path)
    notes, comments = _recommendation_corpus()
    params = {
        "recipients": ["送女生", "送父母", "送孩子"],
        "occasion": "圣诞节",
        "budget_min": 50,
        "budget_max": 300,
        "preferences": ["实用", "仪式感"],
    }
    _seed_task(
        repo,
        orchestrator,
        "rep-recommendation",
        keyword="圣诞礼物",
        template_id="recommendation",
        params=params,
        notes=notes,
        comments=comments,
    )
    status = asyncio.run(orchestrator.analyze_and_report("rep-recommendation"))
    assert status == "report_ready"
    doc = json.loads(repo.get_report("rep-recommendation")["json"])
    first_key = doc["template_payload"]["sections"][0]["items"][0]["item_key"]

    with TestClient(app) as client:
        page = client.get("/reports/rep-recommendation")
        assert page.status_code == 200
        html = page.text
        assert 'id="templateReportBody"' in html
        assert 'data-template-id="recommendation"' in html
        assert 'data-report-template="recommendation"' in html
        assert "好物与礼物推荐" in html and "v1.0" in html
        assert "RECOMMENDATION REPORT" in html
        for heading in ("推荐清单", "按对象/场景推荐", "按预算推荐", "送礼建议与避坑提醒"):
            assert heading in html, heading
        for text in (
            "适合对象",
            "原文价格",
            "推荐亮点",
            "避坑提醒",
            "预算档位",
            "送女生",
            "未标注价格/需自行确认预算",
            "香薰蜡烛",
            "颜值高又有仪式感",
            "提前购买",
            "送孩子",
        ):
            assert text in html, text
        assert "data-evidence-toggle" in html
        assert 'data-feedback-verdict="useful"' in html
        assert 'data-feedback-verdict="useless"' in html
        assert "data-evidence-panel" in html
        assert f'data-item-key="{first_key}"' in html
        assert "999999" not in html
        assert "局限性与声明" in html

        feedback = client.post(
            "/api/tasks/rep-recommendation/finding-feedback",
            json={"item_key": first_key, "verdict": "useful"},
        )
        assert feedback.status_code == 200, feedback.text
        assert "is-active" in client.get("/reports/rep-recommendation").text

        share = client.get("/reports/rep-recommendation/share")
        assert share.status_code == 200
        assert share.headers.get("x-robots-tag") == "noindex"
        assert "TEMPLATE REPORT · RECOMMENDATION" in share.text
        for heading in ("推荐清单", "按对象/场景推荐", "按预算推荐", "送礼建议与避坑提醒"):
            assert heading in share.text, heading
        assert "香薰蜡烛" in share.text and "推荐亮点" in share.text

        md = client.get("/reports/rep-recommendation/download/md").text
        assert "# 圣诞礼物 好物与礼物推荐" in md
        assert "模板：好物与礼物推荐 v1.0" in md
        for heading in ("推荐清单", "按对象/场景推荐", "按预算推荐", "送礼建议与避坑提醒"):
            assert f"## {heading}" in md, heading
        assert "推荐亮点" in md and "避坑提醒" in md and "原文价格" in md
        assert "未标注价格/需自行确认预算" in md
        assert "局限性与声明" in md
        assert "999999" not in md

        payload = json.loads(client.get("/reports/rep-recommendation/download/json").text)
        assert payload["template_id"] == "recommendation"
        assert payload["template_name"] == "好物与礼物推荐"
        assert payload["template_version"] == "1.0"
        assert payload["template_params"] == params
        assert payload["prompt_version"] == "recommendation-2026.12-v1"
        section_keys = {
            section["key"] for section in payload["template_payload"]["sections"]
        }
        assert section_keys == {
            "top_picks",
            "by_recipient",
            "by_budget",
            "shopping_tips",
        }
        metrics = payload["template_payload"]["metrics"]
        assert metrics["threshold_met"] is True
        assert metrics["invalid_evidence_count"] >= 2
        assert metrics["price_source"] == "original_text_only"

        csv_resp = client.get("/reports/rep-recommendation/download/csv")
        assert csv_resp.status_code == 200
        rows = list(csv.reader(io.StringIO(csv_resp.content.decode("utf-8-sig"))))
        header = rows[0]
        assert header[:4] == ["section", "item_type", "item_key", "title"]
        for column in (
            "suitable_for",
            "price_text",
            "budget_band",
            "highlights",
            "cautions",
        ):
            assert column in header, column
        assert header[-1] == "evidence"
        assert all(row[-1] for row in rows[1:])
        title_index = header.index("title")
        price_index = header.index("price_text")
        suitable_index = header.index("suitable_for")
        highlight_index = header.index("highlights")
        top_row = next(row for row in rows[1:] if row[0] == "top_picks" and row[title_index] == "香薰蜡烛")
        assert top_row[price_index] == "129元"
        assert "送女友" in top_row[suitable_index]
        assert "颜值高又有仪式感" in top_row[highlight_index]
        assert all("999999" not in ",".join(row) for row in rows)

        exported_html = client.get(
            "/reports/rep-recommendation/download/html"
        ).text
        assert exported_html.startswith("<!DOCTYPE html>")
        assert "圣诞礼物 好物与礼物推荐" in exported_html
        assert "TEMPLATE REPORT · RECOMMENDATION" in exported_html
        for heading in ("推荐清单", "按对象/场景推荐", "按预算推荐", "送礼建议与避坑提醒"):
            assert f"<h2>{heading}</h2>" in exported_html, heading
        for text in ("适合对象", "原文价格", "推荐亮点", "避坑提醒", "预算档位"):
            assert text in exported_html, text

        package = client.get("/reports/rep-recommendation/download/package")
        assert package.status_code == 200
        with zipfile.ZipFile(io.BytesIO(package.content)) as archive:
            names = set(archive.namelist())
            assert names == {
                "report.md",
                "report.json",
                "recommendation.csv",
                "report.html",
            }
            assert "好物与礼物推荐" in archive.read("report.md").decode("utf-8")
            packaged = json.loads(archive.read("report.json").decode("utf-8"))
            assert packaged["template_id"] == "recommendation"


def test_monitoring_report_page_share_and_exports(tmp_path: Path) -> None:
    app, repo, _orchestrator = _make_app(tmp_path)
    task_id = "rep-monitoring"
    repo.create_task(
        task_id=task_id,
        keyword="某品牌",
        mode="run",
        status="report_ready",
        params_json="{}",
        template_id="monitoring",
        template_version="1.0",
        template_params_json=json.dumps(
            {"compare_mode": "previous_success", "compare_window": 1, "min_samples": 10},
            ensure_ascii=False,
        ),
    )
    evidence = [
        {
            "type": "comment",
            "platform": "xiaohongshu",
            "id": "c1",
            "quote": "售后太差了",
        }
    ]
    doc = {
        "schema_version": "1.2",
        "report_id": "report-rep-monitoring",
        "task_id": task_id,
        "keyword": "某品牌",
        "generated_at": "2026-12-21T00:00:00Z",
        "stats": {
            "notes": 6,
            "comments": 6,
            "effective_comments": 6,
            "quality_score": 80,
        },
        "status": "complete",
        "template_id": "monitoring",
        "template_name": "舆情监控与异动预警",
        "template_version": "1.0",
        "template_params": {
            "compare_mode": "previous_success",
            "compare_window": 1,
            "min_samples": 10,
        },
        "prompt_version": "monitoring-2026.12-v1",
        "summary": "本期有效样本 12 条（上期 12 条），识别 4 个主题；新增主题 1 个、负面上升主题 1 个。",
        "template_payload": {
            "sections": [
                {
                    "key": "overview_changes",
                    "title": "本期概览与变化",
                    "items": [
                        {
                            "item_key": "monitoring-overview",
                            "item_type": "overview",
                            "title": "本期概览与变化",
                            "summary": "本期有效样本 12 条（上期 12 条）。",
                            "category": "本期概览",
                            "payload": {
                                "is_overview": True,
                                "comparable": True,
                                "change_type": "overview",
                                "change_label": "本期概览",
                                "current_samples": 12,
                                "previous_samples": 12,
                                "current_topic_count": 4,
                                "new_topic_count": 1,
                                "disappeared_topic_count": 1,
                                "rising_topic_count": 1,
                                "falling_topic_count": 0,
                                "rising_negative_count": 1,
                                "platform_change_count": 1,
                                "missing_platform_labels": ["抖音"],
                                "disappeared_topics": ["物流与发货"],
                                "platform_changes": [
                                    {
                                        "platform": "bilibili",
                                        "label": "B站",
                                        "previous_samples": 0,
                                        "current_samples": 6,
                                    }
                                ],
                            },
                            "evidence": evidence,
                            "tags": ["本期概览"],
                        }
                    ],
                },
                {
                    "key": "new_topics",
                    "title": "新增主题",
                    "items": [
                        {
                            "item_key": "monitoring-new-price",
                            "item_type": "new_topic",
                            "title": "价格与性价比",
                            "summary": "新增主题「价格与性价比」：本期 2 条独立样本提及（上期 0 条）。",
                            "category": "新增主题",
                            "frequency": 2,
                            "payload": {
                                "topic": "价格与性价比",
                                "change_type": "new",
                                "change_label": "新增主题",
                                "current_count": 2,
                                "previous_count": 0,
                                "delta": 2,
                                "negative_count": 2,
                                "previous_negative_count": 0,
                                "platform_distribution": {"xiaohongshu": 2},
                            },
                            "evidence": evidence,
                            "tags": ["新增主题", "价格与性价比"],
                        }
                    ],
                },
                {
                    "key": "rising_negative",
                    "title": "负面上升主题",
                    "items": [
                        {
                            "item_key": "monitoring-negative-service",
                            "item_type": "rising_negative",
                            "title": "售后服务",
                            "summary": "负面主题「售后服务」负面样本由上期 1 条升至本期 3 条。",
                            "category": "负面上升",
                            "frequency": 3,
                            "payload": {
                                "topic": "售后服务",
                                "change_type": "rising_negative",
                                "change_label": "负面上升",
                                "current_count": 4,
                                "previous_count": 2,
                                "delta": 2,
                                "change_rate": 1.0,
                                "negative_count": 3,
                                "previous_negative_count": 1,
                                "platform_distribution": {
                                    "xiaohongshu": 2,
                                    "bilibili": 2,
                                },
                            },
                            "evidence": evidence,
                            "tags": ["负面上升", "售后服务"],
                        }
                    ],
                },
                {
                    "key": "platform_changes",
                    "title": "平台分布变化",
                    "items": [
                        {
                            "item_key": "monitoring-platform-bilibili",
                            "item_type": "platform_change",
                            "title": "平台变化：B站",
                            "summary": "平台「B站」为本期新出现平台，有效样本 6 条（上期 0 条）。",
                            "category": "平台变化",
                            "frequency": 6,
                            "payload": {
                                "platform": "bilibili",
                                "platform_label": "B站",
                                "change_type": "platform_change",
                                "change_label": "平台变化",
                                "platform_change_type": "new_platform",
                                "current_sample_count": 6,
                                "previous_sample_count": 0,
                                "delta": 6,
                                "platform_distribution": {"bilibili": 6},
                            },
                            "evidence": evidence,
                            "tags": ["平台变化", "B站"],
                        }
                    ],
                },
            ],
            "metrics": {
                "threshold_met": True,
                "comparable": True,
                "baseline": False,
                "samples": 12,
                "previous_samples": 12,
                "missing_thresholds": [],
                "missing_platform_labels": ["抖音"],
                "uncovered_platforms": ["douyin"],
                "snapshot": {
                    "version": 1,
                    "task_id": task_id,
                    "sample_count": 12,
                    "topics": [],
                },
            },
            "limitations": [
                "当前样本未覆盖平台：抖音；缺失平台不代表没有讨论。",
                "舆情监控仅反映同一订阅规则历史样本快照的频次变化，不代表全平台舆情或事实定性。",
            ],
        },
        "limitations": [],
    }
    from xhs_insight.pipeline.report import render_markdown

    repo.upsert_report(
        report_id="report-rep-monitoring",
        task_id=task_id,
        status="complete",
        markdown=render_markdown(doc),
        json_text=json.dumps(doc, ensure_ascii=False),
        file_path_md=str(tmp_path / "reports" / f"{task_id}.md"),
        file_path_json=str(tmp_path / "reports" / f"{task_id}.json"),
        created_at="2026-12-21T00:00:00Z",
        template_id="monitoring",
        template_version="1.0",
        template_params_json=json.dumps(doc["template_params"], ensure_ascii=False),
        prompt_version="monitoring-2026.12-v1",
    )

    with TestClient(app) as client:
        page = client.get(f"/reports/{task_id}")
        assert page.status_code == 200
        html = page.text
        assert 'id="templateReportBody"' in html
        assert 'data-template-id="monitoring"' in html
        assert 'data-report-template="monitoring"' in html
        assert "舆情监控与异动预警" in html and "v1.0" in html
        assert "MONITORING ALERT REPORT" in html
        for heading in ("本期概览与变化", "新增主题", "负面上升主题", "平台分布变化"):
            assert heading in html, heading
        for text in (
            "新增主题「价格与性价比」",
            "负面主题「售后服务」",
            "平台变化：B站",
            "变化类型",
            "频次变化",
            "负面样本",
            "缺失平台",
            "抖音",
        ):
            assert text in html, text
        assert "data-evidence-toggle" in html
        assert 'data-feedback-verdict="useful"' in html
        assert "局限性与声明" in html

        share = client.get(f"/reports/{task_id}/share")
        assert share.status_code == 200
        assert share.headers.get("x-robots-tag") == "noindex"
        assert "舆情监控与异动预警" in share.text
        assert "TEMPLATE REPORT" in share.text
        for heading in ("本期概览与变化", "新增主题", "负面上升主题", "平台分布变化"):
            assert f"<h2>{heading}</h2>" in share.text, heading
        assert "新增主题「价格与性价比」" in share.text
        assert "负面样本" in share.text

        md = client.get(f"/reports/{task_id}/download/md").text
        assert "# 某品牌 舆情监控与异动预警" in md
        assert "模板：舆情监控与异动预警 v1.0" in md
        for heading in ("本期概览与变化", "新增主题", "负面上升主题", "平台分布变化"):
            assert f"## {heading}" in md, heading
        assert "频次变化" in md and "负面样本" in md
        assert "局限性与声明" in md

        payload = json.loads(client.get(f"/reports/{task_id}/download/json").text)
        assert payload["template_id"] == "monitoring"
        assert payload["template_name"] == "舆情监控与异动预警"
        assert payload["template_version"] == "1.0"
        assert payload["template_payload"]["metrics"]["snapshot"]["task_id"] == task_id

        csv_resp = client.get(f"/reports/{task_id}/download/csv")
        assert csv_resp.status_code == 200
        rows = list(csv.reader(io.StringIO(csv_resp.content.decode("utf-8-sig"))))
        assert rows[0][:4] == ["section", "item_type", "item_key", "title"]
        assert {row[0] for row in rows[1:]} == {
            "overview_changes",
            "new_topics",
            "rising_negative",
            "platform_changes",
        }
        assert all(row[-1] for row in rows[1:])

        exported_html = client.get(f"/reports/{task_id}/download/html").text
        assert exported_html.startswith("<!DOCTYPE html>")
        assert "舆情监控与异动预警" in exported_html
        for heading in ("本期概览与变化", "新增主题", "负面上升主题", "平台分布变化"):
            assert f"<h2>{heading}</h2>" in exported_html, heading
        assert "新增主题「价格与性价比」" in exported_html

        package = client.get(f"/reports/{task_id}/download/package")
        assert package.status_code == 200
        with zipfile.ZipFile(io.BytesIO(package.content)) as archive:
            names = set(archive.namelist())
            assert names == {"report.md", "report.json", "monitoring.csv", "report.html"}
            assert "舆情监控与异动预警" in archive.read("report.md").decode("utf-8")
            packaged = json.loads(archive.read("report.json").decode("utf-8"))
            assert packaged["template_id"] == "monitoring"


def test_render_csv_template_branches_are_stable() -> None:
    # 未知模板也能平铺输出，不报错
    doc = {
        "keyword": "测试",
        "template_id": "custom_template",
        "template_name": "自定义模板",
        "status": "complete",
        "template_payload": {
            "sections": [
                {
                    "key": "main",
                    "title": "主要发现",
                    "items": [
                        {
                            "item_key": "item-1",
                            "item_type": "finding",
                            "title": "发现一",
                            "summary": "摘要",
                            "frequency": 2,
                            "evidence": [],
                        }
                    ],
                }
            ],
            "metrics": {},
            "limitations": [],
        },
    }
    csv_text = render_csv(doc)
    assert csv_text.startswith("\ufeff")
    rows = list(csv.reader(io.StringIO(csv_text.lstrip("\ufeff"))))
    assert rows[0][0] == "section"
    assert rows[1][1] == "finding"
    assert rows[1][3] == "发现一"
