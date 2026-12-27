"""真实模板 POC 用例：默认跳过，仅在显式开启真实环境开关时执行。

启用方式：本地已启动 xhs-insight 服务并完成数据源登录后，设置
`XHS_RUN_LIVE_TEMPLATE_POC=1` 运行本用例。用例会调用
`scripts/poc/run_template_poc.py` 走完 pitfall / buying_compare / 复用分析
全流程，并校验脱敏记录中的证据覆盖率、伪造 ID 与跨平台互动口径。
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
LIVE_ENABLED = os.environ.get("XHS_RUN_LIVE_TEMPLATE_POC") == "1"


@pytest.mark.skipif(
    not LIVE_ENABLED,
    reason="真实 POC 用例默认跳过；设置 XHS_RUN_LIVE_TEMPLATE_POC=1 并启动本地服务后执行",
)
def test_live_templates_poc_against_running_service(tmp_path: Path) -> None:
    api = os.environ.get("XHS_INSIGHT_API", "http://127.0.0.1:8000")
    keyword = os.environ.get("XHS_LIVE_POC_KEYWORD", "人体工学椅")
    platforms = os.environ.get("XHS_LIVE_POC_PLATFORMS", "zhihu")
    env = dict(os.environ)
    env["PYTHONUTF8"] = "1"
    command = [
        sys.executable,
        "-X",
        "utf8",
        str(ROOT / "scripts" / "poc" / "run_template_poc.py"),
        "--api",
        api,
        "--keyword",
        keyword,
        "--platforms",
        platforms,
        "--output-dir",
        str(tmp_path),
    ]
    proc = subprocess.run(
        command,
        cwd=str(ROOT),
        env=env,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=1800,
    )
    assert proc.returncode == 0, (proc.stdout[-2000:] + proc.stderr[-2000:])
    records = sorted(tmp_path.glob("templates-poc-*.json"))
    assert records, "POC 脚本未生成记录文件"
    record = json.loads(records[-1].read_text(encoding="utf-8"))
    summary = record["summary"]
    assert summary["passed"] is True
    assert summary["main_conclusion_evidence_coverage_min"] >= 1.0
    assert summary["evidence"]["missing_original_id_count"] == 0
    assert summary["evidence"]["quote_mismatch_count"] == 0
    assert summary["cross_platform_raw_interaction_summed_count"] == 0
    assert summary["reuse_without_collection_all_ok"] is True
    roles = record["task_roles"]
    assert roles["pitfall"]["template_id"] == "pitfall"
    assert roles["buying_compare"]["template_id"] == "buying_compare"
    assert roles["buying_compare"]["corpus_task_id"] == roles["pitfall"]["task_id"]
