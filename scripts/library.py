#!/usr/bin/env python3
"""Maple Code 社区库工具，提示词库与 Skill 库共用同一份脚本，只用标准库。

仓库根目录的 library.json 决定库的种类和审核规则：
  {"kind": "prompts", "owner_updates": "auto", "issue_submissions": true}
  {"kind": "skills",  "owner_updates": "review"}

条目位置：
  提示词  prompts/<作者>/<slug>.md
  Skill   skills/<作者>/<slug>/SKILL.md，以及同一目录下的其他文件
作者目录是 GitHub 登录名的小写；official 目录由维护者管理。

子命令：
  build         校验全部条目并生成 index.json（内容没变时不改写文件）。
  check         校验全部条目；给出 --author/--base 时再检查这次改动是否只动了作者自己的目录。
  review        合并请求的自动审核（pull_request_target）：通过 API 把改动当数据读取，不检出、不执行。
  accept-issue  维护者给投稿 Issue 打上 accepted 标签后，把表单写成提示词文件并提交（仅提示词库）。
"""

from __future__ import annotations

import argparse
import base64
import dataclasses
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
from typing import Callable

ROOT = pathlib.Path(__file__).resolve().parent.parent
INDEX_FILE = "index.json"
MAINTAINERS_FILE = "MAINTAINERS"
CONFIG_FILE = "library.json"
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
SKILL_DESCRIPTION_MAX = 1024
BODY_MAX = 12000
TAGS_MAX = 5
TAG_MAX = 16
DEFAULT_LANGUAGE = "zh-CN"

SKILL_FILE = "SKILL.md"
SKILL_NAME_MAX = 64
SKILL_FILES_MAX = 50
SKILL_FILE_BYTES_MAX = 512 * 1024
SKILL_TOTAL_BYTES_MAX = 2 * 1024 * 1024
SKILL_MD_BYTES_MAX = 64 * 1024
SKILL_DEPTH_MAX = 6
REGULAR_MODES = ("100644", "100755")

PROMPT_KEYS = ("name", "scenario", "description", "tags", "language")
AUTHOR_PATTERN = r"[a-z0-9][a-z0-9-]{0,38}"
PROMPT_SLUG_PATTERN = r"[a-z0-9][a-z0-9-]{1,47}"
SKILL_SLUG_PATTERN = r"[a-z0-9]+(?:-[a-z0-9]+)*"
PROMPT_PATH_RE = re.compile(rf"^prompts/({AUTHOR_PATTERN})/({PROMPT_SLUG_PATTERN})\.md$")
SKILL_PATH_RE = re.compile(rf"^skills/({AUTHOR_PATTERN})/({SKILL_SLUG_PATTERN})/(.+)$")
SKILL_NAME_RE = re.compile(rf"^{SKILL_SLUG_PATTERN}$")
SEGMENT_RE = re.compile(r"^[A-Za-z0-9_][A-Za-z0-9._-]{0,127}$")
LANGUAGE_RE = re.compile(r"^[a-z]{2,3}(-[A-Za-z0-9]{2,8})*$")
CONTROL_RE = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")

REVIEW_MARKER = "<!-- maple-library-review -->"
LABEL_OWNER_UPDATE = "owner-update"
LABEL_NEEDS_REVIEW = "needs-review"
LABEL_NEEDS_CHANGES = "needs-changes"
LABEL_ACCEPTED = "accepted"
API = "https://api.github.com"


class LibraryError(Exception):
    """一个条目不合规；message 直接展示给投稿人。"""


# ---------------------------------------------------------------------------
# 配置
# ---------------------------------------------------------------------------

def load_config() -> dict:
    file = ROOT / CONFIG_FILE
    config = json.loads(file.read_text(encoding="utf-8")) if file.is_file() else {}
    kind = config.get("kind", "prompts")
    if kind not in ("prompts", "skills"):
        raise SystemExit(f"{CONFIG_FILE} 里的 kind 只能是 prompts 或 skills")
    return {
        "kind": kind,
        "owner_updates": config.get("owner_updates", "auto" if kind == "prompts" else "review"),
        "issue_submissions": bool(config.get("issue_submissions", kind == "prompts")),
        "pinned": config.get("pinned", []),
    }


