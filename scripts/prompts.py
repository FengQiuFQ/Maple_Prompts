#!/usr/bin/env python3
"""Maple_Prompts 仓库工具，只用标准库。

子命令：
  build         校验全部提示词并生成 index.json（内容没变时不改写文件）。
  check         校验全部提示词；给出 --author/--base 时再检查这次改动是否只动了作者自己的目录。
  review        合并请求的自动审核（pull_request_target）：只读取改动内容做校验，不执行合并请求里的代码。
                作者只修改或删除自己已收录的提示词时自动合并；新增提示词标记为等待维护者审核。
  accept-issue  维护者给投稿 Issue 打上 accepted 标签后，把表单内容写成提示词文件并提交。

提示词文件：prompts/<作者>/<slug>.md，作者目录是 GitHub 登录名的小写；official 目录由维护者管理。
文件以 --- 包起来的头信息开头（name / scenario / description / tags / language），之后是提示词正文。
"""

from __future__ import annotations

import argparse
import base64
import datetime as _dt
import hashlib
import json
import os
import pathlib
import re
import subprocess
import sys
import urllib.error
import urllib.parse
import urllib.request

ROOT = pathlib.Path(__file__).resolve().parent.parent
PROMPTS_DIR = "prompts"
INDEX_FILE = "index.json"
MAINTAINERS_FILE = "MAINTAINERS"
OFFICIAL_AUTHOR = "official"
SCHEMA = 1

SCENARIOS = [
    "general",
    "coding",
    "writing",
    "translation",
    "study",
    "phone",
    "productivity",
    "roleplay",
    "other",
]

NAME_MAX = 40
DESCRIPTION_MAX = 200
BODY_MAX = 12000
TAGS_MAX = 5
TAG_MAX = 16
DEFAULT_LANGUAGE = "zh-CN"

KEYS = ("name", "scenario", "description", "tags", "language")
SLUG_PATTERN = r"[a-z0-9][a-z0-9-]{1,47}"
AUTHOR_PATTERN = r"[a-z0-9][a-z0-9-]{0,38}"
PATH_RE = re.compile(rf"^{PROMPTS_DIR}/({AUTHOR_PATTERN})/({SLUG_PATTERN})\.md$")
LANGUAGE_RE = re.compile(r"^[a-z]{2,3}(-[A-Za-z0-9]{2,8})*$")
CONTROL_RE = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")

REVIEW_MARKER = "<!-- maple-prompts-review -->"
LABEL_OWNER_UPDATE = "owner-update"
LABEL_NEEDS_REVIEW = "needs-review"
LABEL_NEEDS_CHANGES = "needs-changes"
LABEL_ACCEPTED = "accepted"
API = "https://api.github.com"


class PromptError(Exception):
    """一条提示词不合规；message 直接展示给投稿人。"""


# ---------------------------------------------------------------------------
# 解析与校验
# ---------------------------------------------------------------------------

def normalize_text(text: str) -> str:
    text = text.replace("\r\n", "\n").replace("\r", "\n")
    if text.startswith("﻿"):
        text = text[1:]
    return text


def strip_body(text: str) -> str:
    return text.strip(" \t\n")


def split_document(text: str) -> tuple[list[str], str]:
    """拆成头信息行与正文。正文规则与 Maple Code 一致：结束分隔线之后的内容，去掉首尾空白。"""
    lines = normalize_text(text).split("\n")
    if not lines or lines[0].strip() != "---":
        raise PromptError("文件要以单独一行 --- 开始头信息")
    end = next((i for i in range(1, len(lines)) if lines[i].strip() == "---"), None)
    if end is None:
        raise PromptError("头信息缺少结束的 --- 行")
    return lines[1:end], strip_body("\n".join(lines[end + 1:]))


def split_tags(value: str) -> list[str]:
    return [tag.strip() for tag in re.split(r"[,，、]", value) if tag.strip()]


