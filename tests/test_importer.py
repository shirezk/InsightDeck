import json

import pytest

from tests.conftest import default_request, make_runtime
from xhs_insight.pipeline.importer import ImportValidationError


def _manual_task(runtime, keyword: str = "宠物 出行") -> str:
    request = default_request(runtime.settings, keyword=keyword)
    task = runtime.orchestrator.prepare_task(request, mode="run")
    runtime.repo.update_task(
        task["id"],
        status="needs_manual_input",
        degraded=1,
        fallback_reason="ALL_SOURCES_FAILED",
        finished_at="2026-12-16T04:00:00Z",
    )
    return task["id"]


def _csv_bytes() -> bytes:
    return (
        "note_id,comment_id,content,like_count,created_at,author\n"
        ',,"带狗坐高铁不让进车厢，电话13812345678，只能办托运",128,2026-11-02,"小猫"\n'
        ',,"晕车药根本喂不进去，一路吐了三次，加微信 wxid_abc123",64,2026-11-03,"阿黄"\n'
        ',,"写错表头的一行",0,2026-11-03,"路人"\n'
        ',,"",0,2026-11-03,"空内容"\n'
    ).encode("utf-8")


def test_csv_import_creates_placeholder_masks_pii_and_is_idempotent(tmp_path) -> None:
    runtime = make_runtime(tmp_path)
    task_id = _manual_task(runtime)
    result = runtime.orchestrator.import_data(
        task_id=task_id, filename="manual_comments.csv", data=_csv_bytes(), fmt="auto"
    )
    assert result.rows_total == 4
    assert result.comments_imported == 3
    assert result.rows_rejected == 1
    assert result.rows_duplicate == 0
    assert result.errors and "缺少必填字段 content" in result.errors[0]

    task = runtime.repo.get_task(task_id)
    assert task["status"] == "collected"
    assert task["degraded"] == 1
    assert task["fallback_reason"] == "MANUAL_IMPORT"
    assert "manual_import" in (task["source_used"] or "")
    assert task["quality_score"] is not None
    assert task["comments_count"] == 3

    notes = runtime.repo.load_notes(task_id)
    comments = runtime.repo.load_comments(task_id)
    assert len(notes) == 1
    assert notes[0].note_id.startswith("manual_note_")
    assert notes[0].title == "手动导入样本"
    assert len(comments) == 3
    joined = " ".join(c.content for c in comments)
    assert "13812345678" not in joined
    assert "wxid_abc123" not in joined
    assert "[联系方式已移除]" in joined

    # 再次导入：全部重复，不应报错也不新增
    second = runtime.orchestrator.import_data(
        task_id=task_id, filename="manual_comments.csv", data=_csv_bytes(), fmt="auto"
    )
    assert second.comments_imported == 0
    assert second.rows_duplicate == 3
    assert second.rows_rejected == 1
    assert "没有新增数据" in second.message
    assert runtime.repo.count_task_data(task_id) == (1, 3)
    assert len(runtime.repo.list_manual_imports(task_id)) == 2


def test_json_import_with_notes_and_comments(tmp_path) -> None:
    runtime = make_runtime(tmp_path)
    task_id = _manual_task(runtime)
    payload = {
        "notes": [
            {
                "note_id": "n_001",
                "title": "带狗跨城出行全记录",
                "content": "尝试了宠物托运和顺风车两种方式，价格和体验差别很大。",
                "author": "某用户",
                "like_count": 320,
                "published_at": "2026-10-20",
            }
        ],
        "comments": [
            {"note_id": "n_001", "content": "宠物托运一次要八百，全程看不到，很不放心。", "like_count": 12},
            {"note_id": "unknown_note", "content": "带猫找酒店太难了，打电话问了六家才有一家愿意接。", "like_count": 8},
        ],
    }
    result = runtime.orchestrator.import_data(
        task_id=task_id,
        filename="manual.json",
        data=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
        fmt="json",
    )
    assert result.format == "json"
    assert result.notes_imported == 1
    assert result.comments_imported == 2
    notes = runtime.repo.load_notes(task_id)
    comments = runtime.repo.load_comments(task_id)
    assert {n.note_id for n in notes} == {"n_001", "unknown_note"}
    unknown_note = next(n for n in notes if n.note_id == "unknown_note")
    assert unknown_note.title.startswith("手动导入笔记")
    assert len(comments) == 2


def test_text_paste_import(tmp_path) -> None:
    runtime = make_runtime(tmp_path)
    task_id = _manual_task(runtime)
    text = "宠物托运价格从三百到一千二都有，问了三家中介没说清包含什么。\n\n带狗打车被拒载了三次，最后只能加价叫宠物专车。"
    result = runtime.orchestrator.import_data(task_id=task_id, text=text, fmt="auto")
    assert result.format == "text"
    assert result.comments_imported == 2
    assert result.rows_total == 2


def test_import_rejected_for_pending_task(tmp_path) -> None:
    runtime = make_runtime(tmp_path)
    task = runtime.orchestrator.prepare_task(default_request(runtime.settings), mode="run")
    with pytest.raises(ImportValidationError) as exc:
        runtime.orchestrator.import_data(task_id=task["id"], text="一条有效评论内容，描述宠物出行困扰。")
    assert "仅允许向 needs_manual_input 或 collected 状态导入" in str(exc.value)


def test_all_rejected_rows_do_not_change_task_state(tmp_path) -> None:
    runtime = make_runtime(tmp_path)
    task_id = _manual_task(runtime)
    bad_csv = "content\n\n".encode("utf-8")
    with pytest.raises(ImportValidationError):
        runtime.orchestrator.import_data(task_id=task_id, filename="bad.csv", data=bad_csv, fmt="csv")
    task = runtime.repo.get_task(task_id)
    assert task["status"] == "needs_manual_input"
    assert task["comments_count"] == 0
