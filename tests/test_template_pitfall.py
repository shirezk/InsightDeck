"""避雷与踩坑模板（pitfall）测试：抽取、证据校验、加权聚合、反向样本、门槛降级与无负向样本。"""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from types import SimpleNamespace

from tests.conftest import FIXTURE_SOURCES, make_runtime
from xhs_insight.llm import client as llm_client_module
from xhs_insight.models import CollectRequest, Comment, Evidence, Note
from xhs_insight.pipeline.template_support import weighted_score


def _make_pitfall_corpus() -> tuple[list[Note], list[Comment]]:
    note_specs = [
        ("n1", "xiaohongshu", "某品牌A人体工学椅避雷", "座深太浅，坐久了腰酸"),
        ("n2", "xiaohongshu", "久坐腰托体验", "腰托位置不合适，久坐顶腰"),
        ("n3", "bilibili", "某品牌A安装记录", "安装难度高，说明书看不懂"),
        ("n4", "bilibili", "某品牌A网布体验", "网布偏硬，久坐不舒服"),
        ("n5", "xiaohongshu", "某品牌B售后经历", "大促期间客服推诿，退货困难"),
        ("n6", "xiaohongshu", "坐垫记录", "坐垫两个月就塌陷了"),
        ("n7", "bilibili", "气味记录", "开箱气味刺鼻，通风很久才散"),
        ("n8", "bilibili", "价格记录", "价格便宜但做工粗糙，有人反馈椅脚断裂"),
        ("n9", "xiaohongshu", "尺寸记录", "尺寸偏小，不适合大个子"),
        ("n10", "xiaohongshu", "物流记录", "包装破损，还少了一个螺丝"),
        ("n11", "bilibili", "某品牌A正面体验", "某品牌A整体质量不错，很满意"),
        ("n12", "bilibili", "安装说明体验", "安装说明清楚，整体挺好用"),
    ]
    notes = [
        Note(
            note_id=nid,
            source="demo",
            platform=platform,
            title=title,
            content=content,
            content_hash=f"h-{nid}",
            collected_at="2026-12-21T00:00:00Z",
        )
        for nid, platform, title, content in note_specs
    ]
    comment_specs = [
        ("c1", "n1", "xiaohongshu", "座深确实太浅，久坐腰疼"),
        ("c2", "n2", "xiaohongshu", "腰托顶腰，久坐难受"),
        ("c3", "n3", "bilibili", "安装步骤太复杂，折腾一下午"),
        ("c4", "n4", "bilibili", "网布偏硬，坐久了不舒服"),
        ("c5", "n5", "xiaohongshu", "申请退货一直被某品牌B客服推诿"),
        ("c6", "n6", "xiaohongshu", "坐垫两个月就塌陷了"),
        ("c7", "n7", "bilibili", "开箱气味刺鼻，很难散"),
        ("c8", "n9", "xiaohongshu", "尺寸偏小，小个子也顶腿"),
        ("c9", "n10", "xiaohongshu", "包装破损，还少了一个螺丝"),
        ("c10", "n3", "bilibili", "说明书看不懂，安装门槛高"),
        ("c11", "n1", "xiaohongshu", "网布偏硬，支撑不够"),
        ("c12", "n2", "xiaohongshu", "客服回复很慢，售后困难"),
    ]
    comments = [
        Comment(
            comment_id=cid,
            note_id=nid,
            source="demo",
            platform=platform,
            content=content,
            content_hash=f"hc-{cid}",
            collected_at="2026-12-21T00:00:00Z",
        )
        for cid, nid, platform, content in comment_specs
    ]
    return notes, comments


def _ev(item_type: str, platform: str, item_id: str, quote: str) -> dict:
    return {"type": item_type, "platform": platform, "id": item_id, "quote": quote}


