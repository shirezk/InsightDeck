"""匿名语料的确定性分块与证据校验（7.4、5.7）。"""

from __future__ import annotations

import re
import unicodedata
from dataclasses import dataclass, field
from typing import Literal, Sequence

from ..models import Comment, Evidence, Note

EntryType = Literal["note", "comment"]


@dataclass
class ChunkEntry:
    type: EntryType
    id: str
    text: str
    label: str
    platform: str = "xiaohongshu"


@dataclass
class CorpusChunk:
    chunk_id: str
    entries: list[ChunkEntry] = field(default_factory=list)
    text: str = ""

    @property
    def text_lookup(self) -> dict[tuple[str, str, str], str]:
        return {(entry.type, entry.platform, entry.id): entry.text for entry in self.entries}


@dataclass
class CorpusBundle:
    chunks: list[CorpusChunk]
    text_lookup: dict[tuple[str, str, str], str]
    truncated: bool
    notes_included: int
    comments_included: int


def normalize_for_match(text: str) -> str:
    normalized = unicodedata.normalize("NFKC", text or "")
    return re.sub(r"\s+", "", normalized).casefold()


def verify_evidence(
    evidence: Sequence[Evidence],
    text_lookup: dict[tuple[str, str, str], str],
) -> tuple[list[Evidence], int, int]:
    """返回 (通过的证据, 原证据总数, 通过数)；引文需为对应条目文本的连续子串。"""
    kept: list[Evidence] = []
    total = 0
    seen: set[tuple[str, str, str, str]] = set()
    for item in evidence:
        total += 1
        platform = (item.platform or "xiaohongshu").strip().lower()
        key = (item.type, platform, item.id)
        source_text = text_lookup.get(key)
        if not source_text:
            # 单平台或模型未填平台时，允许按 (type, id) 唯一匹配
            candidates = [
                (candidate_key, value)
                for candidate_key, value in text_lookup.items()
                if candidate_key[0] == item.type and candidate_key[2] == item.id
            ]
            if len(candidates) != 1:
                continue
            key, source_text = candidates[0]
            platform = key[1]
        normalized_quote = normalize_for_match(item.quote)
        if len(normalized_quote) < 2:
            continue
        if normalized_quote not in normalize_for_match(source_text):
            continue
        dedupe_key = (item.type, platform, item.id, normalized_quote)
        if dedupe_key in seen:
            continue
        seen.add(dedupe_key)
        kept.append(
            Evidence(
                type=item.type,
                id=item.id,
                quote=item.quote.strip()[:200],
                platform=platform,
            )
        )
    return kept, total, len(kept)


