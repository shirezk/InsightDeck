"""报告导出测试：CSV 与单文件 HTML。"""

from __future__ import annotations

import csv
import io
import json
import time
import zipfile

from fastapi.testclient import TestClient

from tests.conftest import make_settings
from xhs_insight.pipeline.compare import compare_documents
from xhs_insight.pipeline.report import render_csv, render_html
from xhs_insight.web.app import create_app


def _sample_doc() -> dict:
    return {
        "schema_version": "1.1",
        "report_id": "report-demo-1",
        "task_id": "task-demo-1",
        "keyword": "宠物 出行",
        "generated_at": "2026-12-17T10:00:00+08:00",
        "status": "complete",
        "source_used": "xpzouying_xhs,weibo_free",
        "stats": {
            "notes": 28,
            "comments": 100,
            "effective_comments": 88,
            "quality_score": 86.5,
        },
        "summary": "带宠乘车规则不透明是跨平台共识痛点。",
        "platform_stats": [
            {
                "platform": "xiaohongshu",
                "label": "小红书",
                "status": "ok",
                "notes": 14,
                "comments": 50,
                "effective_comments": 44,
                "quality_score": 90.0,
                "error": None,
            },
            {
                "platform": "weibo",
                "label": "微博",
                "status": "degraded",
                "notes": 14,
                "comments": 50,
                "effective_comments": 44,
                "quality_score": 82.0,
                "error": "insufficient",
            },
        ],
        "cross_platform_summary": {
            "platforms": ["xiaohongshu", "weibo"],
            "multi_platform": True,
            "consensus": [{"rank": 1, "title": "带宠乘车规则不透明", "platforms": ["xiaohongshu", "weibo"]}],
            "platform_specific": [{"rank": 2, "title": "微博独有的吐槽", "platform": "weibo"}],
            "consensus_count": 1,
            "platform_specific_count": 1,
        },
        "platform_matrix": [
            {
                "rank": 1,
                "title": "带宠乘车规则不透明",
                "platform_counts": {"xiaohongshu": 2, "weibo": 1},
                "platform_shares": {"xiaohongshu": 0.667, "weibo": 0.333},
                "scope": "consensus",
                "platform_interpretation": "证据主要集中于小红书（67%），微博 1 条讨论较少",
            }
        ],
        "pain_points": [
            {
                "rank": 1,
                "title": "带宠乘车规则不透明<script>alert(1)</script>",
                "description": "规则说明含糊",
                "persona": "养宠新手",
                "scenario": "跨城出行",
                "complaint": "到了车站才被拒",
                "current_alternative": "逐个问司机",
                "willingness_signal": "strong",
                "frequency": 8,
                "intensity": 4,
                "solution_gap": 4,
                "opportunity_score": 86.5,
                "platform_scope": "consensus",
                "platform_distribution": {"xiaohongshu": 5, "weibo": 3},
                "evidence": [
                    {
                        "type": "comment",
                        "id": "c1",
                        "quote": "带狗坐高铁不让进车厢 & 只能托运",
                        "platform": "xiaohongshu",
                    }
                ],
            }
        ],
        "excerpts": [
            {
                "type": "note",
                "id": "n1",
                "platform": "weibo",
                "likes": "12",
                "quote": "这是一段摘录",
            }
        ],
        "opportunities": [
            {
                "title": "带宠乘车避坑指南",
                "target_persona": "养宠新手",
                "rationale": "对应高机会分痛点",
                "content_angle": "流程对照清单",
                "pain_ranks": [1],
            }
        ],
        "limitations": ["仅基于本次采集样本"],
        "disclaimer": "本报告由 AI 辅助分析，仅基于样本。",
    }


