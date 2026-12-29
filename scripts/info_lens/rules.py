"""规则层：确定性采集形式、载体、过程证据与缺失层关键词兜底。

不联网、不调用模型、不依赖时间与随机数。所有函数均为纯规则逻辑，
输入来自 ChangeSet / ReviewRequest / 测试日志文本，输出为 models 中的数据结构。
"""
from __future__ import annotations

import ast
import fnmatch
import json
import os
import re
import stat
import sys
import tomllib
from pathlib import Path

from .git_tools import parse_diff_lines, read_files_at_ref, tree_files
from .log_parser import has_trusted_output, parse_test_log, shows_pass
from .models import (
    AffectedCaller,
    CallerHit,
    CarrierEvidence,
    CarrierFile,
    ChangeSet,
    ChangedFile,
    Conclusion,
    DiffLine,
    Finding,
    FormEvidence,
    FormFile,
    GapItem,
    GapKind,
    NextStep,
    NewDependency,
    OpenQuestion,
    ProcessEvidence,
    ReviewRequest,
    RuleOutput,
    SideEffectHit,
)

# ---------------------------------------------------------------- 路径分类

_CODE_EXTS = {
    ".py", ".pyi", ".js", ".jsx", ".ts", ".tsx", ".mjs", ".cjs", ".vue", ".svelte",
    ".java", ".kt", ".go", ".rs", ".rb", ".php", ".cs", ".c", ".h", ".cpp", ".hpp", ".swift",
}
_TEST_DIRS = {"tests", "test", "__tests__", "spec"}
_DEPENDENCY_FILES = {
    "pyproject.toml", "setup.py", "setup.cfg", "pipfile", "pipfile.lock",
    "poetry.lock", "uv.lock", "package.json", "package-lock.json", "yarn.lock",
    "pnpm-lock.yaml", "go.mod", "go.sum", "cargo.toml", "cargo.lock", "pom.xml",
    "build.gradle", "build.gradle.kts", "composer.json", "gemfile", "gemfile.lock",
    "environment.yml",
}
_CONFIG_EXTS = {".ini", ".cfg", ".conf", ".toml", ".yaml", ".yml", ".properties", ".json", ".bat", ".sh", ".ps1"}
_CONFIG_NAMES = {"dockerfile", "makefile", ".gitignore"}
_CONFIG_NAME_RES = [
    re.compile(
        r"^(?:vite|webpack|rollup|jest|vitest|playwright|cypress|next|nuxt|babel"
        r"|eslint|postcss|tailwind|svelte|astro)\.config\.[a-z]+$"
    ),
    re.compile(r"^tsconfig[^/]*\.json$"),
    re.compile(r"^\.eslintrc"),
    re.compile(r"^\.prettierrc"),
]


def _suffix(name: str) -> str:
    """取小写扩展名；纯隐藏文件（如 .env）返回空串。"""
    i = name.rfind(".")
    return name[i:].lower() if i > 0 else ""


def _norm_path(path: str) -> str:
    rel = (path or "").replace("\\", "/")
    while rel.startswith("./"):
        rel = rel[2:]
    return rel.lstrip("/")


def classify_path(path: str) -> tuple[bool, bool, bool, bool]:
    """返回 (is_test, is_config, is_dependency, is_code)。"""
    rel = _norm_path(path)
    parts = [p for p in rel.split("/") if p]
    if not parts:
        return False, False, False, False
    dirs = [p.lower() for p in parts[:-1]]
    name = parts[-1]
    lower = name.lower()
    suffix = _suffix(lower)

    is_test = any(d in _TEST_DIRS for d in dirs) or (
        (lower.startswith("test_") and lower.endswith(".py"))
        or lower.endswith("_test.py")
        or lower.endswith("_test.go")
        or re.search(r"\.(?:test|spec)\.[^.]+$", lower) is not None
        or lower in {"conftest.py", "tests.py"}
    )

    is_dependency = (
        lower in _DEPENDENCY_FILES
        or fnmatch.fnmatch(lower, "requirements*.txt")
        or ("requirements" in dirs and suffix == ".txt")
    )

    is_config = (
        lower.startswith(".env")
        or suffix in _CONFIG_EXTS
        or lower in _CONFIG_NAMES
        or lower.startswith("dockerfile.")
        or any(p.match(lower) for p in _CONFIG_NAME_RES)
        or ".github" in dirs
    )

    is_code = suffix in _CODE_EXTS
    return is_test, is_config, is_dependency, is_code


# ---------------------------------------------------------------- 需求条目化

_LIST_MARKER_RES = [
    re.compile(r"^\s*[-*•]\s+"),
    re.compile(r"^\s*\d+[.)]\s+"),
    re.compile(r"^\s*[（(]\d+[）)]\s*"),
    re.compile(r"^\s*#+(?:\s+|$)"),
]


def _strip_list_marker(line: str) -> str:
    text = line.strip()
    if text in {"-", "*", "•"}:
        return ""
    changed = True
    while changed and text:
        changed = False
        for pattern in _LIST_MARKER_RES:
            new = pattern.sub("", text, count=1).strip()
            if new != text:
                text = new
                changed = True
                break
    return text.strip()


def _split_items(text: str) -> list[str]:
    out: list[str] = []
    for raw in (text or "").splitlines():
        item = _strip_list_marker(raw)
        if item:
            out.append(item)
    return out


def itemize_requirements(request: ReviewRequest) -> list[tuple[GapKind, str]]:
    """把需求说明与硬约束拆成有序条目；重复文本只保留首次出现。"""
    items: list[tuple[GapKind, str]] = []
    seen: set[str] = set()
    for text in _split_items(request.requirements):
        if text not in seen:
            seen.add(text)
            items.append(("requirement", text))
    for constraint in request.constraints or []:
        for text in _split_items(constraint):
            if text not in seen:
                seen.add(text)
                items.append(("constraint", text))
    return items


# ---------------------------------------------------------------- 形式层 / 载体层

def _is_pure_code(f: FormFile) -> bool:
    """统计“代码文件”时排除测试、配置与依赖清单。"""
    return f.is_code and not f.is_test and not f.is_config and not f.is_dependency


def collect_form(changeset: ChangeSet) -> FormEvidence:
    files: list[FormFile] = []
    for f in changeset.files:
        is_test, is_config, is_dependency, is_code = classify_path(f.path)
        files.append(
            FormFile(
                path=f.path,
                old_path=f.old_path,
                status=f.status,
                added=f.added,
                deleted=f.deleted,
                binary=f.binary,
                untracked=f.untracked,
                is_test=is_test,
                is_config=is_config,
                is_dependency=is_dependency,
                is_code=is_code,
            )
        )
    files.sort(key=lambda x: x.path)
    return FormEvidence(
        file_count=len(files),
        added_total=sum(f.added for f in files),
        deleted_total=sum(f.deleted for f in files),
        touched_tests=any(f.is_test for f in files),
        touched_config=any(f.is_config for f in files),
        touched_dependencies=any(f.is_dependency for f in files),
        touched_code=any(_is_pure_code(f) for f in files),
        new_files=sum(1 for f in files if f.status == "A"),
        deleted_files=sum(1 for f in files if f.status == "D"),
        untracked_files=sum(1 for f in files if f.untracked),
        binary_files=sum(1 for f in files if f.binary),
        files=files,
    )


def collect_carrier(changeset: ChangeSet, test_log: str | None) -> CarrierEvidence:
    files = [
        CarrierFile(
            path=f.path,
            status=f.status,
            diff=f.diff,
            truncated=f.diff_truncated,
        )
        for f in changeset.files
    ]
    return CarrierEvidence(
        files=files,
        truncated_files=[f.path for f in changeset.files if f.diff_truncated],
        diff_total_chars=sum(len(f.diff) for f in changeset.files),
        test_log=parse_test_log(test_log),
    )


# ---------------------------------------------------------------- 关键词提取（缺失层兜底）

_EN_STOPWORDS = {
    "the", "and", "for", "with", "from", "that", "this", "must", "should", "not",
    "add", "new", "use", "using", "via", "into", "when", "if", "else", "then", "than",
    "all", "any", "each", "only", "also", "an", "or", "of", "to", "in", "on", "by",
    "as", "is", "are", "be", "it", "its", "need", "needs", "will", "can", "may",
    "handle", "support", "a", "we", "our", "please", "ensure", "make", "do", "does",
    "have", "has", "so", "such", "more", "most", "you", "your", "they", "them",
}
_ZH_STOPWORDS = [
    "必须", "需要", "应当", "要求", "支持", "实现", "功能", "以及", "并且", "如果",
    "可以", "应该", "所有", "每个", "任何", "相关", "进行", "提供", "不能", "不得",
    "不要", "没有", "一个", "这个", "那个", "用于", "基于", "通过", "为了", "能够",
    "已经", "或者", "同时", "其中", "我们", "你们", "他们",
]
_ZH_STOPWORDS_SET = set(_ZH_STOPWORDS)
# 2 字符技术词白名单：其余 2 字符 token 视为噪声丢弃
_TWO_CHAR_WHITELIST = {
    "ci", "cd", "ui", "ux", "db", "io", "js", "ts", "tsx", "jsx", "py", "go",
    "ai", "ml", "ga", "qa",
}
_KEYWORD_SCAN_RE = re.compile(r"[A-Za-z][A-Za-z0-9_.-]+|[\u4e00-\u9fff]+")
_CJK_RE = re.compile(r"^[\u4e00-\u9fff]+$")


def _zh_all_stopwords(text: str) -> bool:
    """中文串是否可完全切分为停用词（如「必须实现功能」）。"""
    reachable = [False] * (len(text) + 1)
    reachable[0] = True
    for i in range(len(text)):
        if not reachable[i]:
            continue
        for stop in _ZH_STOPWORDS:
            if text.startswith(stop, i):
                reachable[i + len(stop)] = True
    return reachable[len(text)]


def _extract_keywords(text: str) -> list[str]:
    """从条目文本提取英文 token 与中文 n-gram（保留出现顺序、去重）。"""
    keywords: list[str] = []

    def add(word: str) -> None:
        if word and word not in keywords:
            keywords.append(word)

    for m in _KEYWORD_SCAN_RE.finditer(text or ""):
        raw = m.group(0)
        if _CJK_RE.match(raw):
            # 整串全是停用词时无法判断；否则生成 2..4 字 n-gram，只过滤与停用词完全相等的项
            if _zh_all_stopwords(raw):
                continue
            for size in range(2, min(4, len(raw)) + 1):
                for i in range(len(raw) - size + 1):
                    gram = raw[i : i + size]
                    if gram not in _ZH_STOPWORDS_SET:
                        add(gram)
            if 2 <= len(raw) <= 64 and raw not in _ZH_STOPWORDS_SET:
                add(raw)
        else:
            token = raw.lower().rstrip("._-")
            if token in _EN_STOPWORDS:
                continue
            if len(token) >= 3 or (len(token) == 2 and token in _TWO_CHAR_WHITELIST):
                add(token)
    return keywords


