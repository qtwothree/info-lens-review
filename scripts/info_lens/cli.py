"""信息观审查命令行入口（供 AI 审查者采集规则层证据）：默认只跑规则层，离线、确定性。

用法：
    python3 "<skill目录>/scripts/info_lens.py" --repo <仓库> --requirements-file <需求文件> [选项]
    python3 -m info_lens.cli [选项]        # 在 scripts 目录下运行
    （Windows 用 py -3.12 代替 python3）

退出码：0 成功；2 输入 / git 错误；1 未预期错误。默认只把精简摘要打到 stdout，
完整报告写到当前工作目录的 <id>.json 与 .md（或用 --reports-dir 指定目录）。
"""
from __future__ import annotations

import argparse
import re
import sys
from pathlib import Path

if __package__ in (None, ""):
    _ROOT = Path(__file__).resolve().parent.parent
    if str(_ROOT) not in sys.path:
        sys.path.insert(0, str(_ROOT))
    del _ROOT

from info_lens import config, git_tools, report
from info_lens.models import GitError, InputError, LogParse, ReviewReport, ReviewRequest

RULE_MODE_REASON = "命令行规则模式（未启用 LLM 层）"

# 摘要上限（面向 AI 审查者的精简文本）
SUMMARY_MAX_FILES = 80
SUMMARY_MAX_GAPS = 60
SUMMARY_MAX_FINDINGS = 40
SUMMARY_MAX_CALLER_SYMBOLS = 20
SUMMARY_MAX_CALLER_HITS = 8
SUMMARY_MAX_DEPS = 20
SUMMARY_MAX_LOG_LINES = 5
SUMMARY_MAX_SIDE_SAMPLES = 3
SUMMARY_MAX_TRUNCATED_PATHS = 10

_LENS_LABEL = {"form": "形式", "carrier": "载体", "process": "过程", "gap": "缺失"}
_STEP_KIND_LABEL = {"fix": "修复", "test": "测试固化", "verify": "待确认"}
_LINE_BREAK_RE = re.compile(r"[\r\n\u2028\u2029\x0b\x0c\x85]+")


# ---------------------------------------------------------------- 参数解析


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="信息观审查 CLI",
        description=(
            "信息观审查规则层采证工具：从本地 git 改动与测试日志中采集难伪造的事实证据，"
            "供 AI 审查者参考。默认只跑规则层（不联网、不花 token）。"
        ),
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    parser.add_argument(
        "--repo",
        default=".",
        metavar="PATH",
        help="被审 git 仓库路径（可以是其子目录；默认当前目录）",
    )
    parser.add_argument(
        "--range",
        dest="commit_range",
        default=None,
        metavar="BASE..HEAD",
        help="审查 commit 区间（按第一个 .. 拆成 base/head）；省略则审查未提交改动（含未跟踪新文件）",
    )
    parser.add_argument(
        "--requirements",
        default=None,
        metavar="TEXT",
        help="需求说明文本（与 --requirements-file 二选一必填）",
    )
    parser.add_argument(
        "--requirements-file",
        default=None,
        metavar="PATH",
        help="需求说明文件路径；- 表示从 stdin 读取（与 --requirements 二选一必填）",
    )
    parser.add_argument(
        "--constraint",
        action="append",
        default=[],
        metavar="TEXT",
        help="过程硬约束，每条一个；可重复",
    )
    parser.add_argument(
        "--constraints-file",
        default=None,
        metavar="PATH",
        help="硬约束文件，每行一条；- 表示从 stdin 读取；可与 --constraint 同时使用",
    )
    parser.add_argument(
        "--test-log",
        default=None,
        metavar="TEXT",
        help="测试日志文本（可选，与 --test-log-file 二选一）",
    )
    parser.add_argument(
        "--test-log-file",
        default=None,
        metavar="PATH",
        help="测试日志文件路径；- 表示从 stdin 读取（超过 100KB 会被拒绝）",
    )
    parser.add_argument(
        "--llm",
        choices=("off", "on"),
        default="off",
        help="off=只跑规则层（默认，不联网、不花 token）；on=按环境变量/.env 启用内置 LLM 层（失败自动降级）",
    )
    parser.add_argument(
        "--env-file",
        default=None,
        metavar="PATH",
        help="--llm on 时显式指定 .env 文件（默认 <cwd>/.env，但被审仓库内的 .env 会被忽略）；环境变量始终优先",
    )
    parser.add_argument(
        "--reports-dir",
        default=None,
        metavar="PATH",
        help="报告输出目录（默认当前工作目录）",
    )
    parser.add_argument(
        "--print",
        dest="print_mode",
        choices=("summary", "json", "md"),
        default="summary",
        help="stdout 输出：summary=精简证据摘要（默认）；json=完整报告 JSON；md=Markdown 报告（有长度上限，见 tool-usage）",
    )
    return parser