def parse_prompt(text: str) -> dict:
    header, body = split_document(text)
    meta: dict[str, str] = {}
    for raw in header:
        if not raw.strip():
            continue
        if ":" not in raw:
            raise PromptError(f"头信息这一行缺少冒号：{raw.strip()[:40]}")
        key, value = raw.split(":", 1)
        key = key.strip()
        if key not in KEYS:
            raise PromptError(f"不认识的头信息字段：{key}（可用：{', '.join(KEYS)}）")
        if key in meta:
            raise PromptError(f"头信息字段重复：{key}")
        meta[key] = value.strip()

    name = meta.get("name", "")
    description = meta.get("description", "")
    scenario = meta.get("scenario", "")
    language = meta.get("language", "") or DEFAULT_LANGUAGE
    tags = split_tags(meta.get("tags", ""))

    if not name:
        raise PromptError("缺少名称（name）")
    if len(name) > NAME_MAX:
        raise PromptError(f"名称超过 {NAME_MAX} 个字")
    if not description:
        raise PromptError("缺少说明（description）")
    if len(description) > DESCRIPTION_MAX:
        raise PromptError(f"说明超过 {DESCRIPTION_MAX} 个字")
    if scenario not in SCENARIOS:
        raise PromptError(f"场景（scenario）要是这些之一：{', '.join(SCENARIOS)}")
    if not LANGUAGE_RE.match(language):
        raise PromptError(f"语言（language）格式不对：{language}")
    if len(tags) > TAGS_MAX:
        raise PromptError(f"标签最多 {TAGS_MAX} 个")
    for tag in tags:
        if len(tag) > TAG_MAX:
            raise PromptError(f"标签“{tag[:20]}”超过 {TAG_MAX} 个字")
    if not body:
        raise PromptError("提示词正文是空的")
    if len(body) > BODY_MAX:
        raise PromptError(f"提示词正文超过 {BODY_MAX} 个字（现在 {len(body)} 个）")
    for field, value in (("name", name), ("description", description), ("body", body)):
        if CONTROL_RE.search(value):
            raise PromptError(f"{field} 里有不可见的控制字符")

    return {
        "name": name,
        "scenario": scenario,
        "description": description,
        "tags": tags,
        "language": language,
        "body": body,
    }


def parse_path(path: str) -> tuple[str, str]:
    match = PATH_RE.match(path)
    if not match:
        raise PromptError(
            f"路径要是 {PROMPTS_DIR}/<GitHub 登录名小写>/<slug>.md，slug 只用小写字母、数字和连字符（2–48 位）"
        )
    return match.group(1), match.group(2)


def entry_for(path: str, text: str) -> dict:
    author, slug = parse_path(path)
    prompt = parse_prompt(text)
    body = prompt.pop("body")
    return {
        "id": f"{author}/{slug}",
        "author": author,
        "slug": slug,
        **prompt,
        "path": path,
        "chars": len(body),
        "sha256": hashlib.sha256(body.encode("utf-8")).hexdigest(),
    }


def prompt_files() -> list[str]:
    base = ROOT / PROMPTS_DIR
    if not base.is_dir():
        return []
    return sorted(
        path.relative_to(ROOT).as_posix()
        for path in base.rglob("*")
        if path.is_file() and path.name != ".gitkeep"
    )


def maintainers() -> set[str]:
    file = ROOT / MAINTAINERS_FILE
    if not file.is_file():
        return set()
    return {
        line.split("#", 1)[0].strip().lower()
        for line in file.read_text(encoding="utf-8").splitlines()
        if line.split("#", 1)[0].strip()
    }


def annotate(path: str | None, message: str) -> None:
    """GitHub Actions 注解；Maple Code 读取“validate”检查的注解作为投稿未通过的原因。"""
    safe = message.replace("%", "%25").replace("\r", "").replace("\n", "%0A")
    if path:
        print(f"::error file={path}::{safe}")
    else:
        print(f"::error::{safe}")


def validate_all() -> tuple[list[dict], list[tuple[str, str]]]:
    entries: list[dict] = []
    errors: list[tuple[str, str]] = []
    seen: set[str] = set()
    for path in prompt_files():
        try:
            entry = entry_for(path, (ROOT / path).read_text(encoding="utf-8"))
        except UnicodeDecodeError:
            errors.append((path, "文件要用 UTF-8 编码"))
            continue
        except PromptError as error:
            errors.append((path, str(error)))
            continue
        if entry["id"] in seen:
            errors.append((path, f"重复的提示词：{entry['id']}"))
            continue
        seen.add(entry["id"])
        entries.append(entry)
    return entries, errors


