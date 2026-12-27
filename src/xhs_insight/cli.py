"""命令行入口：serve / run / collect / analyze / report / health / import / purge / backup / restore。"""

from __future__ import annotations

import asyncio
import json
import sys
from datetime import datetime
from pathlib import Path
from typing import Optional

import typer
from rich.console import Console
from rich.table import Table

from .config import load_settings
from .models import CollectRequest
from .orchestrator import Orchestrator
from .pipeline.importer import ImportValidationError
from .resilience.clock import SystemClock
from .storage.backup import BackupError, inspect_backup, restore_database
from .storage.repository import Repository, row_to_task
from .storage.sqlite import Database

cli = typer.Typer(
    name="xhs-insight",
    help="xhs-insight：本地小红书痛点挖掘研究工具（Web + CLI）",
    no_args_is_help=True,
    add_completion=False,
)
console = Console()


def build_runtime(config: Optional[Path] = None) -> tuple:
    settings = load_settings(config_path=config)
    settings.ensure_dirs()
    db = Database(settings.sqlite_path)
    db.migrate()
    repo = Repository(db)
    orchestrator = Orchestrator(settings, db, repo, SystemClock())
    return settings, repo, orchestrator


def _progress(stage: str, message: str, percent: int) -> None:
    console.print(f"[dim]\\[{percent:>3}%][/dim] {message}")


def _print_manual_guidance(task: dict, repo: Repository, allow_manual: bool) -> None:
    console.print(f"\n[yellow]自动采集未获得可用数据[/yellow]：task_id={task['id']}  关键词=\"{task['keyword']}\"")
    attempts = repo.list_attempts(task["id"])
    for item in attempts:
        console.print(
            f"  {item['source_id']:<18} {item['outcome']:<24} {item.get('error_type') or ''} "
            f"{item.get('error_detail') or ''}"
        )
    if not allow_manual:
        return
    console.print("\n请选择任一方式补充数据：")
    console.print(f"  1) 评论 CSV：xhs-insight import --file ./data/manual_comments.csv --task-id {task['id']}")
    console.print(f"  2) 纯文本  ：xhs-insight import --file ./data/manual_comments.txt --task-id {task['id']}")
    console.print(f"  3) JSON    ：xhs-insight import --file ./data/manual.json --task-id {task['id']}")
    console.print("  如为登录或验证码熔断，请在本机完成处理后执行：xhs-insight health --reset <source_id>")
    console.print(f"  导入完成后：xhs-insight analyze --task-id {task['id']} && xhs-insight report --task-id {task['id']}")


@cli.command()
def serve(
    host: Optional[str] = typer.Option(None, help="监听地址，默认取配置文件"),
    port: Optional[int] = typer.Option(None, help="监听端口，默认取配置文件"),
    open_browser: bool = typer.Option(False, "--open-browser", help="启动后自动打开浏览器"),
    config: Optional[Path] = typer.Option(None, "--config", help="配置文件路径"),
) -> None:
    """启动本地 Web 研究台（默认 http://127.0.0.1:8000）。"""
    import threading
    import webbrowser

    import uvicorn

    from .web.app import create_app

    settings = load_settings(config_path=config)
    application = create_app(settings)
    bind_host = host or settings.app.host
    bind_port = port or settings.app.port
    console.print(
        f"[bold]xhs-insight Web[/bold] 已启动：http://{bind_host}:{bind_port}  "
        f"(data={settings.data_dir_path})"
    )
    if open_browser:
        visit_host = "127.0.0.1" if bind_host in ("0.0.0.0", "::", "") else bind_host
        target_url = f"http://{visit_host}:{bind_port}/"
        threading.Timer(1.2, lambda: webbrowser.open(target_url)).start()
    uvicorn.run(application, host=bind_host, port=bind_port, log_level=settings.app.log_level.lower())


