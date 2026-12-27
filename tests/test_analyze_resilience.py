"""LLM 分析截断恢复与默认预算测试。"""

from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Any

from tests.conftest import make_runtime
from xhs_insight.config import LLMConfig, StageMaxTokensConfig
from xhs_insight.llm.client import LLMOutputError
from xhs_insight.models import ClusterResult, ExtractionResult
from xhs_insight.pipeline.analyze import AnalysisPipeline


class _TruncatedThenOkClient:
    def __init__(self, result_factory) -> None:
        self.calls: list[dict[str, Any]] = []
        self.result_factory = result_factory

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
        if len(self.calls) == 1:
            raise LLMOutputError(
                "模型输出被截断（max_tokens=12000，finish_reason=length）",
                raw_text='{"partial": ',
                truncated=True,
            )
        payload = self.result_factory()
        return schema_validator(payload) if schema_validator is not None else payload


def test_default_llm_budgets_cover_multi_platform_analysis(tmp_path: Path) -> None:
    cfg = LLMConfig()
    assert cfg.output_token_budget >= 60000
    assert cfg.stage_max_tokens.extract >= 12000
    assert cfg.stage_max_tokens.cluster >= 12000
    assert cfg.stage_max_tokens.repair >= 8000
    defaults = StageMaxTokensConfig()
    assert defaults.cluster == 12000
    runtime = make_runtime(tmp_path)
    assert runtime.settings.llm.output_token_budget == 60000
    assert runtime.settings.llm.stage_max_tokens.extract == 12000
    assert runtime.settings.llm.stage_max_tokens.cluster == 12000


def test_truncated_extract_and_cluster_use_compact_retry(tmp_path: Path) -> None:
    runtime = make_runtime(tmp_path)
    pipeline = AnalysisPipeline(runtime.settings, runtime.repo, runtime.clock)

    extract_client = _TruncatedThenOkClient(
        lambda: {"chunk_id": "chunk-01", "items": [], "unaddressed_ids": []}
    )

    async def run_extract():
        return await pipeline._call_with_repair(
            extract_client,
            stage="extract",
            system="original extract prompt",
            user="chunk text",
            model_cls=ExtractionResult,
            schema_summary="extract schema",
            chunk_index=1,
        )

    extract_result = asyncio.run(run_extract())
    assert isinstance(extract_result, ExtractionResult)
    assert [call["stage"] for call in extract_client.calls] == ["extract", "extract"]
    assert "精简" in extract_client.calls[1]["system"]
    assert "最多 5 项" in extract_client.calls[1]["system"]
    assert extract_client.calls[1]["user"] == "chunk text"

    cluster_client = _TruncatedThenOkClient(lambda: {"clusters": []})

    async def run_cluster():
        return await pipeline._call_with_repair(
            cluster_client,
            stage="cluster",
            system="original cluster prompt",
            user="items json",
            model_cls=ClusterResult,
            schema_summary="cluster schema",
        )

    cluster_result = asyncio.run(run_cluster())
    assert isinstance(cluster_result, ClusterResult)
    assert [call["stage"] for call in cluster_client.calls] == ["cluster", "cluster"]
    assert "精简" in cluster_client.calls[1]["system"]
    assert "最多 3 条" in cluster_client.calls[1]["system"]
    assert cluster_client.calls[1]["user"] == "items json"
