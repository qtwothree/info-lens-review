"""配置：.env 与 LLM 环境变量解析。

优先级：进程环境变量 > .env（.env 只补未设置或为空的键）。
被审仓库内的 .env 默认忽略（防止仓库里的文件劫持 LLM 端点），需要时用 --env-file 显式指定。
"""
from __future__ import annotations

import os
import stat
from dataclasses import dataclass
from pathlib import Path
from typing import Mapping

DEFAULT_PROVIDER = "anthropic"
SUPPORTED_PROVIDERS = ("anthropic", "openai")
DEFAULT_ANTHROPIC_MODEL = "claude-sonnet-5-6"
DEFAULT_OPENAI_MODEL = "gpt-4o-mini"
DEFAULT_ANTHROPIC_BASE_URL = "https://api.anthropic.com"
DEFAULT_OPENAI_BASE_URL = "https://api.openai.com/v1"
DEFAULT_TIMEOUT = 60.0
MAX_DOTENV_BYTES = 64 * 1024


@dataclass(frozen=True)
class LLMSettings:
    provider: str
    base_url: str
    api_key: str
    model: str
    timeout: float
    available: bool
    reason: str


def config_root() -> Path:
    """配置根目录：当前工作目录（.env 从运行命令时所在的目录读取）；resolve 以展开 Windows 8.3 短路径。"""
    return Path.cwd().resolve()


def _clean(value: str | None) -> str:
    return (value or "").strip()


def _parse_timeout(raw: str | None) -> float:
    text = _clean(raw)
    if not text:
        return DEFAULT_TIMEOUT
    try:
        value = float(text)
    except ValueError:
        return DEFAULT_TIMEOUT
    return value if value > 0 else DEFAULT_TIMEOUT


def _find_closing_quote(text: str, quote: str) -> int:
    """返回引号闭合位置；双引号内支持反斜杠转义，找不到闭合引号返回 -1。"""
    i = 1
    while i < len(text):
        ch = text[i]
        if quote == '"' and ch == "\\":
            i += 2
            continue
        if ch == quote:
            return i
        i += 1
    return -1


def _unescape_double_quoted(text: str) -> str:
    """处理双引号内的转义：\\n、\\"、\\\\；其它反斜杠序列原样保留。"""
    out: list[str] = []
    i = 0
    while i < len(text):
        ch = text[i]
        if ch == "\\" and i + 1 < len(text):
            nxt = text[i + 1]
            if nxt == "n":
                out.append("\n")
            elif nxt in ('"', "\\"):
                out.append(nxt)
            else:
                out.append("\\")
                out.append(nxt)
            i += 2
            continue
        out.append(ch)
        i += 1
    return "".join(out)


def _strip_inline_comment(raw: str) -> str:
    """未加引号的值：去掉「空白 + #」起的行内注释并 strip（raw 为 strip 前的原文）。"""
    for i in range(1, len(raw)):
        if raw[i] == "#" and raw[i - 1].isspace():
            return raw[:i].strip()
    return raw.strip()


def _parse_dotenv_value(raw: str) -> str:
    """解析单个值：成对引号去引号（双引号处理转义），未加引号时去行内注释。"""
    value = raw.strip()
    if not value:
        return ""
    if value[0] in ("'", '"'):
        quote = value[0]
        end = _find_closing_quote(value, quote)
        if end != -1:
            rest = value[end + 1 :].strip()
            # 引号后只允许空白或注释（如 FOO="bar" # 说明）
            if not rest or rest.startswith("#"):
                inner = value[1:end]
                if quote == "'":
                    return inner
                return _unescape_double_quoted(inner)
    return _strip_inline_comment(raw)


def _parse_dotenv_text(text: str) -> dict[str, str]:
    """解析 .env 文本，返回键值映射；后出现的同名键覆盖先出现的。"""
    values: dict[str, str] = {}
    for raw_line in text.splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        # 行首 export 前缀（后须跟空白），如 export LLM_API_KEY=...
        if line.startswith("export") and len(line) > 6 and line[6].isspace():
            line = line[6:].lstrip()
        key, sep, value = line.partition("=")
        if not sep:
            continue
        key = key.strip()
        if not key:
            continue
        values[key] = _parse_dotenv_value(value)
    return values


