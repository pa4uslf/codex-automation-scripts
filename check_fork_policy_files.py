#!/usr/bin/env python3

from __future__ import annotations

import argparse
import difflib
import json
import os
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any


DEFAULT_PATH_GROUPS: list[tuple[str, list[str]]] = [
    ("LICENSE", ["LICENSE", "LICENSE.md", "LICENSE.txt"]),
    ("COPYING", ["COPYING", "COPYING.md", "COPYING.txt"]),
    ("NOTICE", ["NOTICE", "NOTICE.md", "NOTICE.txt"]),
    ("README", ["README.md", "README", "README.rst", "README.txt"]),
]
DEFAULT_OUTPUT = Path("~/codex/fork_policy_report.md").expanduser()
API_BASE = "https://api.github.com"


@dataclass
class FileState:
    label: str
    path: str | None
    sha: str | None
    html_url: str | None
    status: str
    size: int | None = None


class GitHubClient:
    def __init__(self, token: str | None = None, pause_seconds: float = 0.0) -> None:
        self._token = token
        self._pause_seconds = max(pause_seconds, 0.0)
        self._root_contents_cache: dict[tuple[str, str], dict[str, dict[str, Any]]] = {}
        self._text_cache: dict[tuple[str, str, str], str | None] = {}

    def get_json(self, url: str) -> tuple[Any, dict[str, str]]:
        request = urllib.request.Request(
            url,
            headers=self._headers(),
        )
        try:
            with urllib.request.urlopen(request, timeout=20) as response:
                payload = json.loads(response.read().decode("utf-8"))
                headers = {k.lower(): v for k, v in response.headers.items()}
        except urllib.error.HTTPError as exc:
            body = exc.read().decode("utf-8", errors="replace")
            if exc.code == 404:
                return None, {}
            if exc.code == 403 and "rate limit exceeded" in body.lower():
                reset_hint = ""
                reset_at = exc.headers.get("X-RateLimit-Reset")
                if reset_at and reset_at.isdigit():
                    reset_time = datetime.fromtimestamp(int(reset_at), tz=timezone.utc).isoformat()
                    reset_hint = f" 限流重置时间(UTC)：{reset_time}。"
                raise RuntimeError(
                    "GitHub API 已触发匿名限流。"
                    "请设置 GITHUB_TOKEN 或 GH_TOKEN 后重试。"
                    f"{reset_hint}"
                ) from exc
            raise RuntimeError(f"GitHub API {exc.code} {url}: {body}") from exc
        except urllib.error.URLError as exc:
            raise RuntimeError(f"GitHub API 请求失败 {url}: {exc}") from exc

        if self._pause_seconds > 0:
            time.sleep(self._pause_seconds)
        return payload, headers

    def _headers(self) -> dict[str, str]:
        headers = {
            "Accept": "application/vnd.github+json",
            "X-GitHub-Api-Version": "2022-11-28",
            "User-Agent": "fork-policy-checker",
        }
        if self._token:
            headers["Authorization"] = f"Bearer {self._token}"
        return headers

    def get_root_contents(self, full_name: str, branch: str) -> dict[str, dict[str, Any]]:
        cache_key = (full_name, branch)
        cached = self._root_contents_cache.get(cache_key)
        if cached is not None:
            return cached

        payload, _ = self.get_json(
            f"{API_BASE}/repos/{full_name}/contents?ref={urllib.parse.quote(branch)}"
        )
        items: dict[str, dict[str, Any]] = {}
        if isinstance(payload, list):
            for entry in payload:
                if not isinstance(entry, dict):
                    continue
                path = str(entry.get("path") or "")
                if path:
                    items[path] = entry
        self._root_contents_cache[cache_key] = items
        return items

    def get_file_text(self, full_name: str, branch: str, path: str) -> str | None:
        cache_key = (full_name, branch, path)
        if cache_key in self._text_cache:
            return self._text_cache[cache_key]

        encoded_path = "/".join(urllib.parse.quote(part) for part in path.split("/"))
        payload, _ = self.get_json(
            f"{API_BASE}/repos/{full_name}/contents/{encoded_path}?ref={urllib.parse.quote(branch)}"
        )
        if not isinstance(payload, dict) or payload.get("type") != "file":
            self._text_cache[cache_key] = None
            return None

        download_url = payload.get("download_url")
        if not download_url:
            self._text_cache[cache_key] = None
            return None

        request = urllib.request.Request(
            str(download_url),
            headers=self._headers(),
        )
        try:
            with urllib.request.urlopen(request, timeout=20) as response:
                text = response.read().decode("utf-8", errors="replace")
        except urllib.error.HTTPError as exc:
            body = exc.read().decode("utf-8", errors="replace")
            raise RuntimeError(f"GitHub raw 文件读取失败 {download_url}: {exc.code} {body}") from exc
        except urllib.error.URLError as exc:
            raise RuntimeError(f"GitHub raw 文件请求失败 {download_url}: {exc}") from exc

        if self._pause_seconds > 0:
            time.sleep(self._pause_seconds)
        self._text_cache[cache_key] = text
        return text


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="检查 GitHub fork 仓库与上游在 LICENSE/COPYING/NOTICE/README 等关键文件上的漂移。",
    )
    parser.add_argument(
        "--user",
        default=None,
        help="GitHub 用户名。传入后会自动扫描该用户的公开仓库。",
    )
    parser.add_argument(
        "--repo",
        action="append",
        default=[],
        help="单独检查某个仓库，格式 owner/name。可重复传入。",
    )
    parser.add_argument(
        "--include-non-forks",
        action="store_true",
        help="默认只检查 fork；加上后也会在报告里列出非 fork 仓库。",
    )
    parser.add_argument(
        "--output",
        type=Path,
        default=DEFAULT_OUTPUT,
        help=f"输出 Markdown 报告路径，默认 {DEFAULT_OUTPUT}",
    )
    parser.add_argument(
        "--pause-seconds",
        type=float,
        default=0.0,
        help="每次 API 请求后的额外暂停，默认 0。",
    )
    return parser.parse_args()


