"""打包版配置路径解析测试：冻结模式下以可执行文件目录作为数据根目录。"""

from __future__ import annotations

import os
import sys
from pathlib import Path

from xhs_insight.config import load_settings


def test_frozen_load_settings_uses_executable_dir(tmp_path: Path, monkeypatch) -> None:
    exe_dir = tmp_path / "dist" / "xhs-insight"
    exe_dir.mkdir(parents=True)
    (exe_dir / ".env").write_text("DEEPSEEK_API_KEY=sk-frozen-env\n", encoding="utf-8")
    monkeypatch.setattr(sys, "frozen", True, raising=False)
    monkeypatch.setattr(sys, "executable", str(exe_dir / "xhs-insight.exe"))
    monkeypatch.delenv("DEEPSEEK_API_KEY", raising=False)
    monkeypatch.delenv("XHS_HOME", raising=False)
    monkeypatch.delenv("XHS_BASE_DIR", raising=False)
    settings = load_settings()
    assert settings.base_dir == exe_dir.resolve()
    assert settings.data_dir_path == (exe_dir / "data").resolve()
    assert settings.sqlite_path == (exe_dir / "data" / "xhs_insight.db").resolve()
    assert os.environ["DEEPSEEK_API_KEY"] == "sk-frozen-env"


def test_load_settings_honors_xhs_base_dir(tmp_path: Path, monkeypatch) -> None:
    base = tmp_path / "custom-home"
    (base / "config").mkdir(parents=True)
    (base / ".env").write_text("DEEPSEEK_API_KEY=sk-custom-base\n", encoding="utf-8")
    monkeypatch.setenv("XHS_BASE_DIR", str(base))
    monkeypatch.delenv("XHS_HOME", raising=False)
    monkeypatch.delenv("DEEPSEEK_API_KEY", raising=False)
    settings = load_settings()
    assert settings.base_dir == base.resolve()
    assert settings.sqlite_path == (base / "data" / "xhs_insight.db").resolve()