def _pitfall_payload() -> dict:
    return {
        "chunk_id": "chunk-01",
        "items": [
            {
                "risk_type": "尺寸/适配",
                "title": "座深太浅",
                "objects": ["某品牌A"],
                "triggers": ["久坐"],
                "consequence": "久坐时腰酸",
                "severity": 3,
                "evidence": [
                    _ev("note", "xiaohongshu", "n1", "座深太浅，坐久了腰酸"),
                    _ev("comment", "xiaohongshu", "c1", "座深确实太浅，久坐腰疼"),
                    _ev("comment", "xiaohongshu", "c2", "腰托顶腰，久坐难受"),
                ],
            },
            {
                "risk_type": "售后困难",
                "title": "客服推诿",
                "objects": ["某品牌B"],
                "triggers": ["退货"],
                "consequence": "退换货沟通困难",
                "severity": 3,
                "evidence": [
                    _ev("note", "xiaohongshu", "n5", "客服推诿，退货困难"),
                    _ev("comment", "xiaohongshu", "c5", "申请退货一直被某品牌B客服推诿"),
                ],
            },
            {
                "risk_type": "质量缺陷",
                "title": "网布偏硬",
                "objects": ["某品牌A"],
                "triggers": ["久坐"],
                "consequence": "坐感偏硬",
                "severity": 2,
                "evidence": [
                    _ev("note", "bilibili", "n4", "网布偏硬，久坐不舒服"),
                    _ev("comment", "xiaohongshu", "c11", "网布偏硬，支撑不够"),
                ],
            },
            {
                "risk_type": "安全",
                "title": "椅脚断裂",
                "objects": [],
                "triggers": [],
                "consequence": "存在安全风险",
                "severity": 5,
                "evidence": [_ev("note", "bilibili", "n8", "有人反馈椅脚断裂")],
            },
        ],
        "reverse_samples": [
            {
                "title": "整体满意",
                "objects": ["某品牌A"],
                "evidence": [_ev("note", "bilibili", "n11", "某品牌A整体质量不错，很满意")],
            },
            {
                "title": "安装说明清楚",
                "objects": ["某品牌A"],
                "evidence": [_ev("note", "bilibili", "n12", "安装说明清楚，整体挺好用")],
            },
        ],
    }


class _FakeLLM:
    """按多次调用顺序返回预设 JSON 的 Fake LLM。"""

    def __init__(self, responses, holder: dict, **kwargs) -> None:
        self.kwargs = kwargs
        self.responses = responses if isinstance(responses, list) else [responses]
        self.calls: list[dict] = []
        self.budget = SimpleNamespace(
            models_used=["fake-model"],
            calls=0,
            prompt_tokens=0,
            completion_tokens=0,
            fallback_used=False,
        )
        holder["client"] = self

    async def complete_json(
        self,
        *,
        stage: str,
        system: str,
        user: str,
        chunk_index: int | None = None,
        schema_validator=None,
    ):
        self.calls.append(
            {
                "stage": stage,
                "system": system,
                "user": user,
                "chunk_index": chunk_index,
            }
        )
        index = min(len(self.calls) - 1, len(self.responses) - 1)
        response = self.responses[index]
        self.budget.calls = len(self.calls)
        self.budget.prompt_tokens += 10
        self.budget.completion_tokens += 5
        if isinstance(response, Exception):
            raise response
        if callable(response):
            response = response(self.calls[-1])
        return schema_validator(response) if schema_validator is not None else response

    async def aclose(self) -> None:
        return None


def _install_fake_llm(monkeypatch, responses) -> dict:
    holder: dict = {}

    def factory(*args, **kwargs):
        return _FakeLLM(responses, holder, **kwargs)

    monkeypatch.setattr(llm_client_module, "LLMClient", factory)
    return holder


def _create_pitfall_task(
    tmp_path: Path,
    *,
    task_id: str = "task-pitfall",
    notes: list[Note] | None = None,
    comments: list[Comment] | None = None,
    params: dict | None = None,
):
    runtime = make_runtime(tmp_path, sources=FIXTURE_SOURCES)
    corpus_notes, corpus_comments = _make_pitfall_corpus()
    notes = notes if notes is not None else corpus_notes
    comments = comments if comments is not None else corpus_comments
    template_params = {"brands": [], "scenario": [], **(params or {})}
    request = CollectRequest(
        keyword="人体工学椅",
        template_id="pitfall",
        template_params=template_params,
    )
    runtime.repo.create_task(
        task_id=task_id,
        keyword="人体工学椅",
        mode="run",
        status="collected",
        params_json=json.dumps(request.model_dump(mode="json"), ensure_ascii=False),
        template_id="pitfall",
        template_version="1.0",
        template_params_json=json.dumps(template_params, ensure_ascii=False),
    )
    runtime.repo.save_notes_comments(task_id, notes, comments)
    runtime.orchestrator._recompute_task_stats(task_id, request, True)
    return runtime, request