def resolve_token() -> str | None:
    token = os.environ.get("GITHUB_TOKEN") or os.environ.get("GH_TOKEN")
    if token:
        return token

    try:
        result = subprocess.run(
            ["gh", "auth", "token"],
            capture_output=True,
            text=True,
            check=False,
        )
    except FileNotFoundError:
        return None

    if result.returncode != 0:
        return None

    token = result.stdout.strip()
    return token or None


def list_user_repos(client: GitHubClient, user: str) -> list[dict[str, Any]]:
    repos: list[dict[str, Any]] = []
    page = 1
    while True:
        url = f"{API_BASE}/users/{urllib.parse.quote(user)}/repos?per_page=100&page={page}&sort=updated"
        payload, _ = client.get_json(url)
        if payload is None:
            break
        if not isinstance(payload, list):
            raise RuntimeError(f"获取仓库列表失败：{url}")
        if not payload:
            break
        repos.extend(payload)
        if len(payload) < 100:
            break
        page += 1
    return repos


def get_repo_info(client: GitHubClient, full_name: str) -> dict[str, Any]:
    payload, _ = client.get_json(f"{API_BASE}/repos/{full_name}")
    if not isinstance(payload, dict):
        raise RuntimeError(f"仓库不存在或无法读取：{full_name}")
    return payload


def resolve_file_state(
    client: GitHubClient,
    full_name: str,
    branch: str,
    label: str,
    candidates: list[str],
) -> FileState:
    root_items = client.get_root_contents(full_name, branch)
    for candidate in candidates:
        payload = root_items.get(candidate)
        if isinstance(payload, dict) and payload.get("type") == "file":
            return FileState(
                label=label,
                path=str(payload.get("path") or candidate),
                sha=str(payload.get("sha") or ""),
                html_url=str(payload.get("html_url") or ""),
                status="present",
                size=int(payload.get("size") or 0),
            )
    return FileState(
        label=label,
        path=None,
        sha=None,
        html_url=None,
        status="missing",
        size=None,
    )


def compare_states(fork_state: FileState, upstream_state: FileState) -> str:
    if fork_state.status == "missing" and upstream_state.status == "missing":
        return "missing_both"
    if fork_state.status == "missing" and upstream_state.status == "present":
        return "missing_in_fork"
    if fork_state.status == "present" and upstream_state.status == "missing":
        if (fork_state.size or 0) == 0:
            return "empty_in_fork"
        return "fork_only"
    if fork_state.sha == upstream_state.sha:
        return "in_sync"
    if (fork_state.size or 0) == 0 and (upstream_state.size or 0) > 0:
        return "empty_in_fork"
    return "drifted"


