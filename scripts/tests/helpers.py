"""测试辅助：临时 git 仓库、临时目录、LLM 设置夹具与 HTTP mock。"""
from __future__ import annotations

import json as _json
import shutil
import subprocess
import tempfile
from pathlib import Path
from typing import Any, Callable

from info_lens.config import LLMSettings
from info_lens.llm import HTTPRequest, HTTPResponse


def git(repo: str | Path, *args: str, check: bool = True) -> str:
    """在 repo 里运行 git，返回 stdout（UTF-8 解码）。"""
    proc = subprocess.run(
        ["git", "-C", str(repo), *args],
        capture_output=True,
    )
    out = proc.stdout.decode("utf-8", errors="replace")
    err = proc.stderr.decode("utf-8", errors="replace")
    if check and proc.returncode != 0:
        raise AssertionError(f"git {' '.join(args)} 失败：{err.strip()}")
    return out


def init_repo(path: str | Path) -> Path:
    """初始化一个带测试用 user 配置的 git 仓库（不自动提交）。"""
    p = Path(path)
    p.mkdir(parents=True, exist_ok=True)
    git(p, "init", "-q", "-b", "main")
    git(p, "config", "user.email", "test@example.com")
    git(p, "config", "user.name", "Test User")
    git(p, "config", "core.autocrlf", "false")
    git(p, "config", "commit.gpgsign", "false")
    return p


def write(repo: str | Path, rel: str, content: str | bytes) -> Path:
    """在 repo 下写文件（自动建目录、LF 换行）。"""
    p = Path(repo) / rel
    p.parent.mkdir(parents=True, exist_ok=True)
    if isinstance(content, bytes):
        p.write_bytes(content)
    else:
        p.write_text(content, encoding="utf-8", newline="\n")
    return p


def commit_all(repo: str | Path, message: str = "commit") -> str:
    """git add -A 并提交，返回新 commit 的完整 SHA。"""
    git(repo, "add", "-A")
    git(repo, "commit", "-q", "-m", message)
    return git(repo, "rev-parse", "HEAD").strip()


def temp_dir() -> Path:
    """创建一个临时目录（调用方负责删除，可配合 addCleanup(shutil.rmtree, ...)）。"""
    return Path(tempfile.mkdtemp(prefix="info-lens-test-"))


def cleanup(path: str | Path) -> None:
    shutil.rmtree(path, ignore_errors=True)


def unavailable_settings() -> LLMSettings:
    return LLMSettings(
        provider="anthropic",
        base_url="",
        api_key="",
        model="claude-sonnet-5-6",
        timeout=60.0,
        available=False,
        reason="未配置 API key",
    )


def available_settings(**overrides) -> LLMSettings:
    values = dict(
        provider="anthropic",
        base_url="http://llm.test",
        api_key="test-key",
        model="test-model",
        timeout=60.0,
        available=True,
        reason="已配置",
    )
    values.update(overrides)
    return LLMSettings(**values)


class MockTransport:
    """测试用 transport：把 HTTPRequest 交给 handler，返回 handler 的 HTTPResponse。"""

    def __init__(self, handler: Callable[[HTTPRequest], HTTPResponse]):
        self.handler = handler

    def __call__(self, request: HTTPRequest) -> HTTPResponse:
        return self.handler(request)


def make_response(
    status_code: int = 200, *, json: Any = None, text: str | None = None
) -> HTTPResponse:
    """构造测试用 HTTPResponse：优先把 json 序列化为文本，否则用 text。"""
    if json is not None:
        body = _json.dumps(json, ensure_ascii=False)
    else:
        body = text or ""
    return HTTPResponse(status_code=status_code, text=body)
