"""LLM 层：标准库 HTTP（urllib）直连（anthropic / openai）、证据引用校验、提示词构造与响应解析。

规则层产事实证据，LLM 层只做两件事：按需求/硬约束逐条判定，以及把证据组织成可读发现。
任何调用或解析失败都抛 LLMError，由上层降级为纯规则模式。
"""
from __future__ import annotations

import http.client
import json
import re
import socket
import urllib.error
import urllib.request
from dataclasses import dataclass
from typing import Any, Callable

from .config import LLMSettings, SUPPORTED_PROVIDERS
from .git_tools import parse_diff_lines
from .rules import classify_path
from .models import (
    ChangeSet,
    ChangedFile,
    Conclusion,
    Finding,
    LLMAnalysis,
    LLMGapJudgement,
    LogParse,
    NextStep,
    ReviewRequest,
    RuleOutput,
)

__all__ = ["LLMError", "LLMClient", "is_valid_ref", "build_prompt", "analyze"]

# 推理型模型会把 max_tokens 大量花在思考上，8192 留出余量
MAX_TOKENS = 16384
PROMPT_DIFF_BUDGET = 40_000
# 实测：推理型模型在 30k 字符（紧凑 JSON，约 1.1 万输入 token）
# 时能稳定给出 JSON；40k 字符时常把输出预算全耗在推理上、返回空文本。
PROMPT_TOTAL_BUDGET = 30_000
DIFF_BUDGET_STEP = 4_000
MAX_ERROR_BODY_CHARS = 65_536
MAX_RESPONSE_CHARS = 2_000_000
MAX_NUMBER_DIGITS = 9

MAX_SIDE_EFFECT_HITS_IN_PROMPT = 30
MAX_LOG_LINES_IN_PROMPT = 100
MAX_RULE_FINDINGS_IN_PROMPT = 30
MAX_SIDE_EFFECT_REFS = 60
MAX_REQUIREMENTS_IN_PROMPT = 100
MAX_REQUIREMENT_CHARS = 1000
MAX_FORM_FILES_IN_PROMPT = 200
MAX_CALLER_SYMBOLS_IN_PROMPT = 40
MAX_CALLER_HITS_PER_SYMBOL = 10
MAX_GAP_FALLBACK_IN_PROMPT = 100
MAX_NEW_DEPS_IN_PROMPT = 100
MAX_DIFF_ENTRIES_IN_PROMPT = 100

MAX_OPEN_QUESTIONS = 8
MAX_NEXT_STEPS = 8
MAX_FINDING_DESC_CHARS = 1000
MAX_QUESTION_CHARS = 500
MAX_STEP_CHARS = 500
MAX_GAP_NOTE_CHARS = 500
MAX_CONCLUSION_NOTE_CHARS = 1000

_VALID_STATUS = {"已实现", "未实现", "无法判断"}
_VALID_CONFIDENCE = {"确定", "可能", "未验证"}
_VALID_LENS = {"form", "carrier", "process", "gap"}
_VALID_STEP_KINDS = {"fix", "test", "verify"}
_VALID_EQUIVALENCE = {"✓", "✗", "?"}
_VALID_SHIP = {"可以", "先修再上", "不能上", "?"}

_EXPECTED_TOP_KEYS = ("gaps", "findings", "open_questions", "next_steps", "conclusion")

_TEST_LOG_LINE_RE = re.compile(r"^测试日志:第([0-9]+)行$")
_TEST_LOG_NUM_RE = re.compile(r"^测试日志:([0-9]+)$")
_LINE_RE = re.compile(r"^[0-9]+$")
_INT_RE = re.compile(r"^[+-]?[0-9]+$")
_FENCE_RE = re.compile(r"```[A-Za-z0-9_-]*\s*(.*?)```", re.S)


class LLMError(Exception):
    """LLM 调用失败、响应结构异常或内容不可解析。"""


@dataclass
class HTTPRequest:
    """一次同步 HTTP 请求（默认 transport 发往网络，测试里由 mock transport 接收）。"""

    method: str
    url: str
    headers: dict[str, str]
    content: bytes

    def json(self) -> Any:
        return json.loads(self.content.decode("utf-8"))


@dataclass
class HTTPResponse:
    """一次同步 HTTP 响应；只需状态码与文本体。"""

    status_code: int
    text: str

    def json(self) -> Any:
        return json.loads(self.text)


class HTTPTransportError(Exception):
    """HTTP 传输失败（连接失败、底层协议错误等）。"""


class HTTPTimeoutError(HTTPTransportError):
    """请求超时。"""


class HTTPConnectError(HTTPTransportError):
    """无法建立连接。"""


# ================================================================ HTTP 客户端


def _urllib_transport(request: HTTPRequest, timeout: float) -> HTTPResponse:
    """默认 transport：用标准库 urllib 发一次同步 HTTP 请求，把异常归一成 HTTP* 错误。"""
    try:
        req = urllib.request.Request(
            request.url,
            data=request.content,
            headers=dict(request.headers),
            method=request.method,
        )
        with urllib.request.urlopen(req, timeout=timeout) as raw:
            body = raw.read()
            return HTTPResponse(
                status_code=raw.status,
                text=body.decode("utf-8", errors="replace"),
            )
    except urllib.error.HTTPError as exc:
        # 4xx/5xx 也要把响应体交回上层：由 chat() 统一脱敏并截断错误摘要；
        # 这里限量读取，避免超大错误体占内存（额外多读一段，给跨上限的 key 留余量）
        try:
            body = exc.read(MAX_ERROR_BODY_CHARS + 4096)
        except (OSError, http.client.HTTPException):
            body = b""
        finally:
            try:
                exc.close()
            except (OSError, http.client.HTTPException, ValueError):
                pass
        return HTTPResponse(
            status_code=exc.code,
            text=body.decode("utf-8", errors="replace"),
        )
    except (TimeoutError, socket.timeout) as exc:
        raise HTTPTimeoutError(str(exc)) from exc
    except urllib.error.URLError as exc:
        reason = exc.reason
        if isinstance(reason, (TimeoutError, socket.timeout)):
            raise HTTPTimeoutError(str(reason)) from exc
        raise HTTPConnectError(str(reason)) from exc
    except (ValueError, http.client.HTTPException, OSError) as exc:
        raise HTTPTransportError(str(exc)) from exc


def _redact(text: str, secret: str) -> str:
    """错误信息里绝不出现 api_key。"""
    if secret:
        text = text.replace(secret, "***")
    return text


def _clean_text(text: str) -> str:
    """清洗孤立代理字符，避免入库或 JSON 序列化失败。"""
    return text.encode("utf-8", "replace").decode("utf-8")


def _enum_text(value: Any) -> str:
    return _clean_text(value).strip() if isinstance(value, str) else ""


def _as_text(value: Any, limit: int) -> str:
    if not isinstance(value, str):
        return ""
    text = _clean_text(value).strip()
    return text[:limit] if len(text) > limit else text


