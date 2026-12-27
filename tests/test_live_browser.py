r"""真实环境知乎 / 抖音浏览器 POC 测试（默认跳过，仅显式开启时运行）。

启用方式（需先在健康页完成对应平台登录，并保证本机已安装系统 Edge/Chrome）：

    $env:XHS_LIVE_BROWSER_TESTS = "1"
    .\.venv\Scripts\python.exe -m pytest tests\test_live_browser.py -q -s

可选环境变量：
    XHS_LIVE_BROWSER_KEYWORDS   搜索关键词（逗号分隔，默认「人体工学椅,升降桌」）
    XHS_LIVE_BROWSER_RUNS       每个关键词运行次数（默认 1，完整 4.3 验收设为 3）
    XHS_LIVE_BROWSER_MAX_NOTES  每次搜索目标条数（默认 10）
    XHS_LIVE_BROWSER_BASE_DIR   数据根目录（默认仓库根目录；验证便携版时指向 dist/xhs-insight）
"""

from __future__ import annotations

import asyncio
import json
import os
import time
from datetime import datetime
from pathlib import Path
from typing import Any

import pytest

from xhs_insight.adapters.douyin_worker import DouyinWorker
from xhs_insight.adapters.zhihu_worker import ZhihuWorker
from xhs_insight.config import load_settings

LIVE = os.environ.get("XHS_LIVE_BROWSER_TESTS", "").strip() == "1"
REPO_ROOT = Path(__file__).resolve().parents[1]
BASE_DIR = Path(
    os.environ.get("XHS_LIVE_BROWSER_BASE_DIR") or REPO_ROOT
).expanduser().resolve()

pytestmark = pytest.mark.skipif(
    not LIVE,
    reason="设置 XHS_LIVE_BROWSER_TESTS=1 后运行真实浏览器 POC（需已登录本机 Profile）",
)


def _env_int(name: str, default: int) -> int:
    try:
        return max(1, int(os.environ.get(name, "") or default))
    except ValueError:
        return default


def _keywords() -> list[str]:
    raw = os.environ.get("XHS_LIVE_BROWSER_KEYWORDS", "人体工学椅,升降桌")
    items = [item.strip() for item in raw.split(",") if item.strip()]
    return items or ["人体工学椅"]


def _write_record(platform: str, record: dict[str, Any]) -> Path:
    out_dir = BASE_DIR / "data" / "poc_records"
    out_dir.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    path = out_dir / f"live-{platform}-{stamp}.json"
    path.write_text(json.dumps(record, ensure_ascii=False, indent=2), encoding="utf-8")
    return path


def _make_worker(platform: str) -> Any:
    settings = load_settings(base_dir=BASE_DIR)
    source = settings.source(f"{platform}_free")
    assert source is not None, f"配置缺少 {platform}_free"
    cls = ZhihuWorker if platform == "zhihu" else DouyinWorker
    return cls(source, base_dir=BASE_DIR)


def _note_content_id(platform: str, item: dict[str, Any]) -> str:
    if platform == "zhihu":
        kind = item.get("type") or "answer"
        return f"zhihu:{kind}:{item.get('id')}"
    return f"douyin:{item.get('id')}"


async def _run_platform(platform: str) -> dict[str, Any]:
    worker = _make_worker(platform)
    started = time.time()
    record: dict[str, Any] = {
        "checked_at": datetime.now().astimezone().isoformat(timespec="seconds"),
        "platform": platform,
        "base_dir": str(BASE_DIR),
        "keywords": _keywords(),
        "runs": _env_int("XHS_LIVE_BROWSER_RUNS", 1),
        "max_notes": _env_int("XHS_LIVE_BROWSER_MAX_NOTES", 10),
        "searches": [],
        "comments": [],
        "errors": [],
    }
    try:
        status = await worker.session_status()
        record["login_before"] = status
        assert bool(status.get("logged_in")), (
            f"{platform} 未登录：{status.get('detail')}"
        )
        max_notes = int(record["max_notes"])
        for keyword in record["keywords"]:
            for run_index in range(1, int(record["runs"]) + 1):
                run_started = time.time()
                try:
                    payload = await worker.search_content(keyword, limit=max_notes)
                except Exception as exc:  # noqa: BLE001
                    code = getattr(exc, "code", type(exc).__name__)
                    message = getattr(exc, "message", str(exc))
                    record["errors"].append(
                        {
                            "keyword": keyword,
                            "run": run_index,
                            "code": code,
                            "message": message,
                        }
                    )
                    raise AssertionError(
                        f"{platform} 搜索失败 {keyword}#{run_index}: {code} {message}"
                    ) from exc
                items = list(payload.get("items") or [])
                non_empty = sum(
                    1 for item in items if str(item.get("content") or "").strip()
                )
                readonly_guard = payload.get("readonly_guard")
                assert isinstance(readonly_guard, dict), f"{platform} 未返回只读守卫统计"
                record["searches"].append(
                    {
                        "keyword": keyword,
                        "run": run_index,
                        "items": len(items),
                        "non_empty_content": non_empty,
                        "has_more": bool(payload.get("has_more")),
                        "detail_blocked": int(payload.get("detail_blocked") or 0),
                        "readonly_guard": readonly_guard,
                        "elapsed_s": round(time.time() - run_started, 1),
                    }
                )
                expected = min(10, max_notes)
                assert len(items) >= expected, (
                    f"{platform} 搜索有效条数不足：{len(items)} < {expected}"
                )
                assert non_empty >= max(1, int(len(items) * 0.8)), (
                    f"{platform} 正文可用率不足：{non_empty}/{len(items)}"
                )
                if run_index == 1:
                    # 4.3 验收：前 5 条中至少 3 条可获取 ≥5 条评论
                    enough = 0
                    for item in items[:5]:
                        comment_payload = await worker.get_comments(
                            _note_content_id(platform, item), limit=5, page=1
                        )
                        comments = list(comment_payload.get("items") or [])
                        record["comments"].append(
                            {
                                "id": item.get("id"),
                                "count": len(comments),
                                "readonly_guard": comment_payload.get("readonly_guard"),
                            }
                        )
                        if len(comments) >= 5:
                            enough += 1
                            if enough >= 3:
                                break
                    assert enough >= 3, f"{platform} 评论抓取不足：{enough}/3"
    finally:
        await worker.close()
    record["elapsed_s"] = round(time.time() - started, 1)
    # 模拟 worker 进程重启：新建 worker 实例再次探测登录态
    restarted = _make_worker(platform)
    try:
        status_after = await restarted.session_status()
    finally:
        await restarted.close()
    record["login_after_restart"] = status_after
    assert bool(status_after.get("logged_in")), (
        f"{platform} 重启 worker 后登录态丢失：{status_after.get('detail')}"
    )
    record["record_path"] = str(_write_record(platform, record))
    return record


@pytest.mark.parametrize("platform", ["zhihu", "douyin"])
def test_live_browser_platform_poc(platform: str) -> None:
    record = asyncio.run(_run_platform(platform))
    print(json.dumps(record, ensure_ascii=False, indent=2))
