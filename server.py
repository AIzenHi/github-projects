#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
github-projects —— 本机 GitHub 项目看板（装了哪些 / 各自干什么 / 装到什么程度）

零第三方依赖，只用标准库（3.9+）。启动后本机浏览器打开 http://127.0.0.1:8801

用法：
    python server.py                                  # 读同目录 roots.json；没有则提示并扫描当前目录
    python server.py --no-open                        # 只启动服务，不自动开浏览器
    python server.py --port 8801
    python server.py --roots "~/repos:2:oss,~/myprojects:2:own"
    python server.py --config path/to/roots.json

数据四层：
    1) 人工目录 catalog.json：每个项目一句用途速览 + 用途分类（卡片首选，可改判归属）
    2) 可选台账：自备 markdown 表格台账（在 roots.json 的 ledgers 里配置；不配就不读）
    3) 自动发现：特征识别，不依赖 .git；扫描根由 --roots / --config / roots.json 指定
    4) 状态核对：.git / 分支 / venv / node_modules / README / 体积 / 最后改动

设计约定：
    - 只读：除本目录 .cache.json 外不写任何文件，不执行被扫目录里的脚本
    - 首屏先给缓存骨架，体积这类慢指标后台补（单项目 3 秒、总预算 25 秒）
    - 扫描失败不抛错，对应项标未统计，界面照常可用