def _parse_dotenv_file(env_file: Path) -> dict[str, str]:
    """读取并解析 .env：UTF-16/32 BOM 直接按 BOM 解码；否则 UTF-8 失败时依次尝试 utf-8-sig 与 GBK 回退。

    - 文件超过 64KB 抛 ValueError；
    - OSError（如权限不足）直接抛出，换编码也无济于事；
    - UnicodeDecodeError 说明解码失败，继续尝试下一种编码；
    - 仍失败则抛出最后一个异常，由调用方转成不可用原因。
    """
    data = env_file.read_bytes()
    if len(data) > MAX_DOTENV_BYTES:
        raise ValueError(f"文件超过 {MAX_DOTENV_BYTES // 1024}KB 上限")
    if data.startswith(b"\xff\xfe\x00\x00") or data.startswith(b"\x00\x00\xfe\xff"):
        return _parse_dotenv_text(data.decode("utf-32", errors="replace"))
    if data.startswith(b"\xff\xfe") or data.startswith(b"\xfe\xff"):
        return _parse_dotenv_text(data.decode("utf-16", errors="replace"))
    last_exc: UnicodeDecodeError | None = None
    for encoding in ("utf-8", "utf-8-sig", "gbk"):
        try:
            text = data.decode(encoding)
        except UnicodeDecodeError as exc:
            last_exc = exc
            continue
        # UTF-8 下 BOM 会粘在首个键名上，视为解码失败改用 utf-8-sig
        if encoding == "utf-8" and text.startswith("\ufeff"):
            last_exc = UnicodeDecodeError("utf-8", b"", 0, 1, "unexpected BOM")
            continue
        return _parse_dotenv_text(text)
    if last_exc is not None:
        raise last_exc
    return {}


def _dotenv_error_reason(exc: Exception) -> str:
    """把 .env 读取异常转成对外原因；只暴露异常类型或静态说明，不带文件内容或编码细节。"""
    if isinstance(exc, UnicodeDecodeError):
        return ".env 读取失败：无法识别编码（不泄露文件内容）"
    if isinstance(exc, ValueError) and str(exc):
        return f".env 读取失败：{exc}"
    return f".env 读取失败：{type(exc).__name__}（不泄露文件内容）"


def _is_within(path: Path, directory: Path) -> bool:
    """path 是否位于 directory 之内（解析符号链接与相对路径后比较）。"""
    try:
        return path.resolve().is_relative_to(directory.resolve())
    except (OSError, ValueError):
        return False


def _load_dotenv(env_file: Path) -> dict[str, str]:
    """读取 .env：只接受普通文件（不接受符号链接或特殊文件），大小上限在 _parse_dotenv_file 内检查。"""
    st = os.lstat(env_file)
    if not stat.S_ISREG(st.st_mode):
        raise ValueError("不是普通文件（符号链接或特殊文件）")
    return _parse_dotenv_file(env_file)


def rule_mode_settings(reason: str) -> LLMSettings:
    """--llm off 的占位设置：不读 .env、不解析环境变量，绝不发起请求。"""
    return LLMSettings(
        provider=DEFAULT_PROVIDER,
        base_url="",
        api_key="",
        model=DEFAULT_ANTHROPIC_MODEL,
        timeout=DEFAULT_TIMEOUT,
        available=False,
        reason=reason,
    )