_EN_KEYWORD_PATTERNS: dict[str, re.Pattern[str]] = {}


def _keyword_hit(keyword: str, lowered_text: str) -> bool:
    """关键词是否命中文本：中文用子串，英文/标识符要求前后不是字母。"""
    if _CJK_RE.match(keyword):
        return keyword in lowered_text
    pattern = _EN_KEYWORD_PATTERNS.get(keyword)
    if pattern is None:
        pattern = re.compile(rf"(?<![A-Za-z]){re.escape(keyword)}(?![A-Za-z])", re.IGNORECASE)
        _EN_KEYWORD_PATTERNS[keyword] = pattern
    return pattern.search(lowered_text) is not None


def _clip(text: str, limit: int) -> str:
    """截断到 limit 字符以内，超长时末位放省略号。"""
    return text if len(text) <= limit else text[: limit - 1] + "…"


def keyword_gap_fallback(items: list[tuple[GapKind, str]], changeset: ChangeSet) -> list[GapItem]:
    """规则关键词兜底：在新增行与改动路径中查找关键词，判定实现迹象。"""
    added: list[tuple[str, int, str]] = []
    for f in changeset.files:
        for dl in parse_diff_lines(f.diff):
            if dl.kind == "+":
                added.append((f.path, dl.new_line or 0, dl.text))
    path_corpus = " ".join(f.path.lower() for f in changeset.files)
    line_corpus = [(path, line, text.lower(), text.strip()) for path, line, text in added]

    gaps: list[GapItem] = []
    for idx, (kind, text) in enumerate(items, start=1):
        keywords = _extract_keywords(text)
        if not keywords:
            gaps.append(
                GapItem(
                    id=idx,
                    kind=kind,
                    text=text,
                    status="无法判断",
                    source="rule",
                    confidence="未验证",
                    evidence=[],
                    note="规则关键词兜底：无法从条目中提取关键词，无法自动判断，请人工对照 diff",
                )
            )
            continue

        matched_kw: str | None = None
        evidence: list[str] = []
        for path, line, lowered, stripped in line_corpus:
            # 同一行命中多个候选时取最长关键词（如「通过率」优先于其子串「过率」）
            hit = max((kw for kw in keywords if _keyword_hit(kw, lowered)), key=len, default=None)
            if hit is not None:
                if matched_kw is None:
                    matched_kw = hit
                if len(evidence) < 3:
                    evidence.append(f"{path}:{line} — {_clip(stripped, 60)}")
        if matched_kw is None:
            matched_kw = max(
                (kw for kw in keywords if _keyword_hit(kw, path_corpus)), key=len, default=None
            )

        if matched_kw is not None:
            gaps.append(
                GapItem(
                    id=idx,
                    kind=kind,
                    text=text,
                    status="已实现",
                    source="rule",
                    confidence="可能",
                    evidence=evidence[:3],
                    note=f"规则关键词兜底：命中关键词 `{matched_kw}`（启发式，不代表真正实现）",
                )
            )
        else:
            gaps.append(
                GapItem(
                    id=idx,
                    kind=kind,
                    text=text,
                    status="未实现",
                    source="rule",
                    confidence="可能",
                    evidence=[],
                    note="规则关键词兜底：新增行与文件名中均未命中关键词（启发式，可能漏判）",
                )
            )
    return gaps


# ---------------------------------------------------------------- 过程层：通用仓库遍历

_SKIP_REPO_DIRS = {
    ".git", "node_modules", "__pycache__", ".venv", "venv",
    "dist", "build", ".idea", ".vscode", "reports",
}
_MAX_CALLER_FILE_BYTES = 512 * 1024
_MAX_SCANNED_FILES = 5000
_MAX_MANIFEST_BYTES = 2 * 1024 * 1024


def _list_repo_files(repo: Path) -> list[str]:
    """列出仓库内文件（相对路径、正斜杠），跳过隐藏目录与常见产物目录。"""
    out: list[str] = []
    for root, dirs, files in os.walk(repo):
        dirs[:] = [d for d in dirs if d not in _SKIP_REPO_DIRS and not d.startswith(".")]
        for name in files:
            out.append((Path(root) / name).relative_to(repo).as_posix())
    out.sort()
    return out


def _read_text(path: Path, max_bytes: int) -> str | None:
    """读取仓库内的普通文本文件；符号链接、非普通文件、过大、二进制或读失败时返回 None。"""
    try:
        st = os.lstat(path)
        if not stat.S_ISREG(st.st_mode):
            return None
        if st.st_size > max_bytes:
            return None
        data = path.read_bytes()
    except OSError:
        return None
    if len(data) > max_bytes:
        return None
    if b"\x00" in data[:8192]:
        return None
    return data.decode("utf-8", errors="replace")


def _allowed_repo_path(rel: str) -> bool:
    """路径是否不在隐藏目录/产物目录下（与 _list_repo_files 的目录剪枝一致）。"""
    dirs = _norm_path(rel).split("/")[:-1]
    return not any(d in _SKIP_REPO_DIRS or d.startswith(".") for d in dirs)


class _Source:
    """过程层的文件来源：working 读当前工作区，range 读 head 提交快照（带内存缓存）。"""

    def __init__(self, repo: Path | None, changeset: ChangeSet) -> None:
        self.repo = repo
        self.snapshot_ref: str | None = None
        self._all_files_set: set[str] = set()
        if repo is not None and changeset.scope_type == "range" and changeset.head:
            self.snapshot_ref = changeset.head
            raw = [_norm_path(rel) for rel in tree_files(str(repo), changeset.head) if rel]
            self._all_files_set = set(raw)
            self._files = sorted(rel for rel in raw if _allowed_repo_path(rel))
        else:
            self._files = _list_repo_files(repo) if repo is not None else []
        self._reads: dict[tuple[str, int], str | None] = {}

    @property
    def is_snapshot(self) -> bool:
        return self.snapshot_ref is not None

    @property
    def files(self) -> list[str]:
        return self._files

    def has_file(self, rel: str) -> bool:
        """文件是否存在：working 只认磁盘上的普通文件（不认符号链接），range 查快照的普通文件树。"""
        if self.repo is None:
            return False
        rel_n = _norm_path(rel)
        if self.snapshot_ref is not None:
            return rel_n in self._all_files_set
        try:
            return stat.S_ISREG(os.lstat(self.repo / rel_n).st_mode)
        except OSError:
            return False

    def read(self, rel: str, max_bytes: int) -> str | None:
        """读取文件文本；同一文件重复读取命中缓存（range 模式避免重复起 git 进程）。"""
        if self.repo is None:
            return None
        rel_n = _norm_path(rel)
        key = (rel_n, max_bytes)
        if key in self._reads:
            return self._reads[key]
        if self.snapshot_ref is not None:
            text = read_files_at_ref(str(self.repo), self.snapshot_ref, rel_n, max_bytes=max_bytes)
        else:
            text = _read_text(self.repo / rel_n, max_bytes)
        self._reads[key] = text
        return text


# ---------------------------------------------------------------- 过程层：副作用关键词扫描

SIDE_EFFECT_CATEGORIES = ["环境变量", "配置", "日志", "权限/鉴权", "超时/重试", "全局状态/进程"]
_SIDE_EFFECT_SPECS: list[tuple[str, list[str]]] = [
    ("环境变量", [r"os\.environ", r"os\.getenv", r"process\.env", r"getenv\("]),
    # (?<!process) 避免把 JS 的 process.env 同时算作配置
    # 标识符类关键词前后允许是 `_` 或非字母数字（如 request_timeout），但不允许紧贴字母（如 tokenizer/author/roleplay）
    ("配置", [
        r"(?<![A-Za-z0-9])config(?![A-Za-z0-9])",
        r"(?<![A-Za-z0-9])settings(?![A-Za-z0-9])",
        r"feature[_-]?flag",
        r"(?<!process)\.env(?![A-Za-z0-9_])",
    ]),
    ("日志", [
        r"logging\.", r"logger\.",
        r"console\.(?:log|warn|warning|error|info|debug)\s*\(",
        r"log\.(?:info|warn|warning|error|debug)\s*\(",
        r"log\.(?:Print|Printf|Println|Fatal|Panic|Error|Warn)\w*",
        r"stderr",
    ]),
    # 覆盖 auth/oauth/unauthorized/authorize*/authentication，仍排除 author/authority/authorities
    ("权限/鉴权", [
        r"(?<![A-Za-z0-9])(?:o|un|re)?auth(?:or(?:iz|is)|(?!or))[A-Za-z0-9_]*(?![A-Za-z0-9])",
        r"(?<![A-Za-z0-9])permissions?(?![A-Za-z0-9])",
        r"(?<![A-Za-z0-9])roles?(?![A-Za-z0-9])",
        r"(?<![A-Za-z0-9])tokens?(?![A-Za-z0-9])",
        r"(?<![A-Za-z0-9])passwords?(?![A-Za-z0-9])",
        r"(?<![A-Za-z0-9])secrets?(?![A-Za-z0-9])",
        r"(?<![A-Za-z0-9])acls?(?![A-Za-z0-9])",
    ]),
    ("超时/重试", [
        r"(?<![A-Za-z0-9])timeouts?(?![A-Za-z0-9])",
        r"(?<![A-Za-z0-9])retr(?:y|ies|ying|ied|yable)(?![A-Za-z0-9])",
        r"backoff",
        r"sleep\(",
    ]),
    ("全局状态/进程", [
        r"(?<![A-Za-z0-9])global\s+", r"os\.chdir", r"sys\.path", r"os\.system", r"subprocess\.",
    ]),
]
_SIDE_EFFECT_RES = [
    (cat, re.compile("|".join(f"(?:{p})" for p in pats), re.IGNORECASE))
    for cat, pats in _SIDE_EFFECT_SPECS
]
_SIDE_EFFECT_MAX_HITS = 20


# ---------------------------------------------------------------- 过程层：新依赖登记

