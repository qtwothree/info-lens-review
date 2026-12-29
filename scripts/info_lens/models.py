"""数据结构（dataclass 模型）：审查请求、各层证据、审查报告。"""
from __future__ import annotations

import json
import types
from dataclasses import MISSING, dataclass, field, fields, is_dataclass
from typing import Any, Literal, Self, Union, get_args, get_origin, get_type_hints

Confidence = Literal["确定", "可能", "未验证"]
Source = Literal["rule", "llm"]
Lens = Literal["form", "carrier", "process", "gap"]
GapStatus = Literal["已实现", "未实现", "无法判断"]
GapKind = Literal["requirement", "constraint"]
NextStepKind = Literal["fix", "test", "verify"]
Equivalence = Literal["✓", "✗", "?"]
ShipVerdict = Literal["可以", "先修再上", "不能上", "?"]
KnowledgeLevel = Literal["未提供", "仅有声称", "看到了输出", "看到了运行痕迹"]
ScopeType = Literal["working", "range"]


class InputError(ValueError):
    """输入不满足审查前提；CLI 转为退出码 2，其它调用方按需处理。"""


class GitError(InputError):
    """git 只读采集失败。"""


class ValidationError(ValueError):
    """模型校验失败；只继承 ValueError，调用方可按 ValueError 统一处理。"""


# ---------------------------------------------------------------- 通用模型基类


class BaseModel:
    """dataclass 模型的公共基类：提供序列化、拷贝与宽松校验。"""

    def __post_init__(self) -> None:
        _validate_instance(self)

    def model_dump(self) -> dict[str, Any]:
        """递归转成 dict / list / 标量（嵌套模型、模型列表、dict[str,int] 等）。"""
        if not is_dataclass(self):
            return {key: _to_plain(value) for key, value in vars(self).items()}
        return {item.name: _to_plain(getattr(self, item.name)) for item in fields(self)}

    def model_dump_json(self, indent: int | None = None) -> str:
        """序列化为 JSON 文本；不转义非 ASCII 字符。"""
        return json.dumps(self.model_dump(), ensure_ascii=False, indent=indent)

    def model_copy(self, *, update: dict[str, Any] | None = None) -> Self:
        """浅拷贝字段值；update 覆盖后返回同类新实例，不校验。"""
        copied = object.__new__(type(self))
        copied.__dict__.update(self.__dict__)
        if update:
            for key, value in update.items():
                setattr(copied, key, value)
        return copied

    @classmethod
    def model_validate(cls, data: Any) -> Self:
        """从 dict 宽松校验并构造实例；失败抛 ValidationError。"""
        return _validate_model(cls, data, "")


# ---------------------------------------------------------------- 校验与序列化实现

_HINTS_CACHE: dict[type, dict[str, Any]] = {}


def _type_hints(cls: type) -> dict[str, Any]:
    """解析类字段类型（处理注解字符串与 Literal 别名）。"""
    cached = _HINTS_CACHE.get(cls)
    if cached is None:
        cached = get_type_hints(cls)
        _HINTS_CACHE[cls] = cached
    return cached


def _join_path(base: str, part: str) -> str:
    return f"{base}.{part}" if base else part


def _error(path: str, message: str) -> ValidationError:
    return ValidationError(f"{path}: {message}" if path else message)


def _value_label(value: Any) -> str:
    if value is None:
        return "null"
    if isinstance(value, bool):
        return "布尔值"
    if isinstance(value, int):
        return "整数"
    if isinstance(value, float):
        return "小数"
    if isinstance(value, str):
        return "字符串"
    if isinstance(value, dict):
        return "对象"
    if isinstance(value, (list, tuple)):
        return "列表"
    return type(value).__name__


def _expected_label(annotation: Any) -> str:
    if annotation is type(None):
        return "null"
    if annotation is bool:
        return "布尔值"
    if annotation is int:
        return "整数"
    if annotation is float:
        return "小数"
    if annotation is str:
        return "字符串"
    origin = get_origin(annotation)
    if origin is Literal:
        return "|".join(str(item) for item in get_args(annotation))
    if origin is list:
        return "列表"
    if origin is dict:
        return "对象"
    if origin is tuple:
        return "元组"
    if origin in (Union, types.UnionType):
        return " 或 ".join(_expected_label(item) for item in get_args(annotation))
    if isinstance(annotation, type) and issubclass(annotation, BaseModel):
        return annotation.__name__
    return getattr(annotation, "__name__", str(annotation))


