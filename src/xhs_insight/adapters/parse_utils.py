"""第三方响应解析辅助函数。"""

from __future__ import annotations

from typing import Any

LIST_KEYS = (
    "comments",
    "notes",
    "items",
    "results",
    "feeds",
    "list",
    "data",
    "notesList",
    "noteList",
)
ERROR_KEYS = ("error", "error_message", "err_msg", "message", "msg", "detail")


def find_first_list(payload: Any, keys: tuple[str, ...] = LIST_KEYS, _depth: int = 0) -> list[Any] | None:
    if _depth > 4 or payload is None:
        return None
    if isinstance(payload, list):
        return payload
    if isinstance(payload, dict):
        for key in keys:
            if key in payload:
                value = payload[key]
                if isinstance(value, list):
                    return value
                if isinstance(value, dict):
                    nested = find_first_list(value, keys, _depth + 1)
                    if nested is not None:
                        return nested
        for wrapper in ("data", "result", "response", "payload"):
            if wrapper in payload and isinstance(payload[wrapper], (dict, list)):
                nested = find_first_list(payload[wrapper], keys, _depth + 1)
                if nested is not None:
                    return nested
    return None


def find_record_list(
    payload: Any,
    preferred_keys: tuple[str, ...] = LIST_KEYS,
    record_hints: tuple[str, ...] = (),
    _depth: int = 0,
) -> list[Any] | None:
    """先按常见键名找列表；找不到时递归查找带记录特征的字典列表。"""
    found = find_first_list(payload, preferred_keys)
    if found is not None:
        return found

    def walk(obj: Any, depth: int) -> list[Any] | None:
        if depth > 5 or obj is None:
            return None
        if isinstance(obj, list):
            dicts = [item for item in obj if isinstance(item, dict)]
            if len(dicts) != len(obj) or not dicts:
                return None
            if not record_hints or any(
                any(hint in d for hint in record_hints) for d in dicts[:3]
            ):
                return dicts
            return None
        if isinstance(obj, dict):
            for value in obj.values():
                result = walk(value, depth + 1)
                if result is not None:
                    return result
        return None

    return walk(payload, _depth)


def payload_error_text(payload: Any) -> str:
    if isinstance(payload, dict):
        for key in ERROR_KEYS:
            value = payload.get(key)
            if isinstance(value, str) and value.strip():
                return value.strip()
            if isinstance(value, dict):
                code = value.get("code")
                message = (
                    value.get("message")
                    or value.get("detail")
                    or value.get("error")
                    or code
                )
                if isinstance(message, str) and message.strip():
                    if isinstance(code, str) and code.strip() and code != message:
                        return f"{code.strip()}: {message.strip()}"
                    return message.strip()
        if isinstance(payload.get("data"), dict):
            return payload_error_text(payload["data"])
        if isinstance(payload.get("result"), dict):
            return payload_error_text(payload["result"])
    return ""


def first_value(data: dict[str, Any], *keys: str, default: Any = None) -> Any:
    for key in keys:
        if key in data and data[key] is not None and data[key] != "":
            return data[key]
    return default