CONFIG = load_config()
KIND = CONFIG["kind"]
ITEMS_DIR = KIND  # prompts/ 或 skills/
NOUN = "提示词" if KIND == "prompts" else "Skill"


# ---------------------------------------------------------------------------
# 文本解析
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
        raise LibraryError("文件要以单独一行 --- 开始头信息")
    end = next((i for i in range(1, len(lines)) if lines[i].strip() == "---"), None)
    if end is None:
        raise LibraryError("头信息缺少结束的 --- 行")
    return lines[1:end], strip_body("\n".join(lines[end + 1:]))


def split_tags(value: str) -> list[str]:
    return [tag.strip() for tag in re.split(r"[,，、]", value) if tag.strip()]


def unquote(value: str) -> str:
    value = value.strip()
    if len(value) >= 2 and value[0] == value[-1] and value[0] in "\"'":
        return value[1:-1]
    return value


def check_common(name: str, scenario: str, language: str, tags: list[str]) -> None:
    if not name:
        raise LibraryError("缺少名称")
    if len(name) > NAME_MAX:
        raise LibraryError(f"名称超过 {NAME_MAX} 个字")
    if scenario not in SCENARIOS:
        raise LibraryError(f"场景（scenario）要是这些之一：{', '.join(SCENARIOS)}")
    if not LANGUAGE_RE.match(language):
        raise LibraryError(f"语言（language）格式不对：{language}")
    if len(tags) > TAGS_MAX:
        raise LibraryError(f"标签最多 {TAGS_MAX} 个")
    for tag in tags:
        if len(tag) > TAG_MAX:
            raise LibraryError(f"标签“{tag[:20]}”超过 {TAG_MAX} 个字")


def check_controls(**fields: str) -> None:
    for field, value in fields.items():
        if CONTROL_RE.search(value):
            raise LibraryError(f"{field} 里有不可见的控制字符")


def parse_prompt(text: str) -> dict:
    header, body = split_document(text)
    meta: dict[str, str] = {}
    for raw in header:
        if not raw.strip():
            continue
        if ":" not in raw:
            raise LibraryError(f"头信息这一行缺少冒号：{raw.strip()[:40]}")
        key, value = raw.split(":", 1)
        key = key.strip()
        if key not in PROMPT_KEYS:
            raise LibraryError(f"不认识的头信息字段：{key}（可用：{', '.join(PROMPT_KEYS)}）")
        if key in meta:
            raise LibraryError(f"头信息字段重复：{key}")
        meta[key] = value.strip()

    name = meta.get("name", "")
    description = meta.get("description", "")
    scenario = meta.get("scenario", "")
    language = meta.get("language", "") or DEFAULT_LANGUAGE
    tags = split_tags(meta.get("tags", ""))
    check_common(name, scenario, language, tags)
    if not description:
        raise LibraryError("缺少说明（description）")
    if len(description) > DESCRIPTION_MAX:
        raise LibraryError(f"说明超过 {DESCRIPTION_MAX} 个字")
    if not body:
        raise LibraryError("提示词正文是空的")
    if len(body) > BODY_MAX:
        raise LibraryError(f"提示词正文超过 {BODY_MAX} 个字（现在 {len(body)} 个）")
    check_controls(name=name, description=description, body=body)
    return {
        "name": name,
        "scenario": scenario,
        "description": description,
        "tags": tags,
        "language": language,
        "body": body,
    }