_PY_ALIASES = {
    "yaml": "pyyaml",
    "pil": "pillow",
    "sklearn": "scikit-learn",
    "bs4": "beautifulsoup4",
    "dotenv": "python-dotenv",
    "jwt": "pyjwt",
    "dateutil": "python-dateutil",
    "cv2": "opencv-python",
    "win32api": "pywin32",
    "crypto": "pycryptodome",
    "pkg_resources": "setuptools",
}
_NODE_BUILTINS = {
    "fs", "path", "http", "https", "os", "crypto", "url", "util", "stream", "events",
    "child_process", "buffer", "assert", "zlib", "net", "dns", "tls", "querystring",
    "readline", "process", "timers", "vm", "worker_threads", "perf_hooks",
    "module", "async_hooks", "cluster", "console", "constants", "dgram",
    "diagnostics_channel", "domain", "http2", "inspector", "punycode", "repl",
    "string_decoder", "sys", "test", "trace_events", "tty", "v8", "wasi",
}


def in_node_builtins(name: str) -> bool:
    """是否为 Node 内置模块（允许传 `timers/promises`、`node:fs` 或顶层名 `timers`）。"""
    s = (name or "").strip().lower()
    if s.startswith("node:"):
        s = s[len("node:"):]
    top = s.split("/")[0]
    return bool(top) and top in _NODE_BUILTINS
_PY_MANIFEST_EXACT = {"pyproject.toml", "setup.py", "setup.cfg", "pipfile"}
_JS_CALLER_EXTS = {".js", ".jsx", ".ts", ".tsx", ".mjs", ".cjs"}
_REQ_NAME_RE = re.compile(r"^([A-Za-z0-9][A-Za-z0-9._-]*)\s*(?:\[[^\]]*\])?\s*(?:[<>=!~@;].*)?$")
_JSON_PAIR_RE = re.compile(r'"([^"\\]+)"\s*:\s*"([^"\\]*)"')
_JSON_NOISE_KEYS = {
    "type", "name", "version", "private", "main", "module", "types", "typings",
    "license", "description", "author", "scripts", "engines", "browserslist",
    "workspaces", "packagemanager", "sideeffects", "files", "exports", "imports",
    "bin", "dependencies", "devdependencies", "peerdependencies",
    "optionaldependencies", "test", "build", "dev", "start", "lint", "format",
    "preview", "prepare", "clean",
}


def _normalize_dist(name: str) -> str:
    """PEP 503 风格归一化：小写，下划线与点换成连字符。"""
    return name.strip().lower().replace("_", "-").replace(".", "-")


def _extract_req_name(raw: str) -> str | None:
    """从一行依赖声明里提取归一化包名；无法识别返回 None。"""
    s = (raw or "").strip().strip(",").strip()
    if not s or s.startswith("#") or s.startswith("-"):
        return None
    s = s.split("#", 1)[0].strip()
    if not s:
        return None
    if "://" in s and "@" not in s:
        return None
    s = s.strip().strip('"').strip("'").strip().rstrip(",").strip()
    m = _REQ_NAME_RE.match(s)
    if not m:
        return None
    return _normalize_dist(m.group(1))


def _req_parts(value: str) -> list[str]:
    out: list[str] = []
    for part in re.split(r"[\n,]", value or ""):
        n = _extract_req_name(part)
        if n:
            out.append(n)
    return out


def _parse_requirements_text(text: str) -> set[str]:
    return {n for n in (_extract_req_name(line) for line in text.splitlines()) if n}


def _parse_pyproject(text: str) -> set[str]:
    try:
        data = tomllib.loads(text)
    except tomllib.TOMLDecodeError:
        return _parse_requirements_text(text)
    names: set[str] = set()
    project = data.get("project")
    if isinstance(project, dict):
        deps = project.get("dependencies")
        for dep in deps if isinstance(deps, list) else []:
            n = _extract_req_name(str(dep))
            if n:
                names.add(n)
        opt = project.get("optional-dependencies")
        if isinstance(opt, dict):
            for group in opt.values():
                for dep in group if isinstance(group, list) else []:
                    n = _extract_req_name(str(dep))
                    if n:
                        names.add(n)
    groups = data.get("dependency-groups")
    if isinstance(groups, dict):
        for group in groups.values():
            for dep in group if isinstance(group, list) else []:
                if isinstance(dep, str):
                    n = _extract_req_name(dep)
                    if n:
                        names.add(n)
    build = data.get("build-system")
    if isinstance(build, dict):
        requires = build.get("requires")
        for dep in requires if isinstance(requires, list) else []:
            n = _extract_req_name(str(dep))
            if n:
                names.add(n)
    tool = data.get("tool")
    poetry = tool.get("poetry") if isinstance(tool, dict) else None
    if isinstance(poetry, dict):
        for key in ("dependencies", "dev-dependencies"):
            deps = poetry.get(key)
            if isinstance(deps, dict):
                for pkg in deps:
                    if pkg.lower() != "python":
                        names.add(_normalize_dist(pkg))
        pgroups = poetry.get("group")
        if isinstance(pgroups, dict):
            for group in pgroups.values():
                if isinstance(group, dict) and isinstance(group.get("dependencies"), dict):
                    for pkg in group["dependencies"]:
                        if pkg.lower() != "python":
                            names.add(_normalize_dist(pkg))
    return names


_SETUP_DEP_KEYS = {"install_requires", "setup_requires", "tests_require", "extras_require"}


def _iter_python_strings(text: str) -> list[tuple[str, int, int]]:
    """按 Python 字面量规则扫描字符串字面量（跳过注释），返回 (值, 起始下标, 结束下标)。"""
    out: list[tuple[str, int, int]] = []
    n = len(text)
    i = 0
    while i < n:
        ch = text[i]
        if ch == "#":
            j = text.find("\n", i)
            i = n if j == -1 else j + 1
            continue
        if ch not in ("'", '"'):
            i += 1
            continue
        quote = ch
        p = i
        while p > 0 and i - p < 2 and text[p - 1] in "rRbBuUfF":
            p -= 1
        if p > 0 and (text[p - 1].isalnum() or text[p - 1] == "_"):
            p = i
        triple = text.startswith(quote * 3, i)
        delim = quote * 3 if triple else quote
        j = i + len(delim)
        closed = False
        while j < n:
            if text[j] == "\\":
                j += 2
                continue
            if text.startswith(delim, j):
                j += len(delim)
                closed = True
                break
            if not triple and text[j] == "\n":
                break
            j += 1
        end = min(j, n)
        literal = text[p:end]
        value = literal[len(delim): -len(delim)] if closed else literal[len(delim):]
        if closed:
            try:
                evaluated = ast.literal_eval(literal)
                if isinstance(evaluated, str):
                    value = evaluated
            except (SyntaxError, ValueError):
                pass
        out.append((value, p, end))
        i = end if end > i else i + 1
    return out


def _mask_python(text: str) -> str:
    """把字符串字面量与注释替换为空格，长度与下标保持不变，便于扫描代码结构。"""
    chars = list(text)
    n = len(text)
    i = 0
    while i < n:
        ch = text[i]
        if ch == "#":
            while i < n and text[i] != "\n":
                chars[i] = " "
                i += 1
            continue
        if ch not in ("'", '"'):
            i += 1
            continue
        quote = ch
        p = i
        while p > 0 and i - p < 2 and text[p - 1] in "rRbBuUfF":
            p -= 1
        if p > 0 and (text[p - 1].isalnum() or text[p - 1] == "_"):
            p = i
        triple = text.startswith(quote * 3, i)
        delim = quote * 3 if triple else quote
        j = i + len(delim)
        while j < n:
            if text[j] == "\\":
                j += 2
                continue
            if text.startswith(delim, j):
                j += len(delim)
                break
            if not triple and text[j] == "\n":
                break
            j += 1
        j = min(j, n)
        for k in range(p, j):
            if chars[k] != "\n":
                chars[k] = " "
        i = max(j, i + 1)
    return "".join(chars)


def _scan_expr_strings(expr: str) -> list[str]:
    """无法用 ast 解析表达式时，按引号扫描其中的字符串值（跳过字典键）。"""
    masked = _mask_python(expr)
    out: list[str] = []
    for value, _start, end in _iter_python_strings(expr):
        if re.match(r"\s*:", masked[end:]):
            continue  # 字典键
        out.append(value)
    return out


def _strings_from_expr(expr: str, env: dict[str, object], depth: int = 0) -> list[str]:
    """解析赋值右侧表达式里的依赖字符串；ast 失败时退回引号扫描。"""
    if depth > 8:
        return []
    try:
        node = ast.parse(expr.strip(), mode="eval").body
    except (SyntaxError, ValueError):
        return _scan_expr_strings(expr)
    return _strings_from_node(node, env, depth)


def _strings_from_node(node: ast.AST | None, env: dict[str, object], depth: int = 0) -> list[str]:
    """从 list/tuple/set/字典（展开所有值）/dict(...)/变量名 中取依赖字符串。"""
    if node is None or depth > 8:
        return []
    if isinstance(node, ast.Constant):
        return [node.value] if isinstance(node.value, str) else []
    if isinstance(node, (ast.List, ast.Tuple, ast.Set)):
        out: list[str] = []
        for elt in node.elts:
            out.extend(_strings_from_node(elt, env, depth + 1))
        return out
    if isinstance(node, ast.Dict):
        out = []
        for val in node.values:
            out.extend(_strings_from_node(val, env, depth + 1))
        return out
    if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Add):
        return _strings_from_node(node.left, env, depth + 1) + _strings_from_node(
            node.right, env, depth + 1
        )
    if isinstance(node, ast.Name):
        bound = env.get(node.id)
        if isinstance(bound, str):
            return _strings_from_expr(bound, env, depth + 1)
        if isinstance(bound, ast.AST):
            return _strings_from_node(bound, env, depth + 1)
        return []
    if isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id == "dict":
        out = []
        for kw in node.keywords:
            if kw.value is not None:
                out.extend(_strings_from_node(kw.value, env, depth + 1))
        for arg in node.args:
            out.extend(_strings_from_node(arg, env, depth + 1))
        return out
    return []


def _is_setup_call(call: ast.Call) -> bool:
    func = call.func
    if isinstance(func, ast.Name):
        return func.id == "setup"
    if isinstance(func, ast.Attribute):
        return func.attr == "setup"
    return False