# ---------------------------------------------------------------- 输入读取


def _configure_stdio() -> None:
    """尽量把 stdout / stderr 切到 UTF-8；被重定向为 StringIO 等对象时安全跳过。"""
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8", errors="replace")
        except Exception:
            pass


def _decode_bytes(data: bytes) -> str:
    """按 BOM 与编码回退解码文本字节：UTF-16/UTF-32 BOM → utf-8-sig → gbk → utf-8（替换非法字节）。"""
    if data.startswith(b"\xff\xfe\x00\x00") or data.startswith(b"\x00\x00\xfe\xff"):
        return data.decode("utf-32", errors="replace")
    if data.startswith(b"\xff\xfe") or data.startswith(b"\xfe\xff"):
        return data.decode("utf-16", errors="replace")
    for encoding in ("utf-8-sig", "gbk"):
        try:
            return data.decode(encoding)
        except UnicodeDecodeError:
            continue
    return data.decode("utf-8", errors="replace")


MAX_TEXT_BYTES = 10 * 1024 * 1024  # 需求 / 硬约束文本输入上限（文件或 stdin 原始字节）


def _read_stdin_bytes(limit: int | None = None) -> bytes:
    """按字节读 stdin（最多 limit+1 字节，供调用方判断是否超限）；文本流时退回文本读取再编码。"""
    buffer = getattr(sys.stdin, "buffer", None)
    if buffer is not None:
        return buffer.read(limit + 1) if limit is not None else buffer.read()
    if limit is not None:
        return (sys.stdin.read(limit + 1) or "").encode("utf-8")
    return (sys.stdin.read() or "").encode("utf-8")


def _read_text_file(path: str, max_bytes: int = MAX_TEXT_BYTES) -> str:
    """按字节读文件（最多 max_bytes+1 字节），按 _decode_bytes 的规则解码。"""
    try:
        with open(path, "rb") as fh:
            data = fh.read(max_bytes + 1)
    except (OSError, ValueError) as exc:
        raise InputError(f"无法读取文件：{path}") from exc
    if len(data) > max_bytes:
        raise InputError(f"输入过大：{path}（超过 {max_bytes // (1024 * 1024)}MB 上限）")
    return _decode_bytes(data)


def _read_text_source(source: str) -> str:
    """读取文本来源：`-` 表示 stdin（按字节读后解码），其余按文件读取。"""
    if source == "-":
        data = _read_stdin_bytes(MAX_TEXT_BYTES)
        if len(data) > MAX_TEXT_BYTES:
            raise InputError(
                f"输入过大：stdin（超过 {MAX_TEXT_BYTES // (1024 * 1024)}MB 上限）"
            )
        return _decode_bytes(data)
    return _read_text_file(source)


def _split_range(raw: str) -> tuple[str, str]:
    """按第一个 `..` 把 BASE..HEAD 拆成 (base, head)；格式不对抛 InputError。"""
    text = (raw or "").strip()
    if ".." not in text:
        raise InputError(f"commit 区间格式错误：{raw}（应为 BASE..HEAD）")
    base, head = text.split("..", 1)
    base = base.strip()
    head = head.strip()
    if not base or not head:
        raise InputError(f"commit 区间格式错误：{raw}（应为 BASE..HEAD）")
    return base, head


def _load_requirements(args: argparse.Namespace) -> str:
    if args.requirements is not None and args.requirements_file is not None:
        raise InputError("不能同时提供 --requirements 与 --requirements-file")
    if args.requirements is not None:
        return args.requirements
    if args.requirements_file is not None:
        return _read_text_source(args.requirements_file)
    raise InputError("必须提供 --requirements 或 --requirements-file")


