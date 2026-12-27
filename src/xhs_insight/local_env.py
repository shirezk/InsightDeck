"""本机 .env 安全更新：保留注释与无关键，供页面配置大模型 Key 使用。"""

from __future__ import annotations

import json
import re
from pathlib import Path

ENV_LINE_RE = re.compile(r"^\s*([A-Za-z_][A-Za-z0-9_]*)\s*=(.*)$")
SAFE_VALUE_RE = re.compile(r"^[A-Za-z0-9_\-.:/+=]+$")


def _format_env_value(value: str) -> str:
    if value and SAFE_VALUE_RE.match(value):
        return value
    return json.dumps(value, ensure_ascii=False)


def update_env_file(path: str | Path, updates: dict[str, str | None]) -> Path:
    """原地更新 .env 中的键；值为 None 时删除该键，保留其他行与注释。"""
    env_path = Path(path)
    env_path.parent.mkdir(parents=True, exist_ok=True)
    existing_lines: list[str] = []
    if env_path.exists():
        existing_lines = env_path.read_text(encoding="utf-8").splitlines()
    pending = dict(updates)
    output: list[str] = []
    for line in existing_lines:
        match = ENV_LINE_RE.match(line)
        if match and match.group(1) in pending:
            key = match.group(1)
            value = pending.pop(key)
            if value is not None:
                output.append(f"{key}={_format_env_value(value)}")
            continue
        output.append(line)
    for key, value in pending.items():
        if value is not None:
            output.append(f"{key}={_format_env_value(value)}")
    content = "\n".join(output)
    if content:
        content += "\n"
    temp_path = env_path.with_name(f"{env_path.name}.tmp")
    temp_path.write_text(content, encoding="utf-8")
    temp_path.replace(env_path)
    return env_path
