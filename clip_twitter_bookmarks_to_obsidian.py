#!/usr/bin/env python3

from __future__ import annotations

import argparse
import json
import os
import re
import select
import subprocess
import sys
import tempfile
import time
from dataclasses import dataclass
from datetime import datetime, timezone
from html import unescape
from html.parser import HTMLParser
from pathlib import Path
from typing import Any
from urllib.error import HTTPError, URLError
from urllib.parse import urlparse
from urllib.request import Request, urlopen

from twitter_bookmarks_common import DEFAULT_OUTPUT_ROOT, build_tweet_url, load_json, write_json


DEFAULT_OBSIDIAN_DIR = Path(
    os.environ.get("OBSIDIAN_CLIP_DIR", "~/Obsidian/twitter_bookmarks")
).expanduser()
DEFAULT_SOURCE = DEFAULT_OUTPUT_ROOT / "library" / "all_bookmarks.json"
DEFAULT_STATE_PATH = DEFAULT_OUTPUT_ROOT / "clipper_state.json"

OPEN_URL_SCRIPT = """
on run argv
    set targetURL to item 1 of argv
    set tabMode to item 2 of argv
    tell application "Safari"
        activate
        if (count of windows) is 0 then
            make new document
            delay 0.5
        end if
        if tabMode is "reuse" then
            set URL of current tab of front window to targetURL
        else
            tell front window
                set newTab to make new tab with properties {URL:targetURL}
                set current tab to newTab
            end tell
        end if
    end tell
end run
"""

EVAL_JS_SCRIPT = """
on run argv
    set jsCode to item 1 of argv
    tell application "Safari"
        if (count of windows) is 0 then error "Safari is not running."
        return do JavaScript jsCode in current tab of front window
    end tell
end run
"""

HOTKEY_SCRIPT = """
on run argv
    set actionName to item 1 of argv
    tell application "Safari" to activate
    delay 0.2
    tell application "System Events"
        if actionName is "open" then
            keystroke "o" using {command down, shift down}
        else if actionName is "quick" then
            keystroke "o" using {option down, shift down}
        else if actionName is "enter" then
            key code 36
        else if actionName is "escape" then
            key code 53
        else
            error "Unsupported hotkey action: " & actionName
        end if
    end tell
end run
"""

CLOSE_TAB_SCRIPT = """
tell application "Safari"
    if (count of windows) is 0 then return
    tell front window
        if (count of tabs) is greater than 0 then
            close current tab
        end if
    end tell
end tell
"""

GET_PAGE_STATE_JS = r"""
(() => {
  return JSON.stringify({
    href: location.href,
    readyState: document.readyState,
    title: document.title,
    scrollHeight: document.body ? document.body.scrollHeight : 0
  });
})()
"""

