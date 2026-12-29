"""审查流程编排与报告生成：校验输入 → 规则层采证 → LLM 层（可选）→ 合并 → 落盘 JSON / Markdown。"""
from __future__ import annotations

import json
import os
import re
import time
from datetime import datetime
from pathlib import Path

from . import config, git_tools, llm, log_parser, rules
from .config import LLMSettings
from .models import (
    CarrierEvidence,
    Conclusion,
    Finding,
    GapItem,
    InputError,
    LLMAnalysis,
    LLMStatus,
    NextStep,
    OpenQuestion,
    ReportMeta,
    ReportSummary,
    ReviewReport,
    ReviewRequest,
    RuleOutput,
    ScopeInfo,
)

TOOL_VERSION = "0.1.0"
MAX_LOG_BYTES = 100 * 1024
REPORT_ID_RE = re.compile(r"^[0-9A-Za-z][0-9A-Za-z_-]*$")
_CONFIDENCE_ORDER = {"确定": 0, "可能": 1, "未验证": 2}
MD_DIFF_PER_FILE = 4_000
MD_DIFF_TOTAL = 40_000


def get_reports_dir() -> Path:
    """默认报告目录：当前工作目录（可用 --reports-dir 覆盖）。"""
    return Path.cwd()


# ---------------------------------------------------------------- 输入校验


def _has_lone_surrogate(text: str) -> bool:
    """是否含孤立代理项（0xD800–0xDFFF）：这类字符串无法写入 UTF-8。"""
    return any(0xD800 <= ord(ch) <= 0xDFFF for ch in text)


def validate_request(req: ReviewRequest) -> ReviewRequest:
    """规范化并校验审查请求；不合法时抛 InputError（中文消息）。"""
    data = req.model_dump()
    data["repo_path"] = (data.get("repo_path") or "").strip()
    data["requirements"] = (data.get("requirements") or "").strip()
    data["scope_type"] = (data.get("scope_type") or "working").strip() or "working"
    data["base"] = (data.get("base") or "").strip()
    data["head"] = (data.get("head") or "").strip()

    raw_constraints = data.get("constraints") or []
    if isinstance(raw_constraints, str):
        raw_constraints = raw_constraints.splitlines()
    constraints: list[str] = []
    seen: set[str] = set()
    for raw in raw_constraints:
        for line in str(raw).splitlines():
            text = line.strip()
            if text and text not in seen:
                seen.add(text)
                constraints.append(text)
    data["constraints"] = constraints

    raw_log = data.get("test_log")
    text_fields: list[str] = [
        data["repo_path"],
        data["requirements"],
        data["base"],
        data["head"],
        *constraints,
    ]
    if isinstance(raw_log, str):
        text_fields.append(raw_log)
    if any(_has_lone_surrogate(value) for value in text_fields):
        raise InputError("输入包含无效的 Unicode 字符（孤立代理项）")

    if not data["repo_path"]:
        raise InputError("仓库路径不能为空")
    if not data["requirements"]:
        raise InputError("需求说明不能为空")
    if data["scope_type"] not in ("working", "range"):
        raise InputError("审查范围类型无效，应为 working 或 range")
    if data["scope_type"] == "range" and (not data["base"] or not data["head"]):
        raise InputError("commit 区间需要同时提供 base 与 head")

    test_log = raw_log
    if test_log is not None:
        if not isinstance(test_log, str):
            test_log = str(test_log)
        if not test_log.strip():
            test_log = None
        else:
            # 按字符数计（文件路径的 100KB 原始字节上限在 CLI 读文件前单独检查），
            # 避免 GBK 等编码的中文日志解码后转 UTF-8 膨胀而被误拒
            size = len(test_log)
            if size > MAX_LOG_BYTES:
                raise InputError(f"测试日志超过 100KB 上限（当前 {size / 1024:.1f} KB）")
    data["test_log"] = test_log
    return ReviewRequest.model_validate(data)


# ---------------------------------------------------------------- 报告 ID / 存储


