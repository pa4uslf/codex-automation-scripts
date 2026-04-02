#!/usr/bin/env python3

from __future__ import annotations

import argparse
import json
import os
import re
import sys
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from twitter_cli.auth import get_cookies
from twitter_cli.client import TwitterClient
from twitter_cli.config import load_config
from twitter_cli.graphql import FEATURES
from twitter_cli.models import BookmarkFolder, Tweet
from twitter_cli.parser import _deep_get, parse_timeline_response
from twitter_cli.serialization import bookmark_folders_to_data, tweet_to_dict, user_profile_to_dict


DEFAULT_OUTPUT_ROOT = Path(
    os.environ.get("TWITTER_BOOKMARKS_ROOT", "~/twitter_bookmarks")
).expanduser()
DEFAULT_PAGE_SIZE = 40
DEFAULT_MAX_PAGES = 1000


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="通过已安装的 twitter-cli 导出当前账号的全部书签。",
    )
    parser.add_argument(
        "--output-root",
        type=Path,
        default=DEFAULT_OUTPUT_ROOT,
        help=f"导出根目录，默认 {DEFAULT_OUTPUT_ROOT}",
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
        help="单个时间线最多翻页次数，防止异常情况下无限循环。",
    )
    parser.add_argument(
        "--skip-folders",
        action="store_true",
        help="只导出主书签流，不额外抓取书签文件夹。",
    )
    return parser.parse_args()


def ensure_positive(name: str, value: int) -> int:
    if value <= 0:
        raise ValueError(f"{name} 必须大于 0")
    return value


def utc_stamp() -> str:
    return datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")


def slugify(value: str) -> str:
    text = re.sub(r"[^A-Za-z0-9]+", "-", value).strip("-").lower()
    return text or "untitled"


def bookmark_instructions(data: Any) -> Any:
    instructions = _deep_get(data, "data", "bookmark_timeline", "timeline", "instructions")
    if instructions is None:
        instructions = _deep_get(data, "data", "bookmark_timeline_v2", "timeline", "instructions")
    return instructions


def bookmark_folder_instructions(data: Any) -> Any:
    return _deep_get(
        data,
        "data",
        "bookmark_collection_timeline",
        "timeline",
        "instructions",
    )


def fetch_all_timeline(
    client: TwitterClient,
    *,
    operation_name: str,
    get_instructions: Any,
    page_size: int,
    max_pages: int,
    extra_variables: dict[str, Any] | None = None,
    override_base_variables: bool = False,
) -> tuple[list[Tweet], int]:
    tweets: list[Tweet] = []
    seen_ids: set[str] = set()
    seen_cursors: set[str] = set()
    cursor: str | None = None
    pages = 0

    while pages < max_pages:
        if override_base_variables:
            variables: dict[str, Any] = {"count": page_size}
        else:
            variables = {
                "count": page_size,
                "includePromotedContent": False,
                "latestControlAvailable": True,
                "requestContext": "launch",
            }

        if extra_variables:
            variables.update(extra_variables)
        if cursor:
            variables["cursor"] = cursor

        data = client._graphql_get(operation_name, variables, FEATURES)  # noqa: SLF001
        page_tweets, next_cursor = parse_timeline_response(data, get_instructions)
        pages += 1

        for tweet in page_tweets:
            if not tweet.id:
                continue
            if tweet.id in seen_ids:
                continue
            seen_ids.add(tweet.id)
            tweets.append(tweet)

        if not next_cursor:
            break
        if next_cursor == cursor:
            break
        if next_cursor in seen_cursors:
            break

        seen_cursors.add(next_cursor)
        cursor = next_cursor

        if client._request_delay > 0:  # noqa: SLF001
            time.sleep(client._request_delay)
    else:
        raise RuntimeError(
            f"{operation_name} 在 {max_pages} 页后仍未结束，已中止。可以提高 --max-pages 后重试。"
        )

    return tweets, pages


def fetch_all_bookmarks(client: TwitterClient, page_size: int, max_pages: int) -> tuple[list[Tweet], int]:
    return fetch_all_timeline(
        client,
        operation_name="Bookmarks",
        get_instructions=bookmark_instructions,
        page_size=page_size,
        max_pages=max_pages,
    )


def fetch_folder_bookmarks(
    client: TwitterClient,
    folder: BookmarkFolder,
    page_size: int,
    max_pages: int,
) -> tuple[list[Tweet], int]:
    return fetch_all_timeline(
        client,
        operation_name="BookmarkFolderTimeline",
        get_instructions=bookmark_folder_instructions,
        page_size=page_size,
        max_pages=max_pages,
        extra_variables={
            "bookmark_collection_id": folder.id,
            "includePromotedContent": False,
        },
        override_base_variables=True,
    )