EXPAND_AND_SCROLL_JS = r"""
(() => {
  const labels = [
    "Show more",
    "Show replies",
    "Show additional replies",
    "Show this thread",
    "Read more",
    "View more replies",
    "显示更多",
    "显示此串推文",
    "显示这条串文",
    "更多回复",
    "展开更多",
    "显示回复"
  ];
  const startingPath = location.pathname;
  const pathMatch = startingPath.match(/^\/([^/]+)\/status\/(\d+)/);
  const startingScreenName = pathMatch ? pathMatch[1].toLowerCase() : null;
  const statusMatch = startingPath.match(/\/status\/(\d+)/);
  const startingStatusId = statusMatch ? statusMatch[1] : null;

  const isSameAuthorContext = (element) => {
    if (!startingScreenName) return true;
    const article = element.closest('article');
    if (!article) return true;

    const links = Array.from(article.querySelectorAll('a[href]'));
    for (const link of links) {
      const href = link.getAttribute('href') || '';
      if (
        href.toLowerCase() === `/${startingScreenName}` ||
        href.toLowerCase().startsWith(`/${startingScreenName}/`)
      ) {
        return true;
      }
    }

    const articleText = (article.innerText || article.textContent || '').toLowerCase();
    return articleText.includes(`@${startingScreenName}`);
  };

  const scope =
    document.querySelector('[data-testid="primaryColumn"]') ||
    document.querySelector('main') ||
    document.body;
  const nodes = Array.from(
    scope.querySelectorAll('button,[role="button"],a,div,span')
  );
  let clicked = 0;
  const seen = new Set();
  const recommendationLabels = [
    "People to follow",
    "Who to follow",
    "推荐关注",
    "推荐的人",
    "你可能感兴趣的人",
    "你可能认识的人"
  ];

  for (const node of nodes) {
    const text = (node.innerText || node.textContent || "").trim();
    if (!text || text.length > 120) continue;
    if (!labels.some(label => text === label || text.startsWith(label))) continue;

    const target = node.closest('button,[role="button"],a') || node;
    if (!isSameAuthorContext(target)) continue;
    const rect = target.getBoundingClientRect();
    if (rect.width < 2 || rect.height < 2) continue;
    if (rect.bottom < 0 || rect.top > window.innerHeight + 300) continue;
    if (target.tagName === 'A' && target.href) {
      // Avoid navigation links. We only want inline expansion controls.
      continue;
    }

    const key = `${text}|${Math.round(rect.top)}|${Math.round(rect.left)}`;
    if (seen.has(key)) continue;
    seen.add(key);

    try {
      target.click();
      clicked += 1;
    } catch (error) {
      // Ignore click failures and continue trying other controls.
    }
  }

  const textNodes = Array.from(document.querySelectorAll('h1,h2,span,div'));
  let recommendationVisible = false;
  for (const node of textNodes) {
    const text = (node.innerText || node.textContent || "").trim();
    if (!text) continue;
    if (!recommendationLabels.some(label => text === label || text.includes(label))) continue;
    const rect = node.getBoundingClientRect();
    if (rect.bottom >= 0 && rect.top <= window.innerHeight + 300) {
      recommendationVisible = true;
      break;
    }
  }

  const articleCount = document.querySelectorAll('article').length;
  const sameAuthorArticleCount = Array.from(document.querySelectorAll('article')).filter(article => isSameAuthorContext(article)).length;
  const bodyTextLength = document.body && document.body.innerText ? document.body.innerText.length : 0;
  window.scrollBy(0, Math.max(window.innerHeight * 0.9, 700));
  const endingPath = location.pathname;
  const endingMatch = endingPath.match(/\/status\/(\d+)/);
  const endingStatusId = endingMatch ? endingMatch[1] : null;
  const navigatedAway = Boolean(
    startingStatusId &&
    endingStatusId &&
    startingStatusId !== endingStatusId
  ) || (startingPath !== endingPath && endingPath.includes('/status/'));

  return JSON.stringify({
    clicked,
    href: location.href,
    title: document.title,
    scrollY: window.scrollY,
    scrollHeight: document.body ? document.body.scrollHeight : 0,
    articleCount,
    sameAuthorArticleCount,
    bodyTextLength,
    recommendationVisible,
    navigatedAway,
    startingPath,
    endingPath
  });
})()
"""

SCROLL_TO_TOP_JS = r"""
(() => {
  window.scrollTo(0, 0);
  return JSON.stringify({
    href: location.href,
    title: document.title,
    scrollY: window.scrollY
  });
})()
"""

