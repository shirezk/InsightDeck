"""手动导入：CSV / JSON / 文本解析、占位笔记与幂等入库（F-21）。"""

from __future__ import annotations

import csv
import hashlib
import io
import json
from dataclasses import asdict, dataclass, field
from typing import Any

from ..config import Settings
from ..models import PLATFORM_LABELS, CollectRequest, Comment, Note
from ..resilience.clock import Clock
from ..storage.repository import Repository
from ..utils import dumps_json, loads_json, to_iso
from .anonymize import content_hash, sha256_hex
from .normalize import Normalizer
from .quality import evaluate_quality

ALLOWED_IMPORT_STATUSES = (
    "needs_manual_input",
    "collected",
    "analyzed",
    "report_ready",
    "partial_report",
    "failed",
)


class ImportValidationError(Exception):
    pass


@dataclass
class ImportResult:
    task_id: str
    file_name: str | None
    format: str
    rows_total: int = 0
    notes_imported: int = 0
    comments_imported: int = 0
    rows_duplicate: int = 0
    rows_rejected: int = 0
    errors: list[str] = field(default_factory=list)
    status: str = "collected"
    message: str = ""

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def _pick(row: dict[str, Any], *keys: str, default: Any = None) -> Any:
    for key in keys:
        if key in row and row[key] not in (None, ""):
            return row[key]
    return default