def build_corpus(
    notes: Sequence[Note],
    comments: Sequence[Comment],
    *,
    chunk_token_budget: int = 10000,
    max_chunks: int = 5,
    max_note_chars: int = 4000,
    max_comments_per_note: int = 0,
) -> CorpusBundle:
    """按笔记聚合有效评论并分块；超出块数或容量的部分标记截断。

    - 多平台笔记按平台轮询交错排序（平台内按点赞降序），避免单平台高赞笔记占满分块；
    - 每篇笔记最多带入 max_comments_per_note 条高赞评论；0 表示不限制，带入全部有效评论。
    """
    buckets: dict[str, list[Note]] = {}
    for note in notes:
        buckets.setdefault(note.platform or "xiaohongshu", []).append(note)
    for bucket in buckets.values():
        bucket.sort(key=lambda n: (-n.liked, n.note_id))
    platform_order = sorted(
        buckets,
        key=lambda platform: (-max((n.liked for n in buckets[platform]), default=0), platform),
    )
    sorted_notes: list[Note] = []
    depth = 0
    while True:
        added = False
        for platform in platform_order:
            if depth < len(buckets[platform]):
                sorted_notes.append(buckets[platform][depth])
                added = True
        if not added:
            break
        depth += 1

    comments_by_note: dict[tuple[str, str], list[Comment]] = {}
    seen_hashes: set[tuple[str, str]] = set()
    for comment in sorted(comments, key=lambda c: (-c.like_count, c.platform, c.comment_id)):
        if comment.is_noise:
            continue
        platform = comment.platform or "xiaohongshu"
        key_hash = comment.content_hash or comment.content
        hash_key = (platform, key_hash)
        if hash_key in seen_hashes:
            continue
        seen_hashes.add(hash_key)
        comments_by_note.setdefault((platform, comment.note_id), []).append(comment)

    # 字符预算与估算公式保持一致：tokens ≈ chars * 0.8
    char_budget = max(500, int(chunk_token_budget / 0.8))
    chunks: list[CorpusChunk] = []
    current_entries: list[ChunkEntry] = []
    current_len = 0
    included_lookup: dict[tuple[str, str, str], str] = {}
    notes_included = 0
    comments_included = 0
    truncated = False
    stopped = False
    comment_cap = max(0, int(max_comments_per_note))
    limit_comments_per_note = comment_cap > 0

    def flush() -> bool:
        nonlocal current_entries, current_len, truncated
        if not current_entries:
            return True
        if len(chunks) >= max_chunks:
            truncated = True
            return False
        chunk_id = f"chunk-{len(chunks) + 1:02d}"
        text = "\n".join(entry.label for entry in current_entries)
        chunks.append(CorpusChunk(chunk_id=chunk_id, entries=current_entries, text=text))
        current_entries = []
        current_len = 0
        return True

    for note in sorted_notes:
        if stopped:
            break
        note_platform = note.platform or "xiaohongshu"
        content_text = (note.content or "")[:max_note_chars]
        if note.transcript:
            transcript_text = note.transcript[:max_note_chars]
            content_text = f"{content_text}\n[视频字幕/转写]\n{transcript_text}".strip()
        note_text = f"{note.title}\n{content_text}".strip()
        note_label = (
            f"[note id={note.note_id} | platform={note_platform}] "
            f"标题：{note.title}\n正文：{content_text}"
        ).strip()
        note_entry = ChunkEntry(
            type="note",
            id=note.note_id,
            text=note_text,
            label=note_label,
            platform=note_platform,
        )
        entries_for_note: list[ChunkEntry] = [note_entry]
        note_comments = comments_by_note.get((note_platform, note.note_id), [])
        if limit_comments_per_note and len(note_comments) > comment_cap:
            truncated = True
            note_comments = note_comments[:comment_cap]
        for comment in note_comments:
            platform = comment.platform or note_platform
            label = (
                f"[comment id={comment.comment_id} | note={note.note_id} | platform={platform}] "
                f"{comment.content}"
            )
            entries_for_note.append(
                ChunkEntry(
                    type="comment",
                    id=comment.comment_id,
                    text=comment.content,
                    label=label,
                    platform=platform,
                )
            )

        placed_any = False
        for index, entry in enumerate(entries_for_note):
            label = entry.label
            if len(label) > char_budget:
                label = label[: char_budget - 20] + "…（已截断）"
                entry = ChunkEntry(
                    type=entry.type,
                    id=entry.id,
                    text=entry.text[: max(50, char_budget - 20)],
                    label=label,
                    platform=entry.platform,
                )
                truncated = True
            entry_len = len(entry.label) + 1
            if current_len + entry_len > char_budget and current_entries:
                if not flush():
                    stopped = True
                    break
            if len(current_entries) == 0 and len(chunks) >= max_chunks:
                truncated = True
                stopped = True
                break
            # 若当前笔记正文都放不下则跳过剩余条目，避免只有评论没有笔记
            if index > 0 and not placed_any:
                truncated = True
                continue
            current_entries.append(entry)
            current_len += entry_len
            included_lookup[(entry.type, entry.platform, entry.id)] = entry.text
            if entry.type == "note":
                notes_included += 1
                placed_any = True
            else:
                comments_included += 1
        if stopped:
            break
    if not stopped:
        if current_entries:
            if len(chunks) >= max_chunks:
                truncated = True
            else:
                flush()
    # 若还有未处理的笔记，说明超出 max_chunks/容量
    if len(chunks) >= max_chunks and current_entries:
        truncated = True

    return CorpusBundle(
        chunks=chunks,
        text_lookup=included_lookup,
        truncated=truncated,
        notes_included=notes_included,
        comments_included=comments_included,
    )
