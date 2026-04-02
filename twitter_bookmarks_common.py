from __future__ import annotations

import json
import os
import time
from collections import Counter, defaultdict
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from twitter_cli.auth import get_cookies
from twitter_cli.client import TwitterClient
from twitter_cli.config import load_config
from twitter_cli.graphql import FEATURES
from twitter_cli.models import Tweet
from twitter_cli.parser import _deep_get, parse_timeline_response
from twitter_cli.serialization import tweet_to_dict, user_profile_to_dict


DEFAULT_OUTPUT_ROOT = Path(
    os.environ.get("TWITTER_BOOKMARKS_ROOT", "~/twitter_bookmarks")
).expanduser()
DEFAULT_PAGE_SIZE = 40
DEFAULT_MAX_PAGES = 1000


def ensure_positive(name: str, value: int) -> int:
    if value <= 0:
        raise ValueError(f"{name} 必须大于 0")
    return value


def utc_stamp() -> str:
    return datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")


def create_client() -> tuple[dict[str, Any], TwitterClient]:
    config = load_config()
    cookies = get_cookies()
    client = TwitterClient(
        cookies["auth_token"],
        cookies["ct0"],
        config.get("rateLimit"),
        cookie_string=cookies.get("cookie_string"),
    )
    return config, client


def bookmark_instructions(data: Any) -> Any:
    instructions = _deep_get(data, "data", "bookmark_timeline", "timeline", "instructions")
    if instructions is None:
        instructions = _deep_get(data, "data", "bookmark_timeline_v2", "timeline", "instructions")
    return instructions


def fetch_timeline_pages(
    client: TwitterClient,
    *,
    operation_name: str,
    get_instructions: Any,
    page_size: int,
    max_pages: int,
    extra_variables: dict[str, Any] | None = None,
    override_base_variables: bool = False,
) -> tuple[list[list[Tweet]], int, str]:
    pages: list[list[Tweet]] = []
    seen_cursors: set[str] = set()
    cursor: str | None = None

    for page_index in range(max_pages):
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
        pages.append(page_tweets)

        if not next_cursor:
            return pages, page_index + 1, "no_next_cursor"
        if next_cursor == cursor:
            return pages, page_index + 1, "cursor_not_advanced"
        if next_cursor in seen_cursors:
            return pages, page_index + 1, "cursor_repeated"

        seen_cursors.add(next_cursor)
        cursor = next_cursor

        if client._request_delay > 0:  # noqa: SLF001
            time.sleep(client._request_delay)

    raise RuntimeError(
        f"{operation_name} 在 {max_pages} 页后仍未结束，已中止。可以提高 --max-pages 后重试。"
    )


def flatten_unique_tweets(pages: list[list[Tweet]]) -> list[Tweet]:
    tweets: list[Tweet] = []
    seen_ids: set[str] = set()
    for page in pages:
        for tweet in page:
            if not tweet.id or tweet.id in seen_ids:
                continue
            seen_ids.add(tweet.id)
            tweets.append(tweet)
    return tweets


def fetch_all_bookmarks(client: TwitterClient, page_size: int, max_pages: int) -> tuple[list[Tweet], int, str]:
    pages, page_count, stop_reason = fetch_timeline_pages(
        client,
        operation_name="Bookmarks",
        get_instructions=bookmark_instructions,
        page_size=page_size,
        max_pages=max_pages,
    )
    return flatten_unique_tweets(pages), page_count, stop_reason


def fetch_incremental_bookmarks(
    client: TwitterClient,
    existing_ids: set[str],
    page_size: int,
    max_pages: int,
) -> tuple[list[Tweet], int, str]:
    pages, page_count, terminal_reason = fetch_timeline_pages(
        client,
        operation_name="Bookmarks",
        get_instructions=bookmark_instructions,
        page_size=page_size,
        max_pages=max_pages,
    )

    new_tweets: list[Tweet] = []
    seen_new_ids: set[str] = set()

    for index, page in enumerate(pages, start=1):
        page_new = 0
        page_known = 0

        for tweet in page:
            if not tweet.id:
                continue
            if tweet.id in existing_ids:
                page_known += 1
                continue
            if tweet.id in seen_new_ids:
                continue

            seen_new_ids.add(tweet.id)
            new_tweets.append(tweet)
            page_new += 1

        # 一旦某页已经没有任何新内容，且已经出现旧书签，后续就没必要继续看了。
        if page_new == 0 and page_known > 0:
            return new_tweets, index, "reached_existing_bookmarks"

    return new_tweets, page_count, terminal_reason