EXTRACT_LINK_PREVIEWS_JS = r"""
(() => {
  const scope =
    document.querySelector('[data-testid="primaryColumn"]') ||
    document.querySelector('main') ||
    document.body;

  const normalize = (value) => (value || '').replace(/\s+/g, ' ').trim();
  const isExternalHttpUrl = (value) => {
    if (!value) return false;
    try {
      const url = new URL(value, location.href);
      if (!/^https?:$/.test(url.protocol)) return false;
      return !/(^|\.)x\.com$/i.test(url.hostname) && !/(^|\.)twitter\.com$/i.test(url.hostname);
    } catch (error) {
      return false;
    }
  };

  const cards = [];
  const seen = new Set();
  const anchors = Array.from(scope.querySelectorAll('a[href]'));
  for (const anchor of anchors) {
    const href = anchor.href || '';
    if (!isExternalHttpUrl(href)) continue;

    const article = anchor.closest('article') || anchor.closest('div');
    const block = article || anchor.parentElement || anchor;
    const text = normalize(block.innerText || anchor.innerText || anchor.textContent || '');
    const image = block.querySelector('img');
    const imageUrl = image ? (image.src || image.getAttribute('src') || '') : '';
    const key = `${href}|${text.slice(0, 120)}`;
    if (seen.has(key)) continue;
    seen.add(key);

    cards.push({
      href,
      text,
      imageUrl,
      anchorText: normalize(anchor.innerText || anchor.textContent || '')
    });
  }

  if (cards.length === 0) {
    const firstArticle =
      scope.querySelector('article') ||
      scope.querySelector('[data-testid="tweet"]') ||
      scope;
    const articleText = normalize(firstArticle ? firstArticle.innerText || '' : '');
    const lines = articleText.split(/\n+/).map(line => normalize(line)).filter(Boolean);

    let host = '';
    for (const line of lines) {
      const match = line.match(/\bFrom\s+([a-z0-9.-]+\.[a-z]{2,})\b/i);
      if (match) {
        host = match[1].toLowerCase();
        break;
      }
    }

    if (host) {
      let title = '';
      for (const line of lines) {
        if (
          line.toLowerCase().includes(host) ||
          line.length < 8 ||
          /^from\s+/i.test(line)
        ) {
          continue;
        }
        if (
          line.includes(' - ') ||
          /github|gitlab|notion|youtube|medium|substack|huggingface|arxiv/i.test(line) ||
          /[A-Za-z0-9_.-]+\/[A-Za-z0-9_.-]+/.test(line)
        ) {
          title = line;
          break;
        }
      }

      cards.push({
        href: '',
        text: articleText,
        imageUrl: '',
        anchorText: title,
        fallbackHost: host,
        fallbackTitle: title
      });
    }
  }

  return JSON.stringify(cards.slice(0, 20));
})()
"""

SELECT_MAIN_CONTENT_JS = r"""
(() => {
  window.scrollTo(0, 0);
  const candidates = [
    document.querySelector('article'),
    document.querySelector('[data-testid="primaryColumn"]'),
    document.querySelector('main'),
    document.querySelector('[role="main"]'),
    document.body
  ].filter(Boolean);

  let root = candidates[0] || document.body;
  let bestLength = 0;
  for (const candidate of candidates) {
    const text = (candidate.innerText || "").trim();
    if (text.length > bestLength) {
      bestLength = text.length;
      root = candidate;
    }
  }

  const selection = window.getSelection();
  selection.removeAllRanges();
  const range = document.createRange();
  range.selectNodeContents(root);
  selection.addRange(range);
  return JSON.stringify({
    selectedTextLength: selection.toString().length,
    rootTag: root ? root.tagName : null,
    articleCount: document.querySelectorAll('article').length,
    bodyTextLength: (document.body && document.body.innerText ? document.body.innerText.length : 0)
  });
})()
"""


@dataclass
class ClipResult:
    tweet_id: str
    url: str
    status: str
    note_path: str | None
    clipped_at_utc: str
    detail: str
    link_previews: list[dict[str, Any]] | None = None