def _scan_setup_scope(
    node: ast.AST,
    env: dict[str, ast.AST],
    out: list[tuple[ast.Call, dict[str, ast.AST]]],
) -> None:
    """按语句顺序收集简单变量赋值并找出 setup(...) 调用（不跨函数/类作用域）。"""
    if isinstance(node, ast.Assign):
        for target in node.targets:
            if isinstance(target, ast.Name):
                env[target.id] = node.value
    elif isinstance(node, ast.AnnAssign):
        if isinstance(node.target, ast.Name) and node.value is not None:
            env[node.target.id] = node.value
    elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
        inner = dict(env)
        for stmt in node.body:
            _scan_setup_scope(stmt, inner, out)
        return
    elif isinstance(node, ast.Lambda):
        return
    elif isinstance(node, ast.Call) and _is_setup_call(node):
        out.append((node, dict(env)))
    for child in ast.iter_child_nodes(node):
        _scan_setup_scope(child, env, out)


def _extract_setup_expr(text: str, masked: str, pos: int) -> tuple[str, str | None] | None:
    """从 masked[pos:] 取 `= ` 右侧表达式，返回 (表达式文本, 变量名或 None)。"""
    n = len(masked)
    while pos < n and masked[pos] in " \t\\\r\n":
        pos += 1
    if pos >= n:
        return None
    ch = masked[pos]
    if ch in "[({":
        stack: list[str] = []
        pairs = {")": "(", "]": "[", "}": "{"}
        i = pos
        while i < n:
            c = masked[i]
            if c in "[({":
                stack.append(c)
            elif c in ")]}":
                if not stack or stack[-1] != pairs[c]:
                    return None
                stack.pop()
                if not stack:
                    return text[pos : i + 1], None
            i += 1
        return None
    m = re.match(r"[A-Za-z_]\w*", masked[pos:])
    if not m:
        return None
    ident = m.group(0)
    j = pos + len(ident)
    while j < n and masked[j] in " \t":
        j += 1
    if j < n and masked[j] == "(":
        inner = _extract_setup_expr(text, masked, j)
        if inner is None:
            return None
        return f"{ident}{inner[0]}", None
    k = j
    while k < n and masked[k] in " \t":
        k += 1
    if k < n and masked[k] not in "\r\n;,#)]}":
        # 如 `reqs + ["x"]`：取到行尾尽力解析
        line_end = masked.find("\n", pos)
        if line_end == -1:
            line_end = n
        expr = text[pos:line_end].strip()
        return (expr, None) if expr else None
    return ident, ident


def _parse_setup_py_fallback(text: str) -> set[str]:
    """setup.py 语法错误时的兜底：引号/括号感知的关键字扫描。"""
    masked = _mask_python(text)
    env: dict[str, str] = {}
    for m in re.finditer(r"(?m)^[ \t]*([A-Za-z_]\w*)[ \t]*=(?!=)", masked):
        res = _extract_setup_expr(text, masked, m.end())
        if res is not None:
            expr, var = res
            env[m.group(1)] = var if var is not None else expr
    names: set[str] = set()
    for kw in _SETUP_DEP_KEYS:
        for m in re.finditer(rf"(?<![A-Za-z0-9_]){kw}[ \t]*=(?!=)", masked):
            res = _extract_setup_expr(text, masked, m.end())
            if res is None:
                continue
            expr, var = res
            if var is not None:
                bound = env.get(var)
                if bound is None:
                    continue
                values = _strings_from_expr(bound, env)
            else:
                values = _strings_from_expr(expr, env)
            for item in values:
                n = _extract_req_name(item)
                if n:
                    names.add(n)
    return names


def _parse_setup_py(text: str) -> set[str]:
    try:
        tree = ast.parse(text)
    except (SyntaxError, ValueError):
        return _parse_setup_py_fallback(text)
    calls: list[tuple[ast.Call, dict[str, ast.AST]]] = []
    env: dict[str, ast.AST] = {}
    for stmt in tree.body:
        _scan_setup_scope(stmt, env, calls)
    names: set[str] = set()

    def collect_values(node: ast.AST | None, scope_env: dict[str, ast.AST]) -> None:
        for item in _strings_from_node(node, scope_env):
            n = _extract_req_name(item)
            if n:
                names.add(n)

    for call, scope_env in calls:
        for kw in call.keywords:
            if kw.arg in _SETUP_DEP_KEYS:
                collect_values(kw.value, scope_env)
            elif kw.arg is None:
                # setup(**kwargs)：支持字面量 dict 或指向它的变量
                value: ast.AST | None = kw.value
                if isinstance(value, ast.Name):
                    value = scope_env.get(value.id)
                if isinstance(value, ast.Dict):
                    for key, val in zip(value.keys, value.values):
                        if isinstance(key, ast.Constant) and key.value in _SETUP_DEP_KEYS:
                            collect_values(val, scope_env)
    return names


def _parse_setup_cfg(text: str) -> set[str]:
    names: set[str] = set()
    section = ""
    collect = False
    for raw in text.splitlines():
        line = raw.rstrip()
        stripped = line.strip()
        if stripped.startswith("[") and stripped.endswith("]"):
            section = stripped[1:-1].strip().lower()
            collect = False
            continue
        if not stripped or stripped.startswith("#") or stripped.startswith(";"):
            continue
        indented = line[:1].isspace()
        if not indented:
            collect = False
            if section == "options" and re.match(r"install_requires\s*=", stripped):
                collect = True
                names.update(_req_parts(stripped.split("=", 1)[1]))
            elif section == "options.extras_require":
                collect = True
                names.update(_req_parts(stripped.split("=", 1)[1]))
        elif collect:
            names.update(_req_parts(stripped))
    return names


def _parse_pipfile(text: str) -> set[str]:
    try:
        data = tomllib.loads(text)
    except tomllib.TOMLDecodeError:
        return set()
    names: set[str] = set()
    for key in ("packages", "dev-packages"):
        deps = data.get(key)
        if isinstance(deps, dict):
            for pkg in deps:
                names.add(_normalize_dist(str(pkg)))
    return names


def _is_py_manifest(rel: str) -> bool:
    parts = _norm_path(rel).split("/")
    name = parts[-1].lower()
    if name in _PY_MANIFEST_EXACT or fnmatch.fnmatch(name, "requirements*.txt"):
        return True
    return "requirements" in [p.lower() for p in parts[:-1]] and name.endswith(".txt")


def _parse_py_manifest(rel: str, text: str) -> set[str]:
    name = rel.rsplit("/", 1)[-1].lower()
    if name == "pyproject.toml":
        return _parse_pyproject(text)
    if name == "setup.py":
        return _parse_setup_py(text)
    if name == "setup.cfg":
        return _parse_setup_cfg(text)
    if name == "pipfile":
        return _parse_pipfile(text)
    return _parse_requirements_text(text)


def _parse_package_json_added_line(line: str) -> set[str]:
    names: set[str] = set()
    for m in _JSON_PAIR_RE.finditer(line):
        key = m.group(1).strip()
        if not key or key.lower() in _JSON_NOISE_KEYS:
            continue
        if re.fullmatch(r"@?[A-Za-z0-9][A-Za-z0-9._/-]*", key):
            names.add(key.lower())
    return names


def _parse_package_json_deps(text: str) -> set[str]:
    names: set[str] = set()
    try:
        data = json.loads(text)
    except json.JSONDecodeError:
        data = None
    if isinstance(data, dict):
        for key in ("dependencies", "devDependencies", "peerDependencies", "optionalDependencies"):
            deps = data.get(key)
            if isinstance(deps, dict):
                for pkg in deps:
                    names.add(str(pkg).lower())
        return names
    for line in text.splitlines():
        names.update(_parse_package_json_added_line(line))
    return names


def _python_registry(
    source: _Source,
    parsed: list[tuple[ChangedFile, list[DiffLine]]],
) -> tuple[dict[str, str], bool]:
    """返回 (归一化包名 -> 清单路径, 是否存在 Python 清单)。"""
    declared: dict[str, str] = {}
    found = False
    for rel in source.files:
        if not _is_py_manifest(rel):
            continue
        text = source.read(rel, _MAX_MANIFEST_BYTES)
        if text is None:
            continue
        found = True
        for name in _parse_py_manifest(rel, text):
            declared.setdefault(name, rel)
    # 改动清单文件的新增行里的包名也算已登记
    for f, lines in sorted(parsed, key=lambda item: item[0].path):
        if not _is_py_manifest(f.path):
            continue
        found = True
        rel = _norm_path(f.path)
        for dl in lines:
            if dl.kind == "+":
                name = _extract_req_name(dl.text)
                if name:
                    declared.setdefault(name, rel)
    return declared, found


def _js_ancestor_manifests(file_rel: str) -> list[str]:
    parts = _norm_path(file_rel).split("/")[:-1]
    return ["/".join(parts[:i] + ["package.json"]) for i in range(len(parts), -1, -1)]


def _js_registry_for_manifests(
    source: _Source,
    manifest_rels: list[str],
    parsed_by_path: dict[str, tuple[ChangedFile, list[DiffLine]]],
) -> tuple[dict[str, str], bool]:
    """返回 package.json 清单声明的依赖 (包名 -> 清单路径) 与是否存在清单。"""
    declared: dict[str, str] = {}
    found = False
    for rel in manifest_rels:
        if source.has_file(rel):
            text = source.read(rel, _MAX_MANIFEST_BYTES)
            if text is not None:
                # 只有真的读到了清单内容才算「存在清单」；读不了（符号链接/过大/二进制）时
                # 留给 registered=None（无法判断），不误判成「未登记」
                found = True
                for name in _parse_package_json_deps(text):
                    declared.setdefault(name, rel)
        entry = parsed_by_path.get(_norm_path(rel))
        if entry is not None:
            f, lines = entry
            found = True
            for dl in lines:
                if dl.kind == "+":
                    for name in _parse_package_json_added_line(dl.text):
                        declared.setdefault(name, _norm_path(f.path))
    return declared, found


_PY_IMPORT_RE = re.compile(r"^\s*import\s+(.+)$")
_PY_FROM_RE = re.compile(r"^\s*from\s+([.\w]+)\s+import\b")
_JS_IMPORT_RE = re.compile(r"""(?<![\w$.])import\s+(?:[^'"]*?\bfrom\s*)?['"]([^'"]+)['"]""")
_JS_EXPORT_FROM_RE = re.compile(
    r"""(?<![\w$.])export\s+(?:type\s+)?(?:\*(?:\s+as\s+[\w$]+)?|\{[^}]*\})\s*from\s*['"]([^'"]+)['"]"""
)
_JS_DYNAMIC_IMPORT_RE = re.compile(r"""(?<![\w$.])import\s*\(\s*['"]([^'"]+)['"]""")
_JS_REQUIRE_RE = re.compile(r"""(?<![\w$.])require\s*\(\s*['"]([^'"]+)['"]""")
_JS_ALIAS_PREFIXES = (
    "@/", "~/", "~@/", "file:", "virtual:", "http:", "https:", "data:", "node:", "#", "/",
)


