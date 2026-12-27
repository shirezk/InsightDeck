"""好物与礼物推荐模板（recommendation）测试：抽取聚合、证据剔除、预算分档、降级、门槛与标签。"""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from types import SimpleNamespace

from tests.conftest import FIXTURE_SOURCES, make_runtime
from xhs_insight.llm import client as llm_client_module
from xhs_insight.models import CollectRequest, Comment, Note
from xhs_insight.pipeline.report import collect_report_warnings
from xhs_insight.pipeline.template_support import EvidenceIndex, validate_evidence


def _recommendation_corpus() -> tuple[list[Note], list[Comment]]:
    note_specs = [
        ("n1", "xiaohongshu", "圣诞礼物推荐清单", "圣诞礼物推荐香薰蜡烛，颜值高又有仪式感，送女友很合适，价格129元"),
        ("n2", "xiaohongshu", "送闺蜜的实用礼物", "送闺蜜可以选香薰蜡烛，包装好看，氛围感很好，129元"),
        ("n3", "bilibili", "实用小家电测评", "实用小家电推荐加湿器，送父母很实用，199元，物流很快"),
        ("n4", "bilibili", "送爸妈礼物", "送父母实用小家电很贴心，加湿器199元，记得提前买"),
        ("n5", "xiaohongshu", "送男友礼物", "送男友选蓝牙耳机，实用又好看，价格259元"),
        ("n6", "xiaohongshu", "蓝牙耳机分享", "蓝牙耳机送男友不错，259元，物流要提前"),
        ("n7", "xiaohongshu", "平价礼物", "平价好物推荐护手霜，送闺蜜很合适，价格39元"),
        ("n8", "xiaohongshu", "护手霜反馈", "护手霜送闺蜜很实用，39元，包装精致"),
        ("n9", "xiaohongshu", "通用礼物", "这款保温杯挺好，保温杯颜值高，价格89元"),
        ("n10", "xiaohongshu", "保温杯", "保温杯好看实用，89元，适合日常送礼"),
        ("n11", "xiaohongshu", "无价格礼物", "小众礼物推荐定制礼物，送女友很有仪式感，需要提前定制"),
        ("n12", "xiaohongshu", "定制礼物提醒", "定制礼物送女友记得提前定制，物流可能延迟"),
        ("n13", "xiaohongshu", "礼物通用帖", "送礼建议：圣诞节礼物要提前买，物流可能延迟，注意包装"),
        ("n14", "xiaohongshu", "尺寸提醒", "送礼要确认尺寸和口味，定制刻字需要时间"),
        ("n15", "xiaohongshu", "预算提醒", "送礼要控制预算，别超预算，买之前看价格"),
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
        ("c1", "n1", "xiaohongshu", "香薰蜡烛送女友很合适，129元"),
        ("c2", "n2", "xiaohongshu", "香薰蜡烛包装好看，很有仪式感"),
        ("c3", "n3", "bilibili", "加湿器送父母很实用，199元"),
        ("c4", "n5", "xiaohongshu", "蓝牙耳机送男友不错"),
        ("c5", "n7", "xiaohongshu", "护手霜送闺蜜很划算，39元"),
        ("c6", "n9", "xiaohongshu", "保温杯颜值高，89元"),
        ("c7", "n11", "xiaohongshu", "定制礼物送女友很有心意"),
        ("c8", "n13", "xiaohongshu", "圣诞节礼物要提前买，物流会延迟"),
        ("c9", "n14", "xiaohongshu", "送礼注意尺寸和口味"),
        ("c10", "n15", "xiaohongshu", "送礼要控制预算"),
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


def _recommendation_payload() -> dict:
    return {
        "chunk_id": "chunk-01",
        "items": [
            {
                "item_name": "香薰蜡烛",
                "category": "香氛蜡烛",
                "suitable_for": ["送女友", "送闺蜜"],
                "occasion": "圣诞节",
                "price_text": "129元",
                "highlights": ["颜值高又有仪式感", "包装好看"],
                "cautions": [],
                "sentiment": "positive",
                "evidence": [
                    _ev(
                        "note",
                        "xiaohongshu",
                        "n1",
                        "圣诞礼物推荐香薰蜡烛，颜值高又有仪式感，送女友很合适，价格129元",
                    ),
                    _ev("comment", "xiaohongshu", "c1", "香薰蜡烛送女友很合适，129元"),
                    _ev(
                        "note",
                        "xiaohongshu",
                        "n2",
                        "送闺蜜可以选香薰蜡烛，包装好看，氛围感很好，129元",
                    ),
                    _ev("comment", "xiaohongshu", "c2", "香薰蜡烛包装好看，很有仪式感"),
                ],
            },
            {
                "item_name": "香薰蜡烛",
                "category": "香氛蜡烛",
                "suitable_for": ["送女友"],
                "occasion": "圣诞节",
                "price_text": "999999元",
                "highlights": ["顶级材质"],
                "cautions": [],
                "sentiment": "positive",
                "evidence": [_ev("note", "xiaohongshu", "n1", "圣诞礼物推荐香薰蜡烛")],
            },
            {
                "item_name": "加湿器",
                "category": "小家电",
                "suitable_for": ["送父母"],
                "occasion": "",
                "price_text": "199元",
                "highlights": ["送父母很实用"],
                "cautions": ["记得提前买"],
                "sentiment": "positive",
                "evidence": [
                    _ev(
                        "note",
                        "bilibili",
                        "n3",
                        "实用小家电推荐加湿器，送父母很实用，199元，物流很快",
                    ),
                    _ev(
                        "note",
                        "bilibili",
                        "n4",
                        "送父母实用小家电很贴心，加湿器199元，记得提前买",
                    ),
                    _ev("comment", "bilibili", "c3", "加湿器送父母很实用，199元"),
                ],
            },
            {
                "item_name": "蓝牙耳机",
                "category": "数码小物",
                "suitable_for": ["送男友"],
                "occasion": "",
                "price_text": "259元",
                "highlights": ["实用又好看"],
                "cautions": ["物流要提前"],
                "sentiment": "positive",
                "evidence": [
                    _ev("note", "xiaohongshu", "n5", "送男友选蓝牙耳机，实用又好看，价格259元"),
                    _ev("note", "xiaohongshu", "n6", "蓝牙耳机送男友不错，259元，物流要提前"),
                    _ev("comment", "xiaohongshu", "c4", "蓝牙耳机送男友不错"),
                ],
            },
            {
                "item_name": "护手霜",
                "category": "身体护理",
                "suitable_for": ["送闺蜜"],
                "occasion": "",
                "price_text": "39元",
                "highlights": ["送闺蜜很合适", "包装精致"],
                "cautions": [],
                "sentiment": "positive",
                "evidence": [
                    _ev("note", "xiaohongshu", "n7", "平价好物推荐护手霜，送闺蜜很合适，价格39元"),
                    _ev("note", "xiaohongshu", "n8", "护手霜送闺蜜很实用，39元，包装精致"),
                    _ev("comment", "xiaohongshu", "c5", "护手霜送闺蜜很划算，39元"),
                ],
            },
            {
                "item_name": "保温杯",
                "category": "杯具",
                "suitable_for": [],
                "occasion": "日常",
                "price_text": "89元",
                "highlights": ["颜值高", "好看实用"],
                "cautions": [],
                "sentiment": "positive",
                "evidence": [
                    _ev("note", "xiaohongshu", "n9", "这款保温杯挺好，保温杯颜值高，价格89元"),
                    _ev("note", "xiaohongshu", "n10", "保温杯好看实用，89元，适合日常送礼"),
                    _ev("comment", "xiaohongshu", "c6", "保温杯颜值高，89元"),
                ],
            },
            {
                "item_name": "定制礼物",
                "category": "个性化定制",
                "suitable_for": ["送女友"],
                "occasion": "",
                "price_text": "",
                "highlights": ["很有仪式感"],
                "cautions": ["需要提前定制", "物流可能延迟"],
                "sentiment": "positive",
                "evidence": [
                    _ev(
                        "note",
                        "xiaohongshu",
                        "n11",
                        "小众礼物推荐定制礼物，送女友很有仪式感，需要提前定制",
                    ),
                    _ev("note", "xiaohongshu", "n12", "定制礼物送女友记得提前定制，物流可能延迟"),
                    _ev("comment", "xiaohongshu", "c7", "定制礼物送女友很有心意"),
                ],
            },
            {
                "item_name": "不存在的商品",
                "category": "未知",
                "suitable_for": ["送女生"],
                "price_text": "88888元",
                "highlights": ["编造亮点"],
                "sentiment": "positive",
                "evidence": [_ev("comment", "xiaohongshu", "ghost", "根本不存在的评论")],
            },
            {
                "item_name": "围巾",
                "category": "保暖配饰",
                "suitable_for": ["送女生"],
                "price_text": "999元",
                "highlights": ["很暖和"],
                "sentiment": "positive",
                "evidence": [_ev("note", "xiaohongshu", "n1", "完全错误的引文")],
            },
            {
                "item_name": "虚构好物",
                "category": "未知",
                "suitable_for": [],
                "price_text": "",
                "highlights": [],
                "sentiment": "neutral",
                "evidence": [_ev("note", "xiaohongshu", "n1", "圣诞礼物推荐香薰蜡烛")],
            },
            "not-a-dict",
        ],
        "shopping_tips": [
            {
                "tip": "圣诞节礼物要提前买，物流可能延迟",
                "category": "提前购买",
                "evidence": [
                    _ev("note", "xiaohongshu", "n13", "圣诞节礼物要提前买，物流可能延迟"),
                    _ev("comment", "xiaohongshu", "c8", "圣诞节礼物要提前买，物流会延迟"),
                ],
            },
            {
                "tip": "送礼要确认尺寸和口味",
                "category": "尺寸口味",
                "evidence": [
                    _ev("note", "xiaohongshu", "n14", "送礼要确认尺寸和口味"),
                    _ev("comment", "xiaohongshu", "c9", "送礼注意尺寸和口味"),
                ],
            },
            {
                "tip": "送礼要控制预算",
                "category": "预算控制",
                "evidence": [
                    _ev("note", "xiaohongshu", "n15", "送礼要控制预算"),
                    _ev("comment", "xiaohongshu", "c10", "送礼要控制预算"),
                ],
            },
            {
                "tip": "不存在的提醒",
                "category": "其他",
                "evidence": [_ev("comment", "xiaohongshu", "ghost-tip", "编造内容")],
            },
            {
                "tip": "包装要防碎",
                "category": "包装",
                "evidence": [_ev("comment", "xiaohongshu", "c8", "完全错误的引文")],
            },
        ],
    }


class _FakeLLM:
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
            {"stage": stage, "system": system, "user": user, "chunk_index": chunk_index}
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


def _create_recommendation_task(
    tmp_path: Path,
    *,
    task_id: str = "task-recommendation",
    notes: list[Note] | None = None,
    comments: list[Comment] | None = None,
    params: dict | None = None,
    keyword: str = "圣诞礼物",
    runtime: SimpleNamespace | None = None,
):
    runtime = runtime or make_runtime(tmp_path, sources=FIXTURE_SOURCES)
    corpus_notes, corpus_comments = _recommendation_corpus()
    notes = notes if notes is not None else corpus_notes
    comments = comments if comments is not None else corpus_comments
    template_params: dict = {
        "recipients": ["送女生", "送父母", "送孩子"],
        "occasion": "圣诞节",
        "budget_min": 50,
        "budget_max": 300,
        "preferences": ["实用", "仪式感"],
        **(params or {}),
    }
    request = CollectRequest(
        keyword=keyword,
        template_id="recommendation",
        template_params=template_params,
    )
    runtime.repo.create_task(
        task_id=task_id,
        keyword=keyword,
        mode="run",
        status="collected",
        params_json=json.dumps(request.model_dump(mode="json"), ensure_ascii=False),
        template_id="recommendation",
        template_version="1.0",
        template_params_json=json.dumps(template_params, ensure_ascii=False),
    )
    runtime.repo.save_notes_comments(task_id, notes, comments)
    runtime.orchestrator._recompute_task_stats(task_id, request, True)
    return runtime, request


def _run_recommendation(runtime, task_id: str = "task-recommendation") -> tuple[str, dict]:
    status = asyncio.run(runtime.orchestrator.analyze_and_report(task_id))
    report = runtime.repo.get_report(task_id)
    assert report is not None
    return status, json.loads(report["json"])


def _sections(doc: dict) -> dict[str, dict]:
    return {section["key"]: section for section in doc["template_payload"]["sections"]}


def test_recommendation_extraction_aggregation_groups_budget_and_tags(
    tmp_path, monkeypatch
) -> None:
    holder = _install_fake_llm(monkeypatch, [_recommendation_payload()])
    runtime, _request = _create_recommendation_task(tmp_path)
    status, doc = _run_recommendation(runtime)

    assert status == "report_ready"
    assert doc["template_id"] == "recommendation"
    assert doc["template_name"] == "好物与礼物推荐"
    assert doc["template_version"] == "1.0"
    assert doc["status"] == "complete"
    assert doc["prompt_version"] == "recommendation-2026.12-v1"
    assert holder["client"].kwargs["template_id"] == "recommendation"
    assert holder["client"].kwargs["prompt_version"] == "recommendation-2026.12-v1"
    assert holder["client"].calls[0]["stage"] == "extract"
    assert "好物与礼物" in holder["client"].calls[0]["system"]
    assert "禁止推算" in holder["client"].calls[0]["system"]
    assert "送女生" in holder["client"].calls[0]["user"]

    payload = doc["template_payload"]
    sections = _sections(doc)
    assert list(sections) == ["top_picks", "by_recipient", "by_budget", "shopping_tips"]
    metrics = payload["metrics"]
    assert metrics["threshold_met"] is True
    assert metrics["notes_threshold_met"] is True
    assert metrics["comments_threshold_met"] is False
    assert metrics["threshold_rule"] == "notes_or_comments"
    assert metrics["missing_thresholds"] == []
    assert metrics["fallback_used"] is False
    assert metrics["llm_degraded"] is False
    assert metrics["invalid_evidence_count"] == 4
    assert metrics["dropped_items"] >= 4
    assert metrics["dropped_tips"] == 2
    assert metrics["ungrounded_items"] == 1
    assert metrics["dropped_price_texts"] == 1
    assert metrics["no_price_items_count"] == 1
    assert metrics["budget_matched_count"] == 4
    assert metrics["no_budget_match"] is False
    assert metrics["unmatched_recipients"] == ["送孩子"]
    assert metrics["unmatched_occasions"] == []

    # 推荐清单：达到 2 条独立证据，按评分降序；亮点/对象/价格/避坑保留
    top_items = sections["top_picks"]["items"]
    assert [item["title"] for item in top_items][0] == "香薰蜡烛"
    assert {item["title"] for item in top_items} == {
        "香薰蜡烛",
        "加湿器",
        "蓝牙耳机",
        "护手霜",
        "保温杯",
        "定制礼物",
    }
    scores = [item["score"] for item in top_items]
    assert scores == sorted(scores, reverse=True)
    candle = next(item for item in top_items if item["title"] == "香薰蜡烛")
    candle_payload = candle["payload"]
    assert candle["frequency"] >= 2
    assert set(candle_payload["suitable_for"]) == {"送女友", "送闺蜜"}
    assert candle_payload["occasion"] == "圣诞节"
    assert candle_payload["price_text"] == "129元"
    assert set(candle_payload["highlights"]) == {"颜值高又有仪式感", "包装好看"}
    assert candle_payload["tier"] == "main"
    assert candle_payload["in_main_rank"] is True
    assert candle_payload["score_components"]["budget"] == 1.0
    assert {"frequency", "evidence", "positive", "platform", "match", "budget"} <= set(
        candle_payload["score_components"]
    )
    assert candle["evidence"]
    humidifier = next(item for item in top_items if item["title"] == "加湿器")
    assert humidifier["payload"]["cautions"] == ["记得提前买"]
    assert humidifier["payload"]["budget_match"] == "within_budget"
    gift = next(item for item in top_items if item["title"] == "定制礼物")
    assert gift["payload"]["price_text"] == ""
    assert gift["payload"]["budget_band_label"] == "未标注价格/需自行确认预算"
    assert gift["payload"]["budget_match"] == "unknown"
    assert gift["payload"]["cautions"] == ["需要提前定制", "物流可能延迟"]

    # 编造价格、编造亮点、伪造 ID 与无效引文均不进入结果
    serialized = json.dumps(doc, ensure_ascii=False)
    for forbidden in ("999999", "88888", "999元", "顶级材质", "不存在的商品", "虚构好物", "根本不存在的评论", "编造亮点"):
        assert forbidden not in serialized
    assert "围巾" not in serialized

    # 按对象/场景推荐：请求对象优先过滤，无匹配记录说明
    recipient_groups = {}
    for item in sections["by_recipient"]["items"]:
        recipient_groups.setdefault(item["payload"]["group_label"], []).append(item["title"])
    assert set(recipient_groups) == {"送女生", "送父母", "圣诞节"}
    assert "香薰蜡烛" in recipient_groups["送女生"]
    assert "护手霜" in recipient_groups["送女生"]
    assert "定制礼物" in recipient_groups["送女生"]
    assert recipient_groups["送父母"] == ["加湿器"]
    assert recipient_groups["圣诞节"] == ["香薰蜡烛"]
    assert "送孩子" not in recipient_groups
    assert all(item["payload"]["group_type"] for item in sections["by_recipient"]["items"])
    assert all(item["evidence"] for item in sections["by_recipient"]["items"])

    # 按预算推荐：预算边界生成档位，保留原文价格，无价格归入未标注
    budget_groups = {}
    for item in sections["by_budget"]["items"]:
        budget_groups.setdefault(item["payload"]["budget_band_label"], []).append(item["title"])
    assert "0–50 元" in budget_groups and budget_groups["0–50 元"] == ["护手霜"]
    assert "50–100 元" in budget_groups and budget_groups["50–100 元"] == ["保温杯"]
    assert "100–300 元" in budget_groups
    assert set(budget_groups["100–300 元"]) == {"香薰蜡烛", "加湿器", "蓝牙耳机"}
    assert budget_groups["未标注价格/需自行确认预算"] == ["定制礼物"]
    assert all(
        item["payload"]["price_text"] in ("", "39元", "89元", "129元", "199元", "259元")
        for item in sections["by_budget"]["items"]
    )

    # 送礼建议与避坑提醒：每条带有效证据
    tips = {item["title"]: item for item in sections["shopping_tips"]["items"]}
    assert "圣诞节礼物要提前买，物流可能延迟" in tips
    assert "送礼要确认尺寸和口味" in tips
    assert "送礼要控制预算" in tips
    assert "不存在的提醒" not in tips
    assert "包装要防碎" not in tips
    for tip in tips.values():
        assert tip["evidence"]
        assert tip["payload"]["is_shopping_tip"] is True
    assert tips["圣诞节礼物要提前买，物流可能延迟"]["category"] == "提前购买"
    assert tips["送礼要确认尺寸和口味"]["category"] == "尺寸口味"
    assert tips["送礼要控制预算"]["category"] == "预算控制"

    # 标签写入
    tags = runtime.repo.list_corpus_tags("task-recommendation", template_id="recommendation")
    tag_pairs = {(row["tag_type"], row["tag_value"]) for row in tags}
    assert {"recommendation", "recipient", "occasion", "budget_band", "highlight", "caution"} <= {
        row["tag_type"] for row in tags
    }
    assert ("recommendation", "香薰蜡烛") in tag_pairs
    assert ("recipient", "送女友") in tag_pairs
    assert ("occasion", "圣诞节") in tag_pairs
    assert ("budget_band", "100–300 元") in tag_pairs
    assert ("highlight", "颜值高又有仪式感") in tag_pairs
    assert ("caution", "提前购买") in tag_pairs

    # findings 与报告落库、Markdown 与警告
    findings = runtime.repo.list_report_findings(
        "task-recommendation", template_id="recommendation"
    )
    assert findings
    assert {row["section_key"] for row in findings} == set(sections)
    markdown = runtime.repo.get_report("task-recommendation")["markdown"]
    for heading in ("推荐清单", "按对象/场景推荐", "按预算推荐", "送礼建议与避坑提醒"):
        assert f"## {heading}" in markdown
    assert "适合对象" in markdown and "原文价格" in markdown and "避坑提醒" in markdown
    assert "未标注价格/需自行确认预算" in markdown
    assert "999999" not in markdown

    warnings = collect_report_warnings(doc)
    assert any("送孩子" in warning for warning in warnings)
    assert any("不代表所有产品或平台评价" in warning for warning in warnings)
    assert any("已剔除" in warning for warning in warnings)
    assert not any("集中雷点" in warning or "正向口碑主题" in warning for warning in warnings)


def test_recommendation_derived_groups_unlabeled_and_no_price_limitations(
    tmp_path, monkeypatch
) -> None:
    _install_fake_llm(monkeypatch, [_recommendation_payload()])
    runtime, _request = _create_recommendation_task(
        tmp_path,
        task_id="task-rec-derived",
        params={
            "recipients": [],
            "occasion": "",
            "budget_min": None,
            "budget_max": None,
            "preferences": [],
        },
    )
    status, doc = _run_recommendation(runtime, "task-rec-derived")
    assert status == "report_ready"
    sections = _sections(doc)
    groups = {}
    for item in sections["by_recipient"]["items"]:
        groups.setdefault(item["payload"]["group_label"], []).append(item["title"])
    assert "送女友" in groups and "香薰蜡烛" in groups["送女友"]
    assert "通用/未标注对象" in groups and "保温杯" in groups["通用/未标注对象"]
    assert any("圣诞节" == label for label in groups)
    budget_labels = {
        item["payload"]["budget_band_label"] for item in sections["by_budget"]["items"]
    }
    assert {"0–100 元", "100–300 元", "未标注价格/需自行确认预算"} <= budget_labels
    metrics = doc["template_payload"]["metrics"]
    assert metrics["unmatched_recipients"] == []
    assert metrics["unmatched_occasions"] == []
    assert metrics["no_price_items_count"] == 1
    limitations = json.dumps(doc["limitations"], ensure_ascii=False)
    assert "未标注价格/需自行确认预算" in limitations
    assert "不代表所有产品或平台评价" in limitations
    warnings = collect_report_warnings(doc)
    assert any("未标注可解析的原文价格" in warning for warning in warnings)


def test_recommendation_threshold_or_rule_and_partial_observation(
    tmp_path, monkeypatch
) -> None:
    notes, _comments = _recommendation_corpus()
    notes = notes[:5]
    threshold_comments = [
        Comment(
            comment_id=f"x{index}",
            note_id="n1",
            source="demo",
            platform="xiaohongshu",
            content=f"香薰蜡烛送女友，129元，第 {index} 条反馈",
            content_hash=f"hcx-{index}",
            collected_at="2026-12-21T00:00:00Z",
        )
        for index in range(1, 16)
    ]
    payload = {
        "chunk_id": "chunk-01",
        "items": [
            {
                "item_name": "香薰蜡烛",
                "category": "香氛蜡烛",
                "suitable_for": ["送女友"],
                "occasion": "圣诞节",
                "price_text": "129元",
                "highlights": ["送女友很合适"],
                "cautions": [],
                "sentiment": "positive",
                "evidence": [
                    _ev("note", "xiaohongshu", "n1", "圣诞礼物推荐香薰蜡烛"),
                    _ev("comment", "xiaohongshu", "x1", "香薰蜡烛送女友，129元，第 1 条反馈"),
                ],
            }
        ],
        "shopping_tips": [],
    }
    _install_fake_llm(monkeypatch, [payload])
    runtime, _request = _create_recommendation_task(
        tmp_path,
        task_id="task-rec-or",
        notes=notes,
        comments=threshold_comments,
        params={"recipients": ["送女生"], "occasion": "圣诞节"},
    )
    status, doc = _run_recommendation(runtime, "task-rec-or")
    metrics = doc["template_payload"]["metrics"]
    # 笔记不足 10，但有效评论达到 15，按 OR 规则满足门槛
    assert metrics["notes_threshold_met"] is False
    assert metrics["comments_threshold_met"] is True
    assert metrics["threshold_met"] is True
    assert metrics["missing_thresholds"] == []
    assert status == "report_ready"
    assert _sections(doc)["top_picks"]["items"]

    # 笔记与评论均不足：partial，条目仅作样本观察
    runtime2, _request2 = _create_recommendation_task(
        tmp_path / "partial",
        task_id="task-rec-partial",
        notes=notes,
        comments=threshold_comments[:2],
        params={"recipients": ["送女生"], "occasion": "圣诞节"},
    )
    _install_fake_llm(monkeypatch, [payload])
    status2, doc2 = _run_recommendation(runtime2, "task-rec-partial")
    assert status2 == "partial_report"
    assert doc2["status"] == "partial"
    metrics2 = doc2["template_payload"]["metrics"]
    assert metrics2["threshold_met"] is False
    assert metrics2["notes_threshold_met"] is False
    assert metrics2["comments_threshold_met"] is False
    missing_messages = [item["message"] for item in metrics2["missing_thresholds"]]
    assert any("有效笔记数未达门槛" in message for message in missing_messages)
    assert any("有效评论数未达门槛" in message for message in missing_messages)
    top_items = _sections(doc2)["top_picks"]["items"]
    assert top_items
    assert all(item["payload"]["observation"] is True for item in top_items)
    assert all(item["payload"]["tier_label"] == "样本观察" for item in top_items)
    markdown = runtime2.repo.get_report("task-rec-partial")["markdown"]
    assert "样本观察" in markdown
    assert "有效笔记数未达门槛" in markdown


def test_recommendation_no_llm_key_rule_fallback_produces_verified_evidence(
    tmp_path, monkeypatch
) -> None:
    monkeypatch.delenv("DEEPSEEK_API_KEY", raising=False)
    monkeypatch.delenv("MIMO_API_KEY", raising=False)
    monkeypatch.delenv("MIMO_BASE_URL", raising=False)
    runtime, _request = _create_recommendation_task(tmp_path, task_id="task-rec-fallback")
    status, doc = _run_recommendation(runtime, "task-rec-fallback")
    assert status == "partial_report"
    metrics = doc["template_payload"]["metrics"]
    assert metrics["fallback_used"] is True
    assert metrics["llm_degraded"] is True
    assert metrics["fallback_entry_count"] > 0
    assert metrics["fallback_tip_count"] > 0
    assert any("规则降级抽取" in item for item in doc["limitations"])
    assert any("规则降级抽取" in warning for warning in collect_report_warnings(doc))

    sections = _sections(doc)
    top_items = sections["top_picks"]["items"]
    assert top_items
    assert "香薰蜡烛" in {item["title"] for item in top_items}
    assert "实用小家电" in {item["title"] for item in top_items}
    assert sections["by_recipient"]["items"]
    assert sections["by_budget"]["items"]
    assert sections["shopping_tips"]["items"]
    all_items = [item for section in sections.values() for item in section["items"]]
    assert all(item["evidence"] for item in all_items)

    notes, comments = _recommendation_corpus()
    index = EvidenceIndex.from_corpus(notes, comments)
    for item in all_items:
        result = validate_evidence(item["evidence"], index)
        assert len(result.kept) == len(item["evidence"])
        assert result.invalid_count == 0

    # 降级价格仍来自原文，不编造
    candle = next(item for item in top_items if item["title"] == "香薰蜡烛")
    assert candle["payload"]["price_text"] == "129元"
    markdown = runtime.repo.get_report("task-rec-fallback")["markdown"]
    assert "推荐清单" in markdown
    assert "按预算推荐" in markdown
    assert runtime.repo.list_corpus_tags("task-rec-fallback", template_id="recommendation")


def test_recommendation_invalid_llm_output_degrades_to_rules(tmp_path, monkeypatch) -> None:
    from xhs_insight.llm.client import LLMOutputError

    _install_fake_llm(monkeypatch, [LLMOutputError("bad json", raw_text="{")])
    runtime, _request = _create_recommendation_task(
        tmp_path, task_id="task-rec-degraded"
    )
    status, doc = _run_recommendation(runtime, "task-rec-degraded")
    assert status == "partial_report"
    metrics = doc["template_payload"]["metrics"]
    assert metrics["fallback_used"] is True
    assert metrics["llm_degraded"] is True
    assert metrics["fallback_entry_count"] > 0
    assert any("规则降级抽取" in item for item in doc["limitations"])
    sections = _sections(doc)
    assert sections["top_picks"]["items"]
    assert all(item["evidence"] for item in sections["top_picks"]["items"])


def test_recommendation_build_report_rebuilds_from_persisted_findings(
    tmp_path, monkeypatch
) -> None:
    _install_fake_llm(monkeypatch, [_recommendation_payload()])
    runtime, _request = _create_recommendation_task(
        tmp_path, task_id="task-rec-rebuild"
    )
    status, doc = _run_recommendation(runtime, "task-rec-rebuild")
    assert status == "report_ready"
    runtime.orchestrator._template_results.pop("task-rec-rebuild", None)
    status_again = asyncio.run(runtime.orchestrator.report_task("task-rec-rebuild"))
    assert status_again == "report_ready"
    rebuilt = json.loads(runtime.repo.get_report("task-rec-rebuild")["json"])
    sections = _sections(rebuilt)
    assert set(sections) == {"top_picks", "by_recipient", "by_budget", "shopping_tips"}
    assert sections["top_picks"]["items"]
    assert sections["by_recipient"]["items"]
    assert sections["by_budget"]["items"]
    assert sections["shopping_tips"]["items"]
    assert sections["top_picks"]["items"][0]["evidence"]
    assert doc["template_payload"]["sections"][0]["items"][0]["item_key"] == (
        sections["top_picks"]["items"][0]["item_key"]
    )


def test_recommendation_empty_or_all_invalid_evidence_warns(tmp_path, monkeypatch) -> None:
    payload = {
        "chunk_id": "chunk-01",
        "items": [
            {
                "item_name": "香薰蜡烛",
                "category": "香氛蜡烛",
                "price_text": "129元",
                "sentiment": "positive",
                "evidence": [_ev("note", "xiaohongshu", "ghost", "不存在的原文")],
            }
        ],
        "shopping_tips": [],
    }
    _install_fake_llm(monkeypatch, [payload])
    runtime, _request = _create_recommendation_task(
        tmp_path,
        task_id="task-rec-invalid",
        params={"recipients": [], "occasion": "生日", "preferences": []},
    )
    status, doc = _run_recommendation(runtime, "task-rec-invalid")
    # LLM 条目证据全部无效时触发规则降级；这里构造一个没有可识别好物的语料验证空结果
    notes = [
        Note(
            note_id=f"n{i}",
            source="demo",
            platform="xiaohongshu",
            title="日常记录",
            content=f"今天天气不错，随便记录一下第 {i} 条",
            content_hash=f"empty-{i}",
            collected_at="2026-12-21T00:00:00Z",
        )
        for i in range(1, 11)
    ]
    comments = [
        Comment(
            comment_id=f"c{i}",
            note_id=f"n{((i - 1) % 10) + 1}",
            source="demo",
            platform="xiaohongshu",
            content=f"路过看看，第 {i} 条评论",
            content_hash=f"ec-{i}",
            collected_at="2026-12-21T00:00:00Z",
        )
        for i in range(1, 16)
    ]
    runtime2, _request2 = _create_recommendation_task(
        tmp_path / "empty",
        task_id="task-rec-empty",
        notes=notes,
        comments=comments,
        params={"recipients": ["送女生"], "occasion": "生日", "budget_min": 100, "budget_max": 200},
    )
    _install_fake_llm(monkeypatch, [payload])
    status2, doc2 = _run_recommendation(runtime2, "task-rec-empty")
    assert status2 == "partial_report"
    metrics2 = doc2["template_payload"]["metrics"]
    assert metrics2["no_items"] is True
    assert metrics2["no_recommendations"] is True
    assert metrics2["unmatched_recipients"] == ["送女生"]
    assert metrics2["unmatched_occasions"] == ["生日"]
    assert metrics2["no_budget_match"] is False
    sections2 = _sections(doc2)
    assert sections2["top_picks"]["items"] == []
    assert sections2["by_recipient"]["items"] == []
    assert sections2["by_budget"]["items"] == []
    assert sections2["shopping_tips"]["items"] == []
    warnings = collect_report_warnings(doc2)
    assert any("未形成推荐清单" in warning for warning in warnings)
    assert any("送女生" in warning for warning in warnings)
    assert any("生日" in warning for warning in warnings)
    assert any("不代表所有产品或平台评价" in warning for warning in warnings)
    assert "未生成推荐清单" in doc2["summary"]


def test_recommendation_excludes_gender_conflicting_items_for_recipient(
    tmp_path, monkeypatch
) -> None:
    notes, comments = _recommendation_corpus()
    notes.extend(
        [
            Note(
                note_id="n20",
                source="demo",
                platform="xiaohongshu",
                title="送女生香水品牌推荐",
                content=(
                    "送女生可以选香奈儿邂逅香水，味道清新；"
                    "男士香水适合送男友，海洋至尊男士香水留香持久"
                ),
                content_hash="h-n20",
            ),
            Note(
                note_id="n21",
                source="demo",
                platform="bilibili",
                title="女生最喜欢的两种礼物",
                content="-",
                content_hash="h-n21",
            ),
        ]
    )
    comments.extend(
        [
            Comment(
                comment_id="c20",
                note_id="n20",
                source="demo",
                platform="xiaohongshu",
                content="香奈儿邂逅香水送女生很合适",
                content_hash="hc-c20",
            ),
            Comment(
                comment_id="c21",
                note_id="n20",
                source="demo",
                platform="xiaohongshu",
                content="海洋至尊男士香水很招女生喜欢，给男盆友安排上啦",
                content_hash="hc-c21",
            ),
            Comment(
                comment_id="c22",
                note_id="n21",
                source="demo",
                platform="bilibili",
                content="前期盲盒就完事了，一送一个准，又有神秘感",
                content_hash="hc-c22",
            ),
        ]
    )
    payload = {
        "chunk_id": "chunk-01",
        "items": [
            {
                "item_name": "香奈儿邂逅香水",
                "category": "女士香水",
                "suitable_for": ["送女生"],
                "occasion": "圣诞节",
                "price_text": "",
                "highlights": ["味道清新"],
                "cautions": [],
                "sentiment": "positive",
                "evidence": [
                    _ev(
                        "note",
                        "xiaohongshu",
                        "n20",
                        "送女生可以选香奈儿邂逅香水，味道清新",
                    ),
                    _ev("comment", "xiaohongshu", "c20", "香奈儿邂逅香水送女生很合适"),
                ],
            },
            {
                "item_name": "海洋至尊男士香水",
                "category": "男士香水",
                "suitable_for": ["送男友"],
                "occasion": "",
                "price_text": "",
                "highlights": ["留香持久"],
                "cautions": [],
                "sentiment": "positive",
                "evidence": [
                    _ev(
                        "note",
                        "xiaohongshu",
                        "n20",
                        "男士香水适合送男友，海洋至尊男士香水留香持久",
                    ),
                    _ev(
                        "comment",
                        "xiaohongshu",
                        "c21",
                        "海洋至尊男士香水很招女生喜欢，给男盆友安排上啦",
                    ),
                ],
            },
            {
                "item_name": "盲盒",
                "category": "潮玩",
                "suitable_for": ["送女生"],
                "occasion": "",
                "price_text": "",
                "highlights": ["一送一个准"],
                "cautions": [],
                "sentiment": "positive",
                "evidence": [
                    _ev(
                        "comment",
                        "bilibili",
                        "c22",
                        "前期盲盒就完事了，一送一个准，又有神秘感",
                    ),
                ],
            },
        ],
        "shopping_tips": [],
    }
    _install_fake_llm(monkeypatch, [payload])
    runtime, _request = _create_recommendation_task(
        tmp_path,
        task_id="task-rec-gender",
        notes=notes,
        comments=comments,
        params={"recipients": ["送女生"], "occasion": "圣诞节"},
        keyword="送女生香水品牌",
    )
    status, doc = _run_recommendation(runtime, "task-rec-gender")
    assert status == "report_ready"
    sections = _sections(doc)
    top_titles = [item["title"] for item in sections["top_picks"]["items"]]
    assert "香奈儿邂逅香水" in top_titles
    assert "海洋至尊男士香水" not in top_titles
    assert "盲盒" not in top_titles
    metrics = doc["template_payload"]["metrics"]
    assert metrics["recipient_conflict_count"] == 1
    assert metrics["off_topic_count"] == 1
    assert "已排除 1 个与关注对象性别不匹配的推荐条目" in doc["summary"]
    assert "已排除 1 个与关键词主题无关的推荐条目" in doc["summary"]
    assert any("性别不匹配" in item for item in doc["limitations"])
    assert any("关键词主题无关" in item for item in doc["limitations"])
    recipient_titles = [
        item["title"]
        for item in sections["by_recipient"]["items"]
        if item["payload"]["group_label"] == "送女生"
    ]
    assert "香奈儿邂逅香水" in recipient_titles
    assert "海洋至尊男士香水" not in recipient_titles
    markdown = runtime.repo.get_report("task-rec-gender")["markdown"]
    assert "海洋至尊男士香水" not in markdown


def test_recommendation_web_supplement_attaches_price_and_budget_reference(
    tmp_path, monkeypatch
) -> None:
    from xhs_insight.enrichment.models import WebSearchResult
    from xhs_insight.resilience.clock import FakeClock
    from datetime import datetime, timezone

    class FakeWebClient:
        def __init__(self) -> None:
            self.queries: list[str] = []

        async def search(self, query: str, **kwargs):
            self.queries.append(query)
            summary = (
                f"{query} 参考价 199 元，评价不错，值得推荐，留香持久"
            )
            return [
                WebSearchResult(
                    title=f"{query} 结果",
                    url="https://example.com/item",
                    snippet=summary[:100],
                    summary=summary,
                    authority=3,
                    rerank_score=2.0,
                    date="2026-12-01T00:00:00+00:00",
                    site_name="Example",
                )
            ]

        async def fetch(self, url: str):
            return None

    _install_fake_llm(monkeypatch, [_recommendation_payload()])
    runtime = make_runtime(
        tmp_path,
        sources=FIXTURE_SOURCES,
        web_supplement={
            "enabled": True,
            "templates": {"recommendation": {"enabled": True}},
        },
    )
    fake_web = FakeWebClient()
    runtime.orchestrator.web_supplement.client_factory = lambda _cfg: fake_web
    runtime, _request = _create_recommendation_task(tmp_path, runtime=runtime)
    status, doc = _run_recommendation(runtime)
    assert status == "report_ready"
    assert fake_web.queries, "web supplement should query price/review"
    ws = doc["web_supplement"]
    assert ws["provider"] == "deepseek_search"
    assert ws["status"] == "ok"
    assert ws["enabled"] is True
    assert ws["query_count"] >= 2
    assert ws["entities"]
    first = ws["entities"][0]
    assert first["third_party"]["price"]["min"] == 199.0
    assert first["third_party"]["reviews"]
    top_items = _sections(doc)["top_picks"]["items"]
    assert any(item["payload"].get("third_party") for item in top_items)
    reference_items = [
        item
        for item in top_items
        if item["payload"].get("budget_match_source") == "third_party_reference"
    ]
    assert reference_items, "参考价应参与无原文价格条目的预算匹配"
    assert reference_items[0]["payload"]["budget_match"] == "within_budget"
    assert any(
        "第三方网页信息" in limitation for limitation in doc.get("limitations") or []
    )
    markdown = runtime.repo.get_report("task-recommendation")["markdown"]
    assert "第三方网页补充（外部参考）" in markdown
    assert "第三方参考价" in markdown
