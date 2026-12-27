# -*- mode: python ; coding: utf-8 -*-
from pathlib import Path

from PyInstaller.utils.hooks import collect_all

ROOT = Path(SPECPATH).resolve().parent

datas = [
    (str(ROOT / "src" / "xhs_insight" / "web" / "templates"), "xhs_insight/web/templates"),
    (str(ROOT / "src" / "xhs_insight" / "web" / "static"), "xhs_insight/web/static"),
    (str(ROOT / "src" / "xhs_insight" / "storage" / "migrations"), "xhs_insight/storage/migrations"),
]
binaries = []
hiddenimports = [
    "uvicorn.logging",
    "uvicorn.loops.auto",
    "uvicorn.protocols.http.auto",
    "uvicorn.protocols.websockets.auto",
    "uvicorn.lifespan.on",
    "xhs_insight.adapters.weibo_mcp_server",
    "xhs_insight.adapters.zhihu_mcp_server",
    "xhs_insight.adapters.douyin_mcp_server",
    "xhs_insight.adapters.zhihu_worker",
    "xhs_insight.adapters.douyin_worker",
    "xhs_insight.adapters.browser_worker",
    "mcp.server.mcpserver",
    "mcp.server.fastmcp",
]

for package in ("mcp", "bilibili_api", "mcp_server_weibo", "playwright", "bs4"):
    try:
        pkg_datas, pkg_binaries, pkg_hidden = collect_all(package)
        datas += pkg_datas
        binaries += pkg_binaries
        hiddenimports += pkg_hidden
    except Exception:
        pass

a = Analysis(
    [str(ROOT / "packaging" / "launch.py")],
    pathex=[str(ROOT / "src")],
    binaries=binaries,
    datas=datas,
    hiddenimports=hiddenimports,
    hookspath=[],
    hooksconfig={},
    runtime_hooks=[],
    excludes=["tkinter", "pytest"],
    noarchive=False,
)
pyz = PYZ(a.pure)
exe = EXE(
    pyz,
    a.scripts,
    [],
    exclude_binaries=True,
    name="xhs-insight",
    debug=False,
    bootloader_ignore_signals=False,
    strip=False,
    upx=False,
    console=True,
    disable_windowed_traceback=False,
)
coll = COLLECT(
    exe,
    a.binaries,
    a.datas,
    strip=False,
    upx=False,
    name="xhs-insight",
)
