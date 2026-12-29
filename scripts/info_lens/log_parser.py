"""测试日志解析：从粘贴/上传的日志文本里提取汇总行、运行痕迹、失败行与声称。

只做确定性规则匹配，不联网、不调用模型。
知识层次：仅有声称 < 看到了输出 < 看到了运行痕迹（确认真的跑过仍只能靠人亲跑）。
"""
from __future__ import annotations

import re

from .models import LogLine, LogParse

MAX_LOG_BYTES = 100 * 1024
MAX_LINES_PER_LIST = 50
MAX_LINE_CHARS = 300
# 正则只在行前缀上匹配，避免超长单行（10 万字符的 = 或 9）触发回溯卡死
MAX_MATCH_CHARS = 2000

# 强通过行：自身带明确的通过标记，跳过无锚点失败规则与 failed/errors 计数，避免
# 「✓ handles 1 failed login」「test_msg[1 error] PASSED」被误判为失败。
_STRONG_PASS_RE = re.compile(
    r"\bPASSED\b"
    r"|^\s*[✓✔√]\s"
    r"|^\s*PASS\b"
    r"|^\s*ok\s+\S+\s+[\d.]+s"
    r"|\.\.\. ok\b"
)

_FAILURE_RES = [
    re.compile(r"^FAIL:\s"),
    re.compile(r"^ERROR:\s"),
    re.compile(r"^FAILED\b"),
    re.compile(r"^--- FAIL:"),
    re.compile(r"^FAIL\s+\S+\s+[\d.]+s"),
    # Go 构建/初始化失败与裸 FAIL
    re.compile(r"^FAIL\s+\S+\s+\[(?:build|setup) failed\]"),
    re.compile(r"^FAIL\s*$"),
    re.compile(r"^FAIL\t"),
    re.compile(r"^\S+\.go:\d{1,9}:\d{1,9}: "),
    re.compile(r"^\s*FAIL\s+\S+\.(?:py|js|jsx|ts|tsx|mjs|cjs)\b"),
    re.compile(r"^\s*\S+::.+\s+(?:FAILED|ERROR)\b"),
    re.compile(r"^\s*test_\w+\s*\(.*\)\s*(?:\.\.\.)?\s*(?:FAIL|ERROR)\b"),
    re.compile(r"^\s*ERROR\s+\S+"),
    re.compile(r"\b[1-9]\d{0,9}\s+failed\b", re.I),
    re.compile(r"\b[1-9]\d{0,9}\s+failing\b", re.I),
    re.compile(r"\b[1-9]\d{0,9}\s+errors?\b", re.I),
    re.compile(r"^Traceback \(most recent call last\)"),
    # 锚定 AssertionError，避免注释/标题中的子串误报
    re.compile(r"^AssertionError\b"),
    re.compile(r"^(?:\w+\.)*AssertionError:"),
    re.compile(r"^\s*E\s+\w*(?:Error|Exception)\b"),
    re.compile(r"^\s*FAILED\s+\S+"),
    re.compile(r"^\s*(?:✕|✗|×)\s"),
]

# 静态汇总形状；OK / PASS / `==== ... in Xs ====` 需要结合全文上下文动态判断
_SUMMARY_RES = [
    re.compile(r"^Ran \d{1,9} tests? in [\d.]+s"),
    re.compile(r"^FAILED\s*\("),
    re.compile(r"\b\d{1,9}\s+passed\b", re.I),
    re.compile(r"\b\d{1,9}\s+failed\b", re.I),
    re.compile(r"^Tests:\s"),
    re.compile(r"^Test Suites:\s"),
    re.compile(r"\b\d{1,9}\s+passing\b", re.I),
    re.compile(r"\b\d{1,9}\s+failing\b", re.I),
    re.compile(r"^ok\s+\S+\s+[\d.]+s"),
    re.compile(r"^FAIL\s+\S+\s+[\d.]+s"),
    re.compile(r"^collected \d{1,9} items?"),
    re.compile(r"^\s*FAIL\b"),
    re.compile(r"^\d{1,9}\s+tests?,\s+\d{1,9}\s+(?:pass|fail)", re.I),
    # 只认框架的零用例输出形状；行首的普通句子（如「no tests were run」）不算
    re.compile(r"^no tests? (?:were )?(?:found|collected)\b", re.I),
    re.compile(r"^no tests ran(?:\s+in\s+[\d.]+s)?\s*$"),
    re.compile(r"^no test files found\b", re.I),
    # Go 缓存结果（`ok pkg (cached)`）、零用例告警、cargo 的 `running N tests` / `test result:` 汇总
    re.compile(r"^ok\s+\S+\s+\(cached\)"),
    re.compile(r"^testing: warning: no tests to run"),
    re.compile(r"^running \d{1,9} tests?$"),
    re.compile(r"^test result:"),
]