def parse_skill_frontmatter(lines: list[str]) -> tuple[dict[str, str], dict[str, str]]:
    """SKILL.md 头信息的子集：单行 key: value、> / | 多行块，以及缩进的 metadata 子项。"""
    top: dict[str, str] = {}
    meta: dict[str, str] = {}
    index = 0
    while index < len(lines):
        raw = lines[index]
        if not raw.strip() or raw.lstrip().startswith("#"):
            index += 1
            continue
        if raw[0] in " \t":
            raise LibraryError(f"头信息缩进不对：{raw.strip()[:40]}")
        match = re.match(r"^([A-Za-z0-9_-]+):\s*(.*)$", raw)
        if not match:
            raise LibraryError(f"头信息这一行看不懂：{raw.strip()[:40]}")
        key, value = match.group(1), match.group(2).strip()
        index += 1
        block: list[str] = []
        while index < len(lines) and (lines[index].startswith((" ", "\t")) or not lines[index].strip()):
            block.append(lines[index])
            index += 1
        if key in top or (key == "metadata" and meta):
            raise LibraryError(f"头信息字段重复：{key}")
        if key == "metadata":
            if value:
                raise LibraryError("metadata 要写成下一行开始的缩进子项")
            for sub in block:
                if not sub.strip():
                    continue
                sub_match = re.match(r"^\s+([A-Za-z0-9_-]+):\s*(.*)$", sub)
                if not sub_match:
                    raise LibraryError(f"metadata 子项看不懂：{sub.strip()[:40]}")
                meta[sub_match.group(1)] = unquote(sub_match.group(2))
        elif re.fullmatch(r"[>|][+-]?", value):
            parts = [line.strip() for line in block]
            joined = ("\n" if value.startswith("|") else " ").join(part for part in parts if part)
            top[key] = joined.strip()
        else:
            if any(line.strip() for line in block):
                raise LibraryError(f"{key} 的值要写在同一行，或使用 > / | 多行块")
            top[key] = unquote(value)
    return top, meta


def parse_skill_md(slug: str, text: str) -> dict:
    header, body = split_document(text)
    top, meta = parse_skill_frontmatter(header)
    skill_name = top.get("name", "")
    description = top.get("description", "")
    if not skill_name:
        raise LibraryError("SKILL.md 缺少 name")
    if len(skill_name) > SKILL_NAME_MAX or not SKILL_NAME_RE.match(skill_name):
        raise LibraryError(f"name 只能用小写字母、数字和单个连字符，不超过 {SKILL_NAME_MAX} 个字符")
    if skill_name != slug:
        raise LibraryError(f"name（{skill_name}）要和目录名（{slug}）一致")
    if not description:
        raise LibraryError("SKILL.md 缺少 description")
    if len(description) > SKILL_DESCRIPTION_MAX:
        raise LibraryError(f"description 超过 {SKILL_DESCRIPTION_MAX} 个字")
    title = meta.get("title", "") or skill_name
    scenario = meta.get("scenario", "")
    language = meta.get("language", "") or DEFAULT_LANGUAGE
    tags = split_tags(meta.get("tags", ""))
    check_common(title, scenario, language, tags)
    if not body:
        raise LibraryError("SKILL.md 正文是空的")
    check_controls(title=title, description=description, body=body)
    return {
        "name": title,
        "skill": skill_name,
        "scenario": scenario,
        "description": description,
        "tags": tags,
        "language": language,
    }


# ---------------------------------------------------------------------------
# 条目
# ---------------------------------------------------------------------------

@dataclasses.dataclass
class FileRef:
    """条目里的一个文件。rel 是相对条目目录的路径（提示词为空串）；load 返回文件内容。"""

    rel: str
    size: int
    mode: str
    load: Callable[[], bytes]


def parse_path(path: str) -> tuple[str, str, str]:
    """返回（作者，slug，条目内相对路径）。"""
    if KIND == "prompts":
        match = PROMPT_PATH_RE.match(path)
        if not match:
            raise LibraryError(
                "路径要是 prompts/<GitHub 登录名小写>/<slug>.md，slug 只用小写字母、数字和连字符（2–48 位）"
            )
        return match.group(1), match.group(2), ""
    match = SKILL_PATH_RE.match(path)
    if not match:
        raise LibraryError(
            "路径要是 skills/<GitHub 登录名小写>/<skill 名>/…，skill 名只用小写字母、数字和单个连字符"
        )
    return match.group(1), match.group(2), match.group(3)