class MetaTagParser(HTMLParser):
    def __init__(self) -> None:
        super().__init__()
        self.meta: dict[str, str] = {}
        self.title: str = ""
        self._inside_title = False

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        attrs_map = {key.lower(): (value or "") for key, value in attrs}
        if tag.lower() == "meta":
            key = attrs_map.get("property") or attrs_map.get("name")
            content = attrs_map.get("content", "")
            if key and content and key not in self.meta:
                self.meta[key.lower()] = content
        elif tag.lower() == "title":
            self._inside_title = True

    def handle_endtag(self, tag: str) -> None:
        if tag.lower() == "title":
            self._inside_title = False

    def handle_data(self, data: str) -> None:
        if self._inside_title:
            self.title += data


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="用 Safari + Obsidian Web Clipper 自动剪藏 Twitter/X bookmarks。"
    )
    parser.add_argument(
        "--source",
        type=Path,
        default=DEFAULT_SOURCE,
        help=f"来源 JSON，默认 {DEFAULT_SOURCE}",
    )
    parser.add_argument(
        "--obsidian-dir",
        type=Path,
        default=DEFAULT_OBSIDIAN_DIR,
        help=f"Obsidian 目标目录，默认 {DEFAULT_OBSIDIAN_DIR}",
    )
    parser.add_argument(
        "--state-path",
        type=Path,
        default=DEFAULT_STATE_PATH,
        help=f"剪藏状态文件，默认 {DEFAULT_STATE_PATH}",
    )
    parser.add_argument(
        "--limit",
        type=int,
        default=0,
        help="本次最多处理多少条，0 表示不限制。",
    )
    parser.add_argument(
        "--clip-mode",
        choices=["quick", "popup", "pause"],
        default="quick",
        help="quick 用 Quick clip 热键；popup 打开 clipper 后按回车；pause 只展开页面，等待你手动保存。",
    )
    parser.add_argument(
        "--include-clipped",
        action="store_true",
        help="默认会跳过状态文件里已成功剪藏的条目；加上这个参数则重新处理。",
    )
    parser.add_argument(
        "--only-id",
        action="append",
        default=[],
        help="只处理指定 tweet id。可重复传入多次。",
    )
    parser.add_argument(
        "--only-url",
        action="append",
        default=[],
        help="只处理指定 tweet URL。可重复传入多次。",
    )
    parser.add_argument(
        "--oldest-first",
        action="store_true",
        help="按最早书签优先处理。默认按现有顺序处理。",
    )
    parser.add_argument(
        "--expand-rounds",
        type=int,
        default=18,
        help="每个页面最多执行多少轮展开/滚动。",
    )
    parser.add_argument(
        "--min-scroll-steps",
        type=int,
        default=3,
        help="在允许提前停止前，至少执行多少步真实向下滚动。默认 3。",
    )
    parser.add_argument(
        "--page-timeout",
        type=float,
        default=20.0,
        help="等待页面初次加载完成的超时时间（秒）。",
    )
    parser.add_argument(
        "--clip-timeout",
        type=float,
        default=20.0,
        help="等待新 Markdown 文件出现的超时时间（秒）。",
    )
    parser.add_argument(
        "--tab-mode",
        choices=["new", "reuse"],
        default="reuse",
        help="new 为每条书签新建标签页；reuse 为复用当前标签页连续处理。默认 reuse。",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="只列出将处理的条目，不打开 Safari。",
    )
    return parser.parse_args()


def load_records(path: Path) -> list[dict[str, Any]]:
    payload = load_json(path.expanduser())
    if not isinstance(payload, list):
        raise RuntimeError(f"来源文件不是数组：{path}")
    return payload


def load_state(path: Path) -> dict[str, Any]:
    path = path.expanduser()
    if not path.exists():
        return {"items": {}}
    payload = load_json(path)
    if not isinstance(payload, dict):
        return {"items": {}}
    payload.setdefault("items", {})
    return payload


def save_state(path: Path, state: dict[str, Any]) -> None:
    state["updatedAtUTC"] = datetime.now(timezone.utc).isoformat()
    write_json(path.expanduser(), state)


def run_applescript(script: str, *args: str) -> str:
    with tempfile.NamedTemporaryFile("w", suffix=".applescript", delete=False, encoding="utf-8") as handle:
        handle.write(script)
        script_path = Path(handle.name)

    try:
        result = subprocess.run(
            ["osascript", str(script_path), *args],
            capture_output=True,
            text=True,
            check=False,
        )
    finally:
        script_path.unlink(missing_ok=True)

    if result.returncode != 0:
        stderr = result.stderr.strip() or result.stdout.strip() or "Unknown osascript failure"
        raise RuntimeError(stderr)
    return result.stdout.strip()


def eval_safari_js(js_code: str) -> Any:
    try:
        output = run_applescript(EVAL_JS_SCRIPT, js_code)
    except RuntimeError as exc:
        message = str(exc)
        if "Allow JavaScript from Apple Events" in message:
            raise RuntimeError(
                "Safari 未开启“Allow JavaScript from Apple Events”。"
                "请打开 Safari -> Settings -> Advanced -> Show features for web developers，"
                "然后在 Developer 菜单里启用 “Allow JavaScript from Apple Events”。"
            ) from exc
        raise
    if not output:
        return None
    return json.loads(output)


def wait_for_page(url: str, timeout_seconds: float) -> dict[str, Any]:
    deadline = time.time() + timeout_seconds
    while time.time() < deadline:
        state = eval_safari_js(GET_PAGE_STATE_JS)
        if isinstance(state, dict):
            href = str(state.get("href") or "")
            ready = str(state.get("readyState") or "")
            if href.startswith(url.split("?", 1)[0]) and ready in {"interactive", "complete"}:
                return state
        time.sleep(0.5)
    raise RuntimeError(f"页面加载超时：{url}")