@cli.command()
def run(
    keyword: str = typer.Option(..., "--keyword", "-k", help="研究关键词"),
    max_notes: int = typer.Option(30, "--max-notes"),
    max_comments_per_note: int = typer.Option(30, "--max-comments-per-note"),
    max_total_comments: int = typer.Option(500, "--max-total-comments"),
    refresh: bool = typer.Option(False, "--refresh", help="忽略缓存强制刷新"),
    demo: bool = typer.Option(False, "--demo", help="演示模式：合成样例数据 + 本地规则分析"),
    source: Optional[str] = typer.Option(None, "--source", help="只使用指定数据源（不降级）"),
    config: Optional[Path] = typer.Option(None, "--config"),
) -> None:
    """采集、分析并生成报告。"""
    settings, repo, orchestrator = build_runtime(config)
    try:
        request = CollectRequest(
            keyword=keyword,
            max_notes=max_notes,
            max_comments_per_note=max_comments_per_note,
            max_total_comments=max_total_comments,
            quality_gate=settings.quality_gate,
            source_policy=source or "default",
            refresh=refresh,
            demo_mode=demo,
        )
    except Exception as exc:  # noqa: BLE001
        console.print(f"[red]参数错误：{exc}[/red]")
        raise typer.Exit(code=2) from exc
    task = orchestrator.prepare_task(request, mode="run")
    try:
        status = asyncio.run(orchestrator.execute_task(task["id"], progress=_progress))
    except Exception as exc:  # noqa: BLE001
        console.print(f"[red]任务异常：{type(exc).__name__}: {exc}[/red]")
        raise typer.Exit(code=1) from exc
    final = repo.get_task(task["id"])
    assert final is not None
    if status == "needs_manual_input":
        _print_manual_guidance(final, repo, request.allow_manual_fallback)
        raise typer.Exit(code=4)
    if status in ("report_ready", "partial_report"):
        report = repo.get_report(task["id"])
        console.print(
            f"[green]任务完成[/green]：{final['keyword']}  状态={status}  "
            f"降级={'是' if final['degraded'] else '否'}  质量分={final['quality_score']}"
        )
        if report:
            console.print(f"报告：{report['file_path_md']}")
            console.print(f"JSON：{report['file_path_json']}")
        code = 0 if (status == "report_ready" and not final["degraded"]) else 3
        raise typer.Exit(code=code)
    console.print(f"[yellow]任务结束于状态：{status}[/yellow]")
    raise typer.Exit(code=1)


@cli.command()
def collect(
    keyword: str = typer.Option(..., "--keyword", "-k"),
    max_notes: int = typer.Option(30, "--max-notes"),
    max_comments_per_note: int = typer.Option(30, "--max-comments-per-note"),
    max_total_comments: int = typer.Option(500, "--max-total-comments"),
    refresh: bool = typer.Option(False, "--refresh"),
    demo: bool = typer.Option(False, "--demo"),
    source: Optional[str] = typer.Option(None, "--source"),
    config: Optional[Path] = typer.Option(None, "--config"),
) -> None:
    """只执行采集与降级链。"""
    settings, repo, orchestrator = build_runtime(config)
    try:
        request = CollectRequest(
            keyword=keyword,
            max_notes=max_notes,
            max_comments_per_note=max_comments_per_note,
            max_total_comments=max_total_comments,
            quality_gate=settings.quality_gate,
            source_policy=source or "default",
            refresh=refresh,
            demo_mode=demo,
        )
    except Exception as exc:  # noqa: BLE001
        console.print(f"[red]参数错误：{exc}[/red]")
        raise typer.Exit(code=2) from exc
    task = orchestrator.prepare_task(request, mode="collect")
    try:
        status = asyncio.run(orchestrator.execute_task(task["id"], progress=_progress))
    except Exception as exc:  # noqa: BLE001
        console.print(f"[red]任务异常：{exc}[/red]")
        raise typer.Exit(code=1) from exc
    final = repo.get_task(task["id"])
    assert final is not None
    if status == "needs_manual_input":
        _print_manual_guidance(final, repo, request.allow_manual_fallback)
        raise typer.Exit(code=4)
    console.print(
        f"[green]采集完成[/green]：task_id={final['id']}  笔记={final['notes_count']}  "
        f"评论={final['comments_count']}  质量分={final['quality_score']}  降级={'是' if final['degraded'] else '否'}"
    )
    raise typer.Exit(code=0 if not final["degraded"] else 3)


@cli.command()
def analyze(
    task_id: str = typer.Option(..., "--task-id"),
    force: bool = typer.Option(False, "--force", help="重新分析已有任务"),
    config: Optional[Path] = typer.Option(None, "--config"),
) -> None:
    """对已采集任务执行抽取、聚类与打分（随后可用 report 生成报告）。"""
    _settings, repo, orchestrator = build_runtime(config)
    try:
        status = asyncio.run(orchestrator.analyze_task(task_id, force=force, progress=_progress))
    except ValueError as exc:
        console.print(f"[red]{exc}[/red]")
        raise typer.Exit(code=2) from exc
    except Exception as exc:  # noqa: BLE001
        console.print(f"[red]分析异常：{exc}[/red]")
        raise typer.Exit(code=1) from exc
    console.print(f"分析结束：state={status}")
    raise typer.Exit(code=3 if status == "partial_report" else 0)