def classify_risk(result: dict[str, Any]) -> str:
    if not result.get("fork"):
        return "non_fork"
    if not result.get("parent"):
        return "fork_without_parent"

    files = result.get("files") or []
    by_label = {item["label"]: item for item in files}
    license_cmp = (by_label.get("LICENSE") or {}).get("comparison")
    copying_cmp = (by_label.get("COPYING") or {}).get("comparison")
    notice_cmp = (by_label.get("NOTICE") or {}).get("comparison")
    readme_cmp = (by_label.get("README") or {}).get("comparison")

    policy_comparisons = [license_cmp, copying_cmp, notice_cmp]
    if any(cmp in {"drifted", "fork_only", "missing_in_fork", "empty_in_fork"} for cmp in policy_comparisons):
        return "policy_file_changed"

    if all(cmp == "missing_both" for cmp in policy_comparisons):
        if readme_cmp == "drifted":
            return "readme_only_drift_no_policy_files"
        return "no_policy_files"

    if readme_cmp == "drifted":
        return "readme_only_drift"

    if result.get("summary") == "in_sync":
        return "in_sync"

    return "manual_review"


def recommend_action(result: dict[str, Any]) -> str:
    risk = result.get("risk")
    if risk == "in_sync":
        return "no_action"
    if risk == "readme_only_drift":
        return "optional_sync_readme"
    if risk == "readme_only_drift_no_policy_files":
        return "optional_sync_readme"
    if risk == "no_policy_files":
        return "document_license_status"
    if risk == "fork_without_parent":
        return "manual_review"
    if risk != "policy_file_changed":
        return "manual_review"

    files = result.get("files") or []
    policy_items = [
        item for item in files
        if item.get("label") in {"LICENSE", "COPYING", "NOTICE"}
    ]

    comparisons = {item["label"]: item["comparison"] for item in policy_items}
    if any(value == "empty_in_fork" for value in comparisons.values()):
        return "delete_empty_policy_file"
    if any(value == "fork_only" for value in comparisons.values()):
        return "remove_local_policy_file"
    if any(value == "missing_in_fork" for value in comparisons.values()):
        return "restore_from_upstream"
    if any(value == "drifted" for value in comparisons.values()):
        return "sync_upstream_policy_file"
    return "manual_review"


def build_repo_targets(args: argparse.Namespace, client: GitHubClient) -> list[dict[str, Any]]:
    repo_map: dict[str, dict[str, Any]] = {}

    for full_name in args.repo:
        info = get_repo_info(client, full_name)
        repo_map[str(info["full_name"])] = info

    if args.user:
        for repo in list_user_repos(client, args.user):
            full_name = str(repo.get("full_name") or "")
            if full_name:
                repo_map.setdefault(full_name, repo)

    repos = sorted(repo_map.values(), key=lambda item: str(item.get("full_name") or "").lower())
    if not args.include_non_forks:
        repos = [repo for repo in repos if bool(repo.get("fork"))]
    return repos


def check_repo(
    client: GitHubClient,
    repo_info: dict[str, Any],
) -> dict[str, Any]:
    full_name = str(repo_info["full_name"])
    fork = bool(repo_info.get("fork"))
    default_branch = str(repo_info.get("default_branch") or "main")
    license_info = repo_info.get("license") or {}

    result: dict[str, Any] = {
        "full_name": full_name,
        "html_url": repo_info.get("html_url"),
        "fork": fork,
        "archived": bool(repo_info.get("archived")),
        "license": license_info.get("spdx_id") or license_info.get("name") or "NONE",
        "files": [],
        "summary": "non_fork",
        "parent": None,
    }

    if not fork:
        return result

    parent = repo_info.get("parent")
    if not isinstance(parent, dict):
        upstream_info = get_repo_info(client, full_name)
        parent = upstream_info.get("parent")

    if not isinstance(parent, dict):
        result["summary"] = "fork_without_parent"
        return result

    parent_full_name = str(parent["full_name"])
    parent_default_branch = str(parent.get("default_branch") or "main")
    parent_license = parent.get("license") or {}
    result["parent"] = {
        "full_name": parent_full_name,
        "html_url": parent.get("html_url"),
        "archived": bool(parent.get("archived")),
        "license": parent_license.get("spdx_id") or parent_license.get("name") or "NONE",
    }

    statuses: list[str] = []
    for label, candidates in DEFAULT_PATH_GROUPS:
        fork_state = resolve_file_state(client, full_name, default_branch, label, candidates)
        upstream_state = resolve_file_state(client, parent_full_name, parent_default_branch, label, candidates)
        comparison = compare_states(fork_state, upstream_state)
        statuses.append(comparison)
        result["files"].append(
            {
                "label": label,
                "fork": fork_state.__dict__,
                "upstream": upstream_state.__dict__,
                "comparison": comparison,
            }
        )

    if any(status == "drifted" for status in statuses):
        result["summary"] = "drifted"
    elif any(status == "missing_in_fork" for status in statuses):
        result["summary"] = "missing_in_fork"
    elif any(status == "fork_only" for status in statuses):
        result["summary"] = "fork_only"
    elif all(status in {"missing_both", "in_sync"} for status in statuses):
        result["summary"] = "in_sync"
    else:
        result["summary"] = "mixed"

    return result


