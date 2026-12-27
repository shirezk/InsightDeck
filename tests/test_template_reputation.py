"""口碑体检模板（reputation）测试：正负主题、争议点、别名合并、门槛 OR 判定、降级与报告。"""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from types import SimpleNamespace

from tests.conftest import FIXTURE_SOURCES, make_runtime
from xhs_insight.llm import client as llm_client_module
from xhs_insight.models import CollectRequest, Comment, Note
from xhs_insight.pipeline.report import collect_report_warnings


def _reputation_corpus() -> tuple[list[Note], list[Comment]]:
    note_specs = [
        ("n1", "xiaohongshu", "小A人体工学椅开箱", "小A做工扎实，坐感很舒服，整体很满意"),
        ("n2", "xiaohongshu", "某品牌A价格讨论", "某品牌A价格有点贵，性价比一般"),
        ("n3", "bilibili", "某品牌A外观测评", "某品牌A外观好看，颜值在线"),
        ("n4", "bilibili", "小A久坐体验", "小A久坐体验不错，腰托支撑到位，很舒服"),
        ("n5", "xiaohongshu", "某品牌A安装记录", "某品牌A安装说明清楚，很方便"),
        ("n6", "xiaohongshu", "某品牌A客服经历", "某品牌A客服推诿，退款很慢"),
        ("n7", "bilibili", "某品牌A物流记录", "某品牌A快递包装破损"),
        ("n8", "xiaohongshu", "某品牌A体验抱怨", "某品牌A坐久了腰酸，体验不好"),
        ("n9", "xiaohongshu", "某品牌A复购分享", "某品牌A值得买，会回购"),
        ("n10", "bilibili", "某品牌A复购讨论", "某品牌A用着不错，推荐入手"),
        ("n11", "xiaohongshu", "某品牌A宣传讨论", "某品牌A宣传有点夸大，和实物不太一样"),
        ("n12", "xiaohongshu", "某品牌A售后", "某品牌A售后回复很慢，态度敷衍"),
        ("n13", "bilibili", "某品牌A质量反馈", "某品牌A做工有瑕疵，掉漆了"),
        ("n14", "xiaohongshu", "某品牌A日常", "某品牌A颜色好看"),
        ("n15", "bilibili", "某品牌A日常记录", "某品牌A整体还不错，用着顺手"),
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
        ("c1", "n1", "xiaohongshu", "小A坐感确实舒服，做工也扎实"),
        ("c2", "n2", "xiaohongshu", "价格真的偏贵，性价比不高"),
        ("c3", "n3", "bilibili", "外观确实好看"),
        ("c4", "n4", "bilibili", "腰托支撑不错，久坐很舒服"),
        ("c5", "n6", "xiaohongshu", "客服态度敷衍，售后体验不好"),
        ("c6", "n7", "bilibili", "快递包装破损了"),
        ("c7", "n8", "xiaohongshu", "久坐腰酸，体验不好"),
        ("c8", "n9", "xiaohongshu", "值得买，已经回购了"),
        ("c9", "n10", "bilibili", "推荐给朋友了"),
        ("c10", "n2", "xiaohongshu", "价格太贵了"),
        ("c11", "n6", "xiaohongshu", "退款申请被推诿"),
        ("c12", "n13", "bilibili", "做工粗糙，有瑕疵"),
        ("c13", "n14", "xiaohongshu", "颜色很漂亮"),
        ("c14", "n5", "xiaohongshu", "安装很简单，说明书清楚"),
        ("c15", "n15", "bilibili", "整体用着不错，挺满意"),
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


def _reputation_payload() -> dict:
    return {
        "chunk_id": "chunk-01",
        "items": [
            {
                "dimension": "品质",
                "topic": "做工扎实",
                "sentiment": "positive",
                "objects": ["小A"],
                "summary": "做工扎实，细节满意",
                "evidence": [
                    _ev("note", "xiaohongshu", "n1", "小A做工扎实，坐感很舒服，整体很满意"),
                    _ev("comment", "xiaohongshu", "c1", "小A坐感确实舒服，做工也扎实"),
                ],
            },
            {
                "dimension": "品质",
                "topic": "做工瑕疵",
                "sentiment": "negative",
                "objects": ["某品牌A"],
                "summary": "做工粗糙并出现掉漆",
                "evidence": [
                    _ev("note", "bilibili", "n13", "某品牌A做工有瑕疵，掉漆了"),
                    _ev("comment", "bilibili", "c12", "做工粗糙，有瑕疵"),
                ],
            },
            {
                "dimension": "体验",
                "topic": "久坐舒适",
                "sentiment": "positive",
                "objects": ["小A"],
                "summary": "久坐体验舒适",
                "evidence": [
                    _ev("note", "bilibili", "n4", "小A久坐体验不错，腰托支撑到位，很舒服"),
                    _ev("comment", "bilibili", "c4", "腰托支撑不错，久坐很舒服"),
                    _ev("comment", "xiaohongshu", "c14", "安装很简单，说明书清楚"),
                ],
            },
            {
                "dimension": "体验",
                "topic": "久坐腰酸",
                "sentiment": "negative",
                "objects": ["某品牌A"],
                "summary": "久坐后腰酸，体验不好",
                "evidence": [
                    _ev("note", "xiaohongshu", "n8", "某品牌A坐久了腰酸，体验不好"),
                    _ev("comment", "xiaohongshu", "c7", "久坐腰酸，体验不好"),
                ],
            },
            {
                "dimension": "外观",
                "topic": "外观好看",
                "sentiment": "positive",
                "objects": ["某品牌A"],
                "summary": "外观与颜色受到认可",
                "evidence": [
                    _ev("note", "bilibili", "n3", "某品牌A外观好看，颜值在线"),
                    _ev("note", "xiaohongshu", "n14", "某品牌A颜色好看"),
                    _ev("comment", "bilibili", "c3", "外观确实好看"),
                    _ev("comment", "xiaohongshu", "c13", "颜色很漂亮"),
                ],
            },
            {
                "dimension": "价格感知",
                "topic": "价格偏贵",
                "sentiment": "negative",
                "objects": ["某品牌A"],
                "summary": "价格偏贵，性价比一般",
                "evidence": [
                    _ev("note", "xiaohongshu", "n2", "某品牌A价格有点贵，性价比一般"),
                    _ev("comment", "xiaohongshu", "c2", "价格真的偏贵，性价比不高"),
                    _ev("comment", "xiaohongshu", "c10", "价格太贵了"),
                ],
            },
            {
                "dimension": "客服与售后",
                "topic": "客服推诿",
                "sentiment": "negative",
                "objects": ["某品牌A"],
                "summary": "客服回复慢且推诿",
                "evidence": [
                    _ev("note", "xiaohongshu", "n6", "某品牌A客服推诿，退款很慢"),
                    _ev("note", "xiaohongshu", "n12", "某品牌A售后回复很慢，态度敷衍"),
                    _ev("comment", "xiaohongshu", "c5", "客服态度敷衍，售后体验不好"),
                    _ev("comment", "xiaohongshu", "c11", "退款申请被推诿"),
                ],
            },
            {
                "dimension": "物流",
                "topic": "包装破损",
                "sentiment": "negative",
                "objects": ["某品牌A"],
                "summary": "快递包装破损",
                "evidence": [
                    _ev("note", "bilibili", "n7", "某品牌A快递包装破损"),
                    _ev("comment", "bilibili", "c6", "快递包装破损了"),
                ],
            },
            {
                "dimension": "营销真实感",
                "topic": "宣传夸大",
                "sentiment": "negative",
                "objects": ["某品牌A"],
                "summary": "宣传与实物不太一致",
                "evidence": [
                    _ev("note", "xiaohongshu", "n11", "某品牌A宣传有点夸大，和实物不太一样"),
                ],
            },
            {
                "dimension": "品质",
                "topic": "伪造条目",
                "sentiment": "negative",
                "summary": "不应出现",
                "evidence": [_ev("comment", "xiaohongshu", "ghost", "根本不存在的评论")],
            },
            {
                "dimension": "外观",
                "topic": "引文不匹配",
                "sentiment": "positive",
                "summary": "不应出现",
                "evidence": [_ev("note", "xiaohongshu", "n3", "完全错误的引文")],
            },
            "not-a-dict",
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


def _create_reputation_task(
    tmp_path: Path,
    *,
    task_id: str = "task-reputation",
    notes: list[Note] | None = None,
    comments: list[Comment] | None = None,
    params: dict | None = None,
):
    runtime = make_runtime(tmp_path, sources=FIXTURE_SOURCES)
    corpus_notes, corpus_comments = _reputation_corpus()
    notes = notes if notes is not None else corpus_notes
    comments = comments if comments is not None else corpus_comments
    template_params: dict = {
        "brands": ["某品牌A（小A）", "某品牌Z"],
        "dimensions": ["外观", "争议话题"],
        **(params or {}),
    }
    request = CollectRequest(
        keyword="人体工学椅",
        template_id="reputation",
        template_params=template_params,
    )
    runtime.repo.create_task(
        task_id=task_id,
        keyword="人体工学椅",
        mode="run",
        status="collected",
        params_json=json.dumps(request.model_dump(mode="json"), ensure_ascii=False),
        template_id="reputation",
        template_version="1.0",
        template_params_json=json.dumps(template_params, ensure_ascii=False),
    )
    runtime.repo.save_notes_comments(task_id, notes, comments)
    runtime.orchestrator._recompute_task_stats(task_id, request, True)
    return runtime, request


def _run_reputation(runtime, task_id: str = "task-reputation") -> tuple[str, dict]:
    status = asyncio.run(runtime.orchestrator.analyze_and_report(task_id))
    report = runtime.repo.get_report(task_id)
    assert report is not None
    return status, json.loads(report["json"])


def test_reputation_positive_negative_controversy_alias_and_tags(tmp_path, monkeypatch) -> None:
    holder = _install_fake_llm(monkeypatch, [_reputation_payload()])
    runtime, _request = _create_reputation_task(tmp_path)
    status, doc = _run_reputation(runtime)

    assert status == "report_ready"
    assert doc["template_id"] == "reputation"
    assert doc["template_name"] == "品牌与单品口碑体检"
    assert doc["template_version"] == "1.0"
    assert doc["status"] == "complete"
    assert doc["prompt_version"] == "reputation-2026.12-v1"
    assert holder["client"].kwargs["template_id"] == "reputation"
    assert holder["client"].kwargs["prompt_version"] == "reputation-2026.12-v1"
    assert holder["client"].calls[0]["stage"] == "extract"
    assert "口碑" in holder["client"].calls[0]["system"]

    payload = doc["template_payload"]
    sections = {section["key"]: section for section in payload["sections"]}
    assert list(sections) == [
        "summary_topics",
        "positive_topics",
        "negative_topics",
        "controversies",
        "platforms",
    ]
    metrics = payload["metrics"]
    assert metrics["threshold_met"] is True
    assert metrics["notes_threshold_met"] is True
    assert metrics["comments_threshold_met"] is True
    assert metrics["threshold_rule"] == "notes_or_comments"
    assert metrics["invalid_evidence_count"] == 2
    assert metrics["dropped_items"] >= 3
    assert metrics["fallback_used"] is False
    assert metrics["llm_degraded"] is False

    positive = sections["positive_topics"]["items"]
    assert [item["category"] for item in positive] == ["外观"]
    assert "外观" in positive[0]["title"]
    assert positive[0]["payload"]["in_main_rank"] is True
    assert positive[0]["frequency"] == 4
    assert positive[0]["evidence"]

    negative = sections["negative_topics"]["items"]
    negative_dims = {item["category"] for item in negative}
    assert {"价格感知", "客服与售后", "物流"} <= negative_dims
    # 正负并存的品质、体验不进入单向排行；单条证据的营销真实感也不进排行
    assert "品质" not in negative_dims
    assert "体验" not in negative_dims
    assert "营销真实感" not in negative_dims
    assert all(item["payload"]["in_main_rank"] for item in negative)

    controversies = {item["category"]: item for item in sections["controversies"]["items"]}
    assert set(controversies) == {"品质", "体验"}
    quality = controversies["品质"]
    assert quality["payload"]["positive_count"] == 2
    assert quality["payload"]["negative_count"] == 2
    assert quality["payload"]["positive_evidence"]
    assert quality["payload"]["negative_evidence"]
    assert quality["payload"]["is_controversy"] is True
    assert quality["evidence"]

    # 单条证据主题仅在概览中作为样本观察出现
    summary_items = {item["category"]: item for item in sections["summary_topics"]["items"]}
    assert "营销真实感" in summary_items
    assert summary_items["营销真实感"]["payload"]["in_main_rank"] is False
    assert summary_items["营销真实感"]["payload"]["observation"] is True
    assert summary_items["外观"]["payload"]["in_main_rank"] is True

    # 平台分布
    platform_items = sections["platforms"]["items"]
    platform_names = {item["payload"]["platform"] for item in platform_items}
    assert {"xiaohongshu", "bilibili"} <= platform_names
    assert all(item["evidence"] for item in platform_items)
    assert metrics["platform_distribution"]["xiaohongshu"] > 0

    # 别名合并、未覆盖维度与缺失品牌
    assert metrics["brand_alias_merge"]["某品牌A"] == ["小A"]
    assert metrics["brand_status"]["某品牌A"]["included"] is True
    assert "某品牌Z" in metrics["missing_brands"]
    assert metrics["uncovered_dimensions"] == ["争议话题"]
    assert any("别名合并" in item for item in doc["limitations"])
    assert any("某品牌Z" in item and "未找到" in item for item in doc["limitations"])
    assert any("争议话题" in item and "未被覆盖" in item for item in doc["limitations"])

    # 标签写入
    tags = runtime.repo.list_corpus_tags("task-reputation", template_id="reputation")
    tag_types = {row["tag_type"] for row in tags}
    assert {"sentiment", "topic", "brand"} <= tag_types
    tag_pairs = {(row["tag_type"], row["tag_value"]) for row in tags}
    assert ("topic", "外观") in tag_pairs
    assert ("sentiment", "正向") in tag_pairs
    assert ("sentiment", "负向") in tag_pairs
    assert ("sentiment", "争议") in tag_pairs
    assert ("brand", "某品牌A") in tag_pairs

    # findings 与报告落库
    findings = runtime.repo.list_report_findings("task-reputation", template_id="reputation")
    assert findings
    assert {row["section_key"] for row in findings} == set(sections)
    markdown = runtime.repo.get_report("task-reputation")["markdown"]
    for heading in ("口碑概览", "正向主题排行", "负向主题排行", "争议点", "平台分布"):
        assert heading in markdown
    assert "正向证据" in markdown and "负向证据" in markdown
    assert "伪造条目" not in json.dumps(doc, ensure_ascii=False)
    assert "根本不存在的评论" not in json.dumps(doc, ensure_ascii=False)
    warnings = collect_report_warnings(doc)
    assert not any("集中雷点" in warning for warning in warnings)
    assert any("某品牌Z" in warning for warning in warnings)
    assert any("争议话题" in warning for warning in warnings)


def test_reputation_threshold_or_rule_and_partial_observation(tmp_path, monkeypatch) -> None:
    notes, _comments = _reputation_corpus()
    notes = notes[:5]
    threshold_comments = [
        Comment(
            comment_id=f"x{index}",
            note_id=f"n{((index - 1) % 5) + 1}",
            source="demo",
            platform=notes[(index - 1) % 5].platform,
            content=f"外观确实好看，第 {index} 条反馈",
            content_hash=f"hcx-{index}",
            collected_at="2026-12-21T00:00:00Z",
        )
        for index in range(1, 16)
    ]
    payload = {
        "chunk_id": "chunk-01",
        "items": [
            {
                "dimension": "外观",
                "topic": "外观好看",
                "sentiment": "positive",
                "objects": ["某品牌A"],
                "summary": "外观好看",
                "evidence": [
                    _ev("note", "bilibili", "n3", "某品牌A外观好看，颜值在线"),
                    _ev("comment", "xiaohongshu", "x1", "外观确实好看，第 1 条反馈"),
                ],
            }
        ],
    }
    _install_fake_llm(monkeypatch, [payload])
    runtime, _request = _create_reputation_task(
        tmp_path, task_id="task-rep-comments", notes=notes, comments=threshold_comments
    )
    status, doc = _run_reputation(runtime, "task-rep-comments")
    metrics = doc["template_payload"]["metrics"]
    # 笔记不足 15，但有效评论达到 15，按 OR 规则满足门槛
    assert metrics["notes_threshold_met"] is False
    assert metrics["comments_threshold_met"] is True
    assert metrics["threshold_met"] is True
    assert metrics["missing_thresholds"] == []
    assert status == "report_ready"

    # 笔记与评论均不足：partial，仅展示概览观察
    runtime2, _request2 = _create_reputation_task(
        tmp_path / "partial",
        task_id="task-rep-partial",
        notes=notes,
        comments=threshold_comments[:2],
    )
    _install_fake_llm(monkeypatch, [payload])
    status2, doc2 = _run_reputation(runtime2, "task-rep-partial")
    assert status2 == "partial_report"
    assert doc2["status"] == "partial"
    metrics2 = doc2["template_payload"]["metrics"]
    assert metrics2["threshold_met"] is False
    missing_messages = [item["message"] for item in metrics2["missing_thresholds"]]
    assert any("有效笔记数未达门槛" in message for message in missing_messages)
    assert any("有效评论数未达门槛" in message for message in missing_messages)
    sections2 = {
        section["key"]: section for section in doc2["template_payload"]["sections"]
    }
    assert sections2["positive_topics"]["items"] == []
    assert sections2["negative_topics"]["items"] == []
    assert sections2["controversies"]["items"] == []
    assert sections2["summary_topics"]["items"]
    assert all(
        item["payload"]["observation"] is True
        for item in sections2["summary_topics"]["items"]
    )
    markdown = runtime2.repo.get_report("task-rep-partial")["markdown"]
    assert "样本观察" in markdown
    assert "有效笔记数未达门槛" in markdown


def test_reputation_no_negative_samples_and_uncovered_are_distinguished(tmp_path, monkeypatch) -> None:
    notes, comments = _reputation_corpus()
    payload = {
        "chunk_id": "chunk-01",
        "items": [
            {
                "dimension": "外观",
                "topic": "外观好看",
                "sentiment": "positive",
                "objects": ["某品牌A"],
                "summary": "外观好看",
                "evidence": [
                    _ev("note", "bilibili", "n3", "某品牌A外观好看，颜值在线"),
                    _ev("note", "xiaohongshu", "n14", "某品牌A颜色好看"),
                ],
            }
        ],
    }
    _install_fake_llm(monkeypatch, [payload])
    runtime, _request = _create_reputation_task(
        tmp_path,
        task_id="task-rep-pos-only",
        params={"brands": ["某品牌A"], "dimensions": ["外观", "物流"]},
    )
    status, doc = _run_reputation(runtime, "task-rep-pos-only")
    assert status == "report_ready"
    metrics = doc["template_payload"]["metrics"]
    assert metrics["no_positive_samples"] is False
    assert metrics["no_negative_samples"] is True
    assert metrics["uncovered_dimensions"] == ["物流"]
    assert "当前样本未发现负向讨论" in doc["summary"]
    assert "物流" in doc["summary"] and "未被覆盖" in doc["summary"]
    warnings = collect_report_warnings(doc)
    assert any("未发现负向口碑主题" in warning for warning in warnings)
    assert any("物流" in warning for warning in warnings)
    sections = {section["key"]: section for section in doc["template_payload"]["sections"]}
    assert sections["negative_topics"]["items"] == []
    assert sections["positive_topics"]["items"]


def test_reputation_invalid_llm_output_degrades_to_rules(tmp_path, monkeypatch) -> None:
    from xhs_insight.llm.client import LLMOutputError

    _install_fake_llm(monkeypatch, [LLMOutputError("bad json", raw_text="{")])
    runtime, _request = _create_reputation_task(tmp_path, task_id="task-rep-degraded")
    status, doc = _run_reputation(runtime, "task-rep-degraded")
    assert status == "partial_report"
    metrics = doc["template_payload"]["metrics"]
    assert metrics["fallback_used"] is True
    assert metrics["llm_degraded"] is True
    assert metrics["fallback_entry_count"] > 0
    assert any("规则降级抽取" in item for item in doc["limitations"])
    sections = {section["key"]: section for section in doc["template_payload"]["sections"]}
    assert sections["summary_topics"]["items"]
    assert all(item["evidence"] for item in sections["summary_topics"]["items"])
    assert any("已剔除" in item or "验证" in item for item in doc["limitations"]) or sections["platforms"]["items"]


def test_reputation_without_llm_key_rule_fallback_produces_evidence(tmp_path, monkeypatch) -> None:
    monkeypatch.delenv("DEEPSEEK_API_KEY", raising=False)
    monkeypatch.delenv("MIMO_API_KEY", raising=False)
    monkeypatch.delenv("MIMO_BASE_URL", raising=False)
    runtime, _request = _create_reputation_task(tmp_path, task_id="task-rep-fallback")
    status, doc = _run_reputation(runtime, "task-rep-fallback")
    assert status == "partial_report"
    metrics = doc["template_payload"]["metrics"]
    assert metrics["fallback_used"] is True
    assert metrics["llm_degraded"] is True
    assert metrics["fallback_entry_count"] > 0
    assert any("规则降级抽取" in item for item in doc["limitations"])
    sections = {section["key"]: section for section in doc["template_payload"]["sections"]}
    all_items = [item for section in sections.values() for item in section["items"]]
    assert all_items
    assert all(item["evidence"] for item in all_items)
    # 至少能根据“外观好看”“价格偏贵”等原文形成正负观察
    assert sections["summary_topics"]["items"]
    notes, comments = _reputation_corpus()
    runtime.repo.list_report_findings("task-rep-fallback", template_id="reputation")
    assert runtime.repo.get_report("task-rep-fallback")["markdown"].count("口碑概览") >= 1
    assert runtime.repo.list_corpus_tags("task-rep-fallback", template_id="reputation")
    # 降级引文仍必须能在原文索引中通过校验
    from xhs_insight.pipeline.template_support import EvidenceIndex, validate_evidence

    index = EvidenceIndex.from_corpus(notes, comments)
    for item in all_items:
        result = validate_evidence(item["evidence"], index)
        assert len(result.kept) == len(item["evidence"])
        assert result.invalid_count == 0


def test_reputation_build_report_rebuilds_from_persisted_findings(tmp_path, monkeypatch) -> None:
    _install_fake_llm(monkeypatch, [_reputation_payload()])
    runtime, _request = _create_reputation_task(tmp_path, task_id="task-rep-rebuild")
    status, doc = _run_reputation(runtime, "task-rep-rebuild")
    assert status == "report_ready"
    runtime.orchestrator._template_results.pop("task-rep-rebuild", None)
    status_again = asyncio.run(runtime.orchestrator.report_task("task-rep-rebuild"))
    assert status_again == "report_ready"
    rebuilt = json.loads(runtime.repo.get_report("task-rep-rebuild")["json"])
    sections = {section["key"]: section for section in rebuilt["template_payload"]["sections"]}
    assert set(sections) == {
        "summary_topics",
        "positive_topics",
        "negative_topics",
        "controversies",
        "platforms",
    }
    assert sections["positive_topics"]["items"]
    assert sections["controversies"]["items"]