@cli.command()
def report(
    task_id: str = typer.Option(..., "--task-id"),
    config: Optional[Path] = typer.Option(None, "--config"),
) -> None:
    """基于已有分析结果生成或重新生成报告。"""
    _settings, repo, orchestrator = build_runtime(config)
    try:
        status = asyncio.run(orchestrator.report_task(task_id, progress=_progress))
    except ValueError as exc:
        console.print(f"[red]{exc}[/red]")
        raise typer.Exit(code=2) from exc
    except Exception as exc:  # noqa: BLE001
        console.print(f"[red]报告生成异常：{exc}[/red]")
        raise typer.Exit(code=1) from exc
    record = repo.get_report(task_id)
    if record:
        console.print(f"报告文件：{record['file_path_md']}")
        console.print(f"JSON 文件：{record['file_path_json']}")
    raise typer.Exit(code=0 if status == "report_ready" else 3)


@cli.command()
def health(
    reset: Optional[str] = typer.Option(None, "--reset", help="重置指定数据源的熔断状态"),
    reset_rate_limit: Optional[str] = typer.Option(
        None, "--reset-rate-limit", help="重置指定数据源的本地限流计数（填 all 重置全部）"
    ),
    config: Optional[Path] = typer.Option(None, "--config"),
) -> None:
    """查看数据源健康状态，或手动重置熔断与限流计数。"""
    _settings, _repo, orchestrator = build_runtime(config)
    if reset:
        try:
            orchestrator.reset_source(reset)
            console.print(f"[green]{reset} 已重置为 CLOSED[/green]")
        except ValueError as exc:
            console.print(f"[red]{exc}[/red]")
            raise typer.Exit(code=2) from exc
    if reset_rate_limit:
        try:
            result = orchestrator.reset_rate_limit(reset_rate_limit)
            console.print(
                f"[green]{reset_rate_limit} 本地限流计数已清零（清除 {result['cleared']} 条窗口记录）[/green]"
            )
        except ValueError as exc:
            console.print(f"[red]{exc}[/red]")
            raise typer.Exit(code=2) from exc
    table = Table(title="数据源健康")
    for column in ("SOURCE", "STATE", "FAIL", "SOFT", "LAST_ERROR", "NEXT_PROBE", "LAST_SUCCESS"):
        table.add_column(column)
    for row in orchestrator.health_rows():
        table.add_row(
            row["source_id"],
            row["state"],
            str(row.get("consecutive_failures", "-")),
            str(row.get("consecutive_soft_failures", "-")),
            str(row.get("last_error_type") or "-"),
            "需手动重置" if row.get("manual_reset_required") else (row.get("next_probe_at") or "-"),
            row.get("last_success_at") or "-",
        )
    console.print(table)


@cli.command("import")
def import_cmd(
    task_id: str = typer.Option(..., "--task-id"),
    file: Optional[Path] = typer.Option(None, "--file", "-f", help="CSV / JSON / TXT 文件路径"),
    fmt: str = typer.Option("auto", "--format", help="auto / csv / json / text"),
    paste: bool = typer.Option(False, "--paste", help="从标准输入读取纯文本"),
    config: Optional[Path] = typer.Option(None, "--config"),
) -> None:
    """手动导入兜底：CSV / JSON / 纯文本。"""
    _settings, _repo, orchestrator = build_runtime(config)
    try:
        if paste:
            text = sys.stdin.read()
            result = orchestrator.import_data(task_id=task_id, text=text, fmt=fmt)
        else:
            if file is None:
                console.print("[red]请提供 --file 或 --paste[/red]")
                raise typer.Exit(code=2)
            result = orchestrator.import_data(
                task_id=task_id,
                filename=file.name,
                data=file.read_bytes(),
                fmt=fmt,
            )
    except ImportValidationError as exc:
        console.print(f"[red]导入失败：{exc}[/red]")
        raise typer.Exit(code=2) from exc
    console.print(f"[green]{result.message}[/green]")
    console.print(f"任务状态：{result.status}")
    raise typer.Exit(code=0)


@cli.command()
def purge(
    older_than_days: Optional[int] = typer.Option(None, "--older-than-days", help="默认取配置的 7 天"),
    dry_run: bool = typer.Option(False, "--dry-run"),
    config: Optional[Path] = typer.Option(None, "--config"),
) -> None:
    """清理过期匿名数据、缓存与日志。"""
    _settings, _repo, orchestrator = build_runtime(config)
    result = orchestrator.purge(days=older_than_days, dry_run=dry_run)
    console.print(json.dumps(result, ensure_ascii=False, indent=2))


