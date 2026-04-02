#!/usr/bin/env python3

from __future__ import annotations

import argparse
from pathlib import Path

from twitter_bookmarks_common import (
    DEFAULT_OUTPUT_ROOT,
    build_library,
    load_json,
    write_root_readme,
)


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="把导出的 Twitter bookmarks 整理成便于浏览的 library 目录。")
    parser.add_argument(
        "--export-dir",
        type=Path,
        default=None,
        help="要整理的导出目录，默认读取 $TWITTER_BOOKMARKS_ROOT/latest",
    )
    parser.add_argument(
        "--output-root",
        type=Path,
        default=DEFAULT_OUTPUT_ROOT,
        help=f"书签根目录，默认 {DEFAULT_OUTPUT_ROOT}",
    )
    return parser.parse_args()


def resolve_export_dir(output_root: Path, explicit: Path | None) -> Path:
    if explicit is not None:
        return explicit.expanduser()
    latest = output_root.expanduser() / "latest"
    if not latest.exists():
        raise RuntimeError(f"未找到 latest 导出目录：{latest}")
    return latest.resolve()


def main() -> int:
    args = parse_args()
    output_root = args.output_root.expanduser()
    export_dir = resolve_export_dir(output_root, args.export_dir)

    all_bookmarks = load_json(export_dir / "all_bookmarks.json")
    profile_path = export_dir / "profile.json"
    profile = load_json(profile_path) if profile_path.exists() else None
    library_dir = output_root / "library"

    build_library(
        library_dir,
        all_bookmarks,
        profile=profile,
        metadata={
            "sourceExportDir": str(export_dir),
        },
    )
    write_root_readme(output_root)

    print(f"整理完成：{library_dir}")
    print(f"来源快照：{export_dir}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