def _py_import_names(line: str) -> list[str]:
    """从一行 Python 代码提取顶层导入模块名（跳过相对导入与 __future__）。"""
    if line.lstrip().startswith("#"):
        return []
    out: list[str] = []
    m = _PY_IMPORT_RE.match(line)
    if m:
        body = m.group(1).split("#", 1)[0]
        for part in body.split(","):
            part = part.strip()
            if not part:
                continue
            name = re.split(r"\s+as\s+", part)[0].strip()
            top = name.split(".")[0].strip()
            if re.fullmatch(r"[A-Za-z_]\w*", top):
                out.append(top)
    else:
        m = _PY_FROM_RE.match(line)
        if m:
            mod = m.group(1)
            if not mod.startswith("."):
                top = mod.split(".")[0]
                if re.fullmatch(r"[A-Za-z_]\w*", top):
                    out.append(top)
    return [name for name in out if name != "__future__"]


def _js_package_name(spec: str) -> str | None:
    """把 JS 模块说明符归约到顶层包名；相对路径、别名、协议与绝对路径返回 None。"""
    s = (spec or "").strip()
    if not s or s.startswith(".") or s.lower().startswith(_JS_ALIAS_PREFIXES):
        return None
    if s.startswith("@"):
        parts = s.split("/")
        return "/".join(parts[:2]) if len(parts) >= 2 and parts[1] else None
    return s.split("/")[0]


def _mask_js(text: str) -> tuple[str, list[tuple[int, int]]]:
    """把 JS/TS 注释替换为空格（保留换行与下标），并返回字符串字面量区间。"""
    chars = list(text)
    strings: list[tuple[int, int]] = []
    n = len(text)
    i = 0
    while i < n:
        ch = text[i]
        if ch in ("'", '"', "`"):
            start = i
            j = i + 1
            while j < n:
                if text[j] == "\\":
                    j += 2
                    continue
                if text[j] == ch:
                    j += 1
                    break
                if ch != "`" and text[j] == "\n":
                    break
                j += 1
            strings.append((start, min(j, n)))
            i = j if j > i else i + 1
            continue
        if ch == "/" and i + 1 < n and text[i + 1] == "/":
            j = text.find("\n", i)
            if j == -1:
                j = n
            for k in range(i, j):
                chars[k] = " "
            i = j
            continue
        if ch == "/" and i + 1 < n and text[i + 1] == "*":
            j = text.find("*/", i + 2)
            j = n if j == -1 else j + 2
            for k in range(i, j):
                if chars[k] != "\n":
                    chars[k] = " "
            i = j
            continue
        i += 1
    return "".join(chars), strings


_JS_IMPORT_RES = (_JS_IMPORT_RE, _JS_EXPORT_FROM_RE, _JS_DYNAMIC_IMPORT_RE, _JS_REQUIRE_RE)


def _js_imports_from_lines(lines: list[DiffLine]) -> list[tuple[str, int]]:
    """从新增行的连续块中提取 JS/TS 导入的顶层包名与首行行号。"""
    out: list[tuple[str, int]] = []
    block: list[DiffLine] = []

    def flush(run: list[DiffLine]) -> None:
        if not run:
            return
        text = "\n".join(dl.text for dl in run)
        masked, string_spans = _mask_js(text)
        found: list[tuple[int, str]] = []
        for pattern in _JS_IMPORT_RES:
            for m in pattern.finditer(masked):
                # 跳过字符串内容里的伪 import/require（如 `const s = "import x from 'y'"`）
                if any(s <= m.start() < e for s, e in string_spans):
                    continue
                found.append((m.start(), m.group(1)))
        found.sort(key=lambda item: item[0])
        for pos, spec in found:
            pkg = _js_package_name(spec)
            if not pkg or in_node_builtins(pkg):
                continue
            idx = text.count("\n", 0, pos)
            line_no = (run[idx].new_line or 0) if idx < len(run) else 0
            out.append((pkg, line_no))

    for dl in lines:
        if dl.kind == "+":
            block.append(dl)
        elif block:
            flush(block)
            block = []
    flush(block)
    return out


def _js_import_names(line: str) -> list[str]:
    """单行版本：从一行代码提取第三方包名（供兼容调用）。"""
    return [name for name, _ in _js_imports_from_lines([DiffLine(kind="+", new_line=1, text=line)])]


def _is_local_module(source: _Source, file_rel: str, mod: str) -> bool:
    """模块是否位于仓库根、文件所在目录或 src/ 下（视为本地模块）。"""
    if source.repo is None:
        return False
    parts = _norm_path(file_rel).split("/")[:-1]
    file_dir = "/".join(parts)
    for prefix in (file_dir, "", "src"):
        base = f"{prefix}/" if prefix else ""
        if source.has_file(f"{base}{mod}.py") or source.has_file(f"{base}{mod}/__init__.py"):
            return True
    return False


# ---------------------------------------------------------------- 过程层：受影响调用方

_TYPE_PARAMS = r"\[[^\[\]]*(?:\[[^\[\]]*\][^\[\]]*)*\]"
_GENERIC = r"<(?:[^<>]|<[^<>]*>)*>"
_PY_DEF_RES = [
    re.compile(rf"^\s*(?:async\s+)?def\s+(\w+)\s*(?:{_TYPE_PARAMS})?\s*\("),
    re.compile(r"^\s*class\s+(\w+)\b"),
]
_JS_DEF_RES = [
    re.compile(
        rf"^\s*(?:export\s+)?(?:default\s+)?(?:async\s+)?function\s+([\w$]+)\s*(?:{_GENERIC})?\s*\("
    ),
    re.compile(
        rf"^\s*(?:export\s+)?(?:const|let|var)\s+([\w$]+)\s*(?::[^=]+)?=\s*(?:async\s*)?"
        rf"(?:function\b|(?:{_GENERIC})?\s*\()"
    ),
    re.compile(rf"^\s*(?:export\s+)?(?:default\s+)?class\s+([\w$]+)\b"),
    # 类方法 / 对象方法：`  async fetch<T>(url: string): Promise<void> {`
    re.compile(
        rf"^\s+(?:(?:public|private|protected|static|async|get|set|override|readonly)\s+)*"
        rf"([\w$]+)\s*(?:{_GENERIC})?\s*\([^)]*\)\s*(?::\s*[^{{]+)?\{{"
    ),
]
_JS_NON_DEF_WORDS = {
    "if", "for", "while", "switch", "catch", "with", "function", "return", "else",
    "do", "try", "finally", "constructor", "typeof", "instanceof",
}
_GENERIC_SYMBOLS = {
    "get", "set", "run", "main", "init", "load", "save", "read", "write", "update",
    "delete", "create", "build", "render", "start", "stop", "open", "close", "execute",
    "call", "apply", "reset", "clear", "process", "handle", "parse", "format", "check",
    "validate", "setup", "teardown",
}
_CALLER_HIT_LIMIT = 20


def _def_patterns(path: str) -> list[re.Pattern[str]] | None:
    suffix = _suffix(path.rsplit("/", 1)[-1])
    if suffix == ".py":
        return _PY_DEF_RES
    if suffix in _JS_CALLER_EXTS:
        return _JS_DEF_RES
    return None


def _definition_symbol(text: str, patterns: list[re.Pattern[str]], is_js: bool) -> str | None:
    for pattern in patterns:
        m = pattern.match(text)
        if not m:
            continue
        symbol = m.group(1)
        if is_js and symbol in _JS_NON_DEF_WORDS:
            return None
        return symbol
    return None


def _indent_width(line: str) -> int:
    """行首缩进宽度（tab 按 4 空格计）；空白行返回 -1。"""
    if not line.strip():
        return -1
    width = 0
    for ch in line:
        if ch == " ":
            width += 1
        elif ch == "\t":
            width += 4
        else:
            break
    return width


def _count_parens(text: str) -> int:
    """统计代码行里的圆括号净数（忽略字符串与注释中的括号）。"""
    balance = 0
    quote = ""
    i = 0
    n = len(text)
    while i < n:
        ch = text[i]
        if quote:
            if ch == "\\":
                i += 2
                continue
            if ch == quote:
                quote = ""
            i += 1
            continue
        if ch in ("'", '"', "`"):
            quote = ch
            i += 1
            continue
        if ch == "#" or (ch == "/" and i + 1 < n and text[i + 1] == "/"):
            break
        if ch == "(":
            balance += 1
        elif ch == ")":
            balance -= 1
        i += 1
    return balance


def _definition_end(entries: list[tuple[DiffLine, int | None]], start: int, is_js: bool) -> int:
    """定义范围结束下标（不含）：含多行签名，以及后续缩进更深的函数体。"""
    n = len(entries)
    base_indent = _indent_width(entries[start][0].text)
    end = start + 1
    balance = _count_parens(entries[start][0].text)
    # 多行签名：括号未闭合时继续并入后续行（如 `def f(` 到 `):`、TS 参数列表）
    while balance > 0 and end < n:
        balance += _count_parens(entries[end][0].text)
        end += 1
    if is_js:
        joined = "\n".join(e[0].text for e in entries[start:end])
        if "{" not in joined and "=>" not in joined and end < n:
            if entries[end][0].text.strip().startswith("{"):
                end += 1
    # 函数体：直到遇到同级或更外层的非空行（或文件/块结束）
    while end < n:
        indent = _indent_width(entries[end][0].text)
        if indent < 0 or indent > base_indent:
            end += 1
            continue
        break
    return end


def _split_side_runs(
    entries: list[tuple[DiffLine, int | None]],
) -> list[list[tuple[DiffLine, int | None]]]:
    """把一侧的 diff 行按 hunk 拆开（行号不连续处即 hunk 边界）。"""
    runs: list[list[tuple[DiffLine, int | None]]] = []
    cur: list[tuple[DiffLine, int | None]] = []
    prev_no: int | None = None
    for item in entries:
        no = item[1]
        if cur and no is not None and prev_no is not None and no != prev_no + 1:
            runs.append(cur)
            cur = []
        cur.append(item)
        prev_no = no
    if cur:
        runs.append(cur)
    return runs