def _run_pitfall(runtime, task_id: str = "task-pitfall") -> tuple[str, dict]:
    status = asyncio.run(runtime.orchestrator.analyze_and_report(task_id))
    report = runtime.repo.get_report(task_id)
    assert report is not None
    return status, json.loads(report["json"])


def test_pitfall_ranking_individual_reverse_checks_and_tags(tmp_path, monkeypatch) -> None:
    holder = _install_fake_llm(monkeypatch, [_pitfall_payload()])
    runtime, _request = _create_pitfall_task(tmp_path)
    status, doc = _run_pitfall(runtime)

    assert status == "report_ready"
    assert doc["template_id"] == "pitfall"
    assert doc["template_name"] == "避雷与踩坑报告"
    assert doc["template_version"] == "1.0"
    assert doc["status"] == "complete"
    payload = doc["template_payload"]
    sections = {section["key"]: section for section in payload["sections"]}
    assert set(sections) == {"pitfalls", "objects", "conditions", "checks"}
    metrics = payload["metrics"]
    assert metrics["threshold_met"] is True
    assert metrics["invalid_evidence_count"] == 0
    assert metrics["main_count"] == 3
    assert metrics["individual_count"] == 1
    assert metrics["reverse_count"] == 2
    assert holder["client"].kwargs["template_id"] == "pitfall"
    assert holder["client"].kwargs["prompt_version"] == "pitfall-2026.12-v1"
    assert holder["client"].calls and holder["client"].calls[0]["stage"] == "extract"

    pitfalls_items = sections["pitfalls"]["items"]
    main_items = [
        item for item in pitfalls_items if (item["payload"] or {}).get("tier") == "main"
    ]
    individual = [
        item
        for item in pitfalls_items
        if (item["payload"] or {}).get("tier") == "individual"
    ]
    reverse_items = [item for item in pitfalls_items if item["item_type"] == "reverse_sample"]
    assert [item["title"] for item in main_items] == ["座深太浅", "网布偏硬", "客服推诿"]
    assert [item["category"] for item in main_items] == ["尺寸/适配", "质量缺陷", "售后困难"]
    assert len(individual) == 1 and individual[0]["title"] == "椅脚断裂"
    assert "个别提及" in individual[0]["tags"]
    assert individual[0]["payload"]["in_main_rank"] is False
    assert len(reverse_items) == 2
    assert all(item["payload"]["tier"] == "reverse" for item in reverse_items)
    assert all(item["evidence"] for item in reverse_items)

    # 加权评分由程序计算：频次占比 0.35、严重度 0.30、平台覆盖 0.20、证据质量 0.15
    weights = {
        "frequency": 0.35,
        "severity": 0.30,
        "platform": 0.20,
        "evidence": 0.15,
    }
    assert metrics["weights"] == weights
    top = main_items[0]
    assert top["score"] == weighted_score(top["payload"]["score_components"], weights)
    assert top["score"] == 78.0
    assert top["payload"]["independent_evidence_count"] == 3
    assert top["frequency"] == 3
    assert top["payload"]["severity_mean"] == 3.0
    assert top["payload"]["severity_max"] == 3

    # 对象分布：只记录原文出现的对象
    object_titles = [item["title"] for item in sections["objects"]["items"]]
    assert set(object_titles) == {"某品牌A", "某品牌B"}
    assert all(item["evidence"] for item in sections["objects"]["items"])

    # 触发条件：出现 2 次及以上才展示
    condition_titles = {item["title"]: item for item in sections["conditions"]["items"]}
    assert "久坐" in condition_titles
    assert condition_titles["久坐"]["frequency"] >= 2
    assert "退货" in condition_titles

    # 购前确认项由主排行反向生成并带证据
    checks = sections["checks"]["items"]
    assert len(checks) == 3
    assert all(item["evidence"] for item in checks)
    assert {item["category"] for item in checks} == {"尺寸/适配", "质量缺陷", "售后困难"}

    # findings 与标签写入数据库
    findings = runtime.repo.list_report_findings("task-pitfall", template_id="pitfall")
    stored_keys = {row["item_key"] for row in findings}
    flat_keys = {
        item["item_key"]
        for section in payload["sections"]
        for item in section["items"]
    }
    assert stored_keys == flat_keys
    tag_rows = runtime.repo.list_corpus_tags("task-pitfall", template_id="pitfall")
    tag_types = {row["tag_type"] for row in tag_rows}
    assert {"risk_type", "entity"} <= tag_types
    assert ("risk_type", "尺寸/适配") in {
        (row["tag_type"], row["tag_value"]) for row in tag_rows
    }
    assert ("entity", "某品牌A") in {
        (row["tag_type"], row["tag_value"]) for row in tag_rows
    }

    # 报告摘要与 Markdown 限定在证据范围
    assert "座深太浅" in doc["summary"]
    assert "12 篇笔记" in doc["summary"]
    markdown = runtime.repo.get_report("task-pitfall")["markdown"]
    assert "雷点排行" in markdown
    assert "个别提及" in markdown
    assert "反向样本" in markdown
    assert "购前确认项" in markdown