def expand_page(rounds: int, min_scroll_steps: int) -> dict[str, Any]:
    stable_rounds = 0
    last_height = 0
    last_article_count = 0
    last_same_author_article_count = 0
    last_body_text_length = 0
    last_scroll_y = 0
    actual_scroll_steps = 0
    last_state: dict[str, Any] = {}

    for _ in range(rounds):
        state = eval_safari_js(EXPAND_AND_SCROLL_JS)
        if not isinstance(state, dict):
            time.sleep(0.8)
            continue

        current_height = int(state.get("scrollHeight") or 0)
        clicked = int(state.get("clicked") or 0)
        current_article_count = int(state.get("articleCount") or 0)
        current_same_author_article_count = int(state.get("sameAuthorArticleCount") or 0)
        current_body_text_length = int(state.get("bodyTextLength") or 0)
        current_scroll_y = int(state.get("scrollY") or 0)
        recommendation_visible = bool(state.get("recommendationVisible"))
        navigated_away = bool(state.get("navigatedAway"))

        if current_scroll_y > last_scroll_y:
            actual_scroll_steps += 1

        changed = any(
            [
                current_height > last_height,
                current_article_count > last_article_count,
                current_same_author_article_count > last_same_author_article_count,
                current_body_text_length > last_body_text_length,
                current_scroll_y > last_scroll_y,
                clicked > 0,
            ]
        )

        if not changed:
            stable_rounds += 1
        else:
            stable_rounds = 0

        last_height = max(last_height, current_height)
        last_article_count = max(last_article_count, current_article_count)
        last_same_author_article_count = max(
            last_same_author_article_count,
            current_same_author_article_count,
        )
        last_body_text_length = max(last_body_text_length, current_body_text_length)
        last_scroll_y = max(last_scroll_y, current_scroll_y)
        last_state = state
        time.sleep(0.8)

        if navigated_away:
            break
        if recommendation_visible and clicked == 0 and actual_scroll_steps >= min_scroll_steps:
            break
        if stable_rounds >= 3 and actual_scroll_steps >= min_scroll_steps:
            break

    return last_state


def scroll_page_to_top() -> dict[str, Any]:
    payload = eval_safari_js(SCROLL_TO_TOP_JS)
    if isinstance(payload, dict):
        return payload
    return {}


def select_page_content() -> dict[str, Any]:
    payload = eval_safari_js(SELECT_MAIN_CONTENT_JS)
    if not isinstance(payload, dict):
        raise RuntimeError("无法选中页面内容")
    return payload


def extract_link_previews() -> list[dict[str, Any]]:
    payload = eval_safari_js(EXTRACT_LINK_PREVIEWS_JS)
    if isinstance(payload, list):
        return payload
    return []


def trigger_clipper(mode: str) -> None:
    try:
        if mode == "quick":
            run_applescript(HOTKEY_SCRIPT, "quick")
            return
        if mode == "popup":
            run_applescript(HOTKEY_SCRIPT, "open")
            time.sleep(1.2)
            run_applescript(HOTKEY_SCRIPT, "enter")
            return
    except RuntimeError as exc:
        message = str(exc)
        if "不允许发送按键" in message or "not allowed to send keystrokes" in message.lower():
            raise RuntimeError(
                "macOS 未授权脚本发送按键。请到 "
                "System Settings -> Privacy & Security -> Accessibility，"
                "为你当前运行命令的终端（以及必要时的 osascript）开启权限。"
            ) from exc
        raise
    if mode == "pause":
        return
    raise ValueError(f"Unsupported clip mode: {mode}")


def close_current_tab() -> None:
    run_applescript(CLOSE_TAB_SCRIPT)


def snapshot_markdown_files(root: Path) -> dict[str, float]:
    files: dict[str, float] = {}
    if not root.exists():
        return files
    for path in root.rglob("*.md"):
        try:
            files[str(path)] = path.stat().st_mtime
        except FileNotFoundError:
            continue
    return files