def _extract_definitions(
    parsed: list[tuple[ChangedFile, list[DiffLine]]],
) -> dict[str, set[str]]:
    """从 diff（含上下文行）提取定义体被修改的函数/类 → 符号对应的改动文件集合。"""
    defs: dict[str, set[str]] = {}
    for f, lines in parsed:
        patterns = _def_patterns(f.path)
        if patterns is None:
            continue
        is_js = _suffix(f.path.rsplit("/", 1)[-1]) in _JS_CALLER_EXTS
        rel = _norm_path(f.path)
        # old 侧（上下文 + 删除行）与 new 侧（上下文 + 新增行）分别按 hunk 扫描
        for kinds in ((" ", "-"), (" ", "+")):
            entries: list[tuple[DiffLine, int | None]] = [
                (dl, dl.old_line if "-" in kinds else dl.new_line)
                for dl in lines
                if dl.kind in kinds
            ]
            for run in _split_side_runs(entries):
                for i in range(len(run)):
                    symbol = _definition_symbol(run[i][0].text, patterns, is_js)
                    if symbol is None or symbol.startswith("_") or symbol in _GENERIC_SYMBOLS:
                        continue
                    end = _definition_end(run, i, is_js)
                    # 仅新增/删除空白行不属于函数体实质改动
                    if any(
                        run[k][0].kind != " " and run[k][0].text.strip()
                        for k in range(i, end)
                    ):
                        defs.setdefault(symbol, set()).add(rel)
    return defs


def _is_definition_line(line: str, symbol: str) -> bool:
    """判断扫描到的行是否只是该符号的定义行（不计为调用方）。"""
    sym = re.escape(symbol)
    gen = _GENERIC
    patterns = (
        rf"^\s*(?:async\s+)?def\s+{sym}\s*(?:{_TYPE_PARAMS})?\s*\(",
        rf"^\s*class\s+{sym}(?:\b|\()",
        rf"^\s*(?:export\s+)?(?:default\s+)?(?:async\s+)?function\s+{sym}\s*(?:{gen})?\s*\(",
        rf"^\s*(?:export\s+)?(?:const|let|var)\s+{sym}\s*(?::[^=]+)?=\s*(?:async\s*)?(?:function\b|(?:{gen})?\s*\()",
        rf"^\s*(?:export\s+)?(?:default\s+)?class\s+{sym}\b",
        rf"^\s+(?:(?:public|private|protected|static|async|get|set|override|readonly)\s+)*{sym}\s*(?:{gen})?\s*\([^)]*\)\s*(?::\s*[^{{]+)?\{{",
    )
    return any(re.match(p, line) for p in patterns)


def _split_text_lines(text: str) -> list[str]:
    """只按 "\\n" 切行并去掉行尾一个 \\r：与 diff / 日志的行号口径一致，避免 U+2028 等被当成换行。"""
    lines = text.split("\n")
    if lines and lines[-1] == "":
        lines.pop()
    return [ln[:-1] if ln.endswith("\r") else ln for ln in lines]


def _scan_callers(
    source: "_Source",
    defs: dict[str, set[str]],
    changed_paths: set[str],
) -> tuple[list[AffectedCaller], int]:
    """在仓库其他代码文件中查找符号调用形态，返回 (受影响符号列表, 实际扫描文件数)。"""
    hits: dict[str, list[CallerHit]] = {sym: [] for sym in defs}
    truncated: dict[str, bool] = {sym: False for sym in defs}
    scanned = 0
    if source.repo is None or not defs:
        return [], 0
    patterns = {
        sym: re.compile(rf"(?<![\w$]){re.escape(sym)}\s*\(") for sym in defs
    }
    for rel in source.files:
        rel_n = _norm_path(rel)
        if rel_n in changed_paths:
            continue
        _, _, _, is_code = classify_path(rel_n)
        if not is_code:
            continue
        text = source.read(rel_n, _MAX_CALLER_FILE_BYTES)
        if text is None:
            continue
        scanned += 1
        for line_no, line in enumerate(_split_text_lines(text), start=1):
            for sym, pattern in patterns.items():
                if truncated[sym] or sym not in line:
                    continue
                if not pattern.search(line):
                    continue
                if _is_definition_line(line, sym):
                    continue
                if len(hits[sym]) < _CALLER_HIT_LIMIT:
                    hits[sym].append(CallerHit(path=rel_n, line=line_no, text=line.strip()[:200]))
                else:
                    truncated[sym] = True
        if scanned >= _MAX_SCANNED_FILES:
            break
    affected: list[AffectedCaller] = []
    for sym in sorted(defs):
        if hits[sym]:
            affected.append(
                AffectedCaller(
                    symbol=sym,
                    defined_in=sorted(defs[sym]),
                    callers=hits[sym],
                    truncated=truncated[sym],
                )
            )
    return affected, scanned


# ---------------------------------------------------------------- 过程层主入口

def collect_process(changeset: ChangeSet) -> ProcessEvidence:
    """采集过程层证据：副作用扫描、新依赖登记、受影响调用方。"""
    repo: Path | None = None
    if changeset.repo:
        candidate = Path(changeset.repo)
        if candidate.is_dir():
            repo = candidate
    source = _Source(repo, changeset)

    parsed: list[tuple[ChangedFile, list[DiffLine]]] = [
        (f, parse_diff_lines(f.diff)) for f in changeset.files
    ]
    parsed_by_path = {_norm_path(f.path): (f, lines) for f, lines in parsed}

    # 1. 副作用关键词扫描（只扫新增行）
    raw_counts = {cat: 0 for cat in SIDE_EFFECT_CATEGORIES}
    raw_hits: list[tuple[str, str, int, str]] = []
    for f, lines in parsed:
        rel = _norm_path(f.path)
        for dl in lines:
            if dl.kind != "+":
                continue
            for cat, pattern in _SIDE_EFFECT_RES:
                if pattern.search(dl.text):
                    raw_counts[cat] += 1
                    raw_hits.append((cat, rel, dl.new_line or 0, dl.text.strip()[:160]))
    # 只记录有命中的类别，保持固定类别顺序
    counts = {cat: raw_counts[cat] for cat in SIDE_EFFECT_CATEGORIES if raw_counts[cat] > 0}
    cat_order = {cat: i for i, cat in enumerate(SIDE_EFFECT_CATEGORIES)}
    raw_hits.sort(key=lambda h: (cat_order[h[0]], h[1], h[2]))
    side_effect_hits: list[SideEffectHit] = []
    per_cat = {cat: 0 for cat in SIDE_EFFECT_CATEGORIES}
    for cat, path, line, text in raw_hits:
        if per_cat[cat] < _SIDE_EFFECT_MAX_HITS:
            per_cat[cat] += 1
            side_effect_hits.append(SideEffectHit(category=cat, path=path, line=line, text=text))

    # 2. 新依赖登记
    raw_deps: list[tuple[str, str, str, int]] = []
    seen_deps: set[tuple[str, str, str, int]] = set()
    for f, lines in parsed:
        suffix = _suffix(f.path.rsplit("/", 1)[-1])
        if suffix == ".py":
            lang = "python"
        elif suffix in _JS_CALLER_EXTS:
            lang = "js"
        else:
            continue
        rel = _norm_path(f.path)
        if lang == "js":
            occurrences = _js_imports_from_lines(lines)
        else:
            occurrences = []
            for dl in lines:
                if dl.kind != "+":
                    continue
                for imp in _py_import_names(dl.text):
                    occurrences.append((imp, dl.new_line or 0))
        for imp, line_no in occurrences:
            if lang == "python":
                if imp in sys.stdlib_module_names:
                    continue
                if source.repo is not None and _is_local_module(source, rel, imp):
                    continue
            key = (lang, imp, rel, line_no)
            if key in seen_deps:
                continue
            seen_deps.add(key)
            raw_deps.append(key)

    py_declared: dict[str, str] = {}
    py_found = False
    if any(lang == "python" for lang, *_ in raw_deps):
        py_declared, py_found = _python_registry(source, parsed)
    # 同一 JS 包名多处出现时，汇总所有出现位置的祖先 package.json，保证判定一致
    js_manifests: dict[str, list[str]] = {}
    for lang, imp, rel, _ in raw_deps:
        if lang != "js":
            continue
        candidates = js_manifests.setdefault(imp.lower(), [])
        for manifest_rel in _js_ancestor_manifests(rel):
            if manifest_rel not in candidates:
                candidates.append(manifest_rel)
    js_registries = {
        key: _js_registry_for_manifests(source, rels, parsed_by_path)
        for key, rels in js_manifests.items()
    }
    new_dependencies: list[NewDependency] = []
    for lang, imp, rel, line_no in raw_deps:
        if lang == "python":
            dist = _normalize_dist(_PY_ALIASES.get(imp.lower(), imp))
            if not py_found:
                new_dependencies.append(
                    NewDependency(
                        name=dist, import_name=imp, language="python", path=rel, line=line_no,
                        registered=None, registered_in=None,
                        note="仓库未找到 Python 依赖清单，无法确认是否登记",
                    )
                )
            elif dist in py_declared:
                where = py_declared[dist]
                new_dependencies.append(
                    NewDependency(
                        name=dist, import_name=imp, language="python", path=rel, line=line_no,
                        registered=True, registered_in=where, note=f"已在 {where} 中登记",
                    )
                )
            else:
                new_dependencies.append(
                    NewDependency(
                        name=dist, import_name=imp, language="python", path=rel, line=line_no,
                        registered=False, registered_in=None, note="Python 依赖清单中未找到该包",
                    )
                )
        else:
            pkg_key = imp.lower()
            declared, found = js_registries[pkg_key]
            if not found:
                new_dependencies.append(
                    NewDependency(
                        name=imp, import_name=imp, language="js", path=rel, line=line_no,
                        registered=None, registered_in=None,
                        note="未找到 package.json，无法确认是否登记",
                    )
                )
            elif pkg_key in declared:
                where = declared[pkg_key]
                new_dependencies.append(
                    NewDependency(
                        name=imp, import_name=imp, language="js", path=rel, line=line_no,
                        registered=True, registered_in=where, note=f"已在 {where} 中登记",
                    )
                )
            else:
                new_dependencies.append(
                    NewDependency(
                        name=imp, import_name=imp, language="js", path=rel, line=line_no,
                        registered=False, registered_in=None, note="package.json 中未找到该依赖",
                    )
                )

    # 3. 受影响调用方
    defs = _extract_definitions(parsed)
    changed_paths = {_norm_path(f.path) for f in changeset.files}
    changed_paths.update(_norm_path(f.old_path) for f in changeset.files if f.old_path)
    affected_callers, scanned_files = _scan_callers(source, defs, changed_paths)

    notes: list[str] = []
    if repo is None:
        notes.append("未提供仓库路径：跳过依赖清单读取与调用方扫描")
    else:
        notes.append(
            f"调用方扫描：实际扫描 {scanned_files} 个代码文件（跳过改动文件、隐藏/产物目录、二进制与超过 512KB 的文件，上限 {_MAX_SCANNED_FILES}）"
        )
        if source.is_snapshot:
            notes.append("range 模式：过程层基于 head 快照")

    return ProcessEvidence(
        affected_callers=affected_callers,
        new_dependencies=new_dependencies,
        side_effect_hits=side_effect_hits,
        side_effect_counts=counts,
        scanned_files=scanned_files,
        notes=notes,
    )