def test_pitfall_drops_forged_evidence_and_malformed_items(tmp_path, monkeypatch) -> None:
    payload = _pitfall_payload()
    payload["items"].extend(
        [
            {
                "risk_type": "虚假宣传",
                "title": "伪造条目",
                "severity": 4,
                "evidence": [
                    _ev("comment", "xiaohongshu", "ghost-id", "根本不存在的一句评论")
                ],
            },
            {
                "risk_type": "虚假宣传",
                "title": "引文不匹配",
                "severity": 4,
                "evidence": [_ev("note", "xiaohongshu", "n1", "完全错误的引文内容")],
            },
            "not-a-dict",
        ]
    )
    _install_fake_llm(monkeypatch, [payload])
    runtime, _request = _create_pitfall_task(tmp_path)
    status, doc = _run_pitfall(runtime)
    assert status == "report_ready"
    metrics = doc["template_payload"]["metrics"]
    assert metrics["invalid_evidence_count"] == 2
    assert metrics["dropped_items"] >= 3
    all_titles = {
        item["title"]
        for section in doc["template_payload"]["sections"]
        for item in section["items"]
    }
    assert "伪造条目" not in all_titles
    assert "引文不匹配" not in all_titles
    assert "座深太浅" in all_titles
    serialized = json.dumps(doc, ensure_ascii=False)
    assert "根本不存在的一句评论" not in serialized
    assert any("已剔除" in item for item in doc["limitations"])


def test_pitfall_independent_evidence_counts_duplicate_source_once(tmp_path, monkeypatch) -> None:
    payload = {
        "chunk_id": "chunk-01",
        "items": [
            {
                "risk_type": "耐用性",
                "title": "坐垫塌陷",
                "severity": 4,
                "evidence": [
                    _ev("note", "xiaohongshu", "n6", "坐垫两个月就塌陷了"),
                    _ev("note", "xiaohongshu", "n6", "坐垫两个月就塌陷了"),
                ],
            }
        ],
        "reverse_samples": [],
    }
    _install_fake_llm(monkeypatch, [payload])
    runtime, _request = _create_pitfall_task(tmp_path)
    status, doc = _run_pitfall(runtime)
    assert status == "report_ready"
    pitfalls_items = doc["template_payload"]["sections"][0]["items"]
    group = next(item for item in pitfalls_items if item["title"] == "坐垫塌陷")
    assert group["frequency"] == 1
    assert group["payload"]["tier"] == "individual"
    assert group["payload"]["in_main_rank"] is False
    assert doc["template_payload"]["metrics"]["main_count"] == 0


def test_pitfall_no_negative_samples_summary_without_no_risk_claim(tmp_path, monkeypatch) -> None:
    _install_fake_llm(
        monkeypatch,
        [{"chunk_id": "chunk-01", "items": [], "reverse_samples": []}],
    )
    runtime, _request = _create_pitfall_task(tmp_path)
    status, doc = _run_pitfall(runtime)
    assert status == "report_ready"
    metrics = doc["template_payload"]["metrics"]
    assert metrics["no_negative_samples"] is True
    assert metrics["threshold_met"] is True
    assert "当前样本未发现集中雷点" in doc["summary"]
    assert "无风险" not in doc["summary"]
    text = json.dumps(doc, ensure_ascii=False)
    assert "无风险" not in text
    pitfalls = doc["template_payload"]["sections"][0]
    assert [item for item in pitfalls["items"] if item["item_type"] == "pitfall"] == []
    assert any("当前样本未发现集中雷点" in item for item in doc["limitations"])