def make_report_id(now: datetime | None = None, reports_dir: Path | None = None) -> str:
    """生成报告 ID，并用 `.lock` 原子预占，避免同秒并发得到同一 ID。"""
    now = now or datetime.now().astimezone()
    base = now.strftime("%Y%m%d-%H%M%S")
    directory = reports_dir if reports_dir is not None else get_reports_dir()
    directory.mkdir(parents=True, exist_ok=True)
    candidate = base
    counter = 2
    while True:
        lock_path = directory / f".{candidate}.lock"
        try:
            fd = os.open(lock_path, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
        except FileExistsError:
            candidate = f"{base}-{counter}"
            counter += 1
            continue
        os.close(fd)
        # 已有正式文件（例如手工写入的占位文件）时释放锁并继续递增
        if (directory / f"{candidate}.json").exists() or (directory / f"{candidate}.md").exists():
            try:
                lock_path.unlink()
            except OSError:
                pass
            candidate = f"{base}-{counter}"
            counter += 1
            continue
        return candidate


def save_report(report: ReviewReport, reports_dir: Path | None = None) -> tuple[Path, Path]:
    """写临时文件再原子替换为正式 JSON / Markdown，最后释放 ID 锁。

    异常时清理临时文件并重新抛出，不留下半个报告。
    """
    directory = reports_dir if reports_dir is not None else get_reports_dir()
    directory.mkdir(parents=True, exist_ok=True)
    rid = report.meta.id
    json_path = directory / f"{rid}.json"
    md_path = directory / f"{rid}.md"
    tmp_json = directory / f".{rid}.json.tmp"
    tmp_md = directory / f".{rid}.md.tmp"
    try:
        tmp_json.write_text(
            report.model_dump_json(indent=2), encoding="utf-8", newline="\n"
        )
        tmp_md.write_text(build_markdown(report), encoding="utf-8", newline="\n")
        os.replace(tmp_json, json_path)
        os.replace(tmp_md, md_path)
    except BaseException:
        for tmp in (tmp_json, tmp_md):
            try:
                tmp.unlink()
            except OSError:
                pass
        raise
    finally:
        try:
            (directory / f".{rid}.lock").unlink()
        except OSError:
            pass
    return json_path, md_path


def list_reports(reports_dir: Path | None = None) -> list[ReportSummary]:
    directory = reports_dir if reports_dir is not None else get_reports_dir()
    if not directory.is_dir():
        return []
    candidates: list[tuple[float, str, Path]] = []
    for path in directory.glob("*.json"):
        try:
            mtime = path.stat().st_mtime
        except OSError:
            continue
        candidates.append((mtime, path.name, path))
    candidates.sort(key=lambda item: (item[0], item[1]), reverse=True)
    json_files = [item[2] for item in candidates[:200]]
    summaries: list[ReportSummary] = []
    for path in json_files:
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if not isinstance(data, dict):
            continue
        meta = data.get("meta")
        if not isinstance(meta, dict):
            continue
        rid = meta.get("id")
        created_at = meta.get("created_at")
        if not isinstance(rid, str) or not REPORT_ID_RE.match(rid):
            continue
        if rid != path.stem:
            continue
        if not isinstance(created_at, str) or not created_at.strip():
            continue
        scope = meta.get("scope") if isinstance(meta.get("scope"), dict) else {}
        gaps = data.get("gaps") if isinstance(data.get("gaps"), list) else []
        form = data.get("form") if isinstance(data.get("form"), dict) else {}
        files = form.get("files") if isinstance(form.get("files"), list) else []
        findings = data.get("findings") if isinstance(data.get("findings"), list) else []
        llm_status = meta.get("llm_status") if isinstance(meta.get("llm_status"), dict) else {}
        summaries.append(
            ReportSummary(
                id=rid,
                created_at=created_at,
                repo_path=str(meta.get("repo_path") or ""),
                scope_label=str(scope.get("label") or ""),
                file_count=len(files),
                findings_count=len(findings),
                gaps_missing=sum(
                    1
                    for g in gaps
                    if isinstance(g, dict) and g.get("status") == "未实现"
                ),
                llm_degraded=bool(llm_status.get("degraded", True)),
            )
        )
    summaries.sort(key=lambda s: (s.created_at, s.id), reverse=True)
    return summaries


def load_report(report_id: str, reports_dir: Path | None = None) -> ReviewReport:
    rid = (report_id or "").strip()
    if not rid or not REPORT_ID_RE.match(rid):
        raise FileNotFoundError("报告不存在")
    directory = reports_dir if reports_dir is not None else get_reports_dir()
    path = directory / f"{rid}.json"
    if not path.is_file():
        raise FileNotFoundError("报告不存在")
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return ReviewReport.model_validate(data)
    except (OSError, ValueError) as exc:
        raise ValueError(f"报告文件无法解析：{exc}") from exc


# ---------------------------------------------------------------- LLM 结果合并


def _append_note(note: str, extra: str) -> str:
    text = (note or "").strip()
    if not text:
        return extra
    if extra in text:
        return text
    sep = "" if text.endswith(("。", "；", ".", "）", ")")) else " "
    return f"{text}{sep}{extra}"


_SHIP_SEVERITY = {"可以": 0, "?": 1, "先修再上": 2, "不能上": 3}


def sanitize_conclusion(
    conclusion: Conclusion,
    carrier: CarrierEvidence,
    gaps: list[GapItem],
) -> Conclusion:
    """对 LLM 结论做确定性守卫：

    - 测试失败 → 结果等价只能 ✗；有失败 / 结果或过程为 ✗ / 未实现缺口 → 上线至少「先修再上」；
    - 缺少可采信的测试输出 → 结果等价不能是 ✓，上线不能是「可以」；
    - 有未实现缺口 → 过程等价不能是 ✓；
    - 「可以」上线必须同时满足：无阻断、有可采信测试输出、有通过证据（shows_pass）、结果等价为 ✓。
    """
    c = conclusion.model_copy()
    log = carrier.test_log
    trusted = log_parser.has_trusted_output(log)
    pass_evidence = log_parser.shows_pass(log)

    if log.has_failures:
        if c.result_equivalence != "✗":
            c.result_equivalence = "✗"
            c.result_note = _append_note(
                c.result_note, "（校验纠正：测试日志存在失败，结果等价判为 ✗）"
            )
    elif c.result_equivalence == "✓" and not trusted:
        c.result_equivalence = "?"
        c.result_note = _append_note(
            c.result_note, "（校验纠正：缺少可采信的测试输出，不能判为通过）"
        )

    missing = [g for g in gaps if g.status == "未实现"]
    if missing and c.process_equivalence == "✓":
        c.process_equivalence = "?"
        c.process_note = _append_note(
            c.process_note,
            f"（校验纠正：仍有 {len(missing)} 条需求/硬约束未实现，过程等价不能判为通过）",
        )

    blockers: list[str] = []
    if log.has_failures or c.result_equivalence == "✗":
        blockers.append("测试结果不成立（存在失败或结果等价为 ✗）")
    if c.process_equivalence == "✗":
        blockers.append("过程等价为 ✗")
    if missing:
        blockers.append(f"仍有 {len(missing)} 条需求/硬约束未实现")

    if blockers:
        # 有确定性阻断时，「可以」与「?」都不能停留——至少要「先修再上」；更保守的结论保持不变
        if c.ship in ("可以", "?", ""):
            c.ship = "先修再上"
            c.ship_note = _append_note(
                c.ship_note, f"（校验纠正：{'；'.join(blockers)}，不能直接上线）"
            )
    elif c.ship == "可以":
        if not trusted:
            c.ship = "?"
            c.ship_note = _append_note(
                c.ship_note, "（校验纠正：缺少可采信的测试输出，不能判为可以上线）"
            )
        elif not pass_evidence:
            c.ship = "?"
            c.ship_note = _append_note(
                c.ship_note,
                "（校验纠正：测试日志未见通过证据（通过计数或 OK/passed 汇总），不能判为可以上线）",
            )
        elif c.result_equivalence != "✓":
            c.ship = "?"
            c.ship_note = _append_note(
                c.ship_note, "（校验纠正：结果等价未获确认（不是 ✓），不能判为可以上线）"
            )
    return c


def apply_rule_floor(llm_conclusion: Conclusion, rule_conclusion: Conclusion) -> Conclusion:
    """规则层的确定性下限：规则层依据为「先修再上」或「不能上」时，LLM 的上线结论不能更乐观。

    规则层从不下「通过」——它给的「?」只表示「规则层信息不足」，不代表有阻断，
    不应覆盖 LLM 基于证据给出的结论（仍由 sanitize_conclusion 守卫）。
    """
    c = llm_conclusion.model_copy()
    llm_sev = _SHIP_SEVERITY.get(c.ship, 1)
    rule_sev = _SHIP_SEVERITY.get(rule_conclusion.ship, 1)
    if rule_sev >= _SHIP_SEVERITY["先修再上"] and rule_sev > llm_sev:
        c.ship = rule_conclusion.ship
        c.ship_note = _append_note(
            c.ship_note,
            f"（校验纠正：规则层依据为「{rule_conclusion.ship}」：{rule_conclusion.ship_note}）",
        )
    return c


def merge_llm(
    rule: RuleOutput,
    analysis: LLMAnalysis,
) -> tuple[
    Conclusion,
    list[GapItem],
    list[Finding],
    list[OpenQuestion],
    list[NextStep],
]:
    """合并 LLM 判定，并用合并后的 gaps 重算规则层派生内容，避免与旧状态自相矛盾。"""
    judgements = {j.id: j for j in analysis.gaps}
    gaps: list[GapItem] = []
    for gap in rule.gaps:
        j = judgements.get(gap.id)
        if j is None:
            gaps.append(gap)
        else:
            gaps.append(
                gap.model_copy(
                    update={
                        "status": j.status,
                        "source": "llm",
                        "confidence": j.confidence,
                        "evidence": list(j.evidence_refs),
                        "note": j.note,
                    }
                )
            )

    # 规则层派生内容必须基于合并后的 gaps 重新生成
    fresh_findings = rules.build_rule_findings(
        rule.form, rule.carrier, rule.process, gaps
    )
    fresh_questions = rules.build_rule_open_questions(
        rule.form, rule.carrier, rule.process, gaps
    )
    fresh_steps = rules.build_rule_next_steps(
        rule.form, rule.carrier, rule.process, gaps
    )
    fresh_conclusion = rules.build_rule_conclusion(
        rule.form, rule.carrier, rule.process, gaps, fresh_findings
    )

    findings = sorted(
        [*fresh_findings, *analysis.findings],
        key=lambda f: (_CONFIDENCE_ORDER.get(f.confidence, 9), 0 if f.source == "rule" else 1),
    )
    questions = (
        [OpenQuestion(text=text, source="llm") for text in analysis.open_questions]
        if analysis.open_questions
        else fresh_questions
    )
    steps = list(analysis.next_steps) if analysis.next_steps else fresh_steps
    if analysis.conclusion is not None:
        base_conclusion = apply_rule_floor(analysis.conclusion, fresh_conclusion)
    else:
        base_conclusion = fresh_conclusion
    conclusion = sanitize_conclusion(base_conclusion, rule.carrier, gaps)
    return conclusion, gaps, findings, questions, steps


# ---------------------------------------------------------------- 主流程


def run_review(
    req: ReviewRequest,
    *,
    reports_dir: Path | None = None,
    llm_settings: LLMSettings | None = None,
    llm_client: llm.LLMClient | None = None,
    now: datetime | None = None,
) -> ReviewReport:
    """执行一次完整审查并落盘报告。输入/git 问题抛 InputError / GitError。"""
    started = time.monotonic()
    now = now or datetime.now().astimezone()
    req = validate_request(req)

    repo = git_tools.validate_repo(req.repo_path)
    if req.scope_type == "range":
        changeset = git_tools.collect_changes(repo, "range", req.base, req.head)
    else:
        changeset = git_tools.collect_changes(repo, "working")
    if not changeset.files:
        if req.scope_type == "working":
            raise InputError("无改动可审：工作区没有已跟踪改动，也没有未跟踪的新文件")
        raise InputError(f"无改动可审：commit 区间 {req.base}..{req.head} 内没有文件改动")

    rule = rules.collect_all(changeset, req)

    settings = llm_settings or config.get_llm_settings(exclude_dir=req.repo_path)
    status = LLMStatus(
        configured=settings.available,
        available=settings.available,
        degraded=True,
        provider=settings.provider,
        model=settings.model,
        reason=settings.reason,
    )
    conclusion = rule.conclusion
    gaps = list(rule.gaps)
    findings = list(rule.findings)
    questions = list(rule.open_questions)
    steps = list(rule.next_steps)

    if settings.available:
        client = llm_client or llm.LLMClient(settings)
        llm_started = time.monotonic()
        try:
            analysis = llm.analyze(client, req, changeset, rule)
        except llm.LLMError as exc:
            status.degraded = True
            status.available = False
            status.reason = f"LLM 调用失败，已降级为纯规则模式：{exc}"
            status.duration_ms = int((time.monotonic() - llm_started) * 1000)
        else:
            conclusion, gaps, findings, questions, steps = merge_llm(rule, analysis)
            status.degraded = False
            status.reason = "已启用"
            status.duration_ms = int((time.monotonic() - llm_started) * 1000)
            notes = list(analysis.warnings)
            if analysis.dropped_findings:
                notes.insert(
                    0, f"已丢弃 {analysis.dropped_findings} 条未引用有效证据的 LLM 发现"
                )
            status.notes = notes
    else:
        status.degraded = True
        status.reason = settings.reason

    report_id = make_report_id(now=now, reports_dir=reports_dir)
    scope = ScopeInfo(
        type=req.scope_type,
        base=req.base if req.scope_type == "range" else None,
        head=req.head if req.scope_type == "range" else None,
        label="未提交改动" if req.scope_type == "working" else f"{req.base}..{req.head}",
    )
    meta = ReportMeta(
        id=report_id,
        created_at=now.isoformat(timespec="seconds"),
        repo_path=changeset.repo or repo,
        scope=scope,
        llm_status=status,
        duration_ms=int((time.monotonic() - started) * 1000),
        tool_version=TOOL_VERSION,
    )
    report = ReviewReport(
        meta=meta,
        conclusion=conclusion,
        form=rule.form,
        carrier=rule.carrier,
        process=rule.process,
        gaps=gaps,
        findings=findings,
        open_questions=questions,
        next_steps=steps,
    )
    save_report(report, reports_dir=reports_dir)
    return report


# ---------------------------------------------------------------- Markdown


_LINE_BREAK_RE = re.compile(r"[ \t]*(?:\r\n|[\r\n\u2028\u2029\x0b\x0c\x85])+[ \t]*")
_HEADING_PREFIX_RE = re.compile(r"(?m)^([ \t]*)(#+)")
_BACKTICK_RUN_RE = re.compile(r"`+")


def _fold_breaks(text: str) -> str:
    """把各种换行/行分隔符折成单个空格，避免外部文本另起一行。"""
    return _LINE_BREAK_RE.sub(" ", text or "")


def _md_text(text: str) -> str:
    """外部纯文本进 Markdown 前的处理：折行、转义行首标题与 HTML/链接语法。"""
    raw = text or ""
    normalized = _LINE_BREAK_RE.sub("\n", raw)
    escaped_heading = _HEADING_PREFIX_RE.sub(
        lambda m: m.group(1) + "\\" + "\\".join(m.group(2)), normalized
    )
    out = _fold_breaks(escaped_heading)
    return (
        out.replace("<", "&lt;")
        .replace(">", "&gt;")
        .replace("[", "\\[")
        .replace("]", "\\]")
    )


def _md_code(text: str) -> str:
    """把外部文本包成动态反引号代码跨度：换行折空格，反引号多长围栏就多长。"""
    safe = _md_text(text)
    if not safe:
        return "` `"
    longest = max((len(run) for run in _BACKTICK_RUN_RE.findall(safe)), default=0)
    fence = "`" * (longest + 1)
    if (
        safe.startswith("`")
        or safe.endswith("`")
        or safe.startswith(" ")
        or safe.endswith(" ")
    ):
        return f"{fence} {safe} {fence}"
    return f"{fence}{safe}{fence}"


def _md_cell(text: str) -> str:
    """表格单元格：折行并转义竖线（不重复做 HTML 转义）。"""
    return _fold_breaks(text).replace("|", "\\|")


def _md_fence(text: str, minimum: int = 3) -> str:
    """代码块围栏：至少 minimum 个反引号，且比内容里最长连续反引号多 1。"""
    longest = max((len(run) for run in _BACKTICK_RUN_RE.findall(text or "")), default=0)
    return "`" * max(minimum, longest + 1)


_KIND_LABEL = {"fix": "修复", "test": "测试固化", "verify": "待确认"}
_LENS_LABEL = {"form": "形式", "carrier": "载体", "process": "过程", "gap": "缺失"}


def build_markdown(report: ReviewReport) -> str:
    meta = report.meta
    status = meta.llm_status
    lines: list[str] = []
    add = lines.append

    add(f"# 审查报告 {_md_text(meta.id)}")
    add("")
    add(f"- 时间：{_md_text(meta.created_at)}")
    add(f"- 仓库：{_md_code(meta.repo_path)}")
    add(f"- 范围：{_md_text(meta.scope.label)}")
    if status.degraded:
        add(
            f"- LLM：已降级为纯规则模式（{_md_text(status.reason)}；"
            f"provider={_md_text(status.provider)}，model={_md_text(status.model)}）"
        )
    else:
        add(
            f"- LLM：已启用（provider={_md_text(status.provider)}，"
            f"model={_md_text(status.model)}，耗时 {status.duration_ms or 0} ms）"
        )
    for note in status.notes:
        add(f"  - 说明：{_md_text(note)}")
    add("")

    add("## 结论")
    add("")
    c = report.conclusion
    add(f"- 结果等价：{c.result_equivalence} —— {_md_text(c.result_note) or '（无说明）'}")
    add(f"- 过程等价：{c.process_equivalence} —— {_md_text(c.process_note) or '（无说明）'}")
    add(f"- 能否上线：{c.ship} —— {_md_text(c.ship_note) or '（无说明）'}")
    add("")

    add("## 证据")
    add("")
    add("### 形式层")
    add("")
    f = report.form
    add(
        f"{f.file_count} 个文件，+{f.added_total} / −{f.deleted_total} 行；"
        f"测试文件：{'有' if f.touched_tests else '无'}，"
        f"配置：{'有' if f.touched_config else '无'}，"
        f"依赖清单：{'有' if f.touched_dependencies else '无'}。"
    )
    add("")
    if f.files:
        add("| 文件 | 状态 | 增/删 | 标记 |")
        add("|---|---|---|---|")
        for ff in f.files:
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
            if ff.old_path:
                name = f"{_md_code(ff.old_path)} → {_md_code(ff.path)}"
            else:
                name = _md_code(ff.path)
            add(
                f"| {_md_cell(name)} | {_md_text(ff.status)} | +{ff.added}/−{ff.deleted} | "
                f"{'、'.join(flags) or '—'} |"
            )
        add("")

    add("### 载体层")
    add("")
    log = report.carrier.test_log
    if log.provided:
        add(
            f"- 测试日志：知识层次「{_md_text(log.knowledge_level)}」，"
            f"实际运行痕迹：{'是' if log.actually_ran else '否'}，"
            f"失败：{'是' if log.has_failures else '否'}"
        )
        if log.counts:
            count_text = "，".join(f"{_md_text(str(k))}={v}" for k, v in log.counts.items())
            add(f"- 计数：{count_text}")
        sections = (
            ("失败行", log.failure_lines),
            ("汇总行", log.summary_lines),
            ("运行痕迹", log.trace_lines),
            ("声称行", log.claim_lines),
        )
        for label, items in sections:
            if not items:
                continue
            add(f"- {label}：")
            for item in items[:20]:
                add(f"  - 测试日志:第{item.line_no}行 — {_md_code(item.text)}")
            if len(items) > 20:
                add(f"  - …（共 {len(items)} 条，仅列前 20 条）")
    else:
        add("- 测试日志：未提供")
    add("")

    if report.carrier.files:
        add("#### 逐文件 diff")
        add("")
        budget = MD_DIFF_TOTAL
        for cf in report.carrier.files:
            suffix = "，已截断" if cf.truncated else ""
            add(f"**{_md_code(cf.path)}**（状态 {_md_text(cf.status)}{suffix}）")
            add("")
            if not cf.diff.strip():
                add("（无 diff 文本：二进制文件或超出长度上限）")
                add("")
                continue
            if budget <= 0:
                add("（超出 Markdown 总长度上限，未展开）")
                add("")
                continue
            text = cf.diff
            limit = min(MD_DIFF_PER_FILE, budget)
            if len(text) > limit:
                text = text[:limit].rstrip() + "\n…（Markdown 中此 diff 已截断）"
            budget -= len(text)
            fence = _md_fence(text)
            add(f"{fence}diff")
            add(text.rstrip("\n"))
            add(fence)
            add("")
    else:
        add("- 无可展示的 diff")
        add("")

    add("### 过程层")
    add("")
    p = report.process
    add("**受影响调用方**")
    add("")
    if p.affected_callers:
        for ac in p.affected_callers:
            hits = "，".join(f"{_md_code(h.path)}:{h.line}" for h in ac.callers[:8])
            more = "…" if (ac.truncated or len(ac.callers) > 8) else ""
            defined = "、".join(_md_code(path) for path in ac.defined_in)
            add(
                f"- {_md_code(ac.symbol)}（定义于 {defined}）"
                f"← 调用方未在改动中：{hits}{more}"
            )
    else:
        add("- 无")
    add("")
    add("**新依赖登记**")
    add("")
    if p.new_dependencies:
        for dep in p.new_dependencies:
            if dep.registered is True:
                state = f"已登记（{_md_text(dep.registered_in or '依赖清单')}）"
            elif dep.registered is False:
                state = "未登记"
            else:
                state = f"无法判断（{_md_text(dep.note) or '未找到依赖清单'}）"
            add(
                f"- {_md_code(dep.name)}（{_md_code(dep.path)}:{dep.line}，"
                f"{_md_text(dep.language)}）— {state}"
            )
    else:
        add("- 未发现新增第三方依赖")
    add("")
    add("**副作用关键词命中**")
    add("")
    if p.side_effect_counts:
        for cat, count in p.side_effect_counts.items():
            hits = [h for h in p.side_effect_hits if h.category == cat][:5]
            sample = "；".join(
                f"{_md_code(h.path)}:{h.line} {_md_code(h.text[:60])}" for h in hits
            )
            add(f"- {_md_text(str(cat))}：{count} 处（{sample}）")
    else:
        add("- 无命中")
    for note in p.notes:
        add(f"- 说明：{_md_text(note)}")
    add("")
    add("> 未采集：内容层（AI 总结与提交说明）——不作为证据。")
    add("")

    add("## 发现")
    add("")
    if report.findings:
        for fd in report.findings:
            add(
                f"- [{_md_text(fd.confidence)}][{_md_text(fd.lens)}][{_md_text(fd.source)}] "
                f"{_md_text(fd.description)} —— 位置：{_md_text(fd.location)}"
            )
            if fd.evidence_refs:
                refs = "；".join(_md_code(r) for r in fd.evidence_refs[:10])
                if len(fd.evidence_refs) > 10:
                    refs += f" 等 {len(fd.evidence_refs)} 条"
                add(f"  - 证据：{refs}")
    else:
        add("- 无")
    add("")

    add("## 缺失项")
    add("")
    if report.gaps:
        implemented = sum(1 for g in report.gaps if g.status == "已实现")
        missing = sum(1 for g in report.gaps if g.status == "未实现")
        uncertain = sum(1 for g in report.gaps if g.status == "无法判断")
        add(
            f"共 {len(report.gaps)} 条：已实现 {implemented} · 未实现 {missing} · "
            f"无法判断 {uncertain}"
        )
        add("")
        for g in report.gaps:
            kind = "需求" if g.kind == "requirement" else "硬约束"
            add(
                f"- #{g.id} [{_md_text(g.status)}][{kind}]"
                f"[{_md_text(g.source)}][{_md_text(g.confidence)}] {_md_text(g.text)}"
            )
            if g.evidence:
                add(f"  - 依据：{'；'.join(_md_text(item) for item in g.evidence)}")
            if g.note:
                add(f"  - 说明：{_md_text(g.note)}")
    else:
        add("- 无法拆出需求/硬约束条目")
    add("")

    add("## 待判断问题")
    add("")
    if report.open_questions:
        for i, q in enumerate(report.open_questions, 1):
            add(f"{i}. {_md_text(q.text)}")
    else:
        add("- 无")
    add("")

    add("## 下一步")
    add("")
    if report.next_steps:
        for step in report.next_steps:
            label = _KIND_LABEL.get(step.kind, step.kind)
            add(f"- [{_md_text(label)}] {_md_text(step.text)}")
    else:
        add("- 无")
    add("")

    return "\n".join(lines) + "\n"