def _load_constraints(args: argparse.Namespace) -> list[str]:
    items: list[str] = list(args.constraint or [])
    if args.constraints_file is not None:
        text = _read_text_source(args.constraints_file)
        items.extend(text.splitlines())
    return items


def _load_test_log(args: argparse.Namespace) -> str | None:
    if args.test_log is not None and args.test_log_file is not None:
        raise InputError("不能同时提供 --test-log 与 --test-log-file")
    if args.test_log is not None:
        return args.test_log
    if args.test_log_file is None:
        return None
    if args.test_log_file == "-":
        data = _read_stdin_bytes(report.MAX_LOG_BYTES)
        if len(data) > report.MAX_LOG_BYTES:
            raise InputError(
                f"测试日志超过 100KB 上限（当前 {len(data) / 1024:.1f} KB）"
            )
        return _decode_bytes(data)
    path = args.test_log_file
    try:
        with open(path, "rb") as fh:
            data = fh.read(report.MAX_LOG_BYTES + 1)
    except (OSError, ValueError) as exc:
        raise InputError(f"无法读取文件：{path}") from exc
    if len(data) > report.MAX_LOG_BYTES:
        raise InputError(f"测试日志超过 100KB 上限（当前 {len(data) / 1024:.1f} KB）")
    return _decode_bytes(data)


def _build_request(args: argparse.Namespace) -> ReviewRequest:
    scope_type = "working"
    base = ""
    head = ""
    if args.commit_range is not None:
        base, head = _split_range(args.commit_range)
        scope_type = "range"
    return ReviewRequest(
        repo_path=args.repo,
        scope_type=scope_type,
        base=base,
        head=head,
        requirements=_load_requirements(args),
        constraints=_load_constraints(args),
        test_log=_load_test_log(args),
    )


def _repo_root_for_env(repo_path: str) -> str:
    """被审仓库的真实根目录（用于判断 .env 是否落在仓库内）；解析失败时退回原始路径。"""
    if not repo_path:
        return ""
    try:
        return git_tools.validate_repo(repo_path)
    except GitError:
        return repo_path


def _llm_settings(choice: str, repo_path: str = "", env_file: str | None = None):
    """off：只跑规则层（不读 .env / 环境变量，绝不实例化客户端）；on：按环境变量 + .env 配置。"""
    if choice == "on":
        return config.get_llm_settings(
            exclude_dir=_repo_root_for_env(repo_path),
            env_file=env_file,
        )
    return config.rule_mode_settings(RULE_MODE_REASON)


# ---------------------------------------------------------------- 证据摘要


def _oneline(text: str) -> str:
    """把换行折叠成空格，保证摘要一项一行。"""
    return _LINE_BREAK_RE.sub(" ", text or "")


def _yn(value: bool) -> str:
    return "是" if value else "否"


def _overflow(total: int, limit: int, json_ref: str, unit: str = "条") -> str:
    return (
        f"…（共 {total} {unit}，仅列前 {limit} {unit}，其余 {total - limit} {unit}"
        f"完整见 JSON {json_ref}）"
    )


def _log_is_provided(log: LogParse) -> bool:
    """兼容手工构造的 LogParse：knowledge_level 非「未提供」也算提供了日志。"""
    return bool(log.provided or log.knowledge_level != "未提供")


def _summary_form(report_obj: ReviewReport) -> list[str]:
    f = report_obj.form
    lines: list[str] = ["## 形式层"]
    lines.append(
        f"文件 {f.file_count} 个（新增 {f.new_files} / 删除 {f.deleted_files} / "
        f"未跟踪 {f.untracked_files} / 二进制 {f.binary_files}），"
        f"+{f.added_total} / −{f.deleted_total} 行"
    )
    lines.append(
        f"标记：测试 {_yn(f.touched_tests)} · 配置 {_yn(f.touched_config)} · "
        f"依赖清单 {_yn(f.touched_dependencies)} · 代码 {_yn(f.touched_code)}"
    )
    shown = f.files[:SUMMARY_MAX_FILES]
    for ff in shown:
        flags: list[str] = []
        if ff.is_test:
            flags.append("测试")
        if ff.is_config:
            flags.append("配置")
        if ff.is_dependency:
            flags.append("依赖")
        if ff.is_code:
            flags.append("代码")
        if ff.untracked:
            flags.append("未跟踪")
        if ff.binary:
            flags.append("二进制")
        marker = "、".join(flags) if flags else "—"
        if ff.old_path:
            name = f"{_oneline(ff.old_path)} → {_oneline(ff.path)}"
        else:
            name = _oneline(ff.path)
        lines.append(
            f"- {_oneline(ff.status)} +{ff.added}/-{ff.deleted} [{marker}] {name}"
        )
    if len(f.files) > len(shown):
        lines.append(_overflow(len(f.files), SUMMARY_MAX_FILES, "form.files"))
    return lines