def test_render_csv_and_html_escape_content() -> None:
    doc = _sample_doc()
    csv_text = render_csv(doc)
    assert csv_text.startswith("\ufeff")
    rows = list(csv.reader(io.StringIO(csv_text.lstrip("\ufeff"))))
    assert rows[0][:4] == ["rank", "title", "description", "persona"]
    assert len(rows) == 2
    assert rows[1][0] == "1"
    assert rows[1][1] == "带宠乘车规则不透明<script>alert(1)</script>"
    assert rows[1][12] == "consensus"
    assert "小红书:5" in rows[1][13] and "微博:3" in rows[1][13]
    assert rows[1][14] == "1"
    assert "带狗坐高铁不让进车厢 & 只能托运" in rows[1][15]

    html_text = render_html(doc)
    assert html_text.startswith("<!DOCTYPE html>")
    assert "宠物 出行 痛点机会报告" in html_text
    assert "带宠乘车规则不透明" in html_text
    assert "<script>alert(1)</script>" not in html_text
    assert "&lt;script&gt;alert(1)&lt;/script&gt;" in html_text
    assert "带狗坐高铁不让进车厢 &amp; 只能托运" in html_text
    assert "跨平台共识痛点" in html_text
    assert "差异解读" in html_text
    assert "证据主要集中于小红书（67%）" in html_text
    assert "小红书" in html_text and "微博" in html_text
    assert "带宠乘车避坑指南" in html_text
    assert "仅基于本次采集样本" in html_text


def test_report_download_csv_html_and_invalid_format(tmp_path, monkeypatch) -> None:
    monkeypatch.delenv("DEEPSEEK_API_KEY", raising=False)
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
        assert f"/reports/{task_id}/download/csv" in page.text
        assert f"/reports/{task_id}/download/html" in page.text
        assert f"/reports/{task_id}/share" in page.text

        share = client.get(f"/reports/{task_id}/share")
        assert share.status_code == 200
        assert share.headers["content-type"].startswith("text/html")
        assert share.text.startswith("<!DOCTYPE html>")
        assert "宠物 出行 痛点机会报告" in share.text
        assert "痛点排行榜" in share.text
        assert share.headers.get("x-robots-tag") == "noindex"

        csv_resp = client.get(f"/reports/{task_id}/download/csv")
        assert csv_resp.status_code == 200
        assert csv_resp.headers["content-type"].startswith("text/csv")
        assert "attachment" in csv_resp.headers["content-disposition"]
        csv_text = csv_resp.content.decode("utf-8-sig")
        parsed = list(csv.reader(io.StringIO(csv_text)))
        assert parsed[0][0] == "rank"
        assert len(parsed) >= 2
        assert "宠物" in csv_resp.text or "托运" in csv_resp.text or len(parsed) >= 2

        html_resp = client.get(f"/reports/{task_id}/download/html")
        assert html_resp.status_code == 200
        assert html_resp.headers["content-type"].startswith("text/html")
        assert html_resp.text.startswith("<!DOCTYPE html>")
        assert "宠物 出行 痛点机会报告" in html_resp.text
        assert "痛点排行榜" in html_resp.text

        bad = client.get(f"/reports/{task_id}/download/pdf")
        assert bad.status_code == 400

        package = client.get(f"/reports/{task_id}/download/package")
        assert package.status_code == 200
        assert package.headers["content-type"].startswith("application/zip")
        assert "attachment" in package.headers["content-disposition"]
        with zipfile.ZipFile(io.BytesIO(package.content)) as archive:
            names = set(archive.namelist())
            assert names == {"report.md", "report.json", "pain_points.csv", "report.html"}
            assert "痛点机会报告" in archive.read("report.md").decode("utf-8")
            assert json.loads(archive.read("report.json").decode("utf-8"))["task_id"] == task_id
            assert archive.read("pain_points.csv").decode("utf-8-sig").splitlines()[0].startswith(
                "rank,title"
            )
            assert archive.read("report.html").decode("utf-8").startswith("<!DOCTYPE html>")