# 无时间限制的运行痕迹（行号/回溯/命令提示符/pytest 节点/go 结果/TOTAL 表）
_TRACE_RES = [
    re.compile(r"^\s*\S+\.py::.+\s+(?:PASSED|FAILED|ERROR|SKIPPED|XFAIL|XPASS)\b"),
    re.compile(r"^\s*\S+::.+\s+(?:PASSED|FAILED|ERROR|SKIPPED|XFAIL|XPASS)\b"),
    re.compile(r"^\s*test_\w+\s*\(.*\)\s*(?:\.\.\.)?\s*(?:ok|FAIL|ERROR|skipped)\b"),
    re.compile(r"^--- (?:PASS|FAIL|SKIP):"),
    # 失败侧符号保持保守：不要求计时也记为运行痕迹
    re.compile(r"^\s*(?:✕|✗|×)\s"),
    re.compile(
        r"^\s*(?:PS [^>]*>|\$|>)\s*\S*(?:pytest|py\b|python|npm|npx|yarn|pnpm|node|go\s+test|cargo\s+test|unittest|jest|vitest)"
    ),
    re.compile(r"^Traceback \(most recent call last\)"),
    re.compile(r'^\s+File ".*", line \d{1,9}'),
    re.compile(r"^\s+at .+\(.*:\d{1,9}:\d{1,9}\)"),
    re.compile(r"^TOTAL\s+\d{1,9}\s+\d{1,9}"),
    re.compile(r"^Ran \d{1,9} tests? in [\d.]+s"),
    # Go：没有任何测试文件的包
    re.compile(r"^\?\s+\S+\s+\[no test files\]"),
]

_IN_TIME_RE = re.compile(r"\bin [\d.]+s\b", re.I)
_TEST_COUNT_RE = re.compile(
    r"\b\d{1,9}\s+(?:passed|failed|skipped|deselected|errors?|failing|passing)\b", re.I
)
# jest 通过行形态：行首 ✓/✔/√ 且行尾带 (N ms) 计时
_JEST_PASS_TRACE_RE = re.compile(r"^\s*[✓✔√]\s.*\(\d+(?:\.\d+)?\s*m?s\)\s*$")

# G8b：裸 OK / PASS 是否可信，取决于全文里是否真有对应的框架上下文
_OK_RE = re.compile(r"^OK(?:\s*\(.*\))?$")
_OK_DETAIL_RE = re.compile(r"^OK\s*\(.*\)$")
_PASS_HEADER_RE = re.compile(r"^\s*PASS\b")
_RAN_RE = re.compile(r"^Ran \d{1,9} tests?\b")
_GO_CONTEXT_RES = [
    re.compile(r"^--- (?:PASS|FAIL|SKIP):"),
    re.compile(r"^=== RUN\b"),
    re.compile(r"^ok\s+\S+"),
    re.compile(r"^FAIL\s+\S+"),
]
_JEST_CONTEXT_RES = [
    re.compile(r"^Test Suites:\s"),
    re.compile(r"^Tests:\s"),
    _JEST_PASS_TRACE_RE,
]

# 退出码独立提取：不再算作运行痕迹
_EXIT_CODE_RE = re.compile(
    r"(?i)(?:exit code|exit status|return\s*code|returncode|exit_code)\s*[:=]?\s*(-?\d{1,9})"
)