def test_pitfall_below_threshold_returns_partial_observation(tmp_path, monkeypatch) -> None:
    notes, comments = _make_pitfall_corpus()
    _install_fake_llm(monkeypatch, [_pitfall_payload()])
    runtime, _request = _create_pitfall_task(
        tmp_path, notes=notes[:2], comments=[]
    )
    status, doc = _run_pitfall(runtime)
    assert status == "partial_report"
    assert doc["status"] == "partial"
    metrics = doc["template_payload"]["metrics"]
    assert metrics["threshold_met"] is False
    missing_messages = [item["message"] for item in metrics["missing_thresholds"]]
    assert any("有效笔记数未达门槛" in message for message in missing_messages)
    assert any("有效评论数未达门槛" in message for message in missing_messages)
    assert any("有效笔记数未达门槛" in item for item in doc["limitations"])
    pitfalls_items = doc["template_payload"]["sections"][0]["items"]
    assert pitfalls_items
    assert all(item["score"] is None for item in pitfalls_items if item["item_type"] == "pitfall")
    assert all(
        item["payload"]["observation"] is True
        for item in pitfalls_items
        if item["item_type"] == "pitfall"
    )
    markdown = runtime.repo.get_report("task-pitfall")["markdown"]
    assert "样本观察" in markdown


def test_pitfall_llm_unavailable_uses_deterministic_fallback(tmp_path, monkeypatch) -> None:
    monkeypatch.delenv("DEEPSEEK_API_KEY", raising=False)
    monkeypatch.delenv("MIMO_API_KEY", raising=False)
    monkeypatch.delenv("MIMO_BASE_URL", raising=False)
    runtime, _request = _create_pitfall_task(tmp_path)
    status, doc = _run_pitfall(runtime)
    assert status == "partial_report"
    assert doc["status"] == "partial"
    metrics = doc["template_payload"]["metrics"]
    assert metrics["fallback_used"] is True
    assert metrics["llm_degraded"] is True
    findings = runtime.repo.list_report_findings("task-pitfall", template_id="pitfall")
    assert findings
    # 降级条目引文仍来自真实语料并写入报告
    assert doc["template_payload"]["sections"][0]["items"]
    assert any("规则降级抽取" in item for item in doc["limitations"])


def test_pitfall_brands_and_scenario_params_filter_objects(tmp_path, monkeypatch) -> None:
    _install_fake_llm(monkeypatch, [_pitfall_payload()])
    runtime, _request = _create_pitfall_task(
        tmp_path,
        params={"brands": ["某品牌B"], "scenario": ["久坐"]},
    )
    status, doc = _run_pitfall(runtime)
    assert status == "report_ready"
    assert doc["template_params"] == {"brands": ["某品牌B"], "scenario": ["久坐"]}
    sections = {section["key"]: section for section in doc["template_payload"]["sections"]}
    assert [item["title"] for item in sections["objects"]["items"]] == ["某品牌B"]
    conditions = {item["title"] for item in sections["conditions"]["items"]}
    assert "久坐" in conditions


def test_pitfall_note_submission_template_metadata_and_summary_bound(tmp_path, monkeypatch) -> None:
    # 演示模式不调用真实模型，使用规则降级仍能生成带模板信息的报告
    _install_fake_llm(monkeypatch, [_pitfall_payload()])
    runtime, _request = _create_pitfall_task(tmp_path)
    status, doc = _run_pitfall(runtime)
    assert status == "report_ready"
    assert doc["prompt_version"] == "pitfall-2026.12-v1"
    assert doc["template_payload"]["metrics"]["notes"] == 12
    assert doc["template_payload"]["metrics"]["comments"] == 12
    assert "座深太浅" in doc["summary"]
    assert len(doc["summary"]) <= 240