def _short_repr(value: Any, limit: int = 80) -> str:
    if isinstance(value, str):
        text = repr(value[:limit])
    elif isinstance(value, (int, float, bool)) or value is None:
        text = repr(value)
    else:
        text = f"<{type(value).__name__}>"
    return text if len(text) <= limit else text[:limit] + "…"


def _parse_gap_id(value: Any) -> int | None:
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value
    if isinstance(value, float):
        try:
            if value.is_integer():
                return int(value)
        except (ValueError, OverflowError):
            return None
        return None
    if isinstance(value, str):
        text = value.strip()
        if len(text) > MAX_NUMBER_DIGITS or not _INT_RE.match(text):
            return None
        try:
            return int(text)
        except (ValueError, OverflowError):
            return None
    return None


class LLMClient:
    """用标准库 urllib 同步直连 LLM；transport 仅用于测试注入 mock。"""

    def __init__(
        self,
        settings: LLMSettings,
        transport: Callable[[HTTPRequest], HTTPResponse] | None = None,
    ):
        self.settings = settings
        self.transport = transport

    def _send(self, request: HTTPRequest) -> HTTPResponse:
        if self.transport is not None:
            return self.transport(request)
        return _urllib_transport(request, self.settings.timeout)

    def chat(self, system: str, user: str) -> str:
        settings = self.settings
        if not settings.available:
            raise LLMError(f"LLM 不可用：{settings.reason or '未配置'}")
        provider = (settings.provider or "").strip().lower()
        if provider not in SUPPORTED_PROVIDERS:
            raise LLMError(f"不支持的 LLM_PROVIDER：{provider}（应为 anthropic 或 openai）")
        base_url = (settings.base_url or "").strip().rstrip("/")
        if not base_url:
            raise LLMError("LLM 未配置 base_url")
        key = settings.api_key or ""

        if provider == "anthropic":
            url = f"{base_url}/v1/messages"
            headers = {
                "content-type": "application/json",
                "x-api-key": key,
                "authorization": f"Bearer {key}",
                "anthropic-version": "2023-06-01",
            }
            body = {
                "model": settings.model,
                "max_tokens": MAX_TOKENS,
                "system": system,
                "messages": [{"role": "user", "content": user}],
            }
        else:
            url = f"{base_url}/chat/completions"
            headers = {
                "content-type": "application/json",
                "authorization": f"Bearer {key}",
            }
            body = {
                "model": settings.model,
                "max_tokens": MAX_TOKENS,
                "messages": [
                    {"role": "system", "content": system},
                    {"role": "user", "content": user},
                ],
            }

        request = HTTPRequest(
            method="POST",
            url=url,
            headers=headers,
            content=json.dumps(body, ensure_ascii=False).encode("utf-8"),
        )
        try:
            resp = self._send(request)
        except HTTPTimeoutError as exc:
            detail = _redact(str(exc), key) or "请求超时"
            raise LLMError(f"请求失败：{detail}") from exc
        except (HTTPTransportError, ValueError) as exc:
            detail = _redact(str(exc), key) or exc.__class__.__name__
            raise LLMError(f"请求失败：{detail}") from exc

        if resp.status_code < 200 or resp.status_code >= 300:
            # 先脱敏再截断：key 跨 300 字符边界时不会泄漏前缀；
            # 响应体读取上限 64KB（额外多读 key 长度，避免超长 key 跨上限只脱敏一半）
            body = resp.text[: MAX_ERROR_BODY_CHARS + len(key)]
            snippet = _redact(body, key)[:300]
            raise LLMError(f"HTTP {resp.status_code}: {snippet}")

        try:
            data = resp.json()
        except ValueError as exc:
            detail = _redact(str(exc), key)[:200]
            raise LLMError(f"响应不是有效 JSON：{detail}") from exc

        if provider == "anthropic":
            text = self._parse_anthropic(data)
        else:
            text = self._parse_openai(data)
        if len(text) > MAX_RESPONSE_CHARS:
            raise LLMError(f"LLM 响应过长（{len(text)} 字符，超过上限 {MAX_RESPONSE_CHARS}）")
        if not text.strip():
            raise LLMError("LLM 返回内容为空")
        return text

    @staticmethod
    def _parse_anthropic(data: Any) -> str:
        if not isinstance(data, dict):
            raise LLMError("响应结构无法解析：顶层不是 JSON 对象")
        content = data.get("content")
        if not isinstance(content, list):
            raise LLMError("响应结构无法解析：缺少 content 列表")
        parts: list[str] = []
        for block in content:
            if isinstance(block, dict) and block.get("type") == "text":
                text = block.get("text")
                if isinstance(text, str):
                    parts.append(text)
        if not parts:
            raise LLMError("响应结构无法解析：content 中没有文本块")
        return "".join(parts)

    @staticmethod
    def _parse_openai(data: Any) -> str:
        if not isinstance(data, dict):
            raise LLMError("响应结构无法解析：顶层不是 JSON 对象")
        choices = data.get("choices")
        if not isinstance(choices, list) or not choices:
            raise LLMError("响应结构无法解析：缺少 choices")
        first = choices[0]
        if not isinstance(first, dict):
            raise LLMError("响应结构无法解析：choices[0] 不是对象")
        message = first.get("message")
        if not isinstance(message, dict):
            raise LLMError("响应结构无法解析：缺少 message")
        content = message.get("content")
        if isinstance(content, str):
            return content
        if isinstance(content, list):
            parts: list[str] = []
            for item in content:
                if isinstance(item, dict) and isinstance(item.get("text"), str):
                    parts.append(item["text"])
            if not parts:
                raise LLMError("响应结构无法解析：message.content 列表中没有文本")
            return "".join(parts)
        raise LLMError("响应结构无法解析：message.content 类型不正确")


# ================================================================ 证据引用


def _norm_path(path: str) -> str:
    text = (path or "").strip().replace("\\", "/")
    while text.startswith("./"):
        text = text[2:]
    return text


def _file_allowed_lines(file: ChangedFile) -> set[int]:
    """改动文件 diff 中真实解析出的新旧行号集合（含上下文行）。

    diff 为空（二进制、空文件、无 hunk、被采集层截断清空）→ 空集合，不开放任意行号；
    截断 diff 只接受已解析前缀内的行号。
    """
    if not file.diff:
        return set()
    allowed: set[int] = set()
    for line in parse_diff_lines(file.diff):
        if line.new_line is not None:
            allowed.add(line.new_line)
        if line.old_line is not None:
            allowed.add(line.old_line)
    return allowed


def _ranges(nums: set[int]) -> list[tuple[int, int]]:
    ranges: list[list[int]] = []
    for value in sorted(nums):
        if ranges and value == ranges[-1][1] + 1:
            ranges[-1][1] = value
        else:
            ranges.append([value, value])
    return [(start, end) for start, end in ranges]


def _format_line_set(nums: set[int]) -> str:
    if not nums:
        return "无可用行"
    return ", ".join(f"{a}-{b}" if a != b else str(a) for a, b in _ranges(nums))