def wait_for_new_note(root: Path, before: dict[str, float], timeout_seconds: float) -> Path | None:
    deadline = time.time() + timeout_seconds
    while time.time() < deadline:
        after = snapshot_markdown_files(root)
        candidates: list[tuple[float, Path]] = []
        for path_str, mtime in after.items():
            if mtime > before.get(path_str, 0):
                candidates.append((mtime, Path(path_str)))
        if candidates:
            candidates.sort(key=lambda item: item[0], reverse=True)
            return candidates[0][1]
        time.sleep(0.75)
    return None


def detect_new_note(root: Path, before: dict[str, float]) -> Path | None:
    after = snapshot_markdown_files(root)
    candidates: list[tuple[float, Path]] = []
    for path_str, mtime in after.items():
        if mtime > before.get(path_str, 0):
            candidates.append((mtime, Path(path_str)))
    if not candidates:
        return None
    candidates.sort(key=lambda item: item[0], reverse=True)
    return candidates[0][1]


def resolve_url_metadata(url: str, timeout_seconds: float = 12.0) -> dict[str, Any]:
    headers = {
        "User-Agent": (
            "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
            "AppleWebKit/537.36 (KHTML, like Gecko) "
            "Chrome/136.0.0.0 Safari/537.36"
        )
    }
    request = Request(url, headers=headers)

    try:
        with urlopen(request, timeout=timeout_seconds) as response:
            resolved_url = response.geturl()
            content_type = response.headers.get("Content-Type", "")
            raw = response.read(512_000)
    except (HTTPError, URLError, TimeoutError, ValueError):
        return {
            "resolvedUrl": url,
            "title": "",
            "description": "",
            "image": "",
        }

    text = raw.decode("utf-8", errors="replace")
    parser = MetaTagParser()
    parser.feed(text)

    def first_meta(*keys: str) -> str:
        for key in keys:
            value = parser.meta.get(key.lower(), "").strip()
            if value:
                return unescape(value)
        return ""

    title = first_meta("og:title", "twitter:title") or unescape(parser.title.strip())
    description = first_meta(
        "og:description",
        "twitter:description",
        "description",
    )
    image = first_meta("og:image", "twitter:image")

    if "text/html" not in content_type and not title:
        title = urlparse(resolved_url).path.rsplit("/", 1)[-1]

    return {
        "resolvedUrl": resolved_url,
        "title": title.strip(),
        "description": description.strip(),
        "image": image.strip(),
    }


def enrich_link_previews(link_previews: list[dict[str, Any]]) -> list[dict[str, Any]]:
    enriched: list[dict[str, Any]] = []
    seen_urls: set[str] = set()

    for item in link_previews:
        href = str(item.get("href") or "").strip()
        dedupe_key = href or f"fallback:{item.get('fallbackHost','')}:{item.get('fallbackTitle','')}"
        if not dedupe_key or dedupe_key in seen_urls:
            continue
        seen_urls.add(dedupe_key)

        merged = dict(item)
        if href:
            metadata = resolve_url_metadata(href)
            merged.update(metadata)
        else:
            merged.update(
                {
                    "resolvedUrl": "",
                    "title": str(item.get("fallbackTitle") or item.get("anchorText") or "").strip(),
                    "description": "",
                    "image": "",
                }
            )
        enriched.append(merged)

    return enriched


def format_link_preview_block(link_previews: list[dict[str, Any]]) -> str:
    lines = [
        "",
        "## 附加链接卡片信息",
        "",
        "> 该部分由自动化脚本从 X 页面可见的外链预览中补采，弥补 Web Clipper 对卡片保存不完整的问题。",
        "",
    ]

    for index, item in enumerate(link_previews, start=1):
        href = str(item.get("href") or "").strip()
        fallback_host = str(item.get("fallbackHost") or "").strip()
        resolved_url = str(item.get("resolvedUrl") or href).strip()
        host = urlparse(resolved_url).netloc or urlparse(href).netloc or fallback_host
        title = str(item.get("title") or "").strip()
        description = str(item.get("description") or "").strip()
        text = str(item.get("text") or item.get("anchorText") or "").strip()
        image_url = str(item.get("image") or item.get("imageUrl") or "").strip()
        lines.append(f"### 卡片 {index}")
        lines.append("")
        if href:
            lines.append(f"- 原始链接: {href}")
        if resolved_url and href and resolved_url != href:
            lines.append(f"- 解析后链接: {resolved_url}")
        if host:
            lines.append(f"- 域名: {host}")
        if title:
            lines.append(f"- 标题: {title}")
        if description:
            lines.append(f"- 描述: {description}")
        if text:
            lines.append(f"- 可见文本: {text}")
        if image_url:
            lines.append(f"- 图片: ![]({image_url})")
        lines.append("")

    return "\n".join(lines).rstrip() + "\n"