def _summary_carrier(report_obj: ReviewReport) -> list[str]:
    c = report_obj.carrier
    log = c.test_log
    lines: list[str] = ["## 载体层"]
    if not _log_is_provided(log):
        lines.append("- 测试日志：未提供")
    else:
        exit_text = "无" if log.exit_code is None else str(log.exit_code)
        counts_text = (
            "、".join(f"{_oneline(str(k))}={v}" for k, v in log.counts.items()) or "无"
        )
        lines.append(
            f"- 测试日志：知识层次「{_oneline(log.knowledge_level)}」；"
            f"实际运行痕迹：{_yn(log.actually_ran)}；失败：{_yn(log.has_failures)}；"
            f"退出码：{exit_text}；counts：{counts_text}"
        )
        sections = (
            ("失败行（前 5 条）", log.failure_lines, "carrier.test_log.failure_lines"),
            ("汇总行（前 5 条）", log.summary_lines, "carrier.test_log.summary_lines"),
            ("运行痕迹（前 5 条）", log.trace_lines, "carrier.test_log.trace_lines"),
            (
                "声称行（前 5 条，内容层，不可当证据）",
                log.claim_lines,
                "carrier.test_log.claim_lines",
            ),
        )
        for label, items, ref in sections:
            if not items:
                continue
            lines.append(f"  - {label}：")
            for item in items[:SUMMARY_MAX_LOG_LINES]:
                lines.append(
                    f"    - 测试日志:第{item.line_no}行 — {_oneline(item.text)}"
                )
            if len(items) > SUMMARY_MAX_LOG_LINES:
                lines.append(
                    "    "
                    + _overflow(len(items), SUMMARY_MAX_LOG_LINES, ref)
                )

    truncated = c.truncated_files
    if truncated:
        names = "、".join(
            _oneline(p) for p in truncated[:SUMMARY_MAX_TRUNCATED_PATHS]
        )
        if len(truncated) > SUMMARY_MAX_TRUNCATED_PATHS:
            names += f" 等 {len(truncated)} 个"
        trunc_text = f"被截断 {len(truncated)} 个：{names}"
    else:
        trunc_text = "被截断 0 个"
    lines.append(
        f"- diff：采集 {len(c.files)} 个文件；{trunc_text}"
        "（diff 全文见 JSON `carrier.files[].diff`；被截断的文件请自行用 git diff / 读文件核对）"
    )
    return lines