def _trusted_log_lines(log: LogParse) -> set[int]:
    """测试日志中可采信的行号：失败行、汇总行、运行痕迹行；声称行不算。"""
    trusted: set[int] = set()
    for group in (log.failure_lines, log.summary_lines, log.trace_lines):
        for item in group:
            trusted.add(item.line_no)
    return trusted


def _collect_caller_lines(rule: RuleOutput) -> dict[str, set[int]]:
    result: dict[str, set[int]] = {}
    for affected in rule.process.affected_callers:
        for hit in affected.callers:
            result.setdefault(_norm_path(hit.path), set()).add(hit.line)
    return result


def _shown_caller_lines(
    rule: RuleOutput, limits: dict[str, int] | None = None
) -> dict[str, set[int]]:
    """提示词里实际展示的调用方行号（与 _process_payload 的截断保持一致）。"""
    limits = limits or _prompt_limits(1)
    result: dict[str, set[int]] = {}
    for affected in rule.process.affected_callers[: limits["caller_symbols"]]:
        for hit in affected.callers[: limits["caller_hits"]]:
            result.setdefault(_norm_path(hit.path), set()).add(hit.line)
    return result


def _collect_side_lines(rule: RuleOutput) -> dict[str, set[int]]:
    result: dict[str, set[int]] = {}
    for hit in rule.process.side_effect_hits:
        result.setdefault(_norm_path(hit.path), set()).add(hit.line)
    return result


def is_valid_ref(
    ref: str,
    changeset: ChangeSet,
    rule: RuleOutput,
    allowed_paths: set[str] | None = None,
) -> bool:
    """校验 LLM 给出的证据定位是否指向真实存在的改动/调用方/日志位置。

    allowed_paths 为提示词实际展示 diff 的文件路径集合；为 None 时保持兼容，不按路径过滤。
    """
    if not isinstance(ref, str):
        return False
    text = ref.strip()
    if not text:
        return False

    allowed_norm: set[str] | None = None
    if allowed_paths is not None:
        allowed_norm = {_norm_path(str(path)) for path in allowed_paths}

    # 测试日志：只接受 测试日志:第N行 与 测试日志:N，且行号属于可采信行（声称行不可引用）
    match = _TEST_LOG_LINE_RE.match(text) or _TEST_LOG_NUM_RE.match(text)
    if match:
        log: LogParse = rule.carrier.test_log
        if not log.provided:
            return False
        digits = match.group(1)
        if len(digits) > MAX_NUMBER_DIGITS:
            return False
        return int(digits) in _trusted_log_lines(log)

    if ":" not in text:
        return False
    path_part, line_part = text.rsplit(":", 1)
    path = _norm_path(path_part)
    line_text = line_part.strip()
    if not path or not _LINE_RE.match(line_text):
        return False
    if len(line_text) > MAX_NUMBER_DIGITS:
        return False
    line_no = int(line_text)
    if line_no <= 0:
        return False

    # 1) 改动文件：只接受 diff 中真实解析出的行号
    matched_changed = False
    for file in changeset.files:
        if path == _norm_path(file.path) or (file.old_path and path == _norm_path(file.old_path)):
            matched_changed = True
            if allowed_norm is not None and path not in allowed_norm:
                continue
            if line_no in _file_allowed_lines(file):
                return True
    if matched_changed:
        return False

    # 2) 调用方文件：只允许命中行；副作用命中：只允许命中行
    caller_lines = _collect_caller_lines(rule)
    side_lines = _collect_side_lines(rule)
    if path in caller_lines or path in side_lines:
        return line_no in caller_lines.get(path, set()) or line_no in side_lines.get(path, set())
    return False


# ================================================================ 提示词


_SCHEMA_EXAMPLE: dict[str, Any] = {
    "gaps": [
        {
            "id": 1,
            "status": "已实现|未实现|无法判断",
            "confidence": "确定|可能|未验证",
            "evidence_refs": ["path:line"],
            "note": "...",
        }
    ],
    "findings": [
        {
            "lens": "form|carrier|process|gap",
            "confidence": "确定|可能|未验证",
            "location": "path:line",
            "evidence_refs": ["path:line"],
            "description": "...",
        }
    ],
    "open_questions": ["..."],
    "next_steps": [{"text": "...", "kind": "fix|test|verify"}],
    "conclusion": {
        "result_equivalence": "✓|✗|?",
        "result_note": "...",
        "process_equivalence": "✓|✗|?",
        "process_note": "...",
        "ship": "可以|先修再上|不能上|?",
        "ship_note": "...",
    },
}


def _build_system() -> str:
    schema = json.dumps(_SCHEMA_EXAMPLE, ensure_ascii=False, indent=2)
    lines = [
        "你是「信息观审查」（Info-Lens Review）的审查员。你根据规则层采集的事实证据，审查一次 AI 写的代码改动，并只输出严格 JSON。",
        "",
        "审查原则：",
        "1. 只依据用户消息里给出的规则层事实证据（文件清单、diff、测试日志解析、过程层线索、规则层缺口兜底）。不得编造文件、行号、日志、命令或测试结果；证据里没有的内容不要写。",
        "2. 不采信 AI 的内容层自述：任何总结、提交说明、“已完成”“测试通过”之类的文字声称都不作为证据；只有运行输出、逐条结果、耗时/计数等载体痕迹才算线索。",
        "3. 每条 finding 必须引用至少一个有效定位（相对仓库根的「路径:行号」，或测试日志的「测试日志:第N行」），且必须落在 available_refs 清单允许的范围内。没有有效证据就不要输出该 finding，宁可写进 open_questions。",
        "4. 确信度：确定＝有载体证据直接支持；可能＝推测或单侧信号（如只有命名、只有关键词命中）；未验证＝缺少证据。不得把推测标成确定。",
        "5. 「通过」不构成结果等价证明：测试通过只说明符合已写下的断言，不等于需求/硬约束真正实现。结果等价要看需求本身是否有证据支撑。",
        "6. 规则层是启发式：关键词兜底、调用方扫描、依赖登记、副作用扫描都可能漏判或误报；请结合 diff 判断，并在 note 中说明不确定性。",
        "",
        "输出要求：只输出一个严格 JSON 对象。不要 markdown 代码块，不要前后解释文字。结构如下：",
        schema,
        "",
        "字段说明：",
        "- gaps：必须覆盖 requirements 中的全部 id，每个 id 恰好一条。status 取「已实现」「未实现」「无法判断」；标为「已实现」必须给出至少一个有效 evidence_refs，否则只能写「无法判断」。confidence 取「确定」「可能」「未验证」。note 简短说明依据或缺口。",
        "- findings：不要重复罗列 rule_findings 中规则层已有的发现；聚焦「对照需求/硬约束后的判断」「证据之间的关联或矛盾」「规则层启发式线索在 diff 中的证实或证伪」。evidence_refs 至少 1 条有效定位，location 填首个有效定位。",
        "- open_questions：最多 8 条，每条是一个需要人来回答的问题。",
        "- next_steps：最多 8 条；kind 取 fix（修复）、test（建议固化的自动化测试）、verify（需人工确认）；若适用，至少包含一条修复建议和一条测试固化建议。",
        "- conclusion：result_equivalence 判断结果是否等价（需求/硬约束是否真正实现；只有测试通过不足以给 ✓）；process_equivalence 判断过程是否符合要求（调用方同步、依赖登记、未声明副作用等）；ship 取「可以」「先修再上」「不能上」「?」，只有同时满足「无失败、result_equivalence=✓、有可采信的测试输出、无未实现缺口、process_equivalence≠✗」才可给「可以」，否则给「先修再上」或更保守；每项配简短 note。",
        "- 没有把握的结论用「?」与「可能」「未验证」，并说明缺什么证据。",
    ]
    return "\n".join(lines)