def _to_plain(value: Any) -> Any:
    if isinstance(value, BaseModel):
        return value.model_dump()
    if isinstance(value, dict):
        return {_to_plain(key): _to_plain(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [_to_plain(item) for item in value]
    return value


def _validate_tuple(args: tuple[Any, ...], value: Any, path: str) -> tuple[Any, ...]:
    if not isinstance(value, (list, tuple)):
        raise _error(path, f"应为元组，实际为 {_value_label(value)}")
    if not args:
        return tuple(value)
    if len(args) == 2 and args[1] is Ellipsis:
        return tuple(
            _validate_value(args[0], item, f"{path}[{idx}]")
            for idx, item in enumerate(value)
        )
    if len(value) != len(args):
        raise _error(path, f"应为长度 {len(args)} 的元组，实际长度为 {len(value)}")
    return tuple(
        _validate_value(item_type, item, f"{path}[{idx}]")
        for idx, (item_type, item) in enumerate(zip(args, value))
    )


def _validate_value(annotation: Any, value: Any, path: str) -> Any:
    """按类型注解宽松校验并转换值；失败抛带路径的 ValidationError。"""
    if annotation is Any or annotation is object:
        return value
    if annotation is None or annotation is type(None):
        if value is None:
            return None
        raise _error(path, f"应为 null，实际为 {_value_label(value)}")
    if annotation is str:
        if isinstance(value, str):
            return value
        raise _error(path, f"应为字符串，实际为 {_value_label(value)}")
    if annotation is bool:
        if isinstance(value, bool):
            return value
        raise _error(path, f"应为布尔值，实际为 {_value_label(value)}")
    if annotation is int:
        if isinstance(value, int) and not isinstance(value, bool):
            return value
        raise _error(path, f"应为整数，实际为 {_value_label(value)}")
    if annotation is float:
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            raise _error(path, f"应为小数，实际为 {_value_label(value)}")
        return float(value)

    origin = get_origin(annotation)
    args = get_args(annotation)

    if origin is Literal:
        for candidate in args:
            if type(value) is type(candidate) and value == candidate:
                return value
        allowed = "|".join(str(candidate) for candidate in args)
        raise _error(path, f"取值 {value!r} 非法（应为 {allowed}）")

    if origin in (Union, types.UnionType):
        if value is None and type(None) in args:
            return None
        options = [item for item in args if item is not type(None)]
        if len(options) == 1:
            return _validate_value(options[0], value, path)
        for option in options:
            try:
                return _validate_value(option, value, path)
            except ValidationError:
                continue
        expected = " 或 ".join(_expected_label(item) for item in args)
        raise _error(path, f"应为 {expected}，实际为 {_value_label(value)}")

    if origin is list:
        item_type = args[0] if args else Any
        if not isinstance(value, (list, tuple)):
            raise _error(path, f"应为列表，实际为 {_value_label(value)}")
        return [
            _validate_value(item_type, item, f"{path}[{idx}]")
            for idx, item in enumerate(value)
        ]

    if origin is dict:
        key_type, value_type = args if len(args) == 2 else (Any, Any)
        if not isinstance(value, dict):
            raise _error(path, f"应为对象，实际为 {_value_label(value)}")
        result: dict[Any, Any] = {}
        for key, item in value.items():
            item_path = f"{path}[{key!r}]"
            result[_validate_value(key_type, key, item_path)] = _validate_value(
                value_type, item, item_path
            )
        return result

    if origin is tuple:
        return _validate_tuple(args, value, path)

    if annotation is list:
        if not isinstance(value, (list, tuple)):
            raise _error(path, f"应为列表，实际为 {_value_label(value)}")
        return list(value)

    if annotation is dict:
        if not isinstance(value, dict):
            raise _error(path, f"应为对象，实际为 {_value_label(value)}")
        return dict(value)

    if annotation is tuple:
        return _validate_tuple((), value, path)

    if isinstance(annotation, type) and issubclass(annotation, BaseModel):
        return _validate_model(annotation, value, path)

    raise _error(path, f"不支持的类型注解：{annotation!r}")


def _validate_model(model_cls: type[BaseModel], data: Any, path: str) -> BaseModel:
    """按字段宽松校验 dict：缺必填报错、未知字段忽略、缺省用默认值。"""
    if isinstance(data, model_cls):
        return data
    if not isinstance(data, dict):
        raise _error(path, f"应为 {model_cls.__name__} 对象，实际为 {_value_label(data)}")
    hints = _type_hints(model_cls)
    kwargs: dict[str, Any] = {}
    for item in fields(model_cls):
        item_path = _join_path(path, item.name)
        if item.name in data:
            kwargs[item.name] = _validate_value(
                hints.get(item.name, Any), data[item.name], item_path
            )
        elif item.default is MISSING and item.default_factory is MISSING:
            raise ValidationError(f"{item_path}: 缺少必填字段")
    return model_cls(**kwargs)


def _validate_instance(instance: BaseModel) -> None:
    """构造时做一次宽松校验，并把嵌套 dict 转成模型实例。"""
    if not is_dataclass(instance):
        return
    cls = type(instance)
    hints = _type_hints(cls)
    for item in fields(instance):
        value = getattr(instance, item.name)
        coerced = _validate_value(hints.get(item.name, Any), value, item.name)
        if coerced is not value:
            setattr(instance, item.name, coerced)


# ---------------------------------------------------------------- 请求


@dataclass
class ReviewRequest(BaseModel):
    repo_path: str = ""
    scope_type: str = "working"  # "working" | "range"
    base: str = ""
    head: str = ""
    requirements: str = ""
    constraints: list[str] = field(default_factory=list)
    test_log: str | None = None


# ---------------------------------------------------------------- git 原始改动


@dataclass
class ChangedFile(BaseModel):
    path: str
    old_path: str | None = None
    status: str = "M"  # A / M / D / R / C / T ...
    added: int = 0
    deleted: int = 0
    binary: bool = False
    untracked: bool = False
    diff: str = ""
    diff_truncated: bool = False


@dataclass
class ChangeSet(BaseModel):
    repo: str = ""
    scope_type: ScopeType = "working"
    base: str | None = None  # range: 原样 ref；working: None
    head: str | None = None  # range: 原样 ref；working: "HEAD" 或 None（尚无提交）
    head_exists: bool = True
    files: list[ChangedFile] = field(default_factory=list)


@dataclass
class DiffLine(BaseModel):
    kind: Literal["+", "-", " "]
    new_line: int | None = None
    old_line: int | None = None
    text: str = ""


# ---------------------------------------------------------------- 形式层


@dataclass
class FormFile(BaseModel):
    path: str
    old_path: str | None = None
    status: str = "M"
    added: int = 0
    deleted: int = 0
    binary: bool = False
    untracked: bool = False
    is_test: bool = False
    is_config: bool = False
    is_dependency: bool = False
    is_code: bool = False


@dataclass
class FormEvidence(BaseModel):
    file_count: int = 0
    added_total: int = 0
    deleted_total: int = 0
    touched_tests: bool = False
    touched_config: bool = False
    touched_dependencies: bool = False
    touched_code: bool = False
    new_files: int = 0
    deleted_files: int = 0
    untracked_files: int = 0
    binary_files: int = 0
    files: list[FormFile] = field(default_factory=list)


# ---------------------------------------------------------------- 载体层


@dataclass
class LogLine(BaseModel):
    line_no: int
    text: str


@dataclass
class LogParse(BaseModel):
    provided: bool = False
    size_bytes: int = 0
    total_lines: int = 0
    knowledge_level: KnowledgeLevel = "未提供"
    actually_ran: bool = False
    has_failures: bool = False
    exit_code: int | None = None
    ran_zero: bool = False
    summary_lines: list[LogLine] = field(default_factory=list)
    trace_lines: list[LogLine] = field(default_factory=list)
    failure_lines: list[LogLine] = field(default_factory=list)
    claim_lines: list[LogLine] = field(default_factory=list)
    counts: dict[str, int] = field(default_factory=dict)


@dataclass
class CarrierFile(BaseModel):
    path: str
    status: str = "M"
    diff: str = ""
    truncated: bool = False


@dataclass
class CarrierEvidence(BaseModel):
    files: list[CarrierFile] = field(default_factory=list)
    truncated_files: list[str] = field(default_factory=list)
    diff_total_chars: int = 0
    test_log: LogParse = field(default_factory=LogParse)


# ---------------------------------------------------------------- 过程层


@dataclass
class CallerHit(BaseModel):
    path: str
    line: int
    text: str = ""


@dataclass
class AffectedCaller(BaseModel):
    symbol: str
    defined_in: list[str] = field(default_factory=list)
    callers: list[CallerHit] = field(default_factory=list)
    truncated: bool = False


@dataclass
class NewDependency(BaseModel):
    name: str
    import_name: str
    language: Literal["python", "js"]
    path: str
    line: int
    registered: bool | None = None
    registered_in: str | None = None
    note: str = ""


@dataclass
class SideEffectHit(BaseModel):
    category: str
    path: str
    line: int
    text: str = ""


@dataclass
class ProcessEvidence(BaseModel):
    affected_callers: list[AffectedCaller] = field(default_factory=list)
    new_dependencies: list[NewDependency] = field(default_factory=list)
    side_effect_hits: list[SideEffectHit] = field(default_factory=list)
    side_effect_counts: dict[str, int] = field(default_factory=dict)
    scanned_files: int = 0
    notes: list[str] = field(default_factory=list)


# ---------------------------------------------------------------- 缺失层 / 发现


@dataclass
class GapItem(BaseModel):
    id: int
    kind: GapKind
    text: str
    status: GapStatus
    source: Source = "rule"
    confidence: Confidence = "可能"
    evidence: list[str] = field(default_factory=list)
    note: str = ""


@dataclass
class Finding(BaseModel):
    lens: Lens
    confidence: Confidence
    location: str
    description: str
    source: Source = "rule"
    evidence_refs: list[str] = field(default_factory=list)


@dataclass
class OpenQuestion(BaseModel):
    text: str
    source: Source = "rule"


@dataclass
class NextStep(BaseModel):
    text: str
    kind: NextStepKind = "fix"
    source: Source = "rule"


@dataclass
class Conclusion(BaseModel):
    result_equivalence: Equivalence = "?"
    result_note: str = ""
    process_equivalence: Equivalence = "?"
    process_note: str = ""
    ship: ShipVerdict = "?"
    ship_note: str = ""


@dataclass
class RuleOutput(BaseModel):
    form: FormEvidence = field(default_factory=FormEvidence)
    carrier: CarrierEvidence = field(default_factory=CarrierEvidence)
    process: ProcessEvidence = field(default_factory=ProcessEvidence)
    gaps: list[GapItem] = field(default_factory=list)
    findings: list[Finding] = field(default_factory=list)
    open_questions: list[OpenQuestion] = field(default_factory=list)
    next_steps: list[NextStep] = field(default_factory=list)
    conclusion: Conclusion = field(default_factory=Conclusion)


# ---------------------------------------------------------------- LLM 层


@dataclass
class LLMGapJudgement(BaseModel):
    id: int
    status: GapStatus
    confidence: Confidence = "可能"
    evidence_refs: list[str] = field(default_factory=list)
    note: str = ""


@dataclass
class LLMAnalysis(BaseModel):
    gaps: list[LLMGapJudgement] = field(default_factory=list)
    findings: list[Finding] = field(default_factory=list)
    open_questions: list[str] = field(default_factory=list)
    next_steps: list[NextStep] = field(default_factory=list)
    conclusion: Conclusion | None = None
    dropped_findings: int = 0
    warnings: list[str] = field(default_factory=list)


@dataclass
class LLMStatus(BaseModel):
    configured: bool = False
    available: bool = False
    degraded: bool = True
    provider: str = "anthropic"
    model: str = ""
    reason: str = ""
    duration_ms: int | None = None
    notes: list[str] = field(default_factory=list)


# ---------------------------------------------------------------- 报告


@dataclass
class ScopeInfo(BaseModel):
    type: ScopeType = "working"
    base: str | None = None
    head: str | None = None
    label: str = "未提交改动"


@dataclass
class ReportMeta(BaseModel):
    id: str
    created_at: str
    repo_path: str
    scope: ScopeInfo
    llm_status: LLMStatus = field(default_factory=LLMStatus)
    duration_ms: int = 0
    tool_version: str = "0.1.0"


@dataclass
class ReviewReport(BaseModel):
    meta: ReportMeta
    conclusion: Conclusion
    form: FormEvidence
    carrier: CarrierEvidence
    process: ProcessEvidence
    gaps: list[GapItem] = field(default_factory=list)
    findings: list[Finding] = field(default_factory=list)
    open_questions: list[OpenQuestion] = field(default_factory=list)
    next_steps: list[NextStep] = field(default_factory=list)


@dataclass
class ReportSummary(BaseModel):
    id: str
    created_at: str
    repo_path: str
    scope_label: str
    file_count: int = 0
    findings_count: int = 0
    gaps_missing: int = 0
    llm_degraded: bool = True