@cli.command()
def backup(
    output: Optional[Path] = typer.Option(
        None, "--output", "-o", help="备份文件路径，默认写入 data/backups/"
    ),
    config: Optional[Path] = typer.Option(None, "--config"),
) -> None:
    """生成 SQLite 数据库一致性备份。"""
    settings = load_settings(config_path=config)
    settings.ensure_dirs()
    db_path = settings.sqlite_path
    if not db_path.exists():
        console.print(f"[red]数据库不存在：{db_path}[/red]")
        raise typer.Exit(code=2)
    if output is None:
        stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
        output = settings.data_dir_path / "backups" / f"xhs_insight-{stamp}.db"
    dest = Path(output)
    if dest.exists():
        console.print(f"[red]目标文件已存在：{dest}[/red]")
        raise typer.Exit(code=2)
    try:
        saved = Database(db_path).backup_to(dest)
    except Exception as exc:  # noqa: BLE001
        console.print(f"[red]备份失败：{exc}[/red]")
        raise typer.Exit(code=1) from exc
    console.print(f"[green]备份完成[/green]：{saved}")


@cli.command()
def restore(
    file: Path = typer.Option(..., "--file", "-f", help="备份数据库文件路径"),
    yes: bool = typer.Option(False, "--yes", "-y", help="跳过确认直接恢复"),
    config: Optional[Path] = typer.Option(None, "--config"),
) -> None:
    """校验并恢复数据库备份（恢复前自动保存当前数据库回滚快照）。"""
    settings = load_settings(config_path=config)
    settings.ensure_dirs()
    try:
        info = inspect_backup(file)
    except BackupError as exc:
        console.print(f"[red]备份校验失败：{exc}[/red]")
        raise typer.Exit(code=2) from exc
    counts = info["counts"]
    console.print(
        f"备份校验通过：{info['path']} · 迁移版本 {info['migration_version']} · "
        f"任务 {counts['tasks']} · 报告 {counts['reports']} · "
        f"笔记 {counts['notes']} · 评论 {counts['comments']}"
    )
    console.print(f"目标数据库：{settings.sqlite_path}（建议先停止 Web 服务）")
    if not yes:
        if not typer.confirm("将用备份覆盖当前数据库（会先自动保存回滚快照），确认继续？"):
            console.print("已取消恢复")
            raise typer.Exit(code=1)
    try:
        result = restore_database(settings.sqlite_path, file)
    except BackupError as exc:
        console.print(f"[red]恢复失败：{exc}[/red]")
        raise typer.Exit(code=2) from exc
    console.print(f"[green]恢复完成[/green]：{result['db_path']}")
    if result.get("safety_backup"):
        console.print(f"回滚快照：{result['safety_backup']}")
    if result.get("migrations_applied"):
        console.print(f"已补齐迁移：{result['migrations_applied']}")
    raise typer.Exit(code=0)


@cli.command("mcp-serve", hidden=True)
def mcp_serve(name: str = typer.Argument(..., help="bilibili / weibo / zhihu / douyin")) -> None:
    """内部命令：以 stdio 运行内置 MCP 服务（打包版供子进程调用）。"""
    key = (name or "").strip().lower()
    if key == "weibo":
        from .adapters.weibo_mcp_server import mcp as weibo_server

        weibo_server.run(transport="stdio")
        return
    if key == "zhihu":
        from .adapters.zhihu_mcp_server import mcp as zhihu_server

        zhihu_server.run(transport="stdio")
        return
    if key == "douyin":
        from .adapters.douyin_mcp_server import mcp as douyin_server

        douyin_server.run(transport="stdio")
        return
    if key == "bilibili":
        import importlib.util

        settings = load_settings()
        candidates = [
            settings.base_dir / "tools" / "bilibili-mcp" / "mcp_server.py",
            Path(getattr(sys, "_MEIPASS", settings.base_dir))
            / "tools"
            / "bilibili-mcp"
            / "mcp_server.py",
            Path(__file__).resolve().parents[2] / "tools" / "bilibili-mcp" / "mcp_server.py",
        ]
        script = next((path for path in candidates if path.exists()), None)
        if script is None:
            console.print("[red]未找到 B站 MCP 服务脚本[/red]")
            raise typer.Exit(code=2)
        spec = importlib.util.spec_from_file_location("bilibili_mcp_server", script)
        if spec is None or spec.loader is None:
            console.print("[red]无法加载 B站 MCP 服务脚本[/red]")
            raise typer.Exit(code=2)
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        module.mcp.run(transport="stdio")
        return
    console.print(f"[red]未知的内置 MCP 服务：{name}[/red]")
    raise typer.Exit(code=2)


def main() -> None:
    cli()


if __name__ == "__main__":
    main()