def _scope_payload(request: ReviewRequest, changeset: ChangeSet) -> dict[str, Any]:
    if changeset.scope_type == "working":
        label = "未提交改动"
    else:
        label = f"commit 区间 {changeset.base}..{changeset.head}"
    return {
        "repo": changeset.repo or request.repo_path,
        "type": changeset.scope_type,
        "label": label,
        "base": changeset.base,
        "head": changeset.head,
        "head_exists": changeset.head_exists,
    }


def _form_payload(rule: RuleOutput, limits: dict[str, int] | None = None) -> dict[str, Any]:
    limits = limits or _prompt_limits(1)
    form = rule.form
    shown = form.files[: limits["form_files"]]
    files = []
    for f in shown:
        item: dict[str, Any] = {
            "path": f.path,
            "status": f.status,
            "added": f.added,
            "deleted": f.deleted,
            "is_test": f.is_test,
            "is_config": f.is_config,
            "is_dependency": f.is_dependency,
            "is_code": f.is_code,
            "untracked": f.untracked,
            "binary": f.binary,
        }
        if f.old_path:
            item["old_path"] = f.old_path
        files.append(item)
    payload: dict[str, Any] = {
        "file_count": form.file_count,
        "added_total": form.added_total,
        "deleted_total": form.deleted_total,
        "touched_tests": form.touched_tests,
        "touched_config": form.touched_config,
        "touched_dependencies": form.touched_dependencies,
        "touched_code": form.touched_code,
        "new_files": form.new_files,
        "deleted_files": form.deleted_files,
        "untracked_files": form.untracked_files,
        "binary_files": form.binary_files,
        "files": files,
    }
    if len(form.files) > len(shown):
        omitted = len(form.files) - len(shown)
        payload["files_omitted"] = omitted
        payload["files_note"] = (
            f"另有 {omitted} 个文件未列出（单次提示最多展示 {limits['form_files']} 个文件）"
        )
    return payload


def _process_payload(rule: RuleOutput, limits: dict[str, int] | None = None) -> dict[str, Any]:
    limits = limits or _prompt_limits(1)
    proc = rule.process
    hits = proc.side_effect_hits
    symbols = proc.affected_callers[: limits["caller_symbols"]]
    deps = proc.new_dependencies[: limits["new_deps"]]
    payload: dict[str, Any] = {
        "affected_callers": [
            {
                "symbol": c.symbol,
                "defined_in": list(c.defined_in),
                "truncated": c.truncated,
                "callers": [
                    {"path": h.path, "line": h.line, "text": h.text[:200]}
                    for h in c.callers[: limits["caller_hits"]]
                ],
            }
            for c in symbols
        ],
        "new_dependencies": [
            {
                "name": d.name,
                "import_name": d.import_name,
                "language": d.language,
                "path": d.path,
                "line": d.line,
                "registered": d.registered,
                "registered_in": d.registered_in,
                "note": d.note,
            }
            for d in deps
        ],
        "side_effect_counts": dict(proc.side_effect_counts),
        "side_effect_hits": [
            {"category": h.category, "path": h.path, "line": h.line, "text": h.text[:160]}
            for h in hits[: limits["side_hits"]]
        ],
        "side_effect_hits_truncated": len(hits) > limits["side_hits"],
        "scanned_files": proc.scanned_files,
        "notes": list(proc.notes),
    }
    truncation: list[str] = []
    if len(proc.affected_callers) > len(symbols):
        truncation.append(f"另有 {len(proc.affected_callers) - len(symbols)} 个受影响符号未列出")
    if any(len(c.callers) > limits["caller_hits"] for c in symbols):
        truncation.append(f"每个符号最多列出 {limits['caller_hits']} 条调用点")
    if len(proc.new_dependencies) > len(deps):
        truncation.append(f"另有 {len(proc.new_dependencies) - len(deps)} 个新依赖未列出")
    if truncation:
        payload["truncation_note"] = "；".join(truncation)
    return payload


def _log_payload(log: LogParse, max_lines: int = MAX_LOG_LINES_IN_PROMPT) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "provided": log.provided,
        "knowledge_level": log.knowledge_level,
        "actually_ran": log.actually_ran,
        "has_failures": log.has_failures,
        "exit_code": log.exit_code,
        "ran_zero": log.ran_zero,
        "total_lines": log.total_lines,
        "counts": dict(log.counts),
        "summary_lines": [],
        "failure_lines": [],
        "claim_lines": [],
        "trace_lines": [],
        "lines_truncated": False,
    }
    if not log.provided:
        return payload
    remaining = max_lines
    # 失败行最重要，优先保留
    sections = (
        ("failure_lines", log.failure_lines),
        ("summary_lines", log.summary_lines),
        ("trace_lines", log.trace_lines),
        ("claim_lines", log.claim_lines),
    )
    for key, lines in sections:
        take = lines[:remaining]
        payload[key] = [{"line": ln.line_no, "text": ln.text[:300]} for ln in take]
        if len(lines) > len(take):
            payload["lines_truncated"] = True
        remaining = max(0, remaining - len(take))
    return payload


def _clip_text(text: str, limit: int) -> str:
    if len(text) <= limit:
        return text
    return text[:limit] + "…"


def _gap_fallback_payload(
    rule: RuleOutput, limits: dict[str, int] | None = None
) -> dict[str, Any]:
    limits = limits or _prompt_limits(1)
    counts = {"已实现": 0, "未实现": 0, "无法判断": 0}
    shown = rule.gaps[: limits["gap_fallback"]]
    items = []
    for gap in shown:
        if gap.status in counts:
            counts[gap.status] += 1
        items.append(
            {
                "id": gap.id,
                "status": gap.status,
                "confidence": gap.confidence,
                "evidence": [_clip_text(e, 300) for e in gap.evidence[:10]],
                "note": _clip_text(gap.note, limits["gap_text_chars"]),
            }
        )
    payload: dict[str, Any] = {
        "summary": counts,
        "items": items,
        "note": "以上为规则层关键词兜底的判断（启发式，可能漏判/误判），仅供参考，不代表真正实现。",
    }
    if len(rule.gaps) > len(shown):
        omitted = len(rule.gaps) - len(shown)
        payload["items_omitted"] = omitted
        payload["note"] += f" 另有 {omitted} 条缺失项未列出。"
    return payload