# ---------------------------------------------------------------------------
# build / check
# ---------------------------------------------------------------------------

def git(*args: str) -> str:
    return subprocess.run(
        ["git", *args], cwd=ROOT, check=True, capture_output=True, text=True, encoding="utf-8"
    ).stdout.strip()


def last_updated(path: str) -> str:
    try:
        stamp = git("log", "-1", "--format=%cI", "--", path)
    except (OSError, subprocess.CalledProcessError):
        stamp = ""
    if stamp:
        return stamp
    mtime = (ROOT / path).stat().st_mtime
    return _dt.datetime.fromtimestamp(mtime, _dt.timezone.utc).replace(microsecond=0).isoformat()


def command_build(args: argparse.Namespace) -> int:
    entries, errors = validate_all()
    if errors:
        for path, message in errors:
            annotate(path, message)
        print(f"{len(errors)} 个提示词不合规，没有生成索引。", file=sys.stderr)
        return 1
    for entry in entries:
        entry["updated_at"] = last_updated(entry["path"])
    # 官方提示词在前，其余按更新时间从新到旧。
    entries.sort(key=lambda e: (e["author"] != OFFICIAL_AUTHOR, _neg_time(e["updated_at"]), e["id"]))

    output = ROOT / args.output
    if output.is_file():
        try:
            previous = json.loads(output.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            previous = None
        if previous and previous.get("schema") == SCHEMA and previous.get("prompts") == entries:
            print("提示词没有变化，索引保持不变。")
            return 0

    commit = args.commit or _safe_head()
    if not commit:
        print("拿不到当前提交，无法生成固定版本的下载地址。", file=sys.stderr)
        return 1
    index = {
        "schema": SCHEMA,
        "generated_at": _dt.datetime.now(_dt.timezone.utc).replace(microsecond=0).isoformat(),
        "commit": commit,
        "repository": args.repository,
        "scenarios": SCENARIOS,
        "count": len(entries),
        "prompts": entries,
    }
    output.write_text(json.dumps(index, ensure_ascii=False, indent=2) + "\n", encoding="utf-8", newline="\n")
    print(f"已生成 {args.output}：{len(entries)} 个提示词。")
    return 0


def _neg_time(stamp: str) -> float:
    try:
        return -_dt.datetime.fromisoformat(stamp.replace("Z", "+00:00")).timestamp()
    except ValueError:
        return 0.0


def _safe_head() -> str:
    try:
        return git("rev-parse", "HEAD")
    except (OSError, subprocess.CalledProcessError):
        return ""


def command_check(args: argparse.Namespace) -> int:
    _, errors = validate_all()
    if args.author and args.base:
        author = args.author.lower()
        is_maintainer = author in maintainers()
        changes = git("diff", "--name-status", "--no-renames", args.base, "HEAD").splitlines()
        for line in changes:
            if not line.strip():
                continue
            status, path = line.split("\t", 1)
            if is_maintainer:
                continue
            try:
                owner, _ = parse_path(path)
            except PromptError as error:
                errors.append((path, f"投稿只能改 {PROMPTS_DIR}/{author}/ 下的提示词文件。{error}"))
                continue
            if owner != author:
                errors.append((path, f"只能新增或修改自己目录 {PROMPTS_DIR}/{author}/ 下的提示词"))
    for path, message in errors:
        annotate(path, message)
    if errors:
        print(f"校验未通过：{len(errors)} 个问题。", file=sys.stderr)
        return 1
    print("校验通过。")
    return 0


# ---------------------------------------------------------------------------
# 合并请求自动审核
# ---------------------------------------------------------------------------

class GitHub:
    def __init__(self, token: str, repository: str):
        self.token = token
        self.repository = repository

    def request(self, method: str, path: str, body: dict | None = None, accept: str = "application/vnd.github+json"):
        url = path if path.startswith("https://") else f"{API}{path}"
        data = json.dumps(body).encode("utf-8") if body is not None else None
        request = urllib.request.Request(url, data=data, method=method)
        request.add_header("Accept", accept)
        request.add_header("Authorization", f"Bearer {self.token}")
        request.add_header("X-GitHub-Api-Version", "2022-11-28")
        request.add_header("User-Agent", "Maple_Prompts-review")
        if data is not None:
            request.add_header("Content-Type", "application/json")
        try:
            with urllib.request.urlopen(request, timeout=30) as response:
                raw = response.read()
        except urllib.error.HTTPError as error:
            detail = error.read().decode("utf-8", "replace")[:500]
            raise RuntimeError(f"{method} {path} -> HTTP {error.code}: {detail}") from None
        if not raw:
            return None
        if accept.endswith("raw"):
            return raw
        return json.loads(raw)

    def paged(self, path: str) -> list:
        items: list = []
        page = 1
        while True:
            sep = "&" if "?" in path else "?"
            chunk = self.request("GET", f"{path}{sep}per_page=100&page={page}")
            items.extend(chunk)
            if len(chunk) < 100:
                return items
            page += 1

    def repo(self, suffix: str) -> str:
        return f"/repos/{self.repository}{suffix}"


def classify(author: str, changes: list[dict], base_has: callable, is_maintainer: bool) -> tuple[str, list[tuple[str, str]], list[str]]:
    """返回（决定，问题列表，改动摘要）。决定：owner-update / needs-review / invalid。

    changes：[{filename, status, content}]，status 取 GitHub 的 added / modified / removed / renamed。
    """
    author = author.lower()
    errors: list[tuple[str, str]] = []
    summary: list[str] = []
    owner_only = True
    if not changes:
        return "invalid", [(None, "这次合并请求没有改动任何文件")], summary
    for change in changes:
        path = change["filename"]
        status = change["status"]
        if status == "renamed":
            errors.append((path, "不支持重命名提示词文件；要改名请修改头信息里的 name"))
            continue
        try:
            owner, slug = parse_path(path)
        except PromptError as error:
            if is_maintainer:
                owner_only = False
                summary.append(f"维护文件：`{path}`")
                continue
            errors.append((path, f"投稿只能改 {PROMPTS_DIR}/{author}/ 下的提示词文件。{error}"))
            continue
        if owner != author and not is_maintainer:
            errors.append((path, f"只能新增或修改自己目录 {PROMPTS_DIR}/{author}/ 下的提示词"))
            continue
        if status == "removed":
            if not base_has(path):
                errors.append((path, "要删除的提示词不在仓库里"))
                continue
            summary.append(f"删除 `{owner}/{slug}`")
            continue
        try:
            entry = entry_for(path, change.get("content") or "")
        except PromptError as error:
            errors.append((path, str(error)))
            continue
        if status == "added" or not base_has(path):
            owner_only = False
            summary.append(f"新增「{entry['name']}」`{entry['id']}`（{entry['scenario']}，{entry['chars']} 字）")
        else:
            summary.append(f"更新「{entry['name']}」`{entry['id']}`（{entry['chars']} 字）")
    if errors:
        return "invalid", errors, summary
    if is_maintainer:
        return "needs-review", errors, summary
    return ("owner-update" if owner_only else "needs-review"), errors, summary


def review_comment(decision: str, errors: list[tuple[str, str]], summary: list[str]) -> str:
    lines = [REVIEW_MARKER]
    if decision == "owner-update":
        lines.append("**作者更新自己的提示词，校验通过，已自动合并。** 索引会在几分钟内更新。")
    elif decision == "needs-review":
        lines.append("**已收到投稿，校验通过，等待维护者审核。** 审核结果会在这里回复。")
    else:
        lines.append("**校验未通过，请按下面的问题修改后再推送：**")
        for path, message in errors:
            lines.append(f"- {'`' + path + '`：' if path else ''}{message}")
    if summary:
        lines.append("")
        lines.append("改动：")
        lines.extend(f"- {item}" for item in summary)
    return "\n".join(lines)


def command_review(args: argparse.Namespace) -> int:
    event = json.loads(pathlib.Path(os.environ["GITHUB_EVENT_PATH"]).read_text(encoding="utf-8"))
    pr = event["pull_request"]
    if pr.get("draft"):
        print("草稿合并请求，暂不审核。")
        return 0
    gh = GitHub(os.environ["GH_TOKEN"], os.environ["GITHUB_REPOSITORY"])
    number = pr["number"]
    author = pr["user"]["login"]
    head_repo = pr["head"]["repo"]["full_name"] if pr["head"].get("repo") else None
    head_sha = pr["head"]["sha"]
    is_maintainer = author.lower() in maintainers()

    changes = []
    for item in gh.paged(gh.repo(f"/pulls/{number}/files")):
        change = {"filename": item["filename"], "status": item["status"]}
        if item["status"] in ("added", "modified") and head_repo and PATH_RE.match(item["filename"]):
            # 只把改动当数据读取：从合并请求的提交里取文件内容，不检出、不执行。
            path = urllib.parse.quote(item["filename"])
            raw = gh.request(
                "GET",
                f"/repos/{head_repo}/contents/{path}?ref={head_sha}",
                accept="application/vnd.github.raw",
            )
            change["content"] = raw.decode("utf-8", "replace") if raw else ""
        changes.append(change)

    decision, errors, summary = classify(
        author, changes, base_has=lambda p: (ROOT / p).is_file(), is_maintainer=is_maintainer
    )
    print(f"审核结果：{decision}")
    for path, message in errors:
        annotate(path, message)

    upsert_comment(gh, number, review_comment(decision, errors, summary))
    wanted = {
        "owner-update": LABEL_OWNER_UPDATE,
        "needs-review": LABEL_NEEDS_REVIEW,
        "invalid": LABEL_NEEDS_CHANGES,
    }[decision]
    set_labels(gh, number, wanted, {LABEL_OWNER_UPDATE, LABEL_NEEDS_REVIEW, LABEL_NEEDS_CHANGES})

    if decision == "owner-update":
        gh.request(
            "PUT",
            gh.repo(f"/pulls/{number}/merge"),
            {"merge_method": "squash", "sha": head_sha, "commit_title": f"prompt: {author} 更新提示词 (#{number})"},
        )
        dispatch_index(gh)
    return 0


def upsert_comment(gh: GitHub, number: int, body: str) -> None:
    for comment in gh.paged(gh.repo(f"/issues/{number}/comments")):
        if REVIEW_MARKER in (comment.get("body") or "") and comment.get("user", {}).get("type") == "Bot":
            gh.request("PATCH", gh.repo(f"/issues/comments/{comment['id']}"), {"body": body})
            return
    gh.request("POST", gh.repo(f"/issues/{number}/comments"), {"body": body})


def set_labels(gh: GitHub, number: int, wanted: str, managed: set[str]) -> None:
    current = {label["name"] for label in gh.request("GET", gh.repo(f"/issues/{number}/labels")) or []}
    for name in (managed & current) - {wanted}:
        remove_label(gh, number, name)
    if wanted not in current:
        gh.request("POST", gh.repo(f"/issues/{number}/labels"), {"labels": [wanted]})


def remove_label(gh: GitHub, number: int, name: str) -> None:
    try:
        gh.request("DELETE", gh.repo(f"/issues/{number}/labels/{urllib.parse.quote(name)}"))
    except RuntimeError as error:
        print(f"移除标签 {name} 失败：{error}", file=sys.stderr)


def dispatch_index(gh: GitHub) -> None:
    # 用 GITHUB_TOKEN 推送或合并不会触发其他工作流，只有 workflow_dispatch 例外。
    gh.request("POST", gh.repo("/actions/workflows/build-index.yml/dispatches"), {"ref": "main"})


# ---------------------------------------------------------------------------
# Issue 表单投稿
# ---------------------------------------------------------------------------

ISSUE_FIELDS = (
    ("name", "名称"),
    ("scenario", "场景"),
    ("description", "说明"),
    ("tags", "标签"),
    ("license", "许可"),
    ("content", "提示词正文"),
)
NO_RESPONSE = "_No response_"


def parse_issue_form(body: str) -> dict:
    """解析 GitHub Issue 表单生成的正文：“### 标签名”分段，提示词正文是最后一段，原样保留其中的 Markdown 标题。"""
    text = normalize_text(body)
    values: dict[str, str] = {}
    cursor = 0
    for index, (key, label) in enumerate(ISSUE_FIELDS):
        heading = f"### {label}\n"
        start = text.find(heading, cursor)
        if start < 0:
            raise PromptError(f"投稿表单缺少“{label}”一栏")
        start += len(heading)
        if index + 1 < len(ISSUE_FIELDS):
            next_heading = f"\n### {ISSUE_FIELDS[index + 1][1]}\n"
            end = text.find(next_heading, start)
            if end < 0:
                raise PromptError(f"投稿表单缺少“{ISSUE_FIELDS[index + 1][1]}”一栏")
            cursor = end + 1
        else:
            end = len(text)
        value = strip_body(text[start:end])
        values[key] = "" if value == NO_RESPONSE else value
    scenario = values["scenario"].split()[0] if values["scenario"] else ""
    if "[x]" not in values["license"].lower():
        raise PromptError("需要勾选同意以 CC0 1.0 协议公开")
    header = [
        "---",
        f"name: {_one_line(values['name'])}",
        f"scenario: {scenario}",
        f"description: {_one_line(values['description'])}",
    ]
    tags = split_tags(values["tags"])
    if tags:
        header.append(f"tags: {', '.join(tags)}")
    header.append("---")
    document = "\n".join(header) + "\n\n" + strip_body(values["content"]) + "\n"
    parse_prompt(document)
    return {"document": document}


def _one_line(value: str) -> str:
    return " ".join(value.split())


def command_accept_issue(args: argparse.Namespace) -> int:
    event = json.loads(pathlib.Path(os.environ["GITHUB_EVENT_PATH"]).read_text(encoding="utf-8"))
    issue = event["issue"]
    sender = event["sender"]["login"].lower()
    gh = GitHub(os.environ["GH_TOKEN"], os.environ["GITHUB_REPOSITORY"])
    number = issue["number"]
    if sender not in maintainers():
        print(f"{sender} 不是维护者，忽略 accepted 标签。")
        remove_label(gh, number, LABEL_ACCEPTED)
        return 0
    author = issue["user"]["login"].lower()
    path = f"{PROMPTS_DIR}/{author}/issue-{number}.md"
    try:
        parse_path(path)
        document = parse_issue_form(issue.get("body") or "")["document"]
    except PromptError as error:
        gh.request(
            "POST",
            gh.repo(f"/issues/{number}/comments"),
            {"body": f"{REVIEW_MARKER}\n**无法收录：**{error}\n\n修改 Issue 内容后，维护者会重新打上 accepted 标签。"},
        )
        remove_label(gh, number, LABEL_ACCEPTED)
        gh.request("POST", gh.repo(f"/issues/{number}/labels"), {"labels": [LABEL_NEEDS_CHANGES]})
        return 0

    target = ROOT / path
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(document, encoding="utf-8", newline="\n")
    git("config", "user.name", "github-actions[bot]")
    git("config", "user.email", "41898282+github-actions[bot]@users.noreply.github.com")
    git("add", path)
    git("commit", "-m", f"prompt: 收录 #{number}（{issue['user']['login']}）")
    git("push", "origin", "HEAD:main")
    gh.request(
        "POST",
        gh.repo(f"/issues/{number}/comments"),
        {"body": f"{REVIEW_MARKER}\n**已收录**为 `{author}/issue-{number}`，索引会在几分钟内更新。以后可以直接修改 `{path}` 来维护这条提示词。"},
    )
    gh.request("PATCH", gh.repo(f"/issues/{number}"), {"state": "closed", "state_reason": "completed"})
    dispatch_index(gh)
    return 0


# ---------------------------------------------------------------------------


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = parser.add_subparsers(dest="command", required=True)

    build = sub.add_parser("build")
    build.add_argument("--commit", default="")
    build.add_argument("--output", default=INDEX_FILE)
    build.add_argument("--repository", default=os.environ.get("GITHUB_REPOSITORY", "FengQiuFQ/Maple_Prompts"))
    build.set_defaults(func=command_build)

    check = sub.add_parser("check")
    check.add_argument("--author", default="")
    check.add_argument("--base", default="")
    check.set_defaults(func=command_check)

    review = sub.add_parser("review")
    review.set_defaults(func=command_review)

    accept = sub.add_parser("accept-issue")
    accept.set_defaults(func=command_accept_issue)

    args = parser.parse_args()
    return args.func(args)


if __name__ == "__main__":
    sys.exit(main())