# ---------------------------------------------------------------- 规则发现 / 问题 / 步骤 / 结论

_KIND_LABEL: dict[str, str] = {"requirement": "需求", "constraint": "硬约束"}


def _test_log_ref(line_no: int | None) -> str:
    return f"测试日志:第{line_no}行" if line_no else "测试日志"


def _log_provided(log) -> bool:
    """是否提供了测试日志（兼容手工构造的 LogParse）。"""
    return bool(log.provided or log.knowledge_level != "未提供")


def _pure_code_files(form: FormEvidence) -> list[FormFile]:
    return [f for f in form.files if _is_pure_code(f)]


def _has_code_changes(form: FormEvidence) -> bool:
    return form.touched_code or bool(_pure_code_files(form))


def _has_test_changes(form: FormEvidence) -> bool:
    return form.touched_tests or any(f.is_test for f in form.files)


def _unique_names(names) -> list[str]:
    out: list[str] = []
    for name in names:
        if name not in out:
            out.append(name)
    return out


def build_rule_findings(
    form: FormEvidence,
    carrier: CarrierEvidence,
    process: ProcessEvidence,
    gaps: list[GapItem],
) -> list[Finding]:
    """按 form → carrier → process → gap 顺序生成规则层发现，source 固定为 rule。"""
    findings: list[Finding] = []

    # ---------------- form
    code_files = _pure_code_files(form)
    if _has_code_changes(form) and not _has_test_changes(form):
        count = len(code_files) or 1
        loc = f"{code_files[0].path}:1" if code_files else "改动清单"
        findings.append(
            Finding(
                lens="form",
                confidence="可能",
                location=loc,
                description=f"代码有改动（{count} 个代码文件），但未改动任何测试文件",
                source="rule",
                evidence_refs=[f"{f.path}:1" for f in code_files[:10]] or [loc],
            )
        )
    config_paths = [f.path for f in form.files if f.is_config]
    if form.touched_config or config_paths:
        shown = "、".join(config_paths[:10]) + (f" 等 {len(config_paths)} 个" if len(config_paths) > 10 else "")
        loc = f"{config_paths[0]}:1" if config_paths else "改动清单"
        findings.append(
            Finding(
                lens="form",
                confidence="确定",
                location=loc,
                description=f"改动了配置/构建类文件：{shown}",
                source="rule",
                evidence_refs=[f"{p}:1" for p in config_paths[:10]] or [loc],
            )
        )
    dep_paths = [f.path for f in form.files if f.is_dependency]
    if form.touched_dependencies or dep_paths:
        shown = "、".join(dep_paths[:10]) + (f" 等 {len(dep_paths)} 个" if len(dep_paths) > 10 else "")
        loc = f"{dep_paths[0]}:1" if dep_paths else "改动清单"
        findings.append(
            Finding(
                lens="form",
                confidence="确定",
                location=loc,
                description=f"改动了依赖清单文件：{shown}",
                source="rule",
                evidence_refs=[f"{p}:1" for p in dep_paths[:10]] or [loc],
            )
        )
    deleted_paths = [f.path for f in form.files if f.status == "D"]
    if deleted_paths or form.deleted_files > 0:
        shown = "、".join(deleted_paths[:10]) + (
            f" 等 {len(deleted_paths)} 个" if len(deleted_paths) > 10 else ""
        ) if deleted_paths else f"{form.deleted_files} 个"
        loc = f"{deleted_paths[0]}:1" if deleted_paths else "改动清单"
        findings.append(
            Finding(
                lens="form",
                confidence="可能",
                location=loc,
                description=f"删除了文件：{shown}",
                source="rule",
                evidence_refs=[f"{p}:1" for p in deleted_paths[:10]] or [loc],
            )
        )

    # ---------------- carrier
    log = carrier.test_log
    if log.has_failures:
        first = log.failure_lines[0] if log.failure_lines else None
        loc = _test_log_ref(first.line_no) if first else "测试日志"
        total = len(log.failure_lines) if log.failure_lines else (
            log.counts.get("failed", 0) + log.counts.get("errors", 0)
        )
        first_text = first.text[:120] if first else "（未提取到失败行）"
        counted = log.counts.get("failed", 0) + log.counts.get("errors", 0)
        count_note = f"（失败计数 {counted}）" if counted > 0 else ""
        findings.append(
            Finding(
                lens="carrier",
                confidence="确定",
                location=loc,
                description=f"测试日志存在失败：共 {total} 条失败/错误行{count_note}；首条：{first_text}",
                source="rule",
                evidence_refs=[_test_log_ref(l.line_no) for l in log.failure_lines[:5]] or [loc],
            )
        )
    elif log.ran_zero:
        first = log.summary_lines[0] if log.summary_lines else (
            log.trace_lines[0] if log.trace_lines else None
        )
        loc = _test_log_ref(first.line_no) if first else "测试日志"
        refs = _unique_names(
            _test_log_ref(line.line_no) for line in (*log.summary_lines, *log.trace_lines)
        )[:5] or [loc]
        findings.append(
            Finding(
                lens="carrier",
                confidence="确定",
                location=loc,
                description="测试日志显示未执行任何测试（0 个用例）",
                source="rule",
                evidence_refs=refs,
            )
        )
    elif has_trusted_output(log) and not shows_pass(log):
        # 有可采信输出但缺少通过计数或结果汇总（如只有 collected N items / 仅收集输出）
        first = log.summary_lines[0] if log.summary_lines else (
            log.trace_lines[0] if log.trace_lines else None
        )
        loc = _test_log_ref(first.line_no) if first else "测试日志"
        refs = _unique_names(
            _test_log_ref(line.line_no) for line in (*log.summary_lines, *log.trace_lines)
        )[:5] or [loc]
        findings.append(
            Finding(
                lens="carrier",
                confidence="可能",
                location=loc,
                description="测试日志只有收集/准备类输出，未见通过计数或结果汇总",
                source="rule",
                evidence_refs=refs,
            )
        )
    elif log.knowledge_level == "仅有声称":
        first = log.claim_lines[0] if log.claim_lines else None
        loc = _test_log_ref(first.line_no) if first else "测试日志"
        findings.append(
            Finding(
                lens="carrier",
                confidence="未验证",
                location=loc,
                description="测试日志只有通过之类的文字声称，未发现运行输出或耗时/计数痕迹",
                source="rule",
                evidence_refs=[_test_log_ref(l.line_no) for l in log.claim_lines[:5]] or [loc],
            )
        )
    elif log.knowledge_level == "看到了输出":
        first = log.summary_lines[0] if log.summary_lines else None
        loc = _test_log_ref(first.line_no) if first else "测试日志"
        findings.append(
            Finding(
                lens="carrier",
                confidence="可能",
                location=loc,
                description="测试日志为汇总输出，缺少逐条运行痕迹（命令/逐用例结果/耗时），无法确认对应本次改动",
                source="rule",
                evidence_refs=[_test_log_ref(l.line_no) for l in log.summary_lines[:5]] or [loc],
            )
        )
    if carrier.truncated_files:
        paths = carrier.truncated_files
        findings.append(
            Finding(
                lens="carrier",
                confidence="确定",
                location=f"{paths[0]}:1",
                description=f"有 {len(paths)} 个文件的 diff 被截断，报告未完整呈现",
                source="rule",
                evidence_refs=[f"{p}:1" for p in paths[:10]],
            )
        )

    # ---------------- process
    for ac in process.affected_callers:
        refs = [f"{c.path}:{c.line}" for c in ac.callers]
        loc = refs[0] if refs else "改动清单"
        findings.append(
            Finding(
                lens="process",
                confidence="可能",
                location=loc,
                description=(
                    f"符号 `{ac.symbol}` 的定义在本次改动中被修改，但以下引用它的文件不在改动范围内："
                    f"{', '.join(refs)}（可能未同步更新）"
                ),
                source="rule",
                evidence_refs=refs,
            )
        )
    for dep in process.new_dependencies:
        loc = f"{dep.path}:{dep.line}"
        if dep.registered is False:
            findings.append(
                Finding(
                    lens="process",
                    confidence="可能",
                    location=loc,
                    description=f"代码新增第三方依赖 `{dep.name}`（{loc}），但在依赖清单中未见登记",
                    source="rule",
                    evidence_refs=[loc],
                )
            )
        elif dep.registered is None:
            findings.append(
                Finding(
                    lens="process",
                    confidence="未验证",
                    location=loc,
                    description=f"未找到依赖清单，无法确认新增依赖 `{dep.name}` 是否登记",
                    source="rule",
                    evidence_refs=[loc],
                )
            )
    hits_by_cat: dict[str, list[SideEffectHit]] = {}
    for hit in process.side_effect_hits:
        hits_by_cat.setdefault(hit.category, []).append(hit)
    for cat, total in process.side_effect_counts.items():
        if total <= 0:
            continue
        cat_hits = hits_by_cat.get(cat, [])
        if cat_hits:
            first = cat_hits[0]
            loc = f"{first.path}:{first.line}"
            desc = f"副作用扫描命中「{cat}」：{total} 处（如 {loc} `{first.text}`）——请确认是否属于本次需求且已声明"
            refs = [f"{h.path}:{h.line}" for h in cat_hits]
        else:
            loc = "改动清单"
            desc = f"副作用扫描命中「{cat}」：{total} 处——请确认是否属于本次需求且已声明"
            refs = []
        findings.append(
            Finding(
                lens="process",
                confidence="可能",
                location=loc,
                description=desc,
                source="rule",
                evidence_refs=refs,
            )
        )

    # ---------------- gap
    missing = [g for g in gaps if g.status == "未实现"]
    for g in missing[:10]:
        label = _KIND_LABEL.get(g.kind, g.kind)
        findings.append(
            Finding(
                lens="gap",
                confidence="可能",
                location=f"缺失项 #{g.id}",
                description=f"{label}「{g.text}」在本次改动中未找到实现迹象（规则关键词兜底，需人工确认）",
                source="rule",
                evidence_refs=[],
            )
        )
    return findings