def render_report(results: list[dict[str, Any]], args: argparse.Namespace) -> str:
    generated_at = datetime.now(timezone.utc).isoformat()
    counts: dict[str, int] = {}
    risk_counts: dict[str, int] = {}
    for item in results:
        counts[item["summary"]] = counts.get(item["summary"], 0) + 1
        risk = classify_risk(item)
        item["risk"] = risk
        item["recommendation"] = recommend_action(item)
        risk_counts[risk] = risk_counts.get(risk, 0) + 1

    lines = [
        "# Fork Policy File Drift Report",
        "",
        f"- Generated at (UTC): {generated_at}",
        f"- User scope: {args.user or 'manual repo list'}",
        f"- Repositories checked: {len(results)}",
        "",
        "## Summary",
        "",
    ]
    for key in sorted(counts):
        lines.append(f"- {key}: {counts[key]}")
    lines.extend(
        [
            "",
            "## Risk Classes",
            "",
        ]
    )
    for key in sorted(risk_counts):
        lines.append(f"- {key}: {risk_counts[key]}")
    lines.extend(
        [
            "",
            "## Repository Status",
            "",
            "| Repository | Risk | Recommendation | Summary | Fork License | Upstream | Upstream License | Upstream Archived |",
            "| --- | --- | --- | --- | --- | --- | --- | --- |",
        ]
    )

    for item in results:
        parent = item.get("parent") or {}
        lines.append(
            "| {repo} | {risk} | {recommendation} | {summary} | {license} | {upstream} | {up_license} | {archived} |".format(
                repo=item["full_name"],
                risk=item["risk"],
                recommendation=item["recommendation"],
                summary=item["summary"],
                license=item["license"],
                upstream=parent.get("full_name", "-"),
                up_license=parent.get("license", "-"),
                archived="yes" if parent.get("archived") else "no",
            )
        )

    for item in results:
        lines.extend(
            [
                "",
                f"## {item['full_name']}",
                "",
                f"- URL: {item.get('html_url') or ''}",
                f"- Fork: {'yes' if item.get('fork') else 'no'}",
                f"- Archived: {'yes' if item.get('archived') else 'no'}",
                f"- License: {item.get('license')}",
                f"- Summary: {item.get('summary')}",
                f"- Risk: {item.get('risk')}",
                f"- Recommendation: {item.get('recommendation')}",
            ]
        )
        parent = item.get("parent")
        if parent:
            lines.extend(
                [
                    f"- Upstream: {parent.get('full_name')}",
                    f"- Upstream URL: {parent.get('html_url')}",
                    f"- Upstream archived: {'yes' if parent.get('archived') else 'no'}",
                    f"- Upstream license: {parent.get('license')}",
                ]
            )

        if item.get("files"):
            lines.extend(
                [
                    "",
                    "| File Group | Comparison | Fork Path | Upstream Path |",
                    "| --- | --- | --- | --- |",
                ]
            )
            for file_item in item["files"]:
                lines.append(
                    "| {label} | {comparison} | {fork_path} | {up_path} |".format(
                        label=file_item["label"],
                        comparison=file_item["comparison"],
                        fork_path=file_item["fork"]["path"] or "-",
                        up_path=file_item["upstream"]["path"] or "-",
                    )
                )

    return "\n".join(lines).strip() + "\n"