def tweet_record_from_tweet(tweet: Tweet, *, source_label: str) -> dict[str, Any]:
    return {
        "id": tweet.id,
        "tweet": tweet_to_dict(tweet),
        "sources": [
            {
                "type": "main",
                "label": source_label,
            }
        ],
    }


def sort_records(records: list[dict[str, Any]]) -> list[dict[str, Any]]:
    return sorted(
        records,
        key=lambda item: item.get("tweet", {}).get("createdAtISO") or "",
        reverse=True,
    )


def merge_record_lists(existing: list[dict[str, Any]], incoming: list[dict[str, Any]]) -> list[dict[str, Any]]:
    merged: dict[str, dict[str, Any]] = {}

    for item in existing:
        item_id = str(item.get("id") or "")
        if item_id:
            merged[item_id] = item

    for item in incoming:
        item_id = str(item.get("id") or "")
        if not item_id:
            continue
        if item_id in merged:
            continue
        merged[item_id] = item

    return sort_records(list(merged.values()))


def load_json(path: Path) -> Any:
    return json.loads(path.read_text(encoding="utf-8"))


def write_json(path: Path, payload: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")


def build_tweet_url(tweet: dict[str, Any]) -> str:
    author = tweet.get("author") or {}
    screen_name = author.get("screenName") or "i"
    tweet_id = tweet.get("id") or ""
    return f"https://x.com/{screen_name}/status/{tweet_id}"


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
        "- 来源: " + ", ".join(source["label"] for source in item.get("sources", [])),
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
            lines.append(f"- {entry.get('type', '')}: {entry.get('url', '')}")
        lines.append("")

    return "\n".join(lines).strip() + "\n"


def write_tweet_markdowns(tweet_dir: Path, items: list[dict[str, Any]]) -> None:
    tweet_dir.mkdir(parents=True, exist_ok=True)
    for item in items:
        tweet_id = item.get("id") or item.get("tweet", {}).get("id")
        if not tweet_id:
            continue
        (tweet_dir / f"{tweet_id}.md").write_text(render_tweet_markdown(item), encoding="utf-8")


def compute_stats(items: list[dict[str, Any]]) -> dict[str, Any]:
    months = Counter()
    years = Counter()
    authors = Counter()
    timestamps: list[str] = []

    for item in items:
        tweet = item.get("tweet", {})
        created_at = tweet.get("createdAtISO") or ""
        author = (tweet.get("author") or {}).get("screenName") or "unknown"
        if created_at:
            timestamps.append(created_at)
            months[created_at[:7]] += 1
            years[created_at[:4]] += 1
        authors[author] += 1

    return {
        "count": len(items),
        "earliest": min(timestamps) if timestamps else None,
        "latest": max(timestamps) if timestamps else None,
        "months": dict(sorted(months.items())),
        "years": dict(sorted(years.items())),
        "authorCount": len(authors),
        "topAuthors": authors.most_common(50),
    }


def build_library(
    library_dir: Path,
    items: list[dict[str, Any]],
    *,
    profile: dict[str, Any] | None = None,
    metadata: dict[str, Any] | None = None,
) -> None:
    library_dir.mkdir(parents=True, exist_ok=True)
    browse_dir = library_dir / "browse"
    month_dir = browse_dir / "months"
    month_dir.mkdir(parents=True, exist_ok=True)

    items = sort_records(items)
    stats = compute_stats(items)
    write_json(library_dir / "all_bookmarks.json", items)
    write_tweet_markdowns(library_dir / "tweets", items)
    if profile is not None:
        write_json(library_dir / "profile.json", profile)

    items_by_month: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for item in items:
        created_at = item.get("tweet", {}).get("createdAtISO") or ""
        month_key = created_at[:7] if created_at else "unknown"
        items_by_month[month_key].append(item)

    for month_key, month_items in items_by_month.items():
        lines = [
            f"# {month_key}",
            "",
            f"- 条目数: {len(month_items)}",
            "",
        ]
        for item in month_items:
            tweet = item["tweet"]
            author = tweet.get("author") or {}
            created_local = tweet.get("createdAtLocal") or tweet.get("createdAtISO") or ""
            text = (tweet.get("text") or "").replace("\n", " ").strip()
            if len(text) > 120:
                text = text[:117] + "..."
            lines.append(
                f"- {created_local} @{author.get('screenName', 'unknown')} "
                f"[{text or '(空正文)'}](../../tweets/{item['id']}.md)"
            )
        (month_dir / f"{month_key}.md").write_text("\n".join(lines).strip() + "\n", encoding="utf-8")

    author_lines = [
        "# Authors",
        "",
        f"- 作者总数: {stats['authorCount']}",
        "",
    ]
    for author, count in stats["topAuthors"]:
        author_lines.append(f"- @{author}: {count}")
    (browse_dir / "authors.md").write_text("\n".join(author_lines).strip() + "\n", encoding="utf-8")

    root_lines = [
        "# Twitter Bookmarks Library",
        "",
        f"- 总条目数: {stats['count']}",
        f"- 最早推文时间: {stats['earliest'] or 'n/a'}",
        f"- 最新推文时间: {stats['latest'] or 'n/a'}",
    ]
    if profile:
        root_lines.append(f"- 账号: @{profile.get('screenName', '')}")
    root_lines.extend(
        [
            "",
            "## 按月份查看",
            "",
        ]
    )
    for month_key, count in sorted(stats["months"].items(), reverse=True):
        root_lines.append(f"- [{month_key}](browse/months/{month_key}.md): {count}")
    root_lines.extend(
        [
            "",
            "## 常用入口",
            "",
            "- [作者统计](browse/authors.md)",
            "- [全部 JSON](all_bookmarks.json)",
            "- [逐条 Markdown](tweets/)",
            "",
        ]
    )
    if metadata:
        root_lines.extend(
            [
                "## 元数据",
                "",
            ]
        )
        for key, value in metadata.items():
            root_lines.append(f"- {key}: {value}")
        root_lines.append("")

    root_readme = "\n".join(root_lines).strip() + "\n"
    (library_dir / "README.md").write_text(root_readme, encoding="utf-8")

    browse_lines = [
        "# Twitter Bookmarks Browse",
        "",
        f"- 总条目数: {stats['count']}",
        f"- 最早推文时间: {stats['earliest'] or 'n/a'}",
        f"- 最新推文时间: {stats['latest'] or 'n/a'}",
        "",
        "## 按月份查看",
        "",
    ]
    for month_key, count in sorted(stats["months"].items(), reverse=True):
        browse_lines.append(f"- [{month_key}](months/{month_key}.md): {count}")
    browse_lines.extend(
        [
            "",
            "## 其他入口",
            "",
            "- [作者统计](authors.md)",
            "- [返回 library 根目录](../README.md)",
            "",
        ]
    )
    (browse_dir / "README.md").write_text("\n".join(browse_lines).strip() + "\n", encoding="utf-8")

    manifest = {
        "updatedAtUTC": datetime.now(timezone.utc).isoformat(),
        "stats": stats,
        "metadata": metadata or {},
    }
    write_json(library_dir / "manifest.json", manifest)


def update_latest_link(output_root: Path, export_dir: Path) -> None:
    latest = output_root / "latest"
    latest_txt = output_root / "LATEST.txt"

    if latest.exists() or latest.is_symlink():
        if latest.is_symlink() or latest.is_file():
            latest.unlink()
    try:
        latest.symlink_to(export_dir, target_is_directory=True)
    except OSError:
        pass
    latest_txt.write_text(str(export_dir) + "\n", encoding="utf-8")


def write_root_readme(output_root: Path) -> None:
    readme = "\n".join(
        [
            "# Twitter Bookmarks Archive",
            "",
            "- `library/`: 便于日常查看的整理结果",
            "- `exports/`: 每次抓取生成的快照",
            "- `latest`: 最近一次快照的链接",
            "",
        ]
    ).strip() + "\n"
    (output_root / "README.md").write_text(readme, encoding="utf-8")


def profile_to_data(profile: Any) -> dict[str, Any]:
    return user_profile_to_dict(profile)