# 零测试：有输出（或 OK），但没有执行任何用例
_RAN_ZERO_RES = [
    re.compile(r"\bRan 0 tests?\b"),
    re.compile(r"^no tests ran(?:\s+in\s+[\d.]+s)?\s*$"),
    re.compile(r"^collected 0 items?\b"),
    re.compile(r"^Tests:.*\b0 total\b", re.I),
    re.compile(r"^no tests? (?:were )?(?:found|collected)\b", re.I),
    re.compile(r"^no test files found\b", re.I),
    re.compile(r"\b0\s+passed\b", re.I),
    # Go：`testing: warning: no tests to run`、`ok pkg 0.003s [no tests to run]`、`? pkg [no test files]`
    re.compile(r"\bno tests? to run\b", re.I),
    re.compile(r"\[no test files\]", re.I),
    # cargo：`running 0 tests` / `test result: ok. 0 passed; ...`
    re.compile(r"^running 0 tests?$"),
    re.compile(r"^test result:.*\b0 passed\b", re.I),
]

# 正向执行证据：多套件 / 多包日志里存在这些形态时，个别套件为 0 不代表整体 0 用例
_POSITIVE_RES = [
    re.compile(r"\b[1-9]\d{0,9}\s+(?:passed|passing)\b", re.I),
    re.compile(r"^Ran [1-9]\d{0,9} tests?\b"),
    re.compile(r"^ok\s+\S+\s+(?:[\d.]+s|\(cached\))"),
    re.compile(r"^--- (?:PASS|FAIL|SKIP):"),
    re.compile(r"^\s*\S+::.+\s+(?:PASSED|FAILED|ERROR|SKIPPED|XFAIL|XPASS)\b"),
    re.compile(r"^\s*test_\w+\s*\(.*\)\s*(?:\.\.\.)?\s*(?:ok|FAIL|ERROR|skipped)\b"),
    re.compile(r"^\s*[✓✔√]\s"),
]
# Go 包里「没有测试文件 / 没有可跑测试」的逐包痕迹行（不是测试名）
_NO_TEST_FILES_LINE_RE = re.compile(r"^(?:\?|ok)\s+\S+.*\[no tests? (?:files|to run)\]", re.I)

_CLAIM_RES = [
    re.compile(r"测试(?:已)?(?:全部|都|均)?通过"),
    re.compile(r"所有测试(?:均|都)?通过"),
    re.compile(r"(?i)\ball tests?\s+(?:are\s+)?pass(?:ed|ing)?\b"),
    re.compile(r"(?i)\btests?\s+pass(?:ed|ing)?\b"),
    re.compile(r"(?i)\bpassing\b"),
    re.compile(r"✅"),
    re.compile(r"已通过"),
]

_COUNT_RES = [
    (re.compile(r"\bRan (\d{1,9}) tests?"), "total"),
    (re.compile(r"\bcollected (\d{1,9}) items?"), "total"),
    (re.compile(r"\b(\d{1,9})\s+total\b", re.I), "total"),
    (re.compile(r"\b(\d{1,9})\s+passed\b", re.I), "passed"),
    (re.compile(r"\b(\d{1,9})\s+passing\b", re.I), "passed"),
    (re.compile(r"\b(\d{1,9})\s+failed\b", re.I), "failed"),
    (re.compile(r"\b(\d{1,9})\s+failing\b", re.I), "failed"),
    (re.compile(r"\bfailures=(\d{1,9})"), "failed"),
    (re.compile(r"\b(\d{1,9})\s+errors?\b", re.I), "errors"),
    (re.compile(r"\berrors=(\d{1,9})"), "errors"),
    (re.compile(r"\b(\d{1,9})\s+skipped\b", re.I), "skipped"),
]


def _matches(patterns: list[re.Pattern[str]], line: str) -> bool:
    return any(p.search(line) for p in patterns)


def _split_log_lines(text: str) -> list[str]:
    """只按 "\\n" 切行并去掉行尾一个 \\r，保证行号与前端编辑器一致。"""
    lines = text.split("\n")
    if lines and lines[-1] == "":
        lines.pop()
    return [ln[:-1] if ln.endswith("\r") else ln for ln in lines]