def item_path(author: str, slug: str) -> str:
    return f"prompts/{author}/{slug}.md" if KIND == "prompts" else f"skills/{author}/{slug}"


def base_has_item(author: str, slug: str) -> bool:
    target = ROOT / item_path(author, slug)
    return target.is_file() if KIND == "prompts" else (target / SKILL_FILE).is_file()


def decode_utf8(data: bytes, what: str) -> str:
    try:
        return data.decode("utf-8")
    except UnicodeDecodeError:
        raise LibraryError(f"{what} 要用 UTF-8 编码") from None


def build_entry(author: str, slug: str, files: list[FileRef]) -> dict:
    if KIND == "prompts":
        prompt = parse_prompt(decode_utf8(files[0].load(), "文件"))
        body = prompt.pop("body")
        return {
            "id": f"{author}/{slug}",
            "author": "匿名" if author == "anonymous" else author,
            "slug": slug,
            **prompt,
            "path": item_path(author, slug),
            "chars": len(body),
            "sha256": hashlib.sha256(body.encode("utf-8")).hexdigest(),
        }

    if len(files) > SKILL_FILES_MAX:
        raise LibraryError(f"一个 Skill 最多 {SKILL_FILES_MAX} 个文件（现在 {len(files)} 个）")
    total = 0
    skill_md: FileRef | None = None
    for ref in sorted(files, key=lambda f: f.rel):
        segments = ref.rel.split("/")
        if len(segments) > SKILL_DEPTH_MAX or not all(SEGMENT_RE.match(s) for s in segments):
            raise LibraryError(
                f"文件名 {ref.rel} 不合规：只用字母、数字、点、下划线和连字符，不以点开头，目录不超过 {SKILL_DEPTH_MAX} 层"
            )
        if ref.mode not in REGULAR_MODES:
            raise LibraryError(f"{ref.rel} 是符号链接或子模块，Skill 只能包含普通文件")
        if ref.size > SKILL_FILE_BYTES_MAX:
            raise LibraryError(f"{ref.rel} 超过 {SKILL_FILE_BYTES_MAX // 1024} KB")
        total += ref.size
        if ref.rel == SKILL_FILE:
            skill_md = ref
    if total > SKILL_TOTAL_BYTES_MAX:
        raise LibraryError(f"Skill 总大小超过 {SKILL_TOTAL_BYTES_MAX // 1024 // 1024} MB")
    if skill_md is None:
        raise LibraryError(f"目录里缺少 {SKILL_FILE}")
    if skill_md.size > SKILL_MD_BYTES_MAX:
        raise LibraryError(f"{SKILL_FILE} 超过 {SKILL_MD_BYTES_MAX // 1024} KB")
    meta = parse_skill_md(slug, decode_utf8(skill_md.load(), SKILL_FILE))
    return {
        "id": f"{author}/{slug}",
        "author": author,
        "slug": slug,
        **meta,
        "path": item_path(author, slug),
        "size": total,
        "files": [],
    }


def with_file_hashes(entry: dict, files: list[FileRef]) -> dict:
    """生成索引时给 Skill 的每个文件补上大小与 SHA-256，Maple Code 下载后逐个校验。"""
    if KIND == "skills":
        entry["files"] = [
            {"path": ref.rel, "size": ref.size, "sha256": hashlib.sha256(ref.load()).hexdigest()}
            for ref in sorted(files, key=lambda f: f.rel)
        ]
    return entry