def get_llm_settings(
    env: Mapping[str, str] | None = None,
    root: Path | None = None,
    *,
    exclude_dir: Path | str | None = None,
    env_file: Path | str | None = None,
) -> LLMSettings:
    """解析 LLM 配置。

    env 为 None 时读取 os.environ，并用 .env 补齐未设置的键（环境变量优先）。
    .env 默认取 `<root>/.env`（root 缺省为当前工作目录）；位于 exclude_dir
    （通常是 --repo 指向的被审仓库）内时默认忽略；env_file 显式指定时总是读取。
    env 不为 None 时只使用传入的映射，不读任何文件。
    返回的 LLMSettings 不包含任何写到日志/页面的密钥。
    """
    root = Path(root) if root is not None else config_root()
    dotenv_error: str | None = None
    dotenv_skipped = False
    if env is None:
        merged: dict[str, str] = dict(os.environ)
        target: Path | None = Path(env_file) if env_file is not None else root / ".env"
        if env_file is None and exclude_dir is not None and _is_within(target, Path(exclude_dir)):
            dotenv_skipped = True
            target = None
        if target is not None:
            try:
                exists = target.exists()
            except OSError:
                exists = False
            if exists:
                try:
                    loaded = _load_dotenv(target)
                except (OSError, UnicodeDecodeError, ValueError) as exc:
                    dotenv_error = _dotenv_error_reason(exc)
                else:
                    # 环境变量优先：.env 只补未设置或为空的键
                    for key, value in loaded.items():
                        if not _clean(merged.get(key)):
                            merged[key] = value
            elif env_file is not None:
                dotenv_error = ".env 读取失败：文件不存在"
        env = merged

    provider = _clean(env.get("LLM_PROVIDER")).lower() or DEFAULT_PROVIDER
    model_raw = _clean(env.get("LLM_MODEL"))
    timeout = _parse_timeout(env.get("LLM_TIMEOUT"))

    if provider not in SUPPORTED_PROVIDERS:
        return LLMSettings(
            provider=provider,
            base_url="",
            api_key="",
            model=model_raw,
            timeout=timeout,
            available=False,
            reason=f"不支持的 LLM_PROVIDER：{provider}（应为 anthropic 或 openai）",
        )

    # 端点与凭据按 provider 成对读取：不会把一家的凭据发往另一家的端点
    base_url = _clean(env.get("LLM_BASE_URL"))
    if not base_url:
        if provider == "anthropic":
            base_url = _clean(env.get("ANTHROPIC_BASE_URL")) or DEFAULT_ANTHROPIC_BASE_URL
        else:
            base_url = _clean(env.get("OPENAI_BASE_URL")) or DEFAULT_OPENAI_BASE_URL
    base_url = base_url.rstrip("/")

    api_key = _clean(env.get("LLM_API_KEY"))
    if not api_key:
        if provider == "anthropic":
            api_key = _clean(env.get("ANTHROPIC_AUTH_TOKEN")) or _clean(
                env.get("ANTHROPIC_API_KEY")
            )
        else:
            api_key = _clean(env.get("OPENAI_API_KEY"))

    if model_raw:
        model = model_raw
    elif provider == "anthropic":
        model = DEFAULT_ANTHROPIC_MODEL
    else:
        model = DEFAULT_OPENAI_MODEL

    if not api_key:
        details: list[str] = []
        if provider == "openai" and (
            _clean(env.get("ANTHROPIC_AUTH_TOKEN")) or _clean(env.get("ANTHROPIC_API_KEY"))
        ):
            details.append(
                "LLM_PROVIDER=openai 只使用 OPENAI_API_KEY / LLM_API_KEY，不会混用 ANTHROPIC_* 凭据"
            )
        elif provider == "anthropic" and _clean(env.get("OPENAI_API_KEY")):
            details.append(
                "LLM_PROVIDER=anthropic 只使用 ANTHROPIC_AUTH_TOKEN / ANTHROPIC_API_KEY / LLM_API_KEY"
            )
        if dotenv_error is not None:
            details.append(dotenv_error)
        elif dotenv_skipped:
            details.append(
                "被审仓库内的 .env 已忽略；请用环境变量，或用 --env-file 指定仓库外的文件"
            )
        reason = "未配置 API key" if not details else "未配置 API key（" + "；".join(details) + "）"
        return LLMSettings(
            provider=provider,
            base_url=base_url,
            api_key="",
            model=model,
            timeout=timeout,
            available=False,
            reason=reason,
        )
    if not base_url:
        return LLMSettings(
            provider=provider,
            base_url="",
            api_key=api_key,
            model=model,
            timeout=timeout,
            available=False,
            reason="未配置 base_url",
        )
    reason = "已配置"
    if dotenv_error is not None:
        reason = f"已配置（{dotenv_error}，已忽略 .env，仅使用环境变量）"
    elif dotenv_skipped:
        reason = "已配置（被审仓库内的 .env 已忽略）"
    return LLMSettings(
        provider=provider,
        base_url=base_url,
        api_key=api_key,
        model=model,
        timeout=timeout,
        available=True,
        reason=reason,
    )