def _is_summary_line(
    line: str, match_line: str, *, has_ran: bool, go_context: bool, jest_context: bool
) -> bool:
    if _OK_RE.match(line):
        # 裸 OK 只有在同日志里有 Ran N tests 时才算汇总；带括号细节（如 skipped=1）直接算
        return bool(_OK_DETAIL_RE.match(line) or has_ran)
    if _PASS_HEADER_RE.match(line):
        # 裸 PASS 需要 go 上下文；带文件名的 PASS 头（jest）需要 jest 上下文
        if go_context:
            return True
        return line.strip() != "PASS" and jest_context
    # pytest 的 `==== 3 passed in 0.04s ====`：等价于 `^=+.*\bin Xs\b.*=+$`，但不做回溯
    if line.startswith("=") and line.endswith("=") and _IN_TIME_RE.search(match_line):
        return True
    return _matches(_SUMMARY_RES, match_line)


def _is_trace_line(line: str, match_line: str) -> bool:
    if _JEST_PASS_TRACE_RE.match(line):
        return True
    # `in Xs` 只在同行带测试计数时才算运行痕迹（"All tests passed in 1.2s" 不是）
    if _IN_TIME_RE.search(match_line) and _TEST_COUNT_RE.search(match_line):
        return True
    return _matches(_TRACE_RES, match_line)