def build_rule_open_questions(
    form: FormEvidence,
    carrier: CarrierEvidence,
    process: ProcessEvidence,
    gaps: list[GapItem],
) -> list[OpenQuestion]:
    """生成固定两问与按条件追加的待判断问题，最多 8 条。"""
    log = carrier.test_log
    questions: list[str] = []
    if _log_provided(log):
        questions.append("本次测试/日志覆盖的场景，是否覆盖了你关心的业务场景？")
        questions.append("测试断言所期望的结果，是否是你真正想要的结果？")
    else:
        questions.append("未提供测试日志：你打算用什么测试或可复现步骤验证结果等价？")
        questions.append("验证需要覆盖哪些你关心的业务场景？")

    missing = [g for g in gaps if g.status == "未实现"]
    unknown = [g for g in gaps if g.status == "无法判断"]
    if missing:
        questions.append(f"有 {len(missing)} 条需求/硬约束未找到实现迹象（见缺失项），是遗漏还是有意不做？")
    if unknown:
        questions.append(f"有 {len(unknown)} 条需求/硬约束无法用关键词判断，需人工对照 diff 确认")
    if process.affected_callers:
        symbols = "、".join(f"`{ac.symbol}`" for ac in process.affected_callers)
        refs: list[str] = []
        for ac in process.affected_callers:
            refs.extend(f"{c.path}:{c.line}" for c in ac.callers)
        ref_text = ", ".join(refs[:8]) + (" 等" if len(refs) > 8 else "")
        questions.append(f"符号 {symbols} 的调用方未出现在改动中：{ref_text}，是否无需同步更新？")
    unregistered = _unique_names(d.name for d in process.new_dependencies if d.registered is False)
    if unregistered:
        questions.append(f"新增依赖 {'、'.join(unregistered)} 未登记依赖清单，是遗漏还是另有管理方式？")
    if carrier.truncated_files:
        questions.append(f"有 {len(carrier.truncated_files)} 个文件 diff 被截断，需在本地核对")
    if log.ran_zero:
        questions.append("测试日志显示未执行任何测试（0 个用例），是否漏跑了测试？")
    elif has_trusted_output(log) and not shows_pass(log) and not log.has_failures:
        questions.append("测试日志缺少通过的用例计数或结果汇总，是否需要重新运行并保留完整输出？")
    if log.has_failures:
        questions.append("测试日志显示失败：是本次改动引入还是既有问题？")
    return [OpenQuestion(text=text, source="rule") for text in questions[:8]]


_NEXT_STEPS_MAX = 8
_FALLBACK_VERIFY_TEXT = "人工对照 diff 逐条确认需求与硬约束"


def build_rule_next_steps(
    form: FormEvidence,
    carrier: CarrierEvidence,
    process: ProcessEvidence,
    gaps: list[GapItem],
) -> list[NextStep]:
    """生成修复建议、建议固化的测试与需确认事项，最多 8 条。

    全局步骤（失败修复、未登记依赖、调用方核对、仅声称重跑、补测试）优先分配预算，
    剩余预算才给逐条未实现 gap；人工对照 diff 的兜底 verify 始终保留。
    """
    log = carrier.test_log
    globals_steps: list[NextStep] = []

    def add_global(text: str, kind: str) -> None:
        globals_steps.append(NextStep(text=text, kind=kind, source="rule"))

    # 兜底 verify 固定占 1 条
    budget = _NEXT_STEPS_MAX - 1
    dep_names = _unique_names(d.name for d in process.new_dependencies if d.registered is False)
    has_callers = bool(process.affected_callers)
    has_claim_only = _log_provided(log) and not log.has_failures and log.knowledge_level == "仅有声称"
    has_code_test = _has_code_changes(form) and not _has_test_changes(form)
    other_global_count = sum((log.has_failures, has_callers, has_claim_only, has_code_test))
    dep_budget = max(0, budget - other_global_count)

    if log.has_failures:
        first = log.failure_lines[0] if log.failure_lines else None
        ref = _test_log_ref(first.line_no) if first else "测试日志"
        add_global(f"修复测试日志中的失败项（{ref}），重新运行并保留完整输出", "fix")

    if dep_names:
        if len(dep_names) <= dep_budget:
            for name in dep_names:
                add_global(f"在依赖清单中登记 `{name}`（或移除该导入）", "fix")
        else:
            # 依赖过多时合并剩余项，保证调用方核对、补测试等全局步骤不被挤掉
            individual = max(0, dep_budget - 1)
            for name in dep_names[:individual]:
                add_global(f"在依赖清单中登记 `{name}`（或移除该导入）", "fix")
            rest = dep_names[individual:]
            shown = "、".join(f"`{name}`" for name in rest[:5]) + (" 等" if len(rest) > 5 else "")
            add_global(f"在依赖清单中登记其余 {len(rest)} 个新增依赖：{shown}（或移除对应导入）", "fix")

    if has_callers:
        parts: list[str] = []
        for ac in process.affected_callers:
            refs = ", ".join(f"{c.path}:{c.line}" for c in ac.callers[:5])
            if len(ac.callers) > 5:
                refs += " 等"
            parts.append(f"`{ac.symbol}`（{refs}）")
        add_global("核对调用方是否需同步更新：" + "；".join(parts), "verify")

    if has_claim_only:
        add_global("重新运行测试并保留真实输出（命令、耗时、退出码）", "verify")

    if has_code_test:
        add_global("为本次代码改动补一条自动化测试（覆盖主要行为与一个边界/失败路径）", "test")

    steps: list[NextStep] = globals_steps[:budget]
    available = budget - len(steps)

    missing = [g for g in gaps if g.status == "未实现"]
    gap_steps: list[NextStep] = []
    for g in missing:
        label = _KIND_LABEL.get(g.kind, g.kind)
        gap_steps.append(NextStep(text=f"确认并补齐{label}：{g.text}", kind="fix", source="rule"))
        gap_steps.append(NextStep(text="为该条目补一条自动化测试固化", kind="test", source="rule"))

    if len(gap_steps) <= available:
        steps.extend(gap_steps)
    elif available > 0:
        # 预留 1 条给「其余 N 条」提示，其余槽位按顺序保留前面的缺失项
        keep = available - 1
        steps.extend(gap_steps[:keep])
        started = (keep + 1) // 2
        remaining = len(missing) - started
        if remaining > 0:
            steps.append(
                NextStep(
                    text=f"其余 {remaining} 条未实现的需求/硬约束见缺失项，请一并确认",
                    kind="verify",
                    source="rule",
                )
            )

    steps.append(NextStep(text=_FALLBACK_VERIFY_TEXT, kind="verify", source="rule"))
    return steps[:8]


def build_rule_conclusion(
    form: FormEvidence,
    carrier: CarrierEvidence,
    process: ProcessEvidence,
    gaps: list[GapItem],
    findings: list[Finding],
) -> Conclusion:
    """规则层不给出“通过”结论：只区分失败、待确认与人工判断。"""
    log = carrier.test_log
    missing = [g for g in gaps if g.status == "未实现"]
    first_fail = log.failure_lines[0] if log.failure_lines else None

    if log.has_failures:
        result_eq = "✗"
        ref = _test_log_ref(first_fail.line_no if first_fail else None)
        mentions = f"（{ref}）" if first_fail else ""
        result_note = f"测试日志存在失败{mentions}，结果等价不成立，需修复后重新验证"
    elif shows_pass(log):
        result_eq = "?"
        result_note = "测试显示通过，但「通过」只说明符合已写下的断言，不等于结果等价"
    elif log.ran_zero:
        result_eq = "?"
        result_note = "测试日志显示未运行任何测试（0 个用例），不能视为通过"
    elif has_trusted_output(log):
        result_eq = "?"
        result_note = "测试日志缺少通过的用例计数或汇总结果，无法判断结果等价"
    elif log.knowledge_level == "仅有声称":
        result_eq = "?"
        result_note = "只有文字声称，无运行输出；文字声称不构成结果等价证据"
    else:
        result_eq = "?"
        result_note = "未提供测试日志，无法判断结果等价，需补充测试或可复现步骤"

    reasons: list[str] = []
    if missing:
        reasons.append(f"{len(missing)} 条需求/硬约束未找到实现迹象")
    if process.affected_callers:
        reasons.append(f"{len(process.affected_callers)} 个符号存在未同步调用方")
    if reasons:
        process_note = "过程等价待人工确认：" + "，且有 ".join(reasons) + "，需人工对照 diff 判断"
    else:
        process_note = f"过程等价待人工确认：规则层给出 {len(findings)} 条线索，需人工对照 diff 判断"

    if log.has_failures:
        ship = "先修再上"
        ref = _test_log_ref(first_fail.line_no if first_fail else None)
        ship_note = f"测试日志存在失败（{ref}），先修复再上线" if first_fail else "测试日志存在失败，先修复再上线"
        if missing:
            ship_note += f"；另有 {len(missing)} 条需求/硬约束未找到实现迹象（规则兜底，需确认）"
    elif missing:
        ship = "先修再上"
        ship_note = (
            f"有 {len(missing)} 条需求/硬约束未找到实现迹象（规则关键词兜底，需人工确认是否遗漏），"
            "先确认并补齐再上线"
        )
    else:
        ship = "?"
        ship_note = "规则层无法给出可以上线的结论，请人工结合发现与待判断问题判断"

    return Conclusion(
        result_equivalence=result_eq,
        result_note=result_note,
        process_equivalence="?",
        process_note=process_note,
        ship=ship,
        ship_note=ship_note,
    )


# ---------------------------------------------------------------- 主入口

def collect_all(changeset: ChangeSet, request: ReviewRequest) -> RuleOutput:
    """依次采集四层证据与规则层判断，组装 RuleOutput。"""
    form = collect_form(changeset)
    carrier = collect_carrier(changeset, request.test_log)
    process = collect_process(changeset)
    items = itemize_requirements(request)
    gaps = keyword_gap_fallback(items, changeset)
    findings = build_rule_findings(form, carrier, process, gaps)
    open_questions = build_rule_open_questions(form, carrier, process, gaps)
    next_steps = build_rule_next_steps(form, carrier, process, gaps)
    conclusion = build_rule_conclusion(form, carrier, process, gaps, findings)
    return RuleOutput(
        form=form,
        carrier=carrier,
        process=process,
        gaps=gaps,
        findings=findings,
        open_questions=open_questions,
        next_steps=next_steps,
        conclusion=conclusion,
    )