def local_items() -> tuple[dict[tuple[str, str], list[FileRef]], list[tuple[str, str]]]:
    groups: dict[tuple[str, str], list[FileRef]] = {}
    errors: list[tuple[str, str]] = []
    base = ROOT / ITEMS_DIR
    if not base.is_dir():
        return groups, errors
    for directory, dirnames, filenames in os.walk(base, followlinks=False):
        current = pathlib.Path(directory)
        names = list(filenames)
        for dirname in list(dirnames):
            if (current / dirname).is_symlink():
                names.append(dirname)
                dirnames.remove(dirname)
        for name in sorted(names):
            if name == ".gitkeep":
                continue
            path = current / name
            rel = path.relative_to(ROOT).as_posix()
            try:
                author, slug, inner = parse_path(rel)
            except LibraryError as error:
                errors.append((rel, str(error)))
                continue
            mode = "120000" if path.is_symlink() else "100644"
            groups.setdefault((author, slug), []).append(
                FileRef(inner, path.lstat().st_size, mode, lambda p=path: p.read_bytes())
            )
    return groups, errors


def validate_all() -> tuple[list[tuple[dict, list[FileRef]]], list[tuple[str, str]]]:
    groups, errors = local_items()
    entries = []
    for (author, slug), files in sorted(groups.items()):
        try:
            entries.append((build_entry(author, slug, files), files))
        except LibraryError as error:
            errors.append((item_path(author, slug), str(error)))
    return entries, errors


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
    safe = message.replace("%", "%25").replace("\r", "").replace("\n", "%0A")
    print(f"::error file={path}::{safe}" if path else f"::error::{safe}")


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