def build_tweet_url(tweet: dict[str, Any]) -> str:
    author = tweet.get("author") or {}
    screen_name = author.get("screenName") or "i"
    tweet_id = tweet.get("id") or ""
    return f"https://x.com/{screen_name}/status/{tweet_id}"


def write_json(path: Path, payload: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")


def render_tweet_markdown(item: dict[str, Any]) -> str:
    tweet = item["tweet"]
    author = tweet.get("author") or {}
    metrics = tweet.get("metrics") or {}
    quoted = tweet.get("quotedTweet")
    article_title = tweet.get("articleTitle")
    article_text = tweet.get("articleText")
    media = tweet.get("media") or []
    urls = tweet.get("urls") or []

    lines = [
        f"# @{author.get('screenName', 'unknown')} / {tweet.get('id', '')}",
        "",
        f"- URL: {build_tweet_url(tweet)}",
        f"- 作者: {author.get('name', '')} (@{author.get('screenName', '')})",
        f"- 发布时间: {tweet.get('createdAtISO') or tweet.get('createdAt') or ''}",
        f"- 语言: {tweet.get('lang') or ''}",
        (
            "- 指标: "
            f"likes={metrics.get('likes', 0)}, "
            f"retweets={metrics.get('retweets', 0)}, "
            f"replies={metrics.get('replies', 0)}, "
            f"quotes={metrics.get('quotes', 0)}, "
            f"views={metrics.get('views', 0)}, "
            f"bookmarks={metrics.get('bookmarks', 0)}"
        ),
        "- 来源: " + ", ".join(source["label"] for source in item["sources"]),
        "",
        "## 正文",
        "",
        tweet.get("text") or "",
        "",
    ]

    if quoted:
        q_author = quoted.get("author") or {}
        lines.extend(
            [
                "## 引用推文",
                "",
                f"@{q_author.get('screenName', '')} / {q_author.get('name', '')}",
                "",
                quoted.get("text") or "",
                "",
            ]
        )

    if article_title or article_text:
        lines.extend(
            [
                "## Article",
                "",
                article_title or "",
                "",
                article_text or "",
                "",
            ]
        )

    if urls:
        lines.append("## 链接")
        lines.append("")
        lines.extend(f"- {url}" for url in urls)
        lines.append("")

    if media:
        lines.append("## 媒体")
        lines.append("")
        for entry in media:
            lines.append(
                f"- {entry.get('type', '')}: {entry.get('url', '')}"
            )
        lines.append("")

    return "\n".join(lines).strip() + "\n"


def collect_sources(
    main_tweets: list[Tweet],
    folder_exports: list[dict[str, Any]],
) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    merged: dict[str, dict[str, Any]] = {}

    for tweet in main_tweets:
        tweet_dict = tweet_to_dict(tweet)
        merged[tweet.id] = {
            "id": tweet.id,
            "tweet": tweet_dict,
            "sources": [{"type": "main", "label": "main bookmarks"}],
        }

    for folder_export in folder_exports:
        folder = folder_export["folder"]
        for tweet in folder_export["tweets"]:
            tweet_dict = tweet_to_dict(tweet)
            item = merged.setdefault(
                tweet.id,
                {
                    "id": tweet.id,
                    "tweet": tweet_dict,
                    "sources": [],
                },
            )

            # 主书签流里的字段通常更完整；只有第一次见到时才写入 tweet。
            if "tweet" not in item or not item["tweet"]:
                item["tweet"] = tweet_dict

            item["sources"].append(
                {
                    "type": "folder",
                    "id": folder.id,
                    "name": folder.name,
                    "label": f"folder:{folder.name} ({folder.id})",
                }
            )

    merged_list = sorted(
        merged.values(),
        key=lambda item: item["tweet"].get("createdAtISO") or "",
        reverse=True,
    )

    stats = {
        "mainTimelineCount": len(main_tweets),
        "folderCount": len(folder_exports),
        "dedupedCount": len(merged_list),
    }
    return merged_list, stats


def update_latest_link(output_root: Path, export_dir: Path) -> None:
    latest = output_root / "latest"
    latest_txt = output_root / "LATEST.txt"

    if latest.exists() or latest.is_symlink():
        if latest.is_symlink() or latest.is_file():
            latest.unlink()
    try:
        latest.symlink_to(export_dir, target_is_directory=True)
        latest_txt.write_text(str(export_dir) + "\n", encoding="utf-8")
    except OSError:
        latest_txt.write_text(str(export_dir) + "\n", encoding="utf-8")


def export_bookmarks(args: argparse.Namespace) -> Path:
    page_size = min(ensure_positive("page_size", args.page_size), 40)
    max_pages = ensure_positive("max_pages", args.max_pages)
    output_root = args.output_root.expanduser()
    stamp = utc_stamp()
    export_dir = output_root / "exports" / stamp
    raw_dir = export_dir / "raw"
    tweet_dir = export_dir / "tweets"
    folder_dir = raw_dir / "folders"

    output_root.mkdir(parents=True, exist_ok=True)
    export_dir.mkdir(parents=True, exist_ok=True)
    raw_dir.mkdir(parents=True, exist_ok=True)
    tweet_dir.mkdir(parents=True, exist_ok=True)
    folder_dir.mkdir(parents=True, exist_ok=True)

    config = load_config()
    cookies = get_cookies()
    client = TwitterClient(
        cookies["auth_token"],
        cookies["ct0"],
        config.get("rateLimit"),
        cookie_string=cookies.get("cookie_string"),
    )

    profile = client.fetch_me()
    main_tweets, main_pages = fetch_all_bookmarks(client, page_size, max_pages)

    folders: list[BookmarkFolder] = []
    folder_exports: list[dict[str, Any]] = []
    if not args.skip_folders:
        folders = client.fetch_bookmark_folders()
        for index, folder in enumerate(folders, start=1):
            folder_tweets, folder_pages = fetch_folder_bookmarks(client, folder, page_size, max_pages)
            slug = slugify(folder.name)
            file_name = f"{index:02d}-{slug}-{folder.id}.json"
            write_json(folder_dir / file_name, [tweet_to_dict(tweet) for tweet in folder_tweets])
            folder_exports.append(
                {
                    "folder": folder,
                    "pages": folder_pages,
                    "tweets": folder_tweets,
                    "file": f"raw/folders/{file_name}",
                }
            )

    merged, stats = collect_sources(main_tweets, folder_exports)

    for item in merged:
        tweet_id = item["id"] or slugify(item["tweet"].get("createdAtISO") or "tweet")
        md_path = tweet_dir / f"{tweet_id}.md"
        md_path.write_text(render_tweet_markdown(item), encoding="utf-8")

    write_json(export_dir / "profile.json", user_profile_to_dict(profile))
    write_json(export_dir / "folders.json", bookmark_folders_to_data(folders))
    write_json(raw_dir / "main_timeline.json", [tweet_to_dict(tweet) for tweet in main_tweets])
    write_json(export_dir / "all_bookmarks.json", merged)

    manifest = {
        "exportedAtUTC": datetime.now(timezone.utc).isoformat(),
        "outputRoot": str(output_root),
        "exportDir": str(export_dir),
        "screenName": profile.screen_name,
        "pageSize": page_size,
        "mainTimelinePages": main_pages,
        "foldersExported": [
            {
                "id": item["folder"].id,
                "name": item["folder"].name,
                "pages": item["pages"],
                "tweetCount": len(item["tweets"]),
                "file": item["file"],
            }
            for item in folder_exports
        ],
        "stats": stats,
        "files": {
            "profile": "profile.json",
            "folders": "folders.json",
            "mainTimeline": "raw/main_timeline.json",
            "allBookmarks": "all_bookmarks.json",
            "tweetsDir": "tweets/",
        },
    }
    write_json(export_dir / "manifest.json", manifest)
    update_latest_link(output_root, export_dir)

    return export_dir


def main() -> int:
    args = parse_args()
    try:
        export_dir = export_bookmarks(args)
    except Exception as exc:  # noqa: BLE001
        message = str(exc)
        if "No Twitter cookies found" in message or "not authenticated" in message.lower():
            print("导出失败：当前终端无法读取 Twitter/X 认证信息。", file=sys.stderr)
            print(
                "如果你在另一个终端里可以成功执行 `twitter status`，请直接在那个终端里运行这个脚本。",
                file=sys.stderr,
            )
            print(
                "或者先导出 `TWITTER_AUTH_TOKEN` 和 `TWITTER_CT0` 环境变量后再执行。",
                file=sys.stderr,
            )
        else:
            print(f"导出失败：{message}", file=sys.stderr)
        return 1

    print(f"导出完成：{export_dir}")
    print(f"最新导出：{args.output_root.expanduser() / 'latest'}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