def _summary_process(report_obj: ReviewReport) -> list[str]:
    p = report_obj.process
    lines: list[str] = ["## 过程层"]

    if p.affected_callers:
        lines.append(f"- 受影响调用方：共 {len(p.affected_callers)} 个符号")
        shown_symbols = p.affected_callers[:SUMMARY_MAX_CALLER_SYMBOLS]
        for ac in shown_symbols:
            defined = ", ".join(_oneline(x) for x in ac.defined_in) or "未记录"
            hits = ", ".join(
                f"{_oneline(h.path)}:{h.line}"
                for h in ac.callers[:SUMMARY_MAX_CALLER_HITS]
            )
            if ac.truncated or len(ac.callers) > SUMMARY_MAX_CALLER_HITS:
                hits = f"{hits}, …" if hits else "…"
            lines.append(
                f"  - `{_oneline(ac.symbol)}`（定义于 {defined}）← {hits or '无'}"
            )
        if len(p.affected_callers) > len(shown_symbols):
            lines.append(
                "  "
                + _overflow(
                    len(p.affected_callers),
                    SUMMARY_MAX_CALLER_SYMBOLS,
                    "process.affected_callers",
                    "个",
                )
            )
    else:
        lines.append("- 受影响调用方：无")

    if p.new_dependencies:
        lines.append(f"- 新依赖：共 {len(p.new_dependencies)} 条")
        shown_deps = p.new_dependencies[:SUMMARY_MAX_DEPS]
        for dep in shown_deps:
            if dep.registered is True:
                state = f"已登记（{_oneline(dep.registered_in or '依赖清单')}）"
            elif dep.registered is False:
                state = "未登记"
            else:
                state = "无依赖清单（无法判断）"
            lines.append(
                f"  - {_oneline(dep.name)}（{_oneline(dep.language)}，"
                f"{_oneline(dep.path)}:{dep.line}）— {state}"
            )
        if len(p.new_dependencies) > len(shown_deps):
            lines.append(
                "  "
                + _overflow(
                    len(p.new_dependencies),
                    SUMMARY_MAX_DEPS,
                    "process.new_dependencies",
                )
            )
    else:
        lines.append("- 新依赖：未发现")

    if p.side_effect_counts:
        counts_text = "、".join(
            f"{_oneline(str(cat))} {count}"
            for cat, count in p.side_effect_counts.items()
        )
        lines.append(f"- 副作用命中：{counts_text}")
        by_cat: dict[str, list] = {}
        for hit in p.side_effect_hits:
            by_cat.setdefault(hit.category, []).append(hit)
        for cat, count in p.side_effect_counts.items():
            hits = by_cat.get(cat, [])[:SUMMARY_MAX_SIDE_SAMPLES]
            samples = "；".join(
                f"{_oneline(h.path)}:{h.line} `{_oneline(h.text)[:60]}`"
                for h in hits
            )
            if samples:
                lines.append(
                    f"  - {_oneline(str(cat))}：{count} 处，如 {samples}"
                    f"（示例最多 {SUMMARY_MAX_SIDE_SAMPLES} 条）"
                )
            else:
                lines.append(
                    f"  - {_oneline(str(cat))}：{count} 处"
                    f"（示例最多 {SUMMARY_MAX_SIDE_SAMPLES} 条）"
                )
    else:
        lines.append("- 副作用命中：无")

    for note in p.notes:
        lines.append(f"- 说明：{_oneline(note)}")
    return lines


def _summary_gaps(report_obj: ReviewReport) -> list[str]:
    gaps = report_obj.gaps
    lines: list[str] = [
        "## 缺失项（规则关键词兜底——弱信号，请逐条对照 diff 自行判定）"
    ]
    implemented = sum(1 for g in gaps if g.status == "已实现")
    missing = sum(1 for g in gaps if g.status == "未实现")
    uncertain = sum(1 for g in gaps if g.status == "无法判断")
    lines.append(
        f"共 {len(gaps)} 条：已实现 {implemented} · 未实现 {missing} · "
        f"无法判断 {uncertain}"
    )
    shown = gaps[:SUMMARY_MAX_GAPS]
    for g in shown:
        kind = "需求" if g.kind == "requirement" else "硬约束"
        lines.append(
            f"- #{g.id} [{_oneline(g.status)}|{_oneline(g.confidence)}][{kind}] "
            f"{_oneline(g.text)}"
        )
        if g.evidence:
            evidence = "；".join(_oneline(item) for item in g.evidence)
            lines.append(f"  - 依据：{evidence}")
    if len(gaps) > len(shown):
        lines.append(_overflow(len(gaps), SUMMARY_MAX_GAPS, "gaps"))
    return lines


def _summary_findings(report_obj: ReviewReport) -> list[str]:
    findings = report_obj.findings
    lines: list[str] = [f"## 规则发现（{len(findings)} 条）"]
    shown = findings[:SUMMARY_MAX_FINDINGS]
    for fd in shown:
        lens = _LENS_LABEL.get(fd.lens, fd.lens)
        lines.append(
            f"- [{_oneline(fd.confidence)}][{lens}][{_oneline(fd.source)}] "
            f"{_oneline(fd.description)} —— 位置：{_oneline(fd.location)}"
        )
    if len(findings) > len(shown):
        lines.append(_overflow(len(findings), SUMMARY_MAX_FINDINGS, "findings"))
    return lines


def _summary_questions(report_obj: ReviewReport) -> list[str]:
    lines: list[str] = ["## 待判断问题"]
    if report_obj.open_questions:
        for i, q in enumerate(report_obj.open_questions, 1):
            lines.append(f"{i}. {_oneline(q.text)}")
    else:
        lines.append("无")
    return lines


