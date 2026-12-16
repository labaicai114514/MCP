from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Any

from pydantic import ValidationError

from . import workflow
from .config import GroupRange, ProjectConfig
from .errors import AppError
from .export import export_dataset, validate_export
from .ingest import collect_readme_hints, ingest, validate_inputs
from .project import Project, create_project, load_project, save_config


def _configure_stdio() -> None:
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8")
        except (AttributeError, ValueError):
            pass


def _print(obj: Any) -> None:
    sys.stdout.write(json.dumps(obj, ensure_ascii=False, indent=2) + "\n")


def _parse_group_ranges(raw_items: list[str]) -> list[GroupRange]:
    out: list[GroupRange] = []
    for raw in raw_items:
        try:
            if ":" not in raw:
                raise ValueError("missing ':'")
            name, rng = raw.split(":", 1)
            if "-" not in rng:
                raise ValueError("missing '-'")
            start_s, end_s = rng.split("-", 1)
            out.append(GroupRange(group=name.strip(), start=int(start_s.strip()), end=int(end_s.strip())))
        except Exception as exc:  # noqa: BLE001
            raise AppError("INVALID_ARGUMENT", f"group range must be NAME:START-END, got {raw!r}", {"group_range": raw}) from exc
    return out


def _add_config_flags(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--scan-mode", choices=["auto", "fine"], default=None)
    parser.add_argument("--val-ratio", type=float, default=None)
    parser.add_argument("--rework-limit", type=int, default=None)
    parser.add_argument("--lease-seconds", type=int, default=None)
    parser.add_argument("--group-range", action="append", default=None, metavar="NAME:START-END", help="replace split.group_ranges; repeatable")


def _apply_to_config(cfg: ProjectConfig, args: argparse.Namespace) -> bool:
    changed = False
    if getattr(args, "scan_mode", None) is not None:
        cfg.scan.mode = args.scan_mode
        changed = True
    if getattr(args, "val_ratio", None) is not None:
        cfg.split.val_ratio = args.val_ratio
        changed = True
    if getattr(args, "rework_limit", None) is not None:
        cfg.rework_limit = args.rework_limit
        changed = True
    if getattr(args, "lease_seconds", None) is not None:
        cfg.lease_seconds = args.lease_seconds
        changed = True
    ranges = getattr(args, "group_range", None)
    if ranges is not None:
        cfg.split.group_ranges = _parse_group_ranges(ranges)
        changed = True
    return changed


def _validated_config(cfg: ProjectConfig) -> ProjectConfig:
    try:
        return ProjectConfig.model_validate(cfg.model_dump(mode="json"))
    except ValidationError as exc:
        raise AppError("CONFIG_INVALID", "project configuration is invalid", {"errors": exc.errors(include_url=False)}) from exc


def _apply_config_flags(project: Project, args: argparse.Namespace) -> bool:
    changed = _apply_to_config(project.config, args)
    if changed:
        save_config(project)
    return changed


def cmd_init(args: argparse.Namespace) -> int:
    root = Path(args.project_dir)
    name = args.name or root.resolve().name or "project"
    cfg = ProjectConfig(name=name)
    _apply_to_config(cfg, args)
    validated = _validated_config(cfg)
    validate_inputs(args.inputs)
    project = create_project(root, name, config=validated)
    report = ingest(project, args.inputs)
    _print({"ok": True, "project": str(project.root), "ingest": report})
    return 0


def cmd_ingest(args: argparse.Namespace) -> int:
    project = load_project(args.project_dir)
    report = ingest(project, args.inputs)
    _print({"ok": True, "project": str(project.root), "ingest": report})
    return 0


def cmd_serve(args: argparse.Namespace) -> int:
    import uvicorn

    from .api import create_app

    project = load_project(args.project_dir)
    app = create_app(project, mount_mcp=True)
    host = args.host
    _print({"ok": True, "service": "atlabel", "url": f"http://{host}:{args.port}", "mcp": f"http://{host}:{args.port}/mcp", "web": f"http://{host}:{args.port}/"})
    uvicorn.run(app, host=host, port=args.port, log_level="info")
    return 0


def cmd_status(args: argparse.Namespace) -> int:
    project = load_project(args.project_dir)
    _print({"ok": True, "status": workflow.project_status(project), "queue": workflow.queue_stats(project)})
    return 0


def cmd_stats(args: argparse.Namespace) -> int:
    project = load_project(args.project_dir)
    _print(workflow.statistics(project))
    return 0


def cmd_config_show(args: argparse.Namespace) -> int:
    project = load_project(args.project_dir)
    _print({"ok": True, "config": project.config.model_dump(mode="json")})
    return 0


def cmd_config_set(args: argparse.Namespace) -> int:
    project = load_project(args.project_dir)
    changed = _apply_config_flags(project, args)
    _print({"ok": True, "changed": changed, "config": project.config.model_dump(mode="json")})
    return 0


def cmd_split_suggest(args: argparse.Namespace) -> int:
    paths = [Path(p) for p in args.inputs]
    for p in paths:
        if not p.exists():
            raise AppError("INPUT_INVALID", f"input not found: {p}")
    hints = collect_readme_hints(paths)
    _print({
        "ok": True,
        "hints": hints,
        "note": "这些只是压缩包 readme 的候选编号段，含歧义项不会自动生效；确认后用 atlabel config set <project> --group-range NAME:START-END 写入并在重新摄入前配置。",
    })
    return 0


def cmd_export(args: argparse.Namespace) -> int:
    project = load_project(args.project_dir)
    res = export_dataset(project, include_empty=args.include_empty, export_id=args.export_id)
    _print(res)
    return 0


def cmd_validate_export(args: argparse.Namespace) -> int:
    res = validate_export(args.export_dir, allow_empty=args.allow_empty)
    _print(res)
    return 0 if res["ok"] else 1


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="atlabel", description="Agent-driven armor annotation service aligned with armor-ulm")
    sub = parser.add_subparsers(dest="command", required=True)

    p_init = sub.add_parser("init", help="create a project and ingest images")
    p_init.add_argument("project_dir")
    p_init.add_argument("inputs", nargs="+", help="image directories or .zip archives")
    p_init.add_argument("--name", default=None)
    _add_config_flags(p_init)
    p_init.set_defaults(func=cmd_init)

    p_ingest = sub.add_parser("ingest", help="ingest more images into an existing project")
    p_ingest.add_argument("project_dir")
    p_ingest.add_argument("inputs", nargs="+")
    p_ingest.set_defaults(func=cmd_ingest)

    p_serve = sub.add_parser("serve", help="run the single-writer daemon (REST, MCP /mcp and web UI)")
    p_serve.add_argument("project_dir")
    p_serve.add_argument("--host", default="127.0.0.1")
    p_serve.add_argument("--port", type=int, default=8765)
    p_serve.set_defaults(func=cmd_serve)

    p_status = sub.add_parser("status", help="show project status and queue counts")
    p_status.add_argument("project_dir")
    p_status.set_defaults(func=cmd_status)

    p_stats = sub.add_parser("stats", help="show review/rework statistics")
    p_stats.add_argument("project_dir")
    p_stats.set_defaults(func=cmd_stats)

    p_config = sub.add_parser("config", help="show or update project configuration")
    cfg_sub = p_config.add_subparsers(dest="config_command", required=True)
    p_cfg_show = cfg_sub.add_parser("show")
    p_cfg_show.add_argument("project_dir")
    p_cfg_show.set_defaults(func=cmd_config_show)
    p_cfg_set = cfg_sub.add_parser("set")
    p_cfg_set.add_argument("project_dir")
    _add_config_flags(p_cfg_set)
    p_cfg_set.set_defaults(func=cmd_config_set)

    p_split = sub.add_parser("split", help="split configuration helpers")
    split_sub = p_split.add_subparsers(dest="split_command", required=True)
    p_hint = split_sub.add_parser("suggest", help="print candidate group ranges found in readme.txt files (never applied automatically)")
    p_hint.add_argument("inputs", nargs="+")
    p_hint.set_defaults(func=cmd_split_suggest)

    p_export = sub.add_parser("export", help="export accepted items as an armor-ulm dataset")
    p_export.add_argument("project_dir")
    p_export.add_argument("--include-empty", action="store_true")
    p_export.add_argument("--export-id", default=None)
    p_export.set_defaults(func=cmd_export)

    p_val = sub.add_parser("validate-export", help="independently re-read and validate an exported dataset")
    p_val.add_argument("export_dir")
    p_val.add_argument("--allow-empty", action="store_true", default=False)
    p_val.set_defaults(func=cmd_validate_export)

    return parser


def main(argv: list[str] | None = None) -> int:
    _configure_stdio()
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        return int(args.func(args) or 0)
    except AppError as exc:
        sys.stderr.write(json.dumps(exc.to_dict(), ensure_ascii=False, indent=2) + "\n")
        return 2 if exc.code in ("CONFIG_INVALID", "INVALID_ARGUMENT") else 1


if __name__ == "__main__":
    raise SystemExit(main())