def build_policy_diff_report(client: GitHubClient, results: list[dict[str, Any]]) -> str:
    generated_at = datetime.now(timezone.utc).isoformat()
    lines = [
        "# Fork Policy File Diff Report",
        "",
        f"- Generated at (UTC): {generated_at}",
        "",
    ]

    has_section = False
    for item in results:
        if item.get("risk") != "policy_file_changed":
            continue
        parent = item.get("parent") or {}
        if not parent:
            continue

        fork_branch = item.get("default_branch") or "main"
        upstream_branch = parent.get("default_branch") or "main"
        file_items = item.get("files") or []

        repo_header_emitted = False
        for file_item in file_items:
            comparison = file_item.get("comparison")
            label = file_item.get("label")
            if comparison not in {"drifted", "fork_only", "missing_in_fork"}:
                continue
            if label not in {"LICENSE", "COPYING", "NOTICE"}:
                continue

            if not repo_header_emitted:
                has_section = True
                lines.extend(
                    [
                    f"## {item['full_name']}",
                    "",
                    f"- Upstream: {parent.get('full_name')}",
                    f"- Risk: {item.get('risk')}",
                    f"- Recommendation: {item.get('recommendation')}",
                    "",
                ]
            )
                repo_header_emitted = True

            fork_path = file_item["fork"].get("path")
            upstream_path = file_item["upstream"].get("path")
            lines.extend(
                [
                    f"### {label}",
                    "",
                    f"- Comparison: {comparison}",
                    f"- Fork path: {fork_path or '-'}",
                    f"- Upstream path: {upstream_path or '-'}",
                ]
            )

            if comparison == "fork_only":
                lines.extend(
                    [
                        "- Note: 你的 fork 有该文件，而上游没有。",
                        "",
                    ]
                )
                continue

            if comparison == "empty_in_fork":
                lines.extend(
                    [
                        "- Note: 你的 fork 里该文件存在，但内容为空；通常应删除空文件或恢复上游版本。",
                        "",
                    ]
                )
                continue

            if comparison == "missing_in_fork":
                lines.extend(
                    [
                        "- Note: 上游有该文件，但你的 fork 缺失。",
                        "",
                    ]
                )
                continue

            fork_text = client.get_file_text(item["full_name"], fork_branch, str(fork_path)) if fork_path else None
            upstream_text = (
                client.get_file_text(parent["full_name"], upstream_branch, str(upstream_path))
                if upstream_path
                else None
            )

            if fork_text is None or upstream_text is None:
                lines.extend(
                    [
                        "- Note: 无法获取文本内容，需人工打开仓库确认。",
                        "",
                    ]
                )
                continue

            diff_lines = list(
                difflib.unified_diff(
                    upstream_text.splitlines(),
                    fork_text.splitlines(),
                    fromfile=f"{parent['full_name']}:{upstream_path}",
                    tofile=f"{item['full_name']}:{fork_path}",
                    lineterm="",
                    n=3,
                )
            )
            if not diff_lines:
                lines.extend(
                    [
                        "- Note: 文件内容文本级别一致，可能只是 GitHub 检测或换行差异。",
                        "",
                    ]
                )
                continue

            preview = diff_lines[:80]
            lines.extend(
                [
                    "",
                    "```diff",
                    *preview,
                    "```",
                    "",
                ]
            )

    if not has_section:
        lines.extend(
            [
                "当前没有 `policy_file_changed` 仓库，或未检测到可展示的政策文件差异。",
                "",
            ]
        )

    return "\n".join(lines).strip() + "\n"


def main() -> int:
    args = parse_args()
    if not args.user and not args.repo:
        raise SystemExit("至少需要传入 --user 或 --repo。")

    token = resolve_token()
    client = GitHubClient(token=token, pause_seconds=args.pause_seconds)
    repos = build_repo_targets(args, client)
    if not repos:
        raise SystemExit("没有找到可检查的仓库。")

    results = [check_repo(client, repo_info) for repo_info in repos]
    report = render_report(results, args)
    diff_report = build_policy_diff_report(client, results)

    args.output = args.output.expanduser()
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(report, encoding="utf-8")
    diff_output = args.output.with_name(args.output.stem + "_license_diff" + args.output.suffix)
    diff_output.write_text(diff_report, encoding="utf-8")

    print(f"已写入报告：{args.output}")
    print(f"已写入差异报告：{diff_output}")
    print(f"认证方式：{'token' if token else 'anonymous'}")
    for item in results:
        print(f"- {item['full_name']}: {item['summary']}")
    if not token and len(repos) > 10:
        print("提示：当前未检测到 GITHUB_TOKEN/GH_TOKEN，大批量检查可能会触发 GitHub 公共 API 限流。")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
