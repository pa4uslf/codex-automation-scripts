#!/usr/bin/env python3

from __future__ import annotations

import argparse
from datetime import datetime, timezone
from pathlib import Path

from twitter_cli.serialization import tweet_to_dict

from twitter_bookmarks_common import (
    DEFAULT_MAX_PAGES,
    DEFAULT_OUTPUT_ROOT,
    DEFAULT_PAGE_SIZE,
    build_library,
    create_client,
    ensure_positive,
    fetch_incremental_bookmarks,
    load_json,
    merge_record_lists,
    profile_to_data,
    tweet_record_from_tweet,
    update_latest_link,
    utc_stamp,
    write_json,
    write_root_readme,
    write_tweet_markdowns,
)


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="增量同步 Twitter bookmarks，只远程抓取新增内容。")
    parser.add_argument(
        "--output-root",
        type=Path,
        default=DEFAULT_OUTPUT_ROOT,
        help=f"书签根目录，默认 {DEFAULT_OUTPUT_ROOT}",
    )
    parser.add_argument(
        "--page-size",
        type=int,
        default=DEFAULT_PAGE_SIZE,
        help="每页抓取条数，建议保持在 40 以内。",
    )
    parser.add_argument(
        "--max-pages",
        type=int,
        default=DEFAULT_MAX_PAGES,
        help="最多抓取多少页，防止异常情况下无限翻页。",
    )
    return parser.parse_args()


def load_existing_records(output_root: Path) -> tuple[list[dict], str]:
    library_path = output_root / "library" / "all_bookmarks.json"
    if library_path.exists():
        return load_json(library_path), str(library_path)

    latest = output_root / "latest" / "all_bookmarks.json"
    if latest.exists():
        return load_json(latest), str(latest)

    raise RuntimeError(
        "未找到现有书签索引。请先运行一次全量导出，再执行增量同步。"
    )


def main() -> int:
    args = parse_args()
    output_root = args.output_root.expanduser()
    output_root.mkdir(parents=True, exist_ok=True)

    page_size = min(ensure_positive("page_size", args.page_size), 40)
    max_pages = ensure_positive("max_pages", args.max_pages)

    existing_records, existing_source = load_existing_records(output_root)
    existing_ids = {str(item.get("id") or "") for item in existing_records}
    existing_ids.discard("")

    _, client = create_client()
    profile = profile_to_data(client.fetch_me())

    new_tweets, page_count, stop_reason = fetch_incremental_bookmarks(
        client,
        existing_ids,
        page_size,
        max_pages,
    )

    if not new_tweets:
        print("没有发现新的 bookmarks。")
        print(f"现有索引来源：{existing_source}")
        print(f"扫描页数：{page_count}")
        print(f"停止原因：{stop_reason}")
        return 0

    new_records = [
        tweet_record_from_tweet(tweet, source_label="incremental sync")
        for tweet in new_tweets
    ]
    merged_records = merge_record_lists(existing_records, new_records)

    stamp = utc_stamp()
    export_dir = output_root / "exports" / stamp
    raw_dir = export_dir / "raw"
    export_dir.mkdir(parents=True, exist_ok=True)
    raw_dir.mkdir(parents=True, exist_ok=True)

    write_json(export_dir / "profile.json", profile)
    write_json(export_dir / "folders.json", [])
    write_json(raw_dir / "new_bookmarks.json", [tweet_to_dict(tweet) for tweet in new_tweets])
    write_json(export_dir / "all_bookmarks.json", merged_records)
    write_tweet_markdowns(export_dir / "tweets", merged_records)

    manifest = {
        "mode": "incremental",
        "exportedAtUTC": datetime.now(timezone.utc).isoformat(),
        "outputRoot": str(output_root),
        "exportDir": str(export_dir),
        "screenName": profile.get("screenName"),
        "pageSize": page_size,
        "pagesScanned": page_count,
        "stopReason": stop_reason,
        "baseRecordSource": existing_source,
        "stats": {
            "existingCount": len(existing_records),
            "newCount": len(new_records),
            "mergedCount": len(merged_records),
        },
        "files": {
            "profile": "profile.json",
            "newBookmarks": "raw/new_bookmarks.json",
            "allBookmarks": "all_bookmarks.json",
            "tweetsDir": "tweets/",
        },
    }
    write_json(export_dir / "manifest.json", manifest)

    build_library(
        output_root / "library",
        merged_records,
        profile=profile,
        metadata={
            "sourceExportDir": str(export_dir),
            "syncMode": "incremental",
            "newBookmarks": len(new_records),
        },
    )
    update_latest_link(output_root, export_dir)
    write_root_readme(output_root)

    print(f"新增 bookmarks：{len(new_records)}")
    print(f"导出快照：{export_dir}")
    print(f"整理目录：{output_root / 'library'}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