def append_link_previews_to_note(note_path: Path, link_previews: list[dict[str, Any]]) -> bool:
    if not link_previews or not note_path.exists():
        return False

    original = note_path.read_text(encoding="utf-8")
    marker = "## 附加链接卡片信息"
    if marker in original:
        return False

    block = format_link_preview_block(link_previews)
    note_path.write_text(original.rstrip() + "\n\n" + block, encoding="utf-8")
    return True


def wait_for_manual_clip_and_confirmation(
    note_root: Path,
    before: dict[str, float],
    link_previews: list[dict[str, Any]],
) -> tuple[Path | None, bool]:
    print("页面已展开并暂停。请你现在手动使用 Web Clipper 保存。")
    print("检测到新笔记后我会立即补充链接卡片信息；确认无误后请在终端按回车继续。")

    detected_note: Path | None = None
    appended = False
    notified_note = False

    while True:
        if detected_note is None:
            detected_note = detect_new_note(note_root, before)
            if detected_note is not None:
                print(f"  已检测到新笔记：{detected_note}")
                notified_note = True

        if detected_note is not None and link_previews and not appended:
            appended = append_link_previews_to_note(detected_note, link_previews)
            if appended:
                print(f"  已即时补充链接卡片信息：{len(link_previews)} 条")

        ready, _, _ = select.select([sys.stdin], [], [], 0.5)
        if ready:
            sys.stdin.readline()
            return detected_note, appended

        if detected_note is not None and not notified_note:
            print(f"  已检测到新笔记：{detected_note}")
            notified_note = True


def open_url_in_safari(url: str, tab_mode: str) -> None:
    run_applescript(OPEN_URL_SCRIPT, url, tab_mode)


def build_candidates(
    records: list[dict[str, Any]],
    state: dict[str, Any],
    *,
    include_clipped: bool,
    only_ids: set[str],
    oldest_first: bool,
    limit: int,
) -> list[dict[str, Any]]:
    items_state = state.get("items", {})
    candidates: list[dict[str, Any]] = []
    iterable = list(records)
    if oldest_first:
        iterable = list(reversed(iterable))

    for item in iterable:
        tweet_id = str(item.get("id") or "")
        tweet = item.get("tweet") or {}
        if not tweet_id or not tweet:
            continue

        if only_ids and tweet_id not in only_ids:
            continue

        if not include_clipped:
            item_state = items_state.get(tweet_id) or {}
            if item_state.get("status") == "clipped":
                continue

        candidates.append(item)
        if limit > 0 and len(candidates) >= limit:
            break

    return candidates


def normalize_only_ids(only_ids: list[str], only_urls: list[str]) -> set[str]:
    result = {item.strip() for item in only_ids if item.strip()}
    for raw_url in only_urls:
        value = raw_url.strip()
        if not value:
            continue
        if "/status/" not in value:
            raise RuntimeError(f"无法从 URL 提取 tweet id: {value}")
        tweet_id = value.rstrip("/").split("/status/")[-1].split("?", 1)[0].split("#", 1)[0]
        if not tweet_id.isdigit():
            raise RuntimeError(f"无法从 URL 提取合法 tweet id: {value}")
        result.add(tweet_id)
    return result


