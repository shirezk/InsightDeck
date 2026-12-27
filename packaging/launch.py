"""PyInstaller 入口：无参数启动本地 Web 服务并自动打开浏览器。"""

import sys

from xhs_insight.cli import cli

if __name__ == "__main__":
    if len(sys.argv) <= 1:
        sys.argv = [sys.argv[0], "serve", "--open-browser"]
    cli()