def command_build(args: argparse.Namespace) -> int:
    validated, errors = validate_all()
    if errors:
        for path, message in errors:
            annotate(path, message)
        print(f"{len(errors)} 个{NOUN}不合规，没有生成索引。", file=sys.stderr)
        return 1
    entries = []
    for entry, files in validated:
        entry = with_file_hashes(entry, files)
        entry["updated_at"] = last_updated(entry["path"])
        entries.append(entry)
    # 置顶条目按配置顺序排列，其余保留官方优先、更新时间倒序。
    pinned = {item_id: position for position, item_id in enumerate(CONFIG["pinned"])}
    for entry in entries:
        if entry["id"] in pinned:
            entry["pinned"] = True
    entries.sort(key=lambda e: (pinned.get(e["id"], len(pinned)), e["author"] != OFFICIAL_AUTHOR, _neg_time(e["updated_at"]), e["id"]))

    output = ROOT / args.output
    if output.is_file():
        try:
            previous = json.loads(output.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            previous = None
        if (
            previous
            and previous.get("schema") == SCHEMA
            and previous.get("kind") == KIND
            and previous.get("items") == entries
        ):
            print(f"{NOUN}没有变化，索引保持不变。")
            return 0

    commit = args.commit or _safe_head()
    if not commit:
        print("拿不到当前提交，无法生成固定版本的下载地址。", file=sys.stderr)
        return 1
    index = {
        "schema": SCHEMA,
        "kind": KIND,
        "generated_at": _dt.datetime.now(_dt.timezone.utc).replace(microsecond=0).isoformat(),
        "commit": commit,
        "repository": args.repository,
        "scenarios": SCENARIOS,
        "count": len(entries),
        "items": entries,
    }
    output.write_text(json.dumps(index, ensure_ascii=False, indent=2) + "\n", encoding="utf-8", newline="\n")
    print(f"已生成 {args.output}：{len(entries)} 个{NOUN}。")
    return 0


def command_check(args: argparse.Namespace) -> int:
    _, errors = validate_all()
    if args.author and args.base:
        author = args.author.lower()
        if author not in maintainers():
            for line in git("diff", "--name-only", "--no-renames", args.base, "HEAD").splitlines():
                path = line.strip()
                if not path:
                    continue
                try:
                    owner, _, _ = parse_path(path)
                except LibraryError as error:
                    errors.append((path, f"投稿只能改 {ITEMS_DIR}/{author}/ 下的文件。{error}"))
                    continue
                if owner != author:
                    errors.append((path, f"只能新增或修改自己目录 {ITEMS_DIR}/{author}/ 下的{NOUN}"))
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

    def request(self, method: str, path: str, body: dict | None = None):
        url = path if path.startswith("https://") else f"{API}{path}"
        data = json.dumps(body).encode("utf-8") if body is not None else None
        request = urllib.request.Request(url, data=data, method=method)
        request.add_header("Accept", "application/vnd.github+json")
        request.add_header("Authorization", f"Bearer {self.token}")
        request.add_header("X-GitHub-Api-Version", "2022-11-28")
        request.add_header("User-Agent", "Maple-library-review")
        if data is not None:
            request.add_header("Content-Type", "application/json")
        try:
            with urllib.request.urlopen(request, timeout=30) as response:
                raw = response.read()
        except urllib.error.HTTPError as error:
            detail = error.read().decode("utf-8", "replace")[:500]
            raise RuntimeError(f"{method} {path} -> HTTP {error.code}: {detail}") from None
        return json.loads(raw) if raw else None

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


def head_files(gh: GitHub, head_repo: str, head_sha: str) -> Callable[[str, str], list[FileRef]]:
    """合并请求最新提交里某个条目的全部文件；内容按需通过 blob 接口读取。"""
    tree = gh.request("GET", f"/repos/{head_repo}/git/trees/{head_sha}?recursive=1")
    if tree.get("truncated"):
        raise RuntimeError("仓库文件太多，GitHub 返回的目录树被截断")
    entries = [e for e in tree["tree"] if e["type"] in ("blob", "commit")]

    def blob_loader(sha: str) -> Callable[[], bytes]:
        def load() -> bytes:
            blob = gh.request("GET", f"/repos/{head_repo}/git/blobs/{sha}")
            return base64.b64decode(blob["content"])
        return load

    def files_for(author: str, slug: str) -> list[FileRef]:
        target = item_path(author, slug)
        found = []
        for entry in entries:
            path = entry["path"]
            if KIND == "prompts":
                if path == target:
                    found.append(FileRef("", entry.get("size", 0), entry["mode"], blob_loader(entry["sha"])))
            elif path.startswith(target + "/"):
                found.append(
                    FileRef(path[len(target) + 1:], entry.get("size", 0), entry["mode"], blob_loader(entry["sha"]))
                )
        return found

    return files_for


def classify(
    author: str,
    changed_paths: list[str],
    files_for: Callable[[str, str], list[FileRef]],
    base_has: Callable[[str, str], bool],
    is_maintainer: bool,
    owner_updates: str,
) -> tuple[str, list[tuple[str | None, str]], list[str]]:
    """返回（决定，问题列表，改动摘要）。决定：owner-update / needs-review / invalid。"""
    author = author.lower()
    errors: list[tuple[str | None, str]] = []
    summary: list[str] = []
    if not changed_paths:
        return "invalid", [(None, "这次合并请求没有改动任何文件")], summary
    items: list[tuple[str, str]] = []
    other_files = False
    for path in changed_paths:
        try:
            owner, slug, _ = parse_path(path)
        except LibraryError as error:
            if is_maintainer:
                other_files = True
                summary.append(f"维护文件：`{path}`")
            else:
                errors.append((path, f"投稿只能改 {ITEMS_DIR}/{author}/ 下的文件。{error}"))
            continue
        if owner != author and not is_maintainer:
            errors.append((path, f"只能新增或修改自己目录 {ITEMS_DIR}/{author}/ 下的{NOUN}"))
            continue
        if (owner, slug) not in items:
            items.append((owner, slug))

    needs_review = other_files or is_maintainer
    for owner, slug in items:
        item_id = f"{owner}/{slug}"
        exists = base_has(owner, slug)
        files = files_for(owner, slug)
        if not files:
            if not exists:
                errors.append((item_path(owner, slug), f"要删除的{NOUN}不在仓库里"))
            else:
                summary.append(f"删除 `{item_id}`")
            continue
        try:
            entry = build_entry(owner, slug, files)
        except LibraryError as error:
            errors.append((item_path(owner, slug), str(error)))
            continue
        size = f"{entry['chars']} 字" if KIND == "prompts" else f"{len(files)} 个文件"
        if exists:
            summary.append(f"更新「{entry['name']}」`{item_id}`（{size}）")
            if owner_updates != "auto":
                needs_review = True
        else:
            summary.append(f"新增「{entry['name']}」`{item_id}`（{entry['scenario']}，{size}）")
            needs_review = True
    if errors:
        return "invalid", errors, summary
    return ("needs-review" if needs_review else "owner-update"), errors, summary


def review_comment(decision: str, errors: list[tuple[str | None, str]], summary: list[str]) -> str:
    lines = [REVIEW_MARKER]
    if decision == "owner-update":
        lines.append(f"**作者维护自己的{NOUN}，校验通过，已自动合并。** 索引会在几分钟内更新。")
    elif decision == "needs-review":
        lines.append("**校验通过，等待维护者审核。** 审核结果会在这里回复。")
    else:
        lines.append("**校验未通过，请按下面的问题修改后再提交：**")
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
    head_sha = pr["head"]["sha"]
    head_repo = pr["head"]["repo"]["full_name"] if pr["head"].get("repo") else None
    is_maintainer = author.lower() in maintainers()

    changed: list[str] = []
    for item in gh.paged(gh.repo(f"/pulls/{number}/files")):
        for path in (item.get("previous_filename"), item["filename"]):
            if path and path not in changed:
                changed.append(path)

    if head_repo is None:
        decision, errors, summary = "invalid", [(None, "提交来源的仓库已删除，无法读取改动")], []
    else:
        decision, errors, summary = classify(
            author,
            changed,
            files_for=head_files(gh, head_repo, head_sha),
            base_has=base_has_item,
            is_maintainer=is_maintainer,
            owner_updates=CONFIG["owner_updates"],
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
            {"merge_method": "squash", "sha": head_sha, "commit_title": f"{KIND}: {author} 维护{NOUN} (#{number})"},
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
    # 用 GITHUB_TOKEN 合并或推送不会触发其他工作流，只有 workflow_dispatch 例外。
    gh.request("POST", gh.repo("/actions/workflows/build-index.yml/dispatches"), {"ref": "main"})


# ---------------------------------------------------------------------------
# Issue 表单投稿（仅提示词库）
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
            raise LibraryError(f"投稿表单缺少“{label}”一栏")
        start += len(heading)
        if index + 1 < len(ISSUE_FIELDS):
            next_heading = f"\n### {ISSUE_FIELDS[index + 1][1]}\n"
            end = text.find(next_heading, start)
            if end < 0:
                raise LibraryError(f"投稿表单缺少“{ISSUE_FIELDS[index + 1][1]}”一栏")
            cursor = end + 1
        else:
            end = len(text)
        value = strip_body(text[start:end])
        values[key] = "" if value == NO_RESPONSE else value
    scenario = values["scenario"].split()[0] if values["scenario"] else ""
    if "[x]" not in values["license"].lower():
        raise LibraryError("需要勾选同意以 CC0 1.0 协议公开")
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
    if not CONFIG["issue_submissions"] or KIND != "prompts":
        print("这个库不接受 Issue 投稿。")
        return 0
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
    path = f"prompts/{author}/issue-{number}.md"
    try:
        parse_path(path)
        document = parse_issue_form(issue.get("body") or "")["document"]
    except LibraryError as error:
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
    git("commit", "-m", f"prompts: 收录 #{number}（{issue['user']['login']}）")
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
    build.add_argument("--repository", default=os.environ.get("GITHUB_REPOSITORY", ""))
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
    if args.command == "build" and not args.repository:
        args.repository = _repository_from_remote()
    return args.func(args)


def _repository_from_remote() -> str:
    try:
        url = git("remote", "get-url", "origin")
    except (OSError, subprocess.CalledProcessError):
        return ""
    match = re.search(r"github\.com[:/]([^/]+/[^/.]+)", url)
    return match.group(1) if match else ""


if __name__ == "__main__":
    sys.exit(main())