def clip_one(item: dict[str, Any], args: argparse.Namespace) -> ClipResult:
    tweet_id = str(item["id"])
    tweet = item["tweet"]
    url = build_tweet_url(tweet)

    before = snapshot_markdown_files(args.obsidian_dir)
    started_at = datetime.now(timezone.utc).isoformat()

    open_url_in_safari(url, args.tab_mode)
    wait_for_page(url, args.page_timeout)
    expand_page(args.expand_rounds, max(args.min_scroll_steps, 0))
    scroll_page_to_top()
    link_previews = enrich_link_previews(extract_link_previews())

    if args.clip_mode != "pause":
        selection = select_page_content()
        selected_length = int(selection.get("selectedTextLength") or 0)
        if selected_length <= 0:
            print(
                "  提示：页面选区为空，继续按整页模式触发 Web Clipper。"
            )

    if args.clip_mode == "pause":
        note_path, appended_during_pause = wait_for_manual_clip_and_confirmation(
            args.obsidian_dir,
            before,
            link_previews,
        )
    else:
        appended_during_pause = False
        trigger_clipper(args.clip_mode)
        note_path = wait_for_new_note(args.obsidian_dir, before, args.clip_timeout)
    if args.tab_mode == "new":
        close_current_tab()

    if note_path is None:
        detail = "未在目标目录观察到新的 Markdown 文件；请检查 Web Clipper 模板/文件夹配置。"
        return ClipResult(
            tweet_id=tweet_id,
            url=url,
            status="pending_verification",
            note_path=None,
            clipped_at_utc=started_at,
            detail=detail,
            link_previews=link_previews,
        )

    return ClipResult(
        tweet_id=tweet_id,
        url=url,
        status="clipped",
        note_path=str(note_path),
        clipped_at_utc=started_at,
        detail="ok",
        link_previews=[] if appended_during_pause else link_previews,
    )


def main() -> int:
    args = parse_args()
    args.source = args.source.expanduser()
    args.obsidian_dir = args.obsidian_dir.expanduser()
    args.state_path = args.state_path.expanduser()

    if not args.source.exists():
        raise SystemExit(f"来源文件不存在：{args.source}")
    if not args.obsidian_dir.exists():
        raise SystemExit(f"Obsidian 目标目录不存在：{args.obsidian_dir}")

    records = load_records(args.source)
    state = load_state(args.state_path)
    only_ids = normalize_only_ids(args.only_id, args.only_url)
    candidates = build_candidates(
        records,
        state,
        include_clipped=args.include_clipped,
        only_ids=only_ids,
        oldest_first=args.oldest_first,
        limit=max(args.limit, 0),
    )

    if not candidates:
        print("没有需要剪藏的条目。")
        return 0

    print(f"待剪藏条目：{len(candidates)}")
    print(f"来源文件：{args.source}")
    print(f"Obsidian 目录：{args.obsidian_dir}")
    print(f"模式：{args.clip_mode}")
    print(f"标签页模式：{args.tab_mode}")
    if only_ids:
        print(f"定点处理 tweet id：{', '.join(sorted(only_ids))}")

    if args.dry_run:
        for item in candidates[:20]:
            tweet = item["tweet"]
            print(f"- {item['id']} {build_tweet_url(tweet)}")
        if len(candidates) > 20:
            print(f"... 其余 {len(candidates) - 20} 条未显示")
        return 0

    items_state = state.setdefault("items", {})

    for index, item in enumerate(candidates, start=1):
        tweet_id = str(item["id"])
        url = build_tweet_url(item["tweet"])
        print(f"[{index}/{len(candidates)}] {tweet_id} {url}")
        try:
            result = clip_one(item, args)
        except KeyboardInterrupt:
            print("用户中断。")
            save_state(args.state_path, state)
            return 130
        except Exception as exc:  # noqa: BLE001
            items_state[tweet_id] = {
                "url": url,
                "status": "failed",
                "detail": str(exc),
                "updatedAtUTC": datetime.now(timezone.utc).isoformat(),
            }
            print(f"  失败：{exc}")
            save_state(args.state_path, state)
            continue

        items_state[tweet_id] = {
            "url": result.url,
            "status": result.status,
            "detail": result.detail,
            "notePath": result.note_path,
            "updatedAtUTC": result.clipped_at_utc,
            "linkPreviewCount": len(result.link_previews or []),
        }
        if result.note_path and result.link_previews:
            appended = append_link_previews_to_note(Path(result.note_path), result.link_previews)
            if appended:
                print(f"  已补充链接卡片信息：{len(result.link_previews)} 条")
        print(f"  状态：{result.status}")
        if result.note_path:
            print(f"  文件：{result.note_path}")
        save_state(args.state_path, state)

    print(f"状态文件已更新：{args.state_path}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