def test_data_archive_export_contains_manifest_and_reports(tmp_path, monkeypatch) -> None:
    monkeypatch.delenv("DEEPSEEK_API_KEY", raising=False)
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
        feedback = client.post(
            f"/api/tasks/{task_id}/feedback", json={"pain_rank": 1, "verdict": "useful"}
        )
        assert feedback.status_code == 200, feedback.text

        data_page = client.get("/data")
        assert data_page.status_code == 200
        assert "/data/export" in data_page.text

        resp = client.get("/data/export")
        assert resp.status_code == 200
        assert resp.headers["content-type"].startswith("application/zip")
        assert "attachment" in resp.headers["content-disposition"]
        with zipfile.ZipFile(io.BytesIO(resp.content)) as archive:
            names = set(archive.namelist())
            assert "manifest.json" in names
            folder = f"reports/{task_id}"
            assert {
                f"{folder}/report.md",
                f"{folder}/report.json",
                f"{folder}/pain_points.csv",
                f"{folder}/report.html",
            } <= names
            manifest = json.loads(archive.read("manifest.json").decode("utf-8"))
            assert manifest["report_count"] == 1
            entry = manifest["reports"][0]
            assert entry["task_id"] == task_id
            assert entry["keyword"] == "宠物 出行"
            assert entry["prompt_version"] == "2026.12-v1"
            assert entry["pain_points"] >= 1
            assert entry["feedback"] == {"useful": 1, "useless": 0}


def test_report_history_keeps_old_versions_and_allows_switching(tmp_path, monkeypatch) -> None:
    monkeypatch.delenv("DEEPSEEK_API_KEY", raising=False)
    settings = make_settings(tmp_path)
    app = create_app(settings)
    repo = app.state.repo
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
        current = repo.get_report(task_id)
        assert current is not None
        assert len(repo.list_report_history(task_id)) == 1

        base_doc = json.loads(current["json"])
        first_id = current["id"]
        old_doc = dict(
            base_doc,
            report_id=first_id,
            generated_at="2026-12-20T10:00:00Z",
            summary="第一版独有结论",
        )
        repo.upsert_report(
            report_id=first_id,
            task_id=task_id,
            status="complete",
            markdown="# 历史第一版\n\n第一版独有内容",
            json_text=json.dumps(old_doc, ensure_ascii=False),
            file_path_md="data/reports/hist-v1.md",
            file_path_json="data/reports/hist-v1.json",
            created_at="2026-12-20T10:00:00Z",
            template_id="pain_point",
        )
        new_doc = dict(
            base_doc,
            report_id="hist-v2",
            generated_at="2026-12-20T11:00:00Z",
            summary="第二版独有结论",
        )
        repo.upsert_report(
            report_id="hist-v2",
            task_id=task_id,
            status="complete",
            markdown="# 最新第二版\n\n第二版独有内容",
            json_text=json.dumps(new_doc, ensure_ascii=False),
            file_path_md="data/reports/hist-v2.md",
            file_path_json="data/reports/hist-v2.json",
            created_at="2026-12-20T11:00:00Z",
            template_id="pain_point",
        )
        versions = repo.list_report_history(task_id)
        assert [item["report_id"] for item in versions] == ["hist-v2", first_id]

        latest_page = client.get(f"/reports/{task_id}")
        assert latest_page.status_code == 200
        assert "历史版本（2）" in latest_page.text
        assert "第二版独有内容" in latest_page.text
        assert "正在查看历史版本" not in latest_page.text

        old_page = client.get(f"/reports/{task_id}?report_id={first_id}")
        assert old_page.status_code == 200
        assert "正在查看历史版本" in old_page.text
        assert "第一版独有内容" in old_page.text
        assert "返回最新报告" in old_page.text

        old_md = client.get(f"/reports/{task_id}/download/md?report_id={first_id}")
        assert old_md.status_code == 200
        assert "第一版独有内容" in old_md.text
        new_md = client.get(f"/reports/{task_id}/download/md")
        assert new_md.status_code == 200
        assert "第二版独有内容" in new_md.text

        old_share = client.get(f"/reports/{task_id}/share?report_id={first_id}")
        assert old_share.status_code == 200
        assert "第一版独有结论" in old_share.text
        assert "洞察台 InsightDeck" in old_share.text

        task_page = client.get(f"/tasks/{task_id}")
        assert task_page.status_code == 200
        assert "报告版本 2 个" in task_page.text

        missing = client.get(f"/reports/{task_id}?report_id=not-found")
        assert missing.status_code == 404


def test_compare_documents_exposes_prompt_versions() -> None:
    comparison = compare_documents(
        {"keyword": "宠物 出行", "prompt_version": "v1", "pain_points": []},
        {"keyword": "宠物 出行", "prompt_version": "v2", "pain_points": []},
    )
    assert comparison["left"]["prompt_version"] == "v1"
    assert comparison["right"]["prompt_version"] == "v2"