"""

from __future__ import annotations

import argparse
import json
import os
import re
import socket
import subprocess
import sys
import threading
import time
import webbrowser
from datetime import datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, unquote, urlparse

HOST = "127.0.0.1"
PORT = 8801
BASE_DIR = os.path.dirname(os.path.abspath(__file__))
CACHE_FILE = os.path.join(BASE_DIR, ".cache.json")
CATALOG_FILE = os.path.join(BASE_DIR, "catalog.json")  # 人工整理：每个项目的用途速览 + 分类
ROOTS_FILE = os.path.join(BASE_DIR, "roots.json")       # 用户本地配置（已 gitignore）
CACHE_TTL = 20.0  # 内存缓存有效期（秒），过期后重新扫描

# ---------------------------------------------------------------- 扫描根配置
# 实际值在启动时由 --roots / --config / roots.json / 当前目录 决定（见 resolve_config）。
# 每项：path=根目录，depth=下钻层数（1=只看直接子目录），own=是否自有工程根，
#       label=界面上的分区名，ledger=用哪本台账（默认同 kind），
#       containers=自有根下的分类容器目录名，strict=容器内只认带项目特征的子目录

SCAN_ROOTS: list[dict] = []
LEDGERS: dict[str, str] = {}
ALLOW_OPEN_ROOTS: list[str] = []

# 自有工程默认分类（可在 catalog.json 的 ownCategories 里改）
DEFAULT_OWN_CATEGORIES = [
    {"key": "own-project", "name": "自有工程", "blurb": "自己写、自己维护的工程"},
]
OTHER_CAT = {"key": "other-oss", "name": "未分类", "blurb": "还没归类的项目，在 catalog.json 里补一条即可"}

# 这些目录名一律不进（缓存 / 依赖 / 运行时）
EXCLUDE_DIR_NAMES = {
    "node_modules", "venv", ".venv", "env", "site-packages", "__pycache__",
    ".git", ".hg", ".svn", ".idea", ".vscode", "$recycle.bin", "system volume information",
}

# 体积统计：绝不进入的目录（只算项目源码本身）
SIZE_SKIP_DIRS = {"node_modules", ".git", ".venv", "venv", "env", "site-packages", "__pycache__", ".idea", ".vscode"}

# 性能预算
ITEM_SIZE_BUDGET = 3.0     # 单项目递归统计上限（秒）
TOTAL_SIZE_BUDGET = 25.0   # 全部项目体积统计总预算（秒）
ITEM_FILE_CAP = 50000      # 单项目文件数上限，超了标未统计
README_MAX_BYTES = 200 * 1024
DESC_MAX_LEN = 220

MARK_CODE = ("package.json", "pyproject.toml", "cargo.toml", "go.mod", "setup.py", "requirements.txt")
README_NAMES = ("readme.md", "readme.rst", "readme.txt", "readme")
README_PREFIX = ("readme_", "readme-", "readme.")

_state = {
    "data": None,
    "ts": 0.0,
    "sizes": {},
    "sizeDone": 0,
    "sizeTotal": 0,
    "sizeRunning": False,
    "refreshing": False,
    "scanId": 0,
    "errors": [],
}
_lock = threading.Lock()
_scan_lock = threading.Lock()


# ---------------------------------------------------------------- 配置解析


def expand_path(raw: str) -> str:
    """展开 ~ 与环境变量；相对路径按当前工作目录解析。"""
    s = os.path.expandvars(os.path.expanduser(str(raw or "").strip()))
    if s:
        s = os.path.abspath(s)
    return s


def normalize_root(raw: dict) -> dict:
    """把一条扫描根配置规范化成内部结构。"""
    kind = str(raw.get("kind") or "").strip().lower()
    if kind not in ("oss", "own"):
        kind = "own" if raw.get("own") else "oss"
    try:
        depth = int(raw.get("depth") or 2)
    except (TypeError, ValueError):
        depth = 2
    depth = max(1, min(depth, 5))
    path = expand_path(raw.get("path") or "") or os.getcwd()
    label = str(raw.get("label") or "").strip() or ("自有工程" if kind == "own" else "开源项目")
    containers: list[str] = []
    for c in raw.get("containers") or []:
        c = str(c).strip()
        if c and c not in containers:
            containers.append(c)
    exclude: list[str] = []
    for c in raw.get("exclude") or []:
        c = str(c).strip().lower()
        if c and c not in exclude:
            exclude.append(c)
    ledger = str(raw.get("ledger") or kind).strip() or kind
    return {
        "path": path,
        "depth": depth,
        "own": kind == "own",
        "kind": kind,
        "label": label,
        "ledger": ledger,
        "containers": containers,
        "exclude": exclude,
        "strict": bool(raw.get("strict")),
    }


def normalize_ledgers(raw) -> dict:
    """台账配置：{"oss": "path/to/_索引.md", "own": "path/to/_index.md"}，值可留空。"""
    out: dict[str, str] = {}
    if isinstance(raw, dict):
        for k, v in raw.items():
            key = str(k).strip()
            if not key or not isinstance(v, str) or not v.strip():
                continue
            out[key] = expand_path(v)
    return out


def parse_roots_arg(value: str) -> list[dict]:
    """解析 --roots：逗号分隔的「路径[:深度[:类型(oss|own)[:名称]]]」。

    例：--roots "~/repos:2:oss,~/myprojects:2:own:我的工程"
    路径以盘符开头（如 X 盘根下的 repos）时冒号由解析器自动识别。
    """
    roots: list[dict] = []
    for item in value.split(","):
        item = item.strip()
        if not item:
            continue
        parts = item.split(":")
        # 盘符路径：X:\repos → ["X", "\repos", ...]
        if len(parts) >= 2 and len(parts[0]) == 1 and parts[0].isalpha() and parts[1][:1] in ("\\", "/"):
            path = parts[0] + ":" + parts[1]
            rest = parts[2:]
        else:
            path = parts[0]
            rest = parts[1:]
        depth, kind, label = 2, "oss", ""
        for r in rest:
            r = r.strip()
            if not r:
                continue
            if r.isdigit():
                depth = int(r)
            elif r.lower() in ("oss", "own"):
                kind = r.lower()
            else:
                label = r
        roots.append(normalize_root({"path": path, "depth": depth, "kind": kind, "label": label}))
    return roots


def load_config_file(path: str) -> tuple[list[dict], dict]:
    """读取 roots.json / --config 指定的 JSON 配置。"""
    with open(path, "r", encoding="utf-8") as f:
        data = json.load(f)
    if not isinstance(data, dict):
        raise ValueError("配置文件顶层必须是 JSON 对象")
    raw_roots = data.get("roots")
    if not isinstance(raw_roots, list):
        raise ValueError("配置文件缺少 roots 数组")
    roots = [normalize_root(r) for r in raw_roots if isinstance(r, dict) and r.get("path")]
    ledgers = normalize_ledgers(data.get("ledgers"))
    return roots, ledgers


def set_config(roots: list[dict], ledgers: dict) -> None:
    global SCAN_ROOTS, LEDGERS, ALLOW_OPEN_ROOTS
    SCAN_ROOTS = roots
    LEDGERS = ledgers
    ALLOW_OPEN_ROOTS = [c["path"] for c in SCAN_ROOTS]


def resolve_config(args) -> tuple[list[dict], dict, str]:
    """按 --roots > --config > --root > roots.json > 当前目录 的顺序确定扫描根。"""
    if args.roots:
        return parse_roots_arg(args.roots), {}, "命令行 --roots"
    if args.config:
        cfg_path = expand_path(args.config)
        roots, ledgers = load_config_file(cfg_path)
        return roots, ledgers, cfg_path
    if args.root:
        roots = []
        for r in args.root:
            label = os.path.basename(os.path.abspath(os.path.expanduser(r)).rstrip("\\/")) or "当前目录"
            roots.append(normalize_root({"path": r, "depth": 2, "kind": "oss", "label": label}))
        return roots, {}, "命令行 --root"
    if os.path.isfile(ROOTS_FILE):
        roots, ledgers = load_config_file(ROOTS_FILE)
        return roots, ledgers, ROOTS_FILE
    cwd = os.getcwd()
    root = normalize_root({"path": cwd, "depth": 2, "kind": "oss", "label": "当前目录"})
    return [root], {}, ""


def roots_signature() -> list:
    """用于判断缓存是否对应当前扫描配置。"""
    sig = []
    for c in SCAN_ROOTS:
        sig.append([
            os.path.normcase(c["path"]), c["depth"], bool(c["own"]), c["label"],
            c["ledger"], list(c.get("containers") or []), list(c.get("exclude") or []),
            bool(c.get("strict")),
        ])
    return sig


# ---------------------------------------------------------------- 基础工具


def now_str() -> str:
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def read_text(path: str, limit: int = 400_000) -> str:
    try:
        with open(path, "r", encoding="utf-8", errors="replace") as f:
            return f.read(limit)
    except OSError:
        return ""


def fmt_ts(ts: float) -> str:
    try:
        return datetime.fromtimestamp(ts).strftime("%Y-%m-%d %H:%M")
    except (OSError, OverflowError, ValueError):
        return ""


def mtime_of(path: str) -> float:
    try:
        return os.path.getmtime(path)
    except OSError:
        return 0.0


def allowed_dir_name(name: str) -> bool:
    """隐藏目录（.xxx）、下划线开头的缓存/临时目录、依赖与运行环境一律不进。"""
    if not name:
        return False
    if name[0] in "._":
        return False
    return name.lower() not in EXCLUDE_DIR_NAMES


def is_venv_dir(path: str) -> bool:
    """带 pyvenv.cfg 的是解释器环境，不是项目。"""
    try:
        return os.path.isfile(os.path.join(path, "pyvenv.cfg"))
    except OSError:
        return False


# github.com 下这些一级路径不是仓库，抓到就当没抓到
GITHUB_RESERVED = {
    "features", "sponsors", "sponsorships", "marketplace", "topics", "settings", "issues", "pulls",
    "actions", "about", "pricing", "login", "join", "apps", "collections", "trending", "explore",
    "notifications", "orgs", "users", "site", "security", "readme", "enterprise", "events", "blog",
    "codespaces", "discussions", "packages", "new", "organizations", "dashboard", "search", "shop",
}
# owner/repo 第二段是这些词时，说明抓到的是子页面（/issues 等），不是仓库
GITHUB_RESERVED_REPO = {
    "issues", "pulls", "releases", "wiki", "tree", "blob", "commits", "actions", "settings",
    "discussions", "packages", "tags", "graphs", "network", "compare", "archive", "raw",
}


def normalize_upstream(raw: str) -> tuple[str, str]:
    """把各种形态的上游串（git URL / package.json / 台账）规范化成 (url, owner/repo)。"""
    s = (raw or "").strip().strip("`").strip()
    if not s or s in ("—", "-", "－", "无", "本地改造", "未知"):
        return "", ""
    # 常见中文括号备注（如 `owner/repo（MIT）`），先切掉
    s = re.split(r"[（(]", s, maxsplit=1)[0].strip()
    # git+https:// / git+ssh:// / ssh://git@github.com/ 统一成 https
    s = re.sub(r"^(git\+|git://)", "", s, flags=re.I)
    s = re.sub(r"^ssh://", "", s, flags=re.I)
    s = re.sub(r"^git@github\.com:", "https://github.com/", s, flags=re.I)
    m = re.search(r"github\.com[/:]([^/\s?#]+)/([^/\s?#]+)", s, re.I)
    if m:
        owner = m.group(1).strip()
        repo = re.sub(r"\.git$", "", m.group(2).strip(), flags=re.I)
        if owner.lower() in GITHUB_RESERVED or repo.lower() in GITHUB_RESERVED_REPO:
            return "", ""
        if not repo:
            return "", ""
        return f"https://github.com/{owner}/{repo}", f"{owner}/{repo}"
    m = re.match(r"^([A-Za-z0-9._\-]+)/([A-Za-z0-9._\-]+)", s)
    if m and m.group(1).lower() not in GITHUB_RESERVED:
        return "", f"{m.group(1)}/{m.group(2)}"
    return "", ""


# ---------------------------------------------------------------- 台账解析（可选）


def clean_cell(raw: str) -> str:
    s = raw.strip()
    s = s.replace("<br>", " ").replace("<br/>", " ")
    s = re.sub(r"^\*\*(.*)\*\*$", r"\1", s).strip()
    s = s.strip("`").strip()
    return s


def clean_text(raw: str) -> str:
    """台账正文里手写的 markdown 强调 / 行内代码，展示前去掉。"""
    s = raw.strip()
    s = s.replace("<br>", " ").replace("<br/>", " ")
    s = s.replace("**", "").replace("`", "")
    s = re.sub(r"\s+", " ", s)
    return s.strip()


def split_row(line: str) -> list[str]:
    body = line.strip()
    if body.startswith("|"):
        body = body[1:]
    if body.endswith("|"):
        body = body[:-1]
    return [c.strip() for c in body.split("|")]


def is_sep_row(cells: list[str]) -> bool:
    return bool(cells) and all(re.fullmatch(r":?-{2,}:?", c or "") for c in cells if c != "")


def parse_ledger(path: str, kind: str) -> dict:
    """解析 markdown 表格台账（可选功能，格式容忍缺列与 —）。

    oss： 目录 | 上游 | 用途 | 运行时依赖
    own： 项目 | 一句话 | 入口 | 文件/体积 [| 版本控制]
    台账只用来补「用途原句 / 上游 / 运行依赖」，不是必需。
    """
    out: dict = {}
    text = read_text(path, 600_000)
    if not text:
        return out
    for line in text.replace("\r\n", "\n").split("\n"):
        if not line.strip().startswith("|"):
            continue
        cells = split_row(line)
        if len(cells) < 2 or is_sep_row(cells):
            continue
        name = clean_cell(cells[0])
        if not name or name in ("目录", "项目", "位置", "引用方", "页签"):
            continue
        if name.endswith(".tar.gz") or name.endswith(".zip"):
            continue
        if kind == "oss":
            upstream_raw = clean_cell(cells[1]) if len(cells) > 1 else ""
            use = clean_text(cells[2]) if len(cells) > 2 else ""
            deps = clean_text(cells[3]) if len(cells) > 3 else ""
        else:
            upstream_raw = ""
            use = clean_text(cells[1]) if len(cells) > 1 else ""
            deps = clean_text(cells[2]) if len(cells) > 2 else ""
        use = re.sub(r"[（(][^（）()]*[）)]$", "", use).strip() if use in ("—", "-") else use
        if use in ("—", "-", "－"):
            use = ""
        url, repo = normalize_upstream(upstream_raw)
        out[name] = {"use": use, "deps": deps, "upstreamRaw": upstream_raw, "url": url, "repo": repo}
    return out


def build_ledgers() -> dict:
    return {k: parse_ledger(p, k) for k, p in LEDGERS.items() if p}


def lookup_ledger(ledger: dict, name: str) -> dict | None:
    if name in ledger:
        return ledger[name]
    low = name.lower()
    for k, v in ledger.items():
        if k.lower() == low:
            return v
    return None


# ---------------------------------------------------------------- 人工目录（用途速览 + 分类）


def load_catalog() -> dict:
    """读 catalog.json：categories/ownCategories=分类定义，items=项目名 → 用途速览/分类/上游。

    文件缺失或写错都不影响扫描，只当没有整理层；修改后点「重新扫描」即可生效。
    """
    try:
        with open(CATALOG_FILE, "r", encoding="utf-8") as f:
            data = json.load(f)
        if not isinstance(data, dict):
            return {"categories": [], "ownCategories": [], "items": {}}
        cats = [c for c in (data.get("categories") or []) if isinstance(c, dict) and c.get("key")]
        own_cats = [c for c in (data.get("ownCategories") or []) if isinstance(c, dict) and c.get("key")]
        items = data.get("items") if isinstance(data.get("items"), dict) else {}
        return {"categories": cats, "ownCategories": own_cats, "items": items}
    except (OSError, ValueError, TypeError):
        return {"categories": [], "ownCategories": [], "items": {}}


def catalog_lookup(catalog: dict, name: str) -> dict:
    items = catalog.get("items") or {}
    hit = items.get(name)
    if isinstance(hit, dict):
        return hit
    low = name.lower()
    for k, v in items.items():
        if isinstance(v, dict) and k.lower() == low:
            return v
    return {}


def build_categories(catalog: dict) -> dict:
    oss = []
    seen = set()
    for c in catalog.get("categories") or []:
        k = str(c.get("key") or "").strip()
        if not k or k in seen:
            continue
        seen.add(k)
        oss.append({"key": k, "name": str(c.get("name") or k), "blurb": str(c.get("blurb") or "")})
    if OTHER_CAT["key"] not in seen:
        oss.append(dict(OTHER_CAT))

    own = []
    seen_own = set()
    for c in catalog.get("ownCategories") or []:
        k = str(c.get("key") or "").strip()
        if not k or k in seen_own:
            continue
        seen_own.add(k)
        own.append({"key": k, "name": str(c.get("name") or k), "blurb": str(c.get("blurb") or "")})
    if not own:
        own = [dict(c) for c in DEFAULT_OWN_CATEGORIES]
    return {"oss": oss, "own": own}


def own_category(name: str, catalog: dict) -> str:
    """自有工程的分类 key：catalog.json 里写了有效 category 就用，否则归第一个自有分类。"""
    cats = build_categories(catalog)["own"]
    valid = {c["key"] for c in cats}
    cat = catalog_lookup(catalog, name)
    if cat.get("category") in valid:
        return cat["category"]
    return cats[0]["key"] if cats else "own-project"


# ---------------------------------------------------------------- README 摘要


def readme_candidates(path: str) -> list:
    """README 候选文件（README.md 优先，其次 README_zh.md / README.upstream.md 这类）。"""
    try:
        names = os.listdir(path)
    except OSError:
        return []
    cands = []
    for n in names:
        low = n.lower()
        if low in README_NAMES:
            cands.append((0, len(n), low, n))
        elif low.startswith(README_PREFIX) and low.endswith((".md", ".rst")):
            cands.append((1, len(n), low, n))
    if not cands:
        return []
    cands.sort()
    return [os.path.join(path, c[3]) for c in cands]


def pick_readme(path: str) -> str:
    """挑一个 README 文件（不区分大小写，支持 README_zh.md）。"""
    c = readme_candidates(path)
    return c[0] if c else ""


def strip_md(line: str) -> str:
    s = line
    s = re.sub(r"!\[[^\]]*\]\([^)]*\)", "", s)          # 图片
    s = re.sub(r"\[([^\]]*)\]\([^)]*\)", r"\1", s)       # 链接留文字
    s = re.sub(r"<[^>]+>", "", s)                        # HTML 标签
    s = s.replace("**", "").replace("__", "").replace("~~", "")
    s = re.sub(r"`([^`]*)`", r"\1", s)
    return s.strip()


def is_junk_line(line: str) -> bool:
    """badge / 图片 / 纯链接 / 语言切换条 / 导航条 —— 都不是「说明」。"""
    s = line.strip()
    if not s:
        return True
    if s.startswith(("#", ">", "|", "```", "~~~", "![", "[![", "<")):
        return True
    if s.startswith("[") and "](" in s and len(strip_md(s)) < 30:
        return True
    if re.fullmatch(r"[\[\(].*[\]\)]", s):
        return True
    body = strip_md(s)
    if len(body) < 8:
        return True
    if re.search(r"(github\s*stars?|star[- ]history|stargazers|请给个\s*star)", s, re.I):
        return True
    seps = s.count(" | ") + s.count(" · ") + s.count(" ·")
    if seps >= 2 and body[-1:] not in ".。！!？?":
        return True
    return False


def readme_summary(path: str) -> str:
    """README 首个有效段落（跳 badge / 图片 / 纯链接 / HTML 行），截 220 字。"""
    f = pick_readme(path)
    if not f:
        return ""
    try:
        if os.path.getsize(f) > README_MAX_BYTES:
            return ""
        with open(f, "r", encoding="utf-8", errors="replace") as fh:
            text = fh.read(README_MAX_BYTES)
    except OSError:
        return ""

    text = text.replace("\r\n", "\n")
    # 去掉代码块，避免把示例当说明
    text = re.sub(r"```.*?```", "", text, flags=re.S)
    # 去掉跨行 HTML 标签（<p align="center"> 里塞 <img alt="..."> 这种）
    text = re.sub(r"<[A-Za-z/][^>]{0,800}>", "", text, flags=re.S)
    blocks = re.split(r"\n\s*\n", text)
    for block in blocks[:80]:
        parts = []
        for raw in block.split("\n"):
            if is_junk_line(raw):
                continue
            s = strip_md(raw)
            s = re.sub(r"\s+", " ", s).strip()
            if s:
                parts.append(s)
        if not parts:
            continue
        desc = " ".join(parts).strip()
        # 整段是导航条 / 语言切换条（一堆 | · • 隔开的短词），不是说明
        seps = desc.count("|") + desc.count("·") + desc.count("•")
        if seps >= 3 and desc[-1:] not in ".。！!？?":
            continue
        if len(desc) < 30:  # 只有标题 / 口号，不是说明，继续往下找
            continue
        desc = re.sub(r"\s+", " ", desc)
        if len(desc) > DESC_MAX_LEN:
            desc = desc[:DESC_MAX_LEN].rstrip("，。、；：,. ") + "…"
        return desc
    return ""


# ---------------------------------------------------------------- 特征识别


def read_small(path: str, limit: int = 64 * 1024) -> str:
    try:
        if os.path.getsize(path) > 4 * 1024 * 1024:
            return ""
        with open(path, "r", encoding="utf-8", errors="replace") as f:
            return f.read(limit)
    except OSError:
        return ""


def upstream_from_text(text: str, pattern: str, keys: tuple = ()) -> tuple[str, str]:
    """在配置文本里按 pattern 找候选值，命中第一个能归一化成仓库的。"""
    if not text:
        return "", ""
    for m in re.finditer(pattern, text, re.M | re.I):
        if keys and m.group("k").lower() not in keys:
            continue
        url, repo = normalize_upstream(m.group("v"))
        if repo:
            return (url or f"https://github.com/{repo}"), repo
    return "", ""


def upstream_from_package_json(path: str) -> tuple[str, str]:
    f = os.path.join(path, "package.json")
    if not os.path.isfile(f):
        return "", ""
    try:
        with open(f, "r", encoding="utf-8", errors="replace") as fh:
            data = json.loads(fh.read(256 * 1024))
    except (OSError, ValueError):
        return "", ""
    if not isinstance(data, dict):
        return "", ""
    cands = []
    repo = data.get("repository")
    if isinstance(repo, dict):
        cands.extend([repo.get("url"), repo.get("web")])
    elif isinstance(repo, str):
        cands.append(repo)
    cands.append(data.get("homepage"))
    bugs = data.get("bugs")
    if isinstance(bugs, dict):
        cands.append(bugs.get("url"))
    for c in cands:
        if isinstance(c, str):
            url, rp = normalize_upstream(c)
            if rp:
                return (url or f"https://github.com/{rp}"), rp
    return "", ""


def upstream_from_toml(path: str, name: str) -> tuple[str, str]:
    """pyproject.toml / Cargo.toml：只认 repository / homepage / source 这类键。"""
    f = os.path.join(path, name)
    if not os.path.isfile(f):
        return "", ""
    keys = ("homepage", "repository", "repo", "source", "code", "git", "github", "url",
            "homepage-url", "repository-url", "source-url")
    return upstream_from_text(read_small(f), r'^\s*(?P<k>[\w.\-]+)\s*=\s*["\'](?P<v>[^"\']+)["\']', keys)


def upstream_from_setup_py(path: str) -> tuple[str, str]:
    f = os.path.join(path, "setup.py")
    if not os.path.isfile(f):
        return "", ""
    return upstream_from_text(read_small(f), r'(?P<k>url|project_urls)\s*=\s*["\'](?P<v>[^"\']+)["\']', ("url", "project_urls"))


def looks_like_own_repo(repo: str, name: str) -> bool:
    """README 抓到的是不是「这个项目自己」的仓库。

    只看首屏仍然会抓到依赖、友链，所以要求仓库名与目录名互相包含，
    否则宁可判未知。
    """
    a = re.sub(r"[^a-z0-9]", "", re.sub(r"-(main|master)$", "", name.lower()))
    b = re.sub(r"[^a-z0-9]", "", repo.split("/")[-1].lower())
    if not a or not b:
        return False
    return a in b or b in a


def upstream_from_readme(path: str, name: str = "") -> tuple[str, str]:
    """README 首屏（前 40 个非空行、跳过表格行）里的第一个仓库链接。

    只看首屏是有意的：整篇扫会把 API 目录、友链、赞助商当成上游。
    README.md 没链接时再看 README_zh.md 这类同族文件（最多 4 个）。
    """
    for f in readme_candidates(path)[:4]:
        text = read_small(f, 8192).replace("\r\n", "\n")
        lines = [ln for ln in text.split("\n") if ln.strip() and not ln.lstrip().startswith("|")]
        for ln in lines[:40]:
            for m in re.finditer(r"https?://(?:www\.)?github\.com/([A-Za-z0-9._\-]+)/([A-Za-z0-9._\-]+)", ln, re.I):
                url, repo = normalize_upstream(m.group(0))
                if repo and (not name or looks_like_own_repo(repo, name)):
                    return url, repo
    return "", ""


def upstream_from_metadata(path: str, name: str = "") -> tuple[str, str, str]:
    """按 package.json → pyproject.toml → Cargo.toml → setup.py → README 顺序找。"""
    for fn, label in (
        (upstream_from_package_json, "package.json"),
        (lambda p: upstream_from_toml(p, "pyproject.toml"), "pyproject.toml"),
        (lambda p: upstream_from_toml(p, "Cargo.toml"), "Cargo.toml"),
        (upstream_from_setup_py, "setup.py"),
        (lambda p: upstream_from_readme(p, name), "README"),
    ):
        try:
            url, repo = fn(path)
        except (OSError, ValueError, TypeError):
            continue
        if repo:
            return url or f"https://github.com/{repo}", repo, label
    return "", "", ""


def probe_dir(path: str) -> dict:
    """一次 scandir 拿齐特征，不做深递归。"""
    info = {
        "git": False, "branch": "", "gitUrl": "", "repo": "",
        "readme": "", "readmeName": "", "code": [], "actions": False,
        "venv": "", "nodeModules": False, "weak": False, "strong": False,
        "metaUrl": "", "metaRepo": "", "metaFrom": "",
    }
    try:
        entries = list(os.scandir(path))
    except OSError:
        return info

    names = {}
    dirs = set()
    for e in entries:
        try:
            if e.is_dir(follow_symlinks=False):
                dirs.add(e.name)
                names[e.name.lower()] = e.name
            else:
                names[e.name.lower()] = e.name
        except OSError:
            continue

    # .git
    if ".git" in dirs:
        cfg = os.path.join(path, ".git", "config")
        if os.path.isfile(cfg):
            text = read_text(cfg, 20_000)
            m = re.search(r"^\s*url\s*=\s*(\S+)", text, re.M)
            if m:
                url, repo = normalize_upstream(m.group(1))
                info["gitUrl"], info["repo"] = url, repo
                info["git"] = True
        if not info["git"] and os.path.isdir(os.path.join(path, ".git")):
            info["git"] = True
        head = os.path.join(path, ".git", "HEAD")
        if os.path.isfile(head):
            h = read_text(head, 200).strip()
            if h.startswith("ref:"):
                info["branch"] = h.split("/")[-1].strip()
    if info["git"]:
        info["strong"] = True
        info["actions"] = True

    # README
    low_names = list(names.keys())
    for n in low_names:
        if n in README_NAMES:
            info["readme"] = os.path.join(path, names[n])
            info["readmeName"] = names[n]
            break
    if not info["readme"]:
        for n in low_names:
            if n.startswith(README_PREFIX) and n.endswith(".md"):
                info["readme"] = os.path.join(path, names[n])
                info["readmeName"] = names[n]
                break
    if info["readme"]:
        info["weak"] = True

    # 代码清单
    for n in MARK_CODE:
        if n in low_names:
            info["code"].append(names[n])
    if info["code"]:
        info["strong"] = True

    # .github/workflows
    if ".github" in dirs and os.path.isdir(os.path.join(path, ".github", "workflows")):
        info["actions"] = True
        info["strong"] = True

    # 依赖装没装
    for v in (".venv", "venv", "env"):
        if v in dirs:
            info["venv"] = v
            break
    info["nodeModules"] = "node_modules" in dirs

    # 上游：.git 没给出来时才翻元数据（package.json / pyproject / Cargo / setup.py / README）
    if not info["repo"]:
        info["metaUrl"], info["metaRepo"], info["metaFrom"] = upstream_from_metadata(
            path, os.path.basename(path.rstrip("\\/")))
    return info


def readme_desc(path: str) -> str:
    return readme_summary(path)


# ---------------------------------------------------------------- 发现 + 组装


def discover(roots_cfg: list[dict], ledgers: dict, catalog: dict | None = None) -> tuple[list[dict], list[str]]:
    catalog = catalog or {"categories": [], "ownCategories": [], "items": {}}
    items: list[dict] = []
    errors: list[str] = []
    for cfg in roots_cfg:
        root = cfg["path"]
        ledger = ledgers.get(cfg["ledger"], {})
        if not os.path.isdir(root):
            errors.append(f"扫描根不存在：{root}")
            continue
        maxdepth = cfg["depth"]
        containers = {c.lower() for c in (cfg.get("containers") or [])}
        excluded = set(cfg.get("exclude") or [])
        queue: list[tuple[str, int, int]] = [(root, 0, maxdepth)]
        while queue:
            cur, depth, md = queue.pop(0)
            try:
                entries = sorted(os.scandir(cur), key=lambda e: e.name.lower())
            except OSError as e:
                errors.append(f"{cur} 读取失败：{e}")
                continue
            for e in entries:
                try:
                    if not e.is_dir(follow_symlinks=False):
                        continue
                except OSError:
                    continue
                name = e.name
                if not allowed_dir_name(name):
                    continue
                if name.lower() in excluded:
                    continue  # 配置里排除的目录：不进看板、不下钻
                p = e.path
                if name.lower().endswith(".git"):
                    continue  # 裸库不是项目
                if is_venv_dir(p):
                    continue
                d = depth + 1

                probe = probe_dir(p)
                hit_ledger = lookup_ledger(ledger, name)
                # 深度 3 只认强特征（.git / 代码清单 / workflows），
                # 免得把采样目录里一堆只有 README 的子文件夹当项目
                strong_only = d >= 3
                marked = probe["strong"] or (probe["weak"] and not strong_only)
                name_suffix = bool(re.search(r"-(main|master)$", name, re.I))
                if not marked and name_suffix and not strong_only:
                    marked = True

                if cfg["own"]:
                    # 自有根：顶层目录要么是项目，要么是 containers 里配置的分类容器；
                    # 容器的直接子目录算项目（strict=true 时要求带项目特征）。
                    rel_parts = os.path.relpath(p, root).split(os.sep)
                    if len(rel_parts) == 1:
                        hit = name.lower() not in containers
                    elif len(rel_parts) == 2:
                        hit = (rel_parts[0].lower() in containers) and (marked if cfg.get("strict") else True)
                    else:
                        hit = False
                else:
                    hit = bool(hit_ledger) or marked

                if hit:
                    items.append(make_item(p, name, cfg, probe, hit_ledger, ledger, root,
                                           catalog=catalog))
                    # 台账里整体登记的目录（如一个源码汇总仓），若内部另有独立 .git 仓库，
                    # 也单列出来，否则会漏掉子项目
                    if not cfg["own"] and hit_ledger:
                        for sub in find_sub_repos(p):
                            sp = os.path.join(p, sub)
                            items.append(make_item(sp, sub, cfg, probe_dir(sp), hit_ledger,
                                                   ledger, root, parent=name, catalog=catalog))
                    continue  # 命中即止，避免把 monorepo 的子目录全列出来
                if d < md:
                    queue.append((p, d, maxdepth))
    return items, errors


def find_sub_repos(path: str) -> list[str]:
    """直接子目录里自带 .git 的（只一层，不递归）。"""
    out = []
    try:
        with os.scandir(path) as it:
            for e in it:
                try:
                    if not e.is_dir(follow_symlinks=False):
                        continue
                except OSError:
                    continue
                if not allowed_dir_name(e.name):
                    continue
                if os.path.isfile(os.path.join(e.path, ".git", "config")):
                    out.append(e.name)
    except OSError:
        pass
    return sorted(out)


def inherited_ledger(path: str, root: str, ledger: dict) -> dict | None:
    """子项目没有自己的台账行时，继承父目录那行。"""
    cur = os.path.dirname(path)
    rootn = os.path.normcase(root.rstrip("\\/"))
    while cur and os.path.normcase(cur) != rootn:
        base = os.path.basename(cur)
        hit = lookup_ledger(ledger, base)
        if hit:
            return hit
        parent = os.path.dirname(cur)
        if parent == cur:
            break
        cur = parent
    return None


def make_item(path, name, cfg, probe, hit_ledger, ledger, root, parent: str = "",
              catalog: dict | None = None) -> dict:
    catalog = catalog or {"categories": [], "ownCategories": [], "items": {}}
    own = cfg["own"]
    inherited = parent
    led = hit_ledger
    if not led:
        led = inherited_ledger(path, root, ledger)
        if led and not inherited:
            inherited = os.path.basename(os.path.dirname(path))
    registered = bool(led)

    use = (led or {}).get("use", "")
    deps = (led or {}).get("deps", "")
    cat = catalog_lookup(catalog, name)

    # 归类：catalog.json 可以改判一个项目的归属（如放在自有目录里的第三方仓）
    kind = "own" if own else "oss"
    if cat.get("kind") in ("oss", "own"):
        kind = cat["kind"]
    if kind == "oss":
        valid = {c["key"] for c in build_categories(catalog)["oss"]}
        category = cat.get("category") if cat.get("category") in valid else OTHER_CAT["key"]
    else:
        category = own_category(name, catalog)

    # 上游解析：.git → 台账 → 人工目录 → 元数据（package.json/pyproject/...）
    cat_url, cat_repo = normalize_upstream(str(cat.get("repo") or ""))
    candidates = [
        ("git", probe["gitUrl"], probe["repo"]),
        ("台账", (led or {}).get("url", ""), (led or {}).get("repo", "")),
        ("速览", cat_url, cat_repo),
        (probe["metaFrom"] or "元数据", probe["metaUrl"], probe["metaRepo"]),
    ]
    url, repo, upstream_from = "", "", ""
    for src, u, r in candidates:
        if r and "/" in r:
            url = u or f"https://github.com/{r}"
            repo = r
            upstream_from = src
            break

    readme_text = readme_desc(path) if probe["readme"] else ""
    # 用途优先级：catalog 速览（卡片用）→ 台账原句 → README 首段
    cat_desc = str(cat.get("desc") or "").strip()
    desc = cat_desc or use
    source = "速览" if cat_desc else ("台账" if use else "")
    if not desc:
        desc = readme_text
        source = "README" if desc else ""
    needs_note = not desc
    if needs_note:
        desc = "说明待补"
        source = ""

    return {
        "name": name,
        "path": path,
        "rel": os.path.relpath(path, root),
        "root": root,
        "rootLabel": cfg["label"],
        "own": own,
        "kind": kind,
        "category": category,
        "parent": parent,
        "registered": registered,
        "inheritedFrom": inherited,
        "desc": desc,
        "descSource": source,
        "needsNote": needs_note,
        "use": use,
        "readmeText": readme_text,
        "deps": deps,
        "upstream": url,
        "repo": repo,
        "upstreamFrom": upstream_from,
        "upstreamRaw": (led or {}).get("upstreamRaw", ""),
        "git": probe["git"],
        "branch": probe["branch"],
        "venv": probe["venv"],
        "nodeModules": probe["nodeModules"],
        "hasReadme": bool(probe["readme"]),
        "readmeName": probe["readmeName"],
        "code": probe["code"],
        "actions": probe["actions"],
        "mtime": mtime_of(path),
        "updated": fmt_ts(mtime_of(path)),
        "sizeBytes": None,
    }


# ---------------------------------------------------------------- 体积统计


def dir_size(path: str, deadline: float) -> tuple[int, str]:
    """递归统计（scandir 手写栈），带时间/文件数硬保护。"""
    total = 0
    files = 0
    stack = [path]
    tick = 0
    while stack:
        cur = stack.pop()
        try:
            with os.scandir(cur) as it:
                for e in it:
                    tick += 1
                    if tick % 128 == 0 and time.time() > deadline:
                        return total, "timeout"
                    try:
                        if e.is_dir(follow_symlinks=False):
                            if e.name.lower() in SIZE_SKIP_DIRS:
                                continue
                            stack.append(e.path)
                        else:
                            total += e.stat(follow_symlinks=False).st_size
                            files += 1
                            if files > ITEM_FILE_CAP:
                                return total, "too_many"
                    except OSError:
                        continue
        except OSError:
            continue
    return total, "ok"


def run_sizes(scan_id: int, todo: list[dict]) -> None:
    """逐个补体积；超预算的记 -1（未统计），下次扫描重试。"""
    t_all = time.time() + TOTAL_SIZE_BUDGET
    for it in todo:
        if scan_id != _state["scanId"]:
            return
        remain = t_all - time.time()
        if remain <= 0.2:
            with _lock:
                _state["sizes"][it["path"]] = -1
            continue
        size, state = dir_size(it["path"], time.time() + min(ITEM_SIZE_BUDGET, remain))
        with _lock:
            _state["sizes"][it["path"]] = size if state == "ok" else -1
            _state["sizeDone"] = len([v for v in _state["sizes"].values() if v != 0])
    with _lock:
        _state["sizeRunning"] = False
    persist_cache()


def start_sizes(scan_id: int, items: list[dict]) -> None:
    """先沿用上一轮算好的体积（秒出），只补没算过的。"""
    with _lock:
        prev = dict(_state["sizes"])
    seed = {}
    for it in items:
        v = prev.get(it["path"])
        if isinstance(v, int) and v > 0:
            seed[it["path"]] = v
    with _lock:
        _state["sizes"] = seed
        _state["sizeDone"] = len(seed)
        _state["sizeTotal"] = len(items)
        _state["sizeRunning"] = True
    todo = [it for it in items if it["path"] not in seed]
    if not todo:
        with _lock:
            _state["sizeRunning"] = False
        return
    threading.Thread(target=run_sizes, args=(scan_id, todo), daemon=True).start()


# ---------------------------------------------------------------- 汇总


def build_payload(force: bool = False) -> dict:
    with _lock:
        cached = _state["data"]
        fresh = cached is not None and (time.time() - _state["ts"]) < CACHE_TTL
    if cached is not None and fresh and not force:
        return decorate(cached)

    with _scan_lock:
        with _lock:
            if not force and _state["data"] is not None and (time.time() - _state["ts"]) < CACHE_TTL:
                return decorate(_state["data"])
        return _scan_and_store()


def _count_by(items: list[dict], field: str) -> dict:
    out: dict = {}
    for it in items:
        k = it.get(field) or "未知"
        out[k] = out.get(k, 0) + 1
    return dict(sorted(out.items(), key=lambda kv: -kv[1]))


def _scan_and_store() -> dict:
    t0 = time.time()
    ledgers = build_ledgers()
    catalog = load_catalog()
    items, errors = discover(SCAN_ROOTS, ledgers, catalog)

    # 去重（同一真实路径只留一份，按根顺序先到先得）
    seen, uniq = set(), []
    for it in items:
        key = os.path.normcase(os.path.realpath(it["path"]))
        if key in seen:
            continue
        seen.add(key)
        uniq.append(it)

    # 开源项目在前、按分类名排序；自有工程按自有分类顺序
    cats = build_categories(catalog)
    cat_order = {c["key"]: i for i, c in enumerate(cats["oss"])}
    own_order = {c["key"]: i for i, c in enumerate(cats["own"])}
    uniq.sort(key=lambda x: (
        0 if x["kind"] == "oss" else 1,
        (cat_order.get(x["category"], 99) if x["kind"] == "oss" else own_order.get(x["category"], 99)),
        x["name"].lower(),
    ))

    stats = {
        "total": len(uniq),
        "git": sum(1 for x in uniq if x["git"]),
        "deps": sum(1 for x in uniq if x["venv"] or x["nodeModules"]),
        "unregistered": sum(1 for x in uniq if not x["registered"]),
        "own": sum(1 for x in uniq if x["kind"] == "own"),
        "oss": sum(1 for x in uniq if x["kind"] == "oss"),
        "needsNote": sum(1 for x in uniq if x["needsNote"]),
        "thirdParty": sum(1 for x in uniq if x["kind"] == "oss"),
        "upstreamKnown": sum(1 for x in uniq if x["repo"]),
        "upstreamUnknown": sum(1 for x in uniq if not x["repo"]),
        "upstreamBySource": _count_by(uniq, "upstreamFrom"),
    }
    payload = {
        "generatedAt": now_str(),
        "elapsedMs": int((time.time() - t0) * 1000),
        "host": os.environ.get("COMPUTERNAME", "") or socket.gethostname(),
        "user": os.environ.get("USERNAME", ""),
        "port": PORT,
        "items": uniq,
        "stats": stats,
        "categories": cats,
        "catalog": {"exists": os.path.isfile(CATALOG_FILE), "items": len(catalog.get("items") or {})},
        "roots": [{"path": c["path"], "depth": c["depth"], "own": c["own"], "label": c["label"],
                   "exists": os.path.isdir(c["path"])} for c in SCAN_ROOTS],
        "ledgers": {k: {"path": v, "exists": os.path.isfile(v), "rows": len(ledgers.get(k, {}))}
                    for k, v in LEDGERS.items()},
        "errors": errors,
    }
    with _lock:
        _state["data"] = payload
        _state["ts"] = time.time()
        _state["errors"] = errors
        _state["scanId"] += 1
        scan_id = _state["scanId"]
        _state["refreshing"] = False
    start_sizes(scan_id, uniq)
    persist_cache()
    return decorate(payload)


def decorate(payload: dict) -> dict:
    """把后台算好的体积、进度合并进返回体（payload 本体不改）。"""
    with _lock:
        sizes = _state["sizes"]
        meta = {
            "sizeDone": _state["sizeDone"],
            "sizeTotal": _state["sizeTotal"],
            "sizeRunning": _state["sizeRunning"],
            "refreshing": _state["refreshing"],
        }
    out = dict(payload)
    items = []
    total_size = 0
    pending = 0
    for it in payload["items"]:
        v = sizes.get(it["path"])
        n = dict(it)
        n["sizeBytes"] = v
        if v is None:
            pending += 1
        elif v > 0:
            total_size += v
        items.append(n)
    out["items"] = items
    out["sizes"] = {
        "done": meta["sizeDone"],
        "total": meta["sizeTotal"] or len(items),
        "running": meta["sizeRunning"],
        "pending": pending,
    }
    out["refreshing"] = meta["refreshing"]
    st = dict(payload["stats"])
    st["sizeBytes"] = total_size
    st["sizePending"] = pending
    out["stats"] = st
    return out


def persist_cache() -> None:
    try:
        with _lock:
            data = _state["data"]
            sizes = dict(_state["sizes"])
        if not data:
            return
        blob = {"ts": time.time(), "data": data, "sizes": sizes, "roots": roots_signature()}
        tmp = CACHE_FILE + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(blob, f, ensure_ascii=False)
        os.replace(tmp, CACHE_FILE)
    except OSError:
        pass


def load_cache() -> bool:
    try:
        if not os.path.isfile(CACHE_FILE):
            return False
        with open(CACHE_FILE, "r", encoding="utf-8") as f:
            blob = json.load(f)
        if blob.get("roots") != roots_signature():
            return False  # 扫描根变了，旧缓存作废
        data = blob.get("data")
        if not isinstance(data, dict) or not data.get("items"):
            return False
        with _lock:
            _state["data"] = data
            _state["ts"] = float(blob.get("ts") or 0)
            _state["sizes"] = {k: v for k, v in (blob.get("sizes") or {}).items() if isinstance(v, int)}
            _state["sizeTotal"] = len(data["items"])
            _state["sizeDone"] = len(_state["sizes"])
            _state["sizeRunning"] = False
        return True
    except (OSError, ValueError, TypeError):
        return False


def warm_start() -> None:
    """有缓存就先给缓存，后台重扫一遍。"""
    if not load_cache():
        _scan_and_store()
        return
    with _lock:
        _state["refreshing"] = True

    def job():
        try:
            _scan_and_store()
        except Exception:  # 后台线程兜底
            with _lock:
                _state["refreshing"] = False

    threading.Thread(target=job, daemon=True).start()


# ---------------------------------------------------------------- HTTP


def open_path(target: str) -> dict:
    if not target:
        return {"ok": False, "msg": "缺少路径"}
    p = os.path.normpath(target)
    if not os.path.exists(p):
        return {"ok": False, "msg": "路径不存在"}
    real = os.path.normcase(os.path.realpath(p))
    allowed = False
    for r in ALLOW_OPEN_ROOTS:
        try:
            rr = os.path.normcase(os.path.realpath(r))
        except OSError:
            continue
        if not os.path.isdir(rr) and not os.path.isdir(r):
            continue
        if real == rr or real.startswith(rr + os.sep):
            allowed = True
            break
    if not allowed:
        return {"ok": False, "msg": "该路径不在允许范围"}
    try:
        if hasattr(os, "startfile"):
            os.startfile(p)  # noqa: S606  Windows
        elif sys.platform == "darwin":
            subprocess.Popen(["open", p])
        else:
            subprocess.Popen(["xdg-open", p])
        return {"ok": True}
    except OSError as e:
        return {"ok": False, "msg": str(e)}


class Handler(BaseHTTPRequestHandler):
    server_version = "GithubProjects/1.0"

    def log_message(self, fmt, *args):
        pass

    def _send(self, code: int, body: bytes, ctype: str):
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        try:
            self.wfile.write(body)
        except (BrokenPipeError, ConnectionAbortedError):
            pass

    def _json(self, obj, code: int = 200):
        self._send(code, json.dumps(obj, ensure_ascii=False).encode("utf-8"), "application/json; charset=utf-8")

    def do_GET(self):
        parsed = urlparse(self.path)
        path = unquote(parsed.path)
        qs = parse_qs(parsed.query)

        if path in ("/", "/index.html"):
            html_path = os.path.join(BASE_DIR, "index.html")
            if not os.path.isfile(html_path):
                self._send(500, b"index.html missing", "text/plain; charset=utf-8")
                return
            self._send(200, read_text(html_path, 5_000_000).encode("utf-8"), "text/html; charset=utf-8")
            return

        if path == "/api/scan":
            force = qs.get("force", ["0"])[0] == "1"
            try:
                self._json(build_payload(force=force))
            except Exception as e:  # 兜底，不让页面白屏
                self._json({"error": f"{type(e).__name__}: {e}"}, 500)
            return

        if path == "/api/sizes":
            with _lock:
                self._json({
                    "sizes": dict(_state["sizes"]),
                    "done": _state["sizeDone"],
                    "total": _state["sizeTotal"],
                    "running": _state["sizeRunning"],
                })
            return

        if path == "/api/open":
            self._json(open_path(qs.get("path", [""])[0]))
            return

        if path == "/api/ping":
            self._json({"ok": True, "port": PORT})
            return

        if path in ("/api/shutdown", "/api/quit"):
            self._json({"ok": True})
            threading.Thread(target=lambda: (time.sleep(0.25), os._exit(0)), daemon=True).start()
            return

        self._send(404, b"not found", "text/plain; charset=utf-8")

    def do_POST(self):
        parsed = urlparse(self.path)
        path = unquote(parsed.path)
        try:
            n = int(self.headers.get("Content-Length") or 0)
        except ValueError:
            n = 0
        raw = self.rfile.read(min(n, 65536)) if n > 0 else b""
        if path == "/api/open":
            body = {}
            if raw:
                try:
                    body = json.loads(raw.decode("utf-8", "replace"))
                except ValueError:
                    body = {}
            target = ""
            if isinstance(body, dict):
                target = str(body.get("path") or "")
            self._json(open_path(target))
            return
        if path in ("/api/shutdown", "/api/quit"):
            self._json({"ok": True})
            threading.Thread(target=lambda: (time.sleep(0.25), os._exit(0)), daemon=True).start()
            return
        if path == "/api/scan":
            self._json(build_payload(force=True))
            return
        self._send(404, b"not found", "text/plain; charset=utf-8")


def already_running(port: int) -> bool:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.settimeout(0.35)
        return s.connect_ex((HOST, port)) == 0


def main() -> None:
    global PORT
    ap = argparse.ArgumentParser(
        description="GitHub 项目看板：只读扫描本机开源项目与自有工程，生成本地只读网页看板")
    ap.add_argument("--port", type=int, default=PORT, help="监听端口（默认 8801）")
    ap.add_argument("--no-open", action="store_true", help="只启动服务，不自动打开浏览器")
    ap.add_argument("--roots", help="逗号分隔的扫描根：路径[:深度[:类型(oss|own)[:名称]]]，"
                                    "例如 \"~/repos:2:oss,~/myprojects:2:own\"")
    ap.add_argument("--root", action="append", default=[], help="单个扫描根目录（可重复；等价于 --roots 里的 oss 根）")
    ap.add_argument("--config", help="roots.json 配置文件路径")
    args = ap.parse_args()

    PORT = args.port
    try:
        roots, ledgers, source = resolve_config(args)
    except (OSError, ValueError) as e:
        print(f"读取配置失败：{e}", file=sys.stderr)
        sys.exit(1)

    set_config(roots, ledgers)

    if not source:
        print("[提示] 未找到扫描根配置（--roots / --config / 同目录 roots.json）。")
        print(f"[提示] 默认扫描当前目录：{roots[0]['path']}")
        print("[提示] 指定扫描目录示例：python server.py --roots \"~/repos:2:oss,~/myprojects:2:own\"")
        print("[提示] 或复制 roots.json.example 为 roots.json 后按需修改。")
    else:
        print(f"扫描根来自：{source}")
        for r in roots:
            print(f"  - [{r['kind']}] {r['path']}  (depth={r['depth']}, label={r['label']})")

    url = f"http://{HOST}:{PORT}/"

    if already_running(PORT):
        if not args.no_open:
            webbrowser.open(url)
        print(f"已在运行：{url}")
        return

    load_cache()  # 先吃缓存，首屏立刻有数据
    threading.Thread(target=warm_start, daemon=True).start()

    httpd = ThreadingHTTPServer((HOST, PORT), Handler)
    print(f"github-projects 已启动：{url}  (Ctrl+C 退出)")
    if not args.no_open:
        threading.Timer(0.6, lambda: webbrowser.open(url)).start()
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        print("\n已退出")
    finally:
        httpd.server_close()


if __name__ == "__main__":
    try:
        sys.stdout.reconfigure(line_buffering=True)
    except (AttributeError, ValueError):
        pass
    main()