def _summary_next_steps(report_obj: ReviewReport) -> list[str]:
    lines: list[str] = [
        "## 下一步（规则层建议——kind 标签：fix→修复 / test→测试固化 / verify→待确认）"
    ]
    if report_obj.next_steps:
        for step in report_obj.next_steps:
            label = _STEP_KIND_LABEL.get(step.kind, step.kind)
            lines.append(f"- [{label}] {_oneline(step.text)}")
    else:
        lines.append("无")
    return lines


def summary_text(
    report_obj: ReviewReport,
    json_path: Path | str | None = None,
    md_path: Path | str | None = None,
) -> str:
    """生成面向 AI 审查者的精简证据摘要（不是审查结论；完整证据在 JSON 报告）。"""
    meta = report_obj.meta
    if json_path is None:
        json_path = (report.get_reports_dir() / f"{meta.id}.json").resolve()
    if md_path is None:
        md_path = (report.get_reports_dir() / f"{meta.id}.md").resolve()
    status = meta.llm_status

    lines: list[str] = [
        "# 信息观审查 · 证据摘要（规则层采证，供审查者参考）",
        "",
        f"报告 ID：{_oneline(meta.id)}",
        f"报告文件：{_oneline(str(json_path))} ；{_oneline(str(md_path))}",
        f"仓库：{_oneline(meta.repo_path)}",
        f"范围：{_oneline(meta.scope.label)}",
    ]
    if status.degraded:
        lines.append(f"LLM 层：{_oneline(status.reason) or '未说明原因'}")
    else:
        lines.append(
            f"LLM 层：已启用（{_oneline(status.provider)} / {_oneline(status.model)}）"
        )
    lines.append(f"耗时：{meta.duration_ms / 1000:.1f} s")
    lines.append(
        "提示：完整证据（逐文件 diff、全部命中与定位）在 JSON 报告中；本摘要只列要点。"
        "这些是采证结果，不是审查结论。"
    )
    lines.append("")
    lines.append("## 结论（规则层，仅供参考——是否成立由审查者判断）")
    c = report_obj.conclusion
    lines.append(
        f"- 结果等价：{c.result_equivalence} — {_oneline(c.result_note) or '（无说明）'}"
    )
    lines.append(
        f"- 过程等价：{c.process_equivalence} — {_oneline(c.process_note) or '（无说明）'}"
    )
    lines.append(
        f"- 能否上线：{c.ship} — {_oneline(c.ship_note) or '（无说明）'}"
    )
    lines.append("")

    for section in (
        _summary_form(report_obj),
        _summary_carrier(report_obj),
        _summary_process(report_obj),
        _summary_gaps(report_obj),
        _summary_findings(report_obj),
        _summary_questions(report_obj),
        _summary_next_steps(report_obj),
    ):
        lines.extend(section)
        lines.append("")
    return "\n".join(lines[:-1])


# ---------------------------------------------------------------- 主入口


def main(argv: list[str] | None = None) -> int:
    _configure_stdio()
    parser = build_parser()
    try:
        args = parser.parse_args(argv)
    except SystemExit as exc:
        code = exc.code
        if code is None:
            return 0
        return code if isinstance(code, int) else 1

    secret = ""
    try:
        req = _build_request(args)
        settings = _llm_settings(args.llm, args.repo, args.env_file)
        secret = settings.api_key or ""
        reports_dir = Path(args.reports_dir) if args.reports_dir else None
        rep = report.run_review(req, reports_dir=reports_dir, llm_settings=settings)

        out_dir = reports_dir if reports_dir is not None else report.get_reports_dir()
        json_path = (out_dir / f"{rep.meta.id}.json").resolve()
        md_path = (out_dir / f"{rep.meta.id}.md").resolve()

        if args.print_mode == "json":
            print(rep.model_dump_json(indent=2))
        elif args.print_mode == "md":
            print(report.build_markdown(rep))
        else:
            print(summary_text(rep, json_path, md_path))
        return 0
    except InputError as exc:
        print(f"错误：{exc}", file=sys.stderr)
        return 2
    except Exception as exc:
        message = f"{type(exc).__name__}: {exc}"
        if secret:
            message = message.replace(secret, "***")
        print(f"内部错误：{message}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