class ManualImporter:
    def __init__(
        self,
        settings: Settings,
        repo: Repository,
        normalizer: Normalizer,
        clock: Clock,
    ) -> None:
        self.settings = settings
        self.repo = repo
        self.normalizer = normalizer
        self.clock = clock

    # ---------- parsing ----------

    @staticmethod
    def _decode(data: bytes) -> str:
        for encoding in ("utf-8-sig", "utf-8", "gb18030"):
            try:
                return data.decode(encoding)
            except UnicodeDecodeError:
                continue
        raise ImportValidationError("文件编码无法识别，请使用 UTF-8 编码保存")

    def _parse_csv(self, text: str) -> tuple[str, list[dict[str, Any]], list[dict[str, Any]], int]:
        reader = csv.DictReader(io.StringIO(text))
        headers = [(h or "").strip().lower() for h in (reader.fieldnames or [])]
        if not headers:
            raise ImportValidationError("CSV 为空或缺少表头")
        rows: list[dict[str, Any]] = []
        for raw in reader:
            row: dict[str, Any] = {}
            for key, value in raw.items():
                if key is None:
                    continue
                clean_key = str(key).strip().lower()
                row[clean_key] = value.strip() if isinstance(value, str) else value
            if any(v not in (None, "") for v in row.values()):
                rows.append(row)
        if "title" in headers and "content" in headers:
            return "csv", rows, [], len(rows)
        if "content" in headers:
            return "csv", [], rows, len(rows)
        raise ImportValidationError(
            "CSV 表头需要包含 content（评论）或 title + content（笔记）"
        )

    def _parse_json(self, text: str) -> tuple[str, list[dict[str, Any]], list[dict[str, Any]], int]:
        try:
            payload = json.loads(text)
        except ValueError as exc:
            raise ImportValidationError(f"JSON 解析失败：{exc}") from exc
        if not isinstance(payload, dict):
            raise ImportValidationError("JSON 顶层需要是对象：{\"notes\": [...], \"comments\": [...]}")
        raw_notes = payload.get("notes") or []
        raw_comments = payload.get("comments") or []
        if not isinstance(raw_notes, list) or not isinstance(raw_comments, list):
            raise ImportValidationError("JSON 中的 notes 与 comments 必须是数组")
        if not raw_notes and not raw_comments:
            raise ImportValidationError("JSON 中没有任何 notes 或 comments 记录")
        note_rows = [
            {str(k).strip().lower(): v for k, v in item.items()}
            for item in raw_notes
            if isinstance(item, dict)
        ]
        comment_rows = [
            {str(k).strip().lower(): v for k, v in item.items()}
            for item in raw_comments
            if isinstance(item, dict)
        ]
        total = len(raw_notes) + len(raw_comments)
        return "json", note_rows, comment_rows, total

    def _parse_text(self, text: str) -> tuple[str, list[dict[str, Any]], list[dict[str, Any]], int]:
        lines = [line.strip() for line in text.splitlines() if line.strip()]
        if not lines:
            raise ImportValidationError("粘贴内容为空")
        rows = [{"content": line} for line in lines]
        return "text", [], rows, len(rows)

    # ---------- main ----------

    def import_data(
        self,
        *,
        task_id: str,
        filename: str | None = None,
        data: bytes | None = None,
        text: str | None = None,
        fmt: str = "auto",
        platform: str | None = None,
    ) -> ImportResult:
        task = self.repo.get_task(task_id)
        if task is None:
            raise ImportValidationError("任务不存在")
        if task.get("cancelled"):
            raise ImportValidationError("已取消的任务不能导入数据，请重新发起研究")
        if task["status"] not in ALLOWED_IMPORT_STATUSES:
            raise ImportValidationError(
                f"当前任务状态为 {task['status']}，仅允许向 needs_manual_input 或 collected 状态导入，"
                "或向已生成报告/已分析/失败的未取消任务补充数据"
            )
        previous_status = str(task["status"])
        try:
            request = CollectRequest.model_validate(loads_json(task["params_json"], {}) or {})
        except Exception:  # noqa: BLE001
            request = CollectRequest(keyword=task["keyword"], quality_gate=self.settings.quality_gate)
        target_platform = str(platform or "").strip().lower()
        if not target_platform:
            requested_platforms = list(request.platforms or [])
            target_platform = requested_platforms[0] if len(requested_platforms) == 1 else "manual"
        if target_platform not in PLATFORM_LABELS:
            raise ImportValidationError(f"不支持的导入平台：{target_platform}")

        file_hash: str | None = None
        file_name = filename
        rows_total = 0
        note_rows: list[dict[str, Any]] = []
        comment_rows: list[dict[str, Any]] = []
        file_format = "text"

        if text is not None:
            normalized_text = text.strip()
            file_format, note_rows, comment_rows, rows_total = self._parse_text(normalized_text)
            file_hash = hashlib.sha256(normalized_text.encode("utf-8")).hexdigest()
            file_name = filename or "pasted.txt"
        else:
            if data is None:
                raise ImportValidationError("请提供要导入的文件或粘贴文本")
            max_bytes = self.settings.manual_import.max_file_mb * 1024 * 1024
            if len(data) > max_bytes:
                raise ImportValidationError(
                    f"文件大小超过上限 {self.settings.manual_import.max_file_mb}MB"
                )
            file_hash = hashlib.sha256(data).hexdigest()
            decoded = self._decode(data)
            ext = ""
            if filename and "." in filename:
                ext = filename.rsplit(".", 1)[-1].lower()
            chosen = fmt.lower() if fmt and fmt != "auto" else "auto"
            if chosen == "auto":
                if ext == "json":
                    chosen = "json"
                elif ext == "txt":
                    chosen = "text"
                elif ext == "csv":
                    chosen = "csv"
                else:
                    stripped = decoded.lstrip()
                    if stripped.startswith("{"):
                        chosen = "json"
                    elif "," in (decoded.splitlines() or [""])[0]:
                        chosen = "csv"
                    else:
                        chosen = "text"
            if chosen == "json":
                file_format, note_rows, comment_rows, rows_total = self._parse_json(decoded)
            elif chosen == "csv":
                file_format, note_rows, comment_rows, rows_total = self._parse_csv(decoded)
            elif chosen == "text":
                file_format, note_rows, comment_rows, rows_total = self._parse_text(decoded)
            else:
                raise ImportValidationError(f"不支持的导入格式：{fmt}")

        if rows_total == 0:
            raise ImportValidationError("导入文件中没有有效记录")
        if rows_total > self.settings.manual_import.max_rows:
            raise ImportValidationError(
                f"总行数 {rows_total} 超过上限 {self.settings.manual_import.max_rows}"
            )

        now = to_iso(self.clock.now())
        existing_notes = {(note.platform, note.note_id) for note in self.repo.load_notes(task_id)}
        existing_comments = {
            (comment.platform, comment.comment_id) for comment in self.repo.load_comments(task_id)
        }
        new_notes: dict[tuple[str, str], Note] = {}
        new_comments: dict[tuple[str, str], Comment] = {}
        errors: list[str] = []
        rows_duplicate = 0
        rows_rejected = 0
        notes_imported = 0
        comments_imported = 0
        placeholder_id = "manual_note_" + sha256_hex(task["keyword"])[:12]

        # 笔记
        for index, row in enumerate(note_rows, start=1):
            title = str(row.get("title") or "").strip()
            content = str(row.get("content") or "").strip()
            if not title or not content:
                rows_rejected += 1
                errors.append(f"第 {index} 条笔记缺少必填字段 title 或 content")
                continue
            note = self.normalizer.finalize_note(
                source="manual_import",
                platform=target_platform,
                note_id=_pick(row, "note_id") or None,
                title=title,
                content=content,
                content_type=str(_pick(row, "content_type", default="note") or "note").strip()[:20],
                transcript=_pick(row, "transcript", "subtitle"),
                url=_pick(row, "url"),
                author=_pick(row, "author"),
                published_at=_pick(row, "published_at", "published"),
                liked=_pick(row, "like_count", "liked", "likes", default=0),
                collected=_pick(row, "collect_count", "collected", default=0),
                commented=_pick(row, "comment_count", "commented", default=0),
                collected_at=now,
            )
            if note is None:
                rows_rejected += 1
                errors.append(f"第 {index} 条笔记内容无法归一化")
                continue
            note_key = (note.platform, note.note_id)
            if note_key in existing_notes or note_key in new_notes:
                rows_duplicate += 1
                continue
            new_notes[note_key] = note
            notes_imported += 1

        # 评论
        for index, row in enumerate(comment_rows, start=1):
            content = str(_pick(row, "content", "text", default="") or "").strip()
            if not content:
                rows_rejected += 1
                errors.append(f"第 {index} 条评论缺少必填字段 content")
                continue
            parent_id = str(_pick(row, "note_id", default="") or "").strip() or placeholder_id
            comment = self.normalizer.finalize_comment(
                source="manual_import",
                platform=target_platform,
                note_id=parent_id,
                comment_id=_pick(row, "comment_id", "id") or None,
                content=content,
                like_count=_pick(row, "like_count", "likes", "liked", default=0),
                created_at=_pick(row, "created_at", "time"),
                author=_pick(row, "author"),
                collected_at=now,
            )
            if comment is None:
                rows_rejected += 1
                errors.append(f"第 {index} 条评论内容无法归一化")
                continue
            comment_key = (comment.platform, comment.comment_id)
            if comment_key in existing_comments or comment_key in new_comments:
                rows_duplicate += 1
                continue
            note_key = (target_platform, parent_id)
            if note_key not in existing_notes and note_key not in new_notes:
                stub_title = (
                    "手动导入样本" if parent_id == placeholder_id else f"手动导入笔记 {parent_id[:8]}"
                )
                new_notes[note_key] = Note(
                    note_id=parent_id,
                    source="manual_import",
                    platform=target_platform,
                    title=stub_title,
                    content="",
                    content_hash=content_hash(""),
                    collected_at=now,
                )
            new_comments[comment_key] = comment
            comments_imported += 1

        if notes_imported == 0 and comments_imported == 0:
            if rows_duplicate > 0:
                message = (
                    "全部为重复记录，未新增数据"
                    if rows_rejected == 0
                    else f"没有新增数据：重复 {rows_duplicate} 条，拒绝 {rows_rejected} 条"
                )
                self.repo.insert_manual_import(
                    task_id=task_id,
                    file_name=file_name,
                    file_hash=file_hash,
                    file_format=file_format,
                    rows_total=rows_total,
                    notes_imported=0,
                    comments_imported=0,
                    rows_duplicate=rows_duplicate,
                    rows_rejected=rows_rejected,
                    error_summary="；".join(errors[:5]) or None,
                )
                return ImportResult(
                    task_id=task_id,
                    file_name=file_name,
                    format=file_format,
                    rows_total=rows_total,
                    rows_duplicate=rows_duplicate,
                    rows_rejected=rows_rejected,
                    errors=errors[:50],
                    status=task["status"],
                    message=message,
                )
            if rows_rejected > 0:
                raise ImportValidationError(
                    "导入失败：全部记录均被拒绝，前几条原因：" + "；".join(errors[:3])
                )
            raise ImportValidationError("导入文件中没有可导入的记录")

        self.repo.save_notes_comments(
            task_id, list(new_notes.values()), list(new_comments.values())
        )
        total_notes, total_comments = self.repo.count_task_data(task_id)
        all_notes = self.repo.load_notes(task_id)
        all_comments = self.repo.load_comments(task_id)
        comments_enabled = bool(total_comments > 0 or request.max_comments_per_note > 0)
        verdict = evaluate_quality(
            all_notes,
            all_comments,
            request.quality_gate,
            invalid_ratio=0.0,
            comments_enabled=comments_enabled,
            now=self.clock.now(),
        )
        components = {
            **verdict.components.model_dump(),
            "noise_ratio": verdict.noise_ratio,
            "duplicate_ratio": verdict.duplicate_ratio,
            "effective_comments": verdict.effective_comments,
            "invalid_ratio": verdict.invalid_ratio,
            "reasons": verdict.reasons,
        }
        source_parts = [
            part.strip() for part in str(task.get("source_used") or "").split(",") if part.strip()
        ]
        if "manual_import" not in source_parts:
            source_parts.append("manual_import")
        needs_reanalyze = previous_status in (
            "analyzed",
            "report_ready",
            "partial_report",
            "failed",
        )
        self.repo.update_task(
            task_id,
            notes_count=total_notes,
            comments_count=total_comments,
            quality_score=verdict.score,
            quality_components_json=dumps_json(components),
            stale=1 if verdict.stale else 0,
            degraded=1,
            fallback_reason="MANUAL_IMPORT",
            source_used=",".join(source_parts),
            status="collected",
            error_summary=(
                "已导入补充数据，请重新分析并生成最新报告"
                if needs_reanalyze
                else task.get("error_summary")
            ),
            finished_at=now,
        )
        summary = f"新增笔记 {notes_imported} 条、评论 {comments_imported} 条，跳过重复 {rows_duplicate} 条，拒绝 {rows_rejected} 条。"
        self.repo.insert_manual_import(
            task_id=task_id,
            file_name=file_name,
            file_hash=file_hash,
            file_format=file_format,
            rows_total=rows_total,
            notes_imported=notes_imported,
            comments_imported=comments_imported,
            rows_duplicate=rows_duplicate,
            rows_rejected=rows_rejected,
            error_summary="；".join(errors[:5]) or None,
        )
        return ImportResult(
            task_id=task_id,
            file_name=file_name,
            format=file_format,
            rows_total=rows_total,
            notes_imported=notes_imported,
            comments_imported=comments_imported,
            rows_duplicate=rows_duplicate,
            rows_rejected=rows_rejected,
            errors=errors[:50],
            status="collected",
            message=f"导入完成：{summary}",
        )