def _rule_findings_payload(
    rule: RuleOutput, limits: dict[str, int] | None = None
) -> dict[str, Any]:
    limits = limits or _prompt_limits(1)
    shown = rule.findings[: limits["rule_findings"]]
    items = [
        {
            "lens": f.lens,
            "confidence": f.confidence,
            "location": f.location,
            "description": _clip_text(f.description, limits["finding_desc_chars"]),
        }
        for f in shown
    ]
    payload: dict[str, Any] = {
        "count": len(rule.findings),
        "items": items,
        "note": "规则层已有发现，LLM 的 findings 不要重复罗列这些内容。",
    }
    if len(rule.findings) > len(shown):
        omitted = len(rule.findings) - len(shown)
        payload["items_omitted"] = omitted
        payload["note"] += f" 另有 {omitted} 条规则发现未列出。"
    return payload


def _diff_order_key(f: ChangedFile) -> tuple[int, int, str]:
    """预算不够时的展示优先级：代码 → 配置/依赖 → 测试 → 文档/其他；同级小文件优先。"""
    is_test, is_config, is_dependency, is_code = classify_path(f.path)
    if is_code and not is_test and not is_config and not is_dependency:
        rank = 0
    elif is_config or is_dependency:
        rank = 1
    elif is_test:
        rank = 2
    else:
        rank = 3
    return (rank, len(f.diff), f.path)


DIFF_ORDER_NOTE = "代码 → 配置/依赖 → 测试 → 文档/其他（同级小文件优先）"


def _diff_payload(
    files: list[ChangedFile],
    diff_budget: int = PROMPT_DIFF_BUDGET,
    max_entries: int = MAX_DIFF_ENTRIES_IN_PROMPT,
) -> tuple[list[dict[str, Any]], set[str], int, list[str]]:
    """返回 (diff 条目, 实际展示内容的文件路径集合, 未展示数量, 未展示路径)。"""
    remaining = diff_budget
    result: list[dict[str, Any]] = []
    shown_paths: set[str] = set()
    omitted = 0
    omitted_paths: list[str] = []
    for idx, f in enumerate(sorted(files, key=_diff_order_key)):
        if idx >= max_entries:
            omitted += 1
            omitted_paths.append(f.path)
            continue
        entry: dict[str, Any] = {
            "path": f.path,
            "status": f.status,
            "added": f.added,
            "deleted": f.deleted,
            "binary": f.binary,
            "truncated": f.diff_truncated,
            "diff": "",
        }
        if f.old_path:
            entry["old_path"] = f.old_path
        notes: list[str] = []
        if f.binary:
            notes.append("二进制文件，无文本 diff")
            if f.diff_truncated:
                notes.append("采集层已截断该文件 diff，无展示前缀")
            entry["note"] = "；".join(notes)
            result.append(entry)
            shown_paths.add(f.path)
            continue
        if f.diff_truncated:
            notes.append(
                "采集层已截断该文件 diff，无展示前缀"
                if not f.diff
                else "采集层已截断该文件 diff"
            )
        elif not f.diff:
            notes.append("无 diff 内容")
        content_shown = False
        if f.diff:
            if remaining <= 0:
                entry["truncated"] = True
                if diff_budget > 0:
                    notes.append(f"diff 超出总预算 {diff_budget} 字符，未展示")
                else:
                    notes.append("diff 因提示词总预算不足未展示")
                omitted += 1
                omitted_paths.append(f.path)
            elif len(f.diff) <= remaining:
                entry["diff"] = f.diff
                remaining -= len(f.diff)
                content_shown = True
            else:
                entry["diff"] = f.diff[:remaining]
                entry["truncated"] = True
                notes.append(f"diff 超出总预算 {diff_budget} 字符，已截断")
                remaining = 0
                content_shown = True
        if content_shown or not f.diff:
            shown_paths.add(f.path)
        if notes:
            entry["note"] = "；".join(notes)
        result.append(entry)
    return result, shown_paths, omitted, omitted_paths


def _allowed_paths(changeset: ChangeSet, shown_paths: set[str]) -> set[str]:
    allowed: set[str] = set()
    for file in changeset.files:
        if file.path in shown_paths:
            allowed.add(_norm_path(file.path))
            if file.old_path:
                allowed.add(_norm_path(file.old_path))
    return allowed


def _refs_payload(
    changeset: ChangeSet,
    rule: RuleOutput,
    shown_paths: set[str] | None = None,
    limits: dict[str, int] | None = None,
) -> dict[str, Any]:
    limits = limits or _prompt_limits(1)
    if shown_paths is None:
        shown_paths = {f.path for f in changeset.files}
    changed: list[dict[str, str]] = []
    for f in changeset.files:
        if f.path not in shown_paths:
            continue
        allowed = _file_allowed_lines(f)
        notes: list[str] = []
        if f.binary:
            notes.append("二进制文件")
        elif f.diff_truncated:
            notes.append("diff 已截断，仅已解析前缀可引用" if f.diff else "diff 被截断且无展示前缀")
        elif not f.diff:
            notes.append("无 diff 内容")
        elif not allowed:
            notes.append("diff 中未解析出行号")
        desc = _format_line_set(allowed)
        entry: dict[str, str] = {"path": f.path, "lines": desc}
        if notes:
            entry["note"] = "；".join(notes)
        changed.append(entry)
        if f.old_path and f.old_path != f.path:
            old_entry: dict[str, str] = {"path": f.old_path, "lines": desc}
            if notes:
                old_entry["note"] = entry["note"]
            changed.append(old_entry)

    all_changed_paths = {_norm_path(f.path) for f in changeset.files}
    all_changed_paths |= {
        _norm_path(f.old_path) for f in changeset.files if f.old_path
    }
    shown_changed_paths = _allowed_paths(changeset, shown_paths)

    def _path_citable(path: str) -> bool:
        norm = _norm_path(path)
        return norm not in all_changed_paths or norm in shown_changed_paths

    caller_lines = {
        path: lines
        for path, lines in _shown_caller_lines(rule, limits).items()
        if _path_citable(path)
    }
    caller_files = [
        {"path": path, "lines": sorted(lines)} for path, lines in sorted(caller_lines.items())
    ]

    side_all = sorted(
        {
            f"{_norm_path(h.path)}:{h.line}"
            for h in rule.process.side_effect_hits
            if _path_citable(h.path)
        }
    )
    side_refs = side_all[: limits["side_refs"]]

    log = rule.carrier.test_log
    trusted = sorted(_trusted_log_lines(log))
    if log.provided and trusted:
        log_ref: dict[str, Any] = {
            "available": True,
            "total_lines": log.total_lines,
            "citable_lines": trusted,
            "format": "测试日志:第N行（N 必须属于 citable_lines；也接受 测试日志:N）",
            "note": "只允许引用 citable_lines 中的行；claim_lines 声称行不可引用。",
        }
    elif log.provided:
        log_ref = {
            "available": False,
            "total_lines": log.total_lines,
            "note": "日志中没有可采信行（仅有声称行，声称行不可引用），不得引用 测试日志:...",
        }
    else:
        log_ref = {"available": False, "note": "未提供测试日志，不得引用 测试日志:..."}

    return {
        "changed_files": changed,
        "caller_files": caller_files,
        "side_effect_hits": side_refs,
        "side_effect_hits_truncated": len(side_all) > len(side_refs),
        "test_log": log_ref,
        "note": "仅列出本提示词已展示 diff 的改动文件；未展示 diff 的文件不可引用。",
        "format": "只允许使用以上清单内的定位；路径为相对仓库根的正斜杠路径；格式为 路径:行号 或 测试日志:第N行。",
    }