def parse_test_log(text: str | None) -> LogParse:
    """解析测试日志文本（None 或空白视为未提供）。"""
    if text is None or not text.strip():
        return LogParse(provided=False)

    raw_lines = _split_log_lines(text)
    result = LogParse(
        provided=True,
        size_bytes=len(text.encode("utf-8", errors="replace")),
        total_lines=len(raw_lines),
    )

    # 第一遍：收集非空行与全文级标志，决定 summary/claim 的上下文相关判定
    records: list[tuple[int, str, str, str]] = []  # (行号, 原行, 匹配前缀, 去空白截断文本)
    for idx, raw in enumerate(raw_lines, start=1):
        line = raw
        stripped = line.strip()
        if not stripped:
            continue
        match_line = line[:MAX_MATCH_CHARS]
        text_trim = stripped[:MAX_LINE_CHARS]
        records.append((idx, line, match_line, text_trim))

    has_ran = any(_RAN_RE.match(line) for _, line, _, _ in records)
    go_context = any(_matches(_GO_CONTEXT_RES, m) for _, _, m, _ in records)
    jest_context = any(_matches(_JEST_CONTEXT_RES, m) for _, _, m, _ in records)

    # 退出码：任一非 0 的退出码行都判失败（保守），exit_code 优先取最后一次非 0 值
    exit_code: int | None = None
    last_nonzero: int | None = None
    exit_line_nos: set[int] = set()
    exit_failure_nos: set[int] = set()
    for idx, line, match_line, text_trim in records:
        if _STRONG_PASS_RE.search(match_line):
            continue  # 强通过行（如测试名「handles exit code 1」）不提取退出码
        matches = list(_EXIT_CODE_RE.finditer(match_line))
        if not matches:
            continue
        exit_line_nos.add(idx)
        for match in matches:
            try:
                value = int(match.group(1))
            except (ValueError, IndexError):
                continue
            exit_code = value
            if value != 0:
                last_nonzero = value
                exit_failure_nos.add(idx)
    if last_nonzero is not None:
        exit_code = last_nonzero

    # 第二遍：分类、计数
    zero_signal = False
    positive_signal = False
    any_failure_line = False
    for idx, line, match_line, text_trim in records:
        strong_pass = bool(_STRONG_PASS_RE.search(match_line))
        is_exit_failure = idx in exit_failure_nos
        is_exit_line = idx in exit_line_nos

        is_failure = (
            (not strong_pass and _matches(_FAILURE_RES, match_line)) or is_exit_failure
        )
        is_summary = _is_summary_line(
            line,
            match_line,
            has_ran=has_ran,
            go_context=go_context,
            jest_context=jest_context,
        ) or is_exit_line
        is_trace = _is_trace_line(line, match_line)
        if is_failure:
            any_failure_line = True
        # 零用例 / 正向执行证据只在可采信的测试输出行（失败 / 汇总，以及 Go 的逐包无测试痕迹行）里认：
        # 普通文字里的「no tests were run」、测试名里的字样都不算；是否真为 0 用例还要看有无正向证据
        zero_here = _matches(_RAN_ZERO_RES, match_line)
        if (is_summary or is_failure) and zero_here:
            zero_signal = True
        elif is_trace and zero_here and _NO_TEST_FILES_LINE_RE.search(match_line):
            zero_signal = True
        if (is_summary or is_trace) and not zero_here and _matches(_POSITIVE_RES, match_line):
            positive_signal = True

        # 裸 OK / 裸 PASS 在缺少框架上下文时不提升知识层次，但作为声称保留
        bare_ok = bool(_OK_RE.match(line))
        bare_pass = bool(_PASS_HEADER_RE.match(line))
        is_claim = (not is_failure and not is_summary and not is_trace) and (
            _matches(_CLAIM_RES, match_line) or bare_ok or bare_pass
        )

        if is_failure and len(result.failure_lines) < MAX_LINES_PER_LIST:
            result.failure_lines.append(LogLine(line_no=idx, text=text_trim))
        if is_summary and len(result.summary_lines) < MAX_LINES_PER_LIST:
            result.summary_lines.append(LogLine(line_no=idx, text=text_trim))
        if is_trace and len(result.trace_lines) < MAX_LINES_PER_LIST:
            result.trace_lines.append(LogLine(line_no=idx, text=text_trim))
        if is_claim and len(result.claim_lines) < MAX_LINES_PER_LIST:
            result.claim_lines.append(LogLine(line_no=idx, text=text_trim))

        for pattern, key in _COUNT_RES:
            # failed/errors 计数只从汇总行或失败行提取，且强通过行不提取
            if key in ("failed", "errors") and (
                strong_pass or not (is_summary or is_failure)
            ):
                continue
            for match in pattern.finditer(match_line):
                try:
                    value = int(match.group(1))
                except (ValueError, IndexError):
                    continue
                result.counts[key] = max(result.counts.get(key, 0), value)

    result.exit_code = exit_code
    # 多套件 / 多包日志：只有不存在任何正向执行证据时，零用例标记才成立
    # （如 cargo doc-tests 为 0 但单元测试通过、Go 部分包 [no test files] 但别的包通过）
    positive_signal = (
        positive_signal or any_failure_line or result.counts.get("passed", 0) > 0
    )
    result.ran_zero = zero_signal and not positive_signal

    if result.trace_lines:
        result.knowledge_level = "看到了运行痕迹"
    elif result.summary_lines:
        result.knowledge_level = "看到了输出"
    else:
        result.knowledge_level = "仅有声称"

    result.actually_ran = result.knowledge_level == "看到了运行痕迹"
    result.has_failures = (
        bool(result.failure_lines)
        or result.counts.get("failed", 0) > 0
        or result.counts.get("errors", 0) > 0
        or bool(exit_failure_nos)
    )
    return result


# ---------------------------------------------------------------- 下游共用的判定助手


_PASS_TEXT_RE = re.compile(
    r"^OK\b|^ok\s+\S+|^PASS$|\b[1-9]\d*\s+passed\b|\b[1-9]\d*\s+passing\b"
    r"|^Tests:.*\b[1-9]\d* passed\b",
    re.I,
)


def has_trusted_output(log: LogParse) -> bool:
    """是否有可采信的测试输出：有运行输出/痕迹，且不是零测试、不是非零退出码。"""
    if not log.provided or log.knowledge_level not in ("看到了输出", "看到了运行痕迹"):
        return False
    if log.ran_zero:
        return False
    if log.exit_code is not None and log.exit_code != 0:
        return False
    return True


def shows_pass(log: LogParse) -> bool:
    """日志是否给出了正向通过证据（可采信输出、无失败、有通过计数或 OK 行）。

    注意：仅有「collected N items」「Ran N tests」这类收集/启动输出不算通过。
    """
    if not has_trusted_output(log) or log.has_failures:
        return False
    if log.counts.get("passed", 0) > 0:
        return True
    return any(_PASS_TEXT_RE.search(item.text) for item in log.summary_lines)