def _prompt_limits(scale: int) -> dict[str, int]:
    """按倍率收缩提示词各列表上限（scale=1 时即默认上限）。"""

    def cap(default: int, minimum: int = 1) -> int:
        return max(minimum, default // scale)

    return {
        "requirements": cap(MAX_REQUIREMENTS_IN_PROMPT),
        "requirement_chars": cap(MAX_REQUIREMENT_CHARS, 100),
        "form_files": cap(MAX_FORM_FILES_IN_PROMPT),
        "caller_symbols": cap(MAX_CALLER_SYMBOLS_IN_PROMPT),
        "caller_hits": cap(MAX_CALLER_HITS_PER_SYMBOL),
        "new_deps": cap(MAX_NEW_DEPS_IN_PROMPT),
        "gap_fallback": cap(MAX_GAP_FALLBACK_IN_PROMPT),
        "rule_findings": cap(MAX_RULE_FINDINGS_IN_PROMPT),
        "log_lines": cap(MAX_LOG_LINES_IN_PROMPT),
        "side_hits": cap(MAX_SIDE_EFFECT_HITS_IN_PROMPT),
        "side_refs": cap(MAX_SIDE_EFFECT_REFS),
        "diff_entries": cap(MAX_DIFF_ENTRIES_IN_PROMPT),
        "gap_text_chars": cap(500, 100),
        "finding_desc_chars": cap(300, 100),
    }


def _build_user_payload(
    request: ReviewRequest,
    changeset: ChangeSet,
    rule: RuleOutput,
    limits: dict[str, int],
    diff_budget: int,
) -> tuple[dict[str, Any], set[str]]:
    payload: dict[str, Any] = {
        "task": "请按 system 中的信息观审查原则，对下面的改动输出严格 JSON 审查结果。",
        "scope": _scope_payload(request, changeset),
    }
    req_items = rule.gaps[: limits["requirements"]]
    payload["requirements"] = [
        {
            "id": gap.id,
            "kind": gap.kind,
            "text": _clip_text(gap.text, limits["requirement_chars"]),
        }
        for gap in req_items
    ]
    if len(rule.gaps) > len(req_items):
        omitted = len(rule.gaps) - len(req_items)
        payload["requirements_omitted"] = omitted
        payload["requirements_note"] = (
            f"另有 {omitted} 条未列出（需求/硬约束；单次提示最多展示 {limits['requirements']} 条）"
        )
    payload["form"] = _form_payload(rule, limits)
    payload["process"] = _process_payload(rule, limits)
    payload["test_log"] = _log_payload(rule.carrier.test_log, limits["log_lines"])
    payload["rule_gap_fallback"] = _gap_fallback_payload(rule, limits)
    payload["rule_findings"] = _rule_findings_payload(rule, limits)
    entries, shown_paths, diff_omitted, omitted_paths = _diff_payload(
        changeset.files, diff_budget, limits["diff_entries"]
    )
    payload["available_refs"] = _refs_payload(changeset, rule, shown_paths, limits)
    payload["diffs"] = entries
    if diff_omitted:
        payload["diffs_omitted"] = diff_omitted
        shown_names = "、".join(omitted_paths[:20])
        more = f" 等 {len(omitted_paths)} 个" if len(omitted_paths) > 20 else ""
        payload["diffs_note"] = (
            f"另有 {diff_omitted} 个文件的 diff 未展示（{shown_names}{more}）；"
            f"展示优先级：{DIFF_ORDER_NOTE}"
        )
    return payload, _allowed_paths(changeset, shown_paths)


def _build_prompt_parts(
    request: ReviewRequest, changeset: ChangeSet, rule: RuleOutput
) -> tuple[str, str, set[str]]:
    """返回 (system, user, allowed_paths)；user 总长受 PROMPT_TOTAL_BUDGET 约束。"""
    system = _build_system()
    diff_budget = PROMPT_DIFF_BUDGET
    scale = 1
    while True:
        limits = _prompt_limits(scale)
        payload, allowed_paths = _build_user_payload(
            request, changeset, rule, limits, diff_budget
        )
        user = json.dumps(payload, ensure_ascii=False, separators=(",", ":"))
        if len(user) <= PROMPT_TOTAL_BUDGET:
            has_diff = any(entry.get("diff") for entry in payload.get("diffs", []))
            wants_diff = any(f.diff for f in changeset.files)
            if diff_budget == 0 and wants_diff and not has_diff and scale < 64:
                # 当前缩放档位压到没有 diff 预算：再放大一档，把预算让给 diff 内容
                scale *= 2
                diff_budget = PROMPT_DIFF_BUDGET
                continue
            return system, user, allowed_paths
        if diff_budget > 0:
            diff_budget = max(0, diff_budget - DIFF_BUDGET_STEP)
            continue
        if scale >= 64:
            break
        scale *= 2
        # 其它列表降级后重新给 diff 预算机会（可能已能装下更多 diff）
        diff_budget = PROMPT_DIFF_BUDGET

    # 极端输入兜底：只保留最小骨架，确保不超过总预算
    payload = {
        "task": "提示词因体量过大已缩减；证据不足时请写进 open_questions。",
        "scope": _scope_payload(request, changeset),
        "requirements": [],
        "requirements_note": (
            f"另有 {len(rule.gaps)} 条需求/硬约束未列出（提示词体量过大）" if rule.gaps else ""
        ),
        "diffs": [],
        "diffs_note": (
            f"另有 {len(changeset.files)} 个文件的 diff 未展示（提示词体量过大）"
            if changeset.files
            else ""
        ),
        "available_refs": {
            "changed_files": [],
            "caller_files": [],
            "side_effect_hits": [],
            "test_log": {"available": False, "note": "提示词已缩减，不得引用 测试日志:..."},
            "note": "提示词已缩减，未展示任何可引用定位。",
            "format": "只允许使用以上清单内的定位；当前清单为空。",
        },
    }
    user = json.dumps(payload, ensure_ascii=False, separators=(",", ":"))
    return system, user, set()


def build_prompt(
    request: ReviewRequest, changeset: ChangeSet, rule: RuleOutput
) -> tuple[str, str]:
    """返回 (system, user)；user 为 JSON 文本，包含事实证据与可用引用清单。"""
    system, user, _allowed_paths = _build_prompt_parts(request, changeset, rule)
    return system, user


# ================================================================ 响应解析


def _expected_key_count(data: dict[str, Any]) -> int:
    return sum(1 for key in _EXPECTED_TOP_KEYS if key in data)


def _try_loads(candidate: str) -> dict[str, Any] | None:
    try:
        data = json.loads(candidate)
    except (ValueError, RecursionError, TypeError):
        return None
    return data if isinstance(data, dict) else None


def _extract_json(raw: str) -> dict[str, Any]:
    """按优先级抽取 JSON 对象：整段 → 代码围栏 → 每个 { 位置的 raw_decode。"""
    text = (raw or "").strip()
    if not text:
        raise LLMError("LLM 返回内容为空")

    # ① 整段合法 JSON 对象直接使用（字符串里即使含 ```json 也不受影响）
    whole = _try_loads(text)
    if whole is not None:
        return whole

    # 候选按 (期望顶层键数量, 出现位置) 排序，取最大者
    candidates: list[tuple[int, int, dict[str, Any]]] = []
    # ② markdown 代码围栏内容
    for match in _FENCE_RE.finditer(text):
        inner = match.group(1).strip()
        if not inner:
            continue
        data = _try_loads(inner)
        if data is not None:
            count = _expected_key_count(data)
            if count > 0:
                candidates.append((count, match.start(1), data))
    # ③ 正文中每个 { 位置尝试 raw_decode
    decoder = json.JSONDecoder()
    pos = text.find("{")
    while pos != -1:
        data: Any = None
        try:
            data, _end = decoder.raw_decode(text, pos)
        except (ValueError, RecursionError, TypeError):
            data = None
        if isinstance(data, dict):
            count = _expected_key_count(data)
            if count > 0:
                candidates.append((count, pos, data))
        pos = text.find("{", pos + 1)

    if not candidates:
        raise LLMError("LLM 返回的 JSON 无法解析：未找到包含审查字段的 JSON 对象")
    candidates.sort(key=lambda item: (item[0], item[1]))
    return candidates[-1][2]


def _filter_refs(
    raw: Any,
    changeset: ChangeSet,
    rule: RuleOutput,
    allowed_paths: set[str] | None = None,
) -> tuple[list[str], int]:
    """过滤无效证据引用，返回 (有效引用列表, 无效条数)。"""
    if not isinstance(raw, list):
        return [], 0
    seen: set[str] = set()
    valid: list[str] = []
    invalid = 0
    for item in raw:
        if not isinstance(item, str):
            invalid += 1
            continue
        ref = _clean_text(item).strip()
        if not ref:
            invalid += 1
            continue
        if is_valid_ref(ref, changeset, rule, allowed_paths):
            if ref not in seen:
                seen.add(ref)
                valid.append(ref)
        else:
            invalid += 1
    return valid, invalid


def _parse_gaps(
    data: dict[str, Any],
    changeset: ChangeSet,
    rule: RuleOutput,
    warnings: list[str],
    allowed_paths: set[str] | None = None,
) -> list[LLMGapJudgement]:
    raw_gaps = data.get("gaps")
    if raw_gaps is None:
        raw_gaps = []
    elif not isinstance(raw_gaps, list):
        warnings.append("gaps 字段不是列表，已忽略")
        raw_gaps = []

    valid_ids = set(range(1, len(rule.gaps) + 1))
    seen_ids: set[int] = set()
    result: list[LLMGapJudgement] = []

    for idx, item in enumerate(raw_gaps, start=1):
        if not isinstance(item, dict):
            warnings.append(f"gaps 第 {idx} 项不是对象，已忽略")
            continue
        gap_id = _parse_gap_id(item.get("id"))
        if gap_id is None or gap_id not in valid_ids:
            warnings.append(
                f"gaps 第 {idx} 项 id 非法（{_short_repr(item.get('id'))}），已忽略"
            )
            continue
        if gap_id in seen_ids:
            warnings.append(f"gaps 中 id={gap_id} 重复，已忽略后出现项")
            continue
        status = _enum_text(item.get("status"))
        if status not in _VALID_STATUS:
            warnings.append(
                f"gaps 中 id={gap_id} 的 status 非法（{_short_repr(item.get('status'))}），已忽略"
            )
            continue

        raw_conf = item.get("confidence")
        conf = _enum_text(raw_conf)
        if conf not in _VALID_CONFIDENCE:
            conf = "可能"
            if raw_conf not in (None, ""):
                warnings.append(f"gaps 中 id={gap_id} 的 confidence 非法，已按「可能」处理")

        refs, invalid_count = _filter_refs(
            item.get("evidence_refs"), changeset, rule, allowed_paths
        )
        if invalid_count:
            warnings.append(f"gaps 中 id={gap_id} 过滤了 {invalid_count} 条无效证据引用")
        note = _as_text(item.get("note"), MAX_GAP_NOTE_CHARS)

        if status == "已实现" and not refs:
            status = "无法判断"
            conf = "未验证"
            suffix = "（LLM 未给出有效证据定位）"
            note = f"{note}{suffix}" if note else suffix
            warnings.append(
                f"gaps 中 id={gap_id} 标为「已实现」但缺少有效证据，已降级为「无法判断」"
            )

        seen_ids.add(gap_id)
        result.append(
            LLMGapJudgement(id=gap_id, status=status, confidence=conf, evidence_refs=refs, note=note)
        )
    return result


def _parse_findings(
    data: dict[str, Any],
    changeset: ChangeSet,
    rule: RuleOutput,
    warnings: list[str],
    allowed_paths: set[str] | None = None,
) -> tuple[list[Finding], int, int]:
    """返回 (保留的发现, 格式无效丢弃数, 无有效证据丢弃数)。"""
    raw_findings = data.get("findings")
    if raw_findings is None:
        raw_findings = []
    elif not isinstance(raw_findings, list):
        warnings.append("findings 字段不是列表，已忽略")
        raw_findings = []

    result: list[Finding] = []
    dropped_malformed = 0
    dropped_no_evidence = 0
    for idx, item in enumerate(raw_findings, start=1):
        if not isinstance(item, dict):
            dropped_malformed += 1
            warnings.append(f"findings 第 {idx} 项不是对象，已丢弃")
            continue
        lens = _enum_text(item.get("lens"))
        confidence = _enum_text(item.get("confidence"))
        description = _as_text(item.get("description"), MAX_FINDING_DESC_CHARS)

        problems: list[str] = []
        if lens not in _VALID_LENS:
            problems.append("lens 非法")
        if confidence not in _VALID_CONFIDENCE:
            problems.append("confidence 非法")
        if not description:
            problems.append("description 为空")
        if problems:
            dropped_malformed += 1
            warnings.append(f"findings 第 {idx} 项：{'、'.join(problems)}，已丢弃")
            continue

        refs, invalid_count = _filter_refs(
            item.get("evidence_refs"), changeset, rule, allowed_paths
        )
        if invalid_count:
            warnings.append(f"findings 第 {idx} 项过滤了 {invalid_count} 条无效证据引用")

        raw_location = item.get("location")
        location = _clean_text(raw_location).strip() if isinstance(raw_location, str) else ""

        if not refs:
            # 证据为空时，尝试把 location 本身当引用
            if location and is_valid_ref(location, changeset, rule, allowed_paths):
                refs = [location]
            else:
                dropped_no_evidence += 1
                warnings.append(f"findings 第 {idx} 项缺少有效证据引用，已丢弃")
                continue

        if not location or not is_valid_ref(location, changeset, rule, allowed_paths):
            if location:
                warnings.append(f"findings 第 {idx} 项 location 非法，已改用首个有效引用")
            location = refs[0]

        result.append(
            Finding(
                lens=lens,
                confidence=confidence,
                location=location,
                description=description,
                source="llm",
                evidence_refs=refs,
            )
        )
    return result, dropped_malformed, dropped_no_evidence


def _parse_open_questions(data: dict[str, Any], warnings: list[str]) -> list[str]:
    raw = data.get("open_questions")
    if raw is None:
        return []
    if not isinstance(raw, list):
        warnings.append("open_questions 字段不是列表，已忽略")
        return []
    result: list[str] = []
    overflow = False
    skipped = 0
    for item in raw:
        if not isinstance(item, str):
            skipped += 1
            continue
        text = _as_text(item, MAX_QUESTION_CHARS)
        if not text:
            continue
        if len(result) >= MAX_OPEN_QUESTIONS:
            overflow = True
            continue
        result.append(text)
    if skipped:
        warnings.append(f"open_questions 忽略 {skipped} 条非字符串项")
    if overflow:
        warnings.append(f"open_questions 超过 {MAX_OPEN_QUESTIONS} 条，已只保留前 {MAX_OPEN_QUESTIONS} 条")
    return result


def _parse_next_steps(data: dict[str, Any], warnings: list[str]) -> list[NextStep]:
    raw = data.get("next_steps")
    if raw is None:
        return []
    if not isinstance(raw, list):
        warnings.append("next_steps 字段不是列表，已忽略")
        return []
    result: list[NextStep] = []
    overflow = False
    for idx, item in enumerate(raw, start=1):
        step: NextStep | None = None
        if isinstance(item, dict):
            text = _as_text(item.get("text"), MAX_STEP_CHARS)
            if not text:
                warnings.append(f"next_steps 第 {idx} 项缺少 text，已忽略")
                continue
            raw_kind = item.get("kind")
            kind = _enum_text(raw_kind)
            if kind not in _VALID_STEP_KINDS:
                if raw_kind not in (None, ""):
                    warnings.append(f"next_steps 第 {idx} 项 kind 非法，已按 fix 处理")
                kind = "fix"
            step = NextStep(text=text, kind=kind, source="llm")
        elif isinstance(item, str):
            text = _as_text(item, MAX_STEP_CHARS)
            if not text:
                continue
            step = NextStep(text=text, kind="fix", source="llm")
        else:
            warnings.append(f"next_steps 第 {idx} 项类型不支持，已忽略")
            continue
        if len(result) >= MAX_NEXT_STEPS:
            overflow = True
            continue
        result.append(step)
    if overflow:
        warnings.append(f"next_steps 超过 {MAX_NEXT_STEPS} 条，已只保留前 {MAX_NEXT_STEPS} 条")
    return result


def _parse_conclusion(data: dict[str, Any], warnings: list[str]) -> Conclusion | None:
    raw = data.get("conclusion")
    if raw is None:
        return None
    if not isinstance(raw, dict):
        warnings.append("conclusion 不是对象，已忽略")
        return None

    fields = ("result_equivalence", "result_note", "process_equivalence", "process_note", "ship", "ship_note")
    if not any(key in raw for key in fields):
        warnings.append("conclusion 结构无效，已忽略")
        return None

    values: dict[str, str] = {}
    for key in ("result_equivalence", "process_equivalence", "ship"):
        values[key] = _enum_text(raw.get(key))
    notes: dict[str, str] = {}
    for key in ("result_note", "process_note", "ship_note"):
        notes[key] = _as_text(raw.get(key), MAX_CONCLUSION_NOTE_CHARS)

    valid_verdict = (
        values["result_equivalence"] in _VALID_EQUIVALENCE
        or values["process_equivalence"] in _VALID_EQUIVALENCE
        or values["ship"] in _VALID_SHIP
    )
    if not valid_verdict:
        warnings.append("conclusion 缺少有效判定字段（结果/过程/上线至少一项合法），已忽略")
        return None

    for key, allowed in (
        ("result_equivalence", _VALID_EQUIVALENCE),
        ("process_equivalence", _VALID_EQUIVALENCE),
        ("ship", _VALID_SHIP),
    ):
        if values[key] not in allowed:
            if values[key]:
                warnings.append(
                    f"conclusion.{key} 值非法（{_short_repr(values[key])}），已按 ? 处理"
                )
            values[key] = "?"

    return Conclusion(
        result_equivalence=values["result_equivalence"],
        result_note=notes["result_note"],
        process_equivalence=values["process_equivalence"],
        process_note=notes["process_note"],
        ship=values["ship"],
        ship_note=notes["ship_note"],
    )


def analyze(
    client: LLMClient,
    request: ReviewRequest,
    changeset: ChangeSet,
    rule: RuleOutput,
) -> LLMAnalysis:
    """调用 LLM 并按契约宽松校验其 JSON 响应。"""
    try:
        system, user, allowed_paths = _build_prompt_parts(request, changeset, rule)
        raw = client.chat(system, user)
        if len(raw) > MAX_RESPONSE_CHARS:
            raise LLMError(
                f"LLM 响应过长（{len(raw)} 字符，超过上限 {MAX_RESPONSE_CHARS}）"
            )
        data = _extract_json(raw)

        warnings: list[str] = []
        gaps = _parse_gaps(data, changeset, rule, warnings, allowed_paths)
        findings, dropped_malformed, dropped_no_evidence = _parse_findings(
            data, changeset, rule, warnings, allowed_paths
        )
        open_questions = _parse_open_questions(data, warnings)
        next_steps = _parse_next_steps(data, warnings)
        conclusion = _parse_conclusion(data, warnings)

        # dropped_findings 按契约只统计因缺少有效证据引用而被丢弃的发现；
        # 格式无效被丢弃的发现记录在 warnings 里
        dropped_findings = dropped_no_evidence
        if dropped_no_evidence:
            warnings.append(f"丢弃 {dropped_no_evidence} 条缺少有效证据引用的 LLM 发现")
        if dropped_malformed:
            warnings.append(f"丢弃 {dropped_malformed} 条格式无效的 LLM 发现")

        if not gaps and not findings and not open_questions and not next_steps and conclusion is None:
            raise LLMError("LLM 返回的 JSON 不含可用内容")

        return LLMAnalysis(
            gaps=gaps,
            findings=findings,
            open_questions=open_questions,
            next_steps=next_steps,
            conclusion=conclusion,
            dropped_findings=dropped_findings,
            warnings=warnings,
        )
    except LLMError:
        raise
    except Exception as exc:  # KeyboardInterrupt / SystemExit 不属于 Exception，不会被吞
        raise LLMError(f"LLM 响应无法解析：{type(exc).__name__}") from exc
