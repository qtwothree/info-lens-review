"""LLM 层测试：MockTransport 模拟响应（绝不发真实网络请求）、引用校验、提示词与解析。

运行（在 scripts/ 目录下）：python3 -m unittest tests.test_llm -v（Windows 用 py -3.12）
"""
from __future__ import annotations

import http.client
import io
import json
import unittest
import urllib.error
from typing import Any
from unittest.mock import patch

from info_lens.config import LLMSettings
import info_lens.llm as llm_mod
from info_lens.llm import (
    HTTPConnectError,
    HTTPRequest,
    HTTPResponse,
    HTTPTimeoutError,
    HTTPTransportError,
    LLMClient,
    LLMError,
    analyze,
    build_prompt,
    is_valid_ref,
)
from info_lens.log_parser import parse_test_log
from info_lens.models import (
    AffectedCaller,
    CallerHit,
    CarrierEvidence,
    ChangeSet,
    ChangedFile,
    Finding,
    FormEvidence,
    FormFile,
    GapItem,
    LogLine,
    LogParse,
    NewDependency,
    ProcessEvidence,
    ReviewRequest,
    RuleOutput,
    SideEffectHit,
)
from tests.helpers import MockTransport, make_response, unavailable_settings

SECRET = "sk-secret-key-123"


def make_settings(provider: str = "anthropic", **overrides: Any) -> LLMSettings:
    values: dict[str, Any] = dict(
        provider=provider,
        base_url="http://llm.test",
        api_key=SECRET,
        model="test-model",
        timeout=30.0,
        available=True,
        reason="已配置",
    )
    values.update(overrides)
    return LLMSettings(**values)


# ================================================================ LLMClient: anthropic


class LLMClientAnthropicTest(unittest.TestCase):
    def test_success_checks_url_headers_body_and_joins_text_blocks(self) -> None:
        seen: list[HTTPRequest] = []

        def handler(request: HTTPRequest) -> HTTPResponse:
            seen.append(request)
            return make_response(
                200,
                json={
                    "id": "msg_1",
                    "type": "message",
                    "role": "assistant",
                    "content": [
                        {"type": "text", "text": "第一段"},
                        {"type": "tool_use", "id": "toolu_1", "name": "x", "input": {}},
                        {"type": "text", "text": "第二段"},
                    ],
                },
            )

        # base_url 末尾多一个斜杠，客户端应自行规整，避免双斜杠
        client = LLMClient(make_settings(base_url="http://llm.test/"), transport=MockTransport(handler))
        out = client.chat("系统提示", "用户内容")
        self.assertEqual(out, "第一段第二段")

        self.assertEqual(len(seen), 1)
        req = seen[0]
        self.assertEqual(req.method, "POST")
        self.assertEqual(str(req.url), "http://llm.test/v1/messages")
        self.assertEqual(req.headers["content-type"], "application/json")
        self.assertEqual(req.headers["x-api-key"], SECRET)
        self.assertEqual(req.headers["authorization"], f"Bearer {SECRET}")
        self.assertEqual(req.headers["anthropic-version"], "2023-06-01")
        body = json.loads(req.content)
        self.assertEqual(
            body,
            {
                "model": "test-model",
                "max_tokens": llm_mod.MAX_TOKENS,
                "system": "系统提示",
                "messages": [{"role": "user", "content": "用户内容"}],
            },
        )

    def test_http_500_error_truncates_body_and_redacts_key(self) -> None:
        body_text = f"upstream failed for key {SECRET} " + ("x" * 600)
        client = LLMClient(
            make_settings(),
            transport=MockTransport(lambda request: make_response(500, text=body_text)),
        )
        with self.assertRaises(LLMError) as ctx:
            client.chat("s", "u")
        msg = str(ctx.exception)
        self.assertTrue(msg.startswith("HTTP 500: "))
        self.assertNotIn(SECRET, msg)
        self.assertNotIn("x" * 400, msg)
        self.assertLessEqual(len(msg), len("HTTP 500: ") + 300)

    def test_http_error_redacts_before_truncating_boundary_key(self) -> None:
        # key 出现在响应体第 261 字符处且长于 39 字符：先截断后脱敏会泄漏 key 前缀
        long_key = "sk-" + "k" * 60
        body_text = "a" * 260 + long_key + "b" * 300
        client = LLMClient(
            make_settings(api_key=long_key),
            transport=MockTransport(lambda request: make_response(500, text=body_text)),
        )
        with self.assertRaises(LLMError) as ctx:
            client.chat("s", "u")
        msg = str(ctx.exception)
        self.assertTrue(msg.startswith("HTTP 500: "))
        self.assertNotIn(long_key, msg)
        self.assertNotIn(long_key[:20], msg)
        self.assertIn("***", msg)
        self.assertLessEqual(len(msg), len("HTTP 500: ") + 300)

    def test_http_error_redacts_key_longer_than_output_limit(self) -> None:
        huge_key = "q" * 400
        body_text = "error " + huge_key + " tail"
        client = LLMClient(
            make_settings(api_key=huge_key),
            transport=MockTransport(lambda request: make_response(500, text=body_text)),
        )
        with self.assertRaises(LLMError) as ctx:
            client.chat("s", "u")
        msg = str(ctx.exception)
        self.assertNotIn("q" * 10, msg)
        self.assertIn("***", msg)
        self.assertLessEqual(len(msg), len("HTTP 500: ") + 300)

    def test_http_401_raises_llm_error(self) -> None:
        client = LLMClient(
            make_settings(),
            transport=MockTransport(
                lambda request: make_response(401, json={"error": {"message": "invalid x-api-key"}})
            ),
        )
        with self.assertRaises(LLMError) as ctx:
            client.chat("s", "u")
        self.assertIn("HTTP 401", str(ctx.exception))
        self.assertNotIn(SECRET, str(ctx.exception))

    def test_timeout_and_connection_errors_raise_llm_error(self) -> None:
        def timeout_handler(request: HTTPRequest) -> HTTPResponse:
            raise HTTPTimeoutError("timed out")

        def connect_handler(request: HTTPRequest) -> HTTPResponse:
            raise HTTPConnectError(f"连接被拒绝（{SECRET}）")

        for name, handler in (("timeout", timeout_handler), ("connect", connect_handler)):
            with self.subTest(kind=name):
                client = LLMClient(make_settings(), transport=MockTransport(handler))
                with self.assertRaises(LLMError) as ctx:
                    client.chat("s", "u")
                msg = str(ctx.exception)
                self.assertTrue(msg.startswith("请求失败："))
                self.assertNotIn(SECRET, msg)

    def test_transport_errors_use_message_or_class_name(self) -> None:
        def value_handler(request: HTTPRequest) -> HTTPResponse:
            raise ValueError("bad url")

        client = LLMClient(make_settings(), transport=MockTransport(value_handler))
        with self.assertRaises(LLMError) as ctx:
            client.chat("s", "u")
        self.assertEqual(str(ctx.exception), "请求失败：bad url")

        def empty_handler(request: HTTPRequest) -> HTTPResponse:
            raise HTTPTransportError("")

        client = LLMClient(make_settings(), transport=MockTransport(empty_handler))
        with self.assertRaises(LLMError) as ctx:
            client.chat("s", "u")
        self.assertEqual(str(ctx.exception), "请求失败：HTTPTransportError")

    def test_non_json_response_raises_llm_error(self) -> None:
        client = LLMClient(
            make_settings(),
            transport=MockTransport(
                lambda request: make_response(200, text="<html>not json</html>")
            ),
        )
        with self.assertRaises(LLMError) as ctx:
            client.chat("s", "u")
        self.assertIn("JSON", str(ctx.exception))

    def test_structure_errors_raise_llm_error(self) -> None:
        payloads: list[Any] = [
            ["not", "an", "object"],
            {"id": "msg_1"},
            {"content": "plain text"},
            {"content": []},
            {"content": [{"type": "tool_use", "id": "t1"}]},
            {"content": [{"type": "text", "text": 123}]},
            {"content": [{"type": "text", "text": "   "}]},
        ]
        for payload in payloads:
            with self.subTest(payload=payload):
                client = LLMClient(
                    make_settings(),
                    transport=MockTransport(
                        lambda request, p=payload: make_response(200, json=p)
                    ),
                )
                with self.assertRaises(LLMError):
                    client.chat("s", "u")

    def test_unavailable_settings_raises_without_sending_request(self) -> None:
        called: list[HTTPRequest] = []

        def handler(request: HTTPRequest) -> HTTPResponse:
            called.append(request)
            return make_response(200, json={"content": [{"type": "text", "text": "ok"}]})

        client = LLMClient(unavailable_settings(), transport=MockTransport(handler))
        with self.assertRaises(LLMError) as ctx:
            client.chat("s", "u")
        self.assertIn("不可用", str(ctx.exception))
        self.assertEqual(called, [])

    def test_unsupported_provider_raises_llm_error(self) -> None:
        called: list[HTTPRequest] = []

        def handler(request: HTTPRequest) -> HTTPResponse:
            called.append(request)
            return make_response(200, json={})

        client = LLMClient(make_settings(provider="gemini"), transport=MockTransport(handler))
        with self.assertRaises(LLMError) as ctx:
            client.chat("s", "u")
        self.assertIn("gemini", str(ctx.exception))
        self.assertEqual(called, [])


# ================================================================ LLMClient: openai


class LLMClientOpenAITest(unittest.TestCase):
    def test_success_checks_url_headers_body_and_parses_choices(self) -> None:
        seen: list[HTTPRequest] = []

        def handler(request: HTTPRequest) -> HTTPResponse:
            seen.append(request)
            return make_response(
                200,
                json={
                    "id": "chatcmpl-1",
                    "choices": [
                        {
                            "index": 0,
                            "message": {"role": "assistant", "content": "结果文本"},
                            "finish_reason": "stop",
                        }
                    ],
                },
            )

        settings = make_settings(
            provider="openai", base_url="http://oa.test/v1", api_key="oa-secret", model="gpt-x"
        )
        out = LLMClient(settings, transport=MockTransport(handler)).chat("系统", "用户")
        self.assertEqual(out, "结果文本")

        self.assertEqual(len(seen), 1)
        req = seen[0]
        self.assertEqual(req.method, "POST")
        self.assertEqual(str(req.url), "http://oa.test/v1/chat/completions")
        self.assertEqual(req.headers["content-type"], "application/json")
        self.assertEqual(req.headers["authorization"], "Bearer oa-secret")
        self.assertNotIn("x-api-key", req.headers)
        self.assertNotIn("anthropic-version", req.headers)
        body = json.loads(req.content)
        self.assertEqual(
            body,
            {
                "model": "gpt-x",
                "max_tokens": llm_mod.MAX_TOKENS,
                "messages": [
                    {"role": "system", "content": "系统"},
                    {"role": "user", "content": "用户"},
                ],
            },
        )

    def test_list_content_parts_are_joined(self) -> None:
        client = LLMClient(
            make_settings(provider="openai"),
            transport=MockTransport(
                lambda request: make_response(
                    200,
                    json={
                        "choices": [
                            {
                                "message": {
                                    "content": [
                                        {"type": "text", "text": "甲"},
                                        {"type": "image_url", "image_url": {"url": "x"}},
                                        {"type": "text", "text": "乙"},
                                    ]
                                }
                            }
                        ]
                    },
                )
            ),
        )
        self.assertEqual(client.chat("s", "u"), "甲乙")

    def test_structure_errors_raise_llm_error(self) -> None:
        payloads: list[Any] = [
            [],
            {"choices": []},
            {"choices": "nope"},
            {"choices": [1]},
            {"choices": [{}]},
            {"choices": [{"message": {}}]},
            {"choices": [{"message": {"content": None}}]},
            {"choices": [{"message": {"content": 123}}]},
            {"choices": [{"message": {"content": []}}]},
            {"choices": [{"message": {"content": [{"type": "text"}]}}]},
        ]
        for payload in payloads:
            with self.subTest(payload=payload):
                client = LLMClient(
                    make_settings(provider="openai"),
                    transport=MockTransport(
                        lambda request, p=payload: make_response(200, json=p)
                    ),
                )
                with self.assertRaises(LLMError):
                    client.chat("s", "u")

    def test_http_error_and_non_json(self) -> None:
        client = LLMClient(
            make_settings(provider="openai"),
            transport=MockTransport(lambda request: make_response(429, text="rate limited")),
        )
        with self.assertRaises(LLMError) as ctx:
            client.chat("s", "u")
        self.assertIn("HTTP 429", str(ctx.exception))

        client = LLMClient(
            make_settings(provider="openai"),
            transport=MockTransport(lambda request: make_response(200, text="not json")),
        )
        with self.assertRaises(LLMError):
            client.chat("s", "u")

    def test_malformed_base_url_raises_llm_error(self) -> None:
        # 不注入 mock：走默认 urllib transport；非法协议在本地即被拒绝，不会联网
        settings = make_settings(provider="openai", base_url="ht tp://bad")
        client = LLMClient(settings)
        with self.assertRaises(LLMError) as ctx:
            client.chat("s", "u")
        self.assertTrue(str(ctx.exception).startswith("请求失败："))
        self.assertNotIn(SECRET, str(ctx.exception))


# ================================================================ 默认 transport（urllib）


class _FakeRawResponse:
    """模拟 urllib.request.urlopen 返回的上下文管理器响应。"""

    def __init__(self, status: int, body: bytes):
        self.status = status
        self.body = body

    def __enter__(self) -> "_FakeRawResponse":
        return self

    def __exit__(self, exc_type, exc, tb) -> bool:
        return False

    def read(self) -> bytes:
        return self.body


class DefaultTransportTests(unittest.TestCase):
    def _transport(self, request: HTTPRequest) -> HTTPResponse:
        return llm_mod._urllib_transport(request, timeout=5.0)

    def test_default_transport_sends_request_and_decodes_utf8(self) -> None:
        captured: list[tuple[Any, float]] = []

        def fake_urlopen(req, timeout):
            captured.append((req, timeout))
            body = json.dumps(
                {"content": [{"type": "text", "text": "好"}]}, ensure_ascii=False
            ).encode("utf-8")
            return _FakeRawResponse(200, body)

        with patch.object(llm_mod.urllib.request, "urlopen", side_effect=fake_urlopen):
            out = LLMClient(
                make_settings(base_url="http://llm.test/", timeout=12.5)
            ).chat("系统", "用户")

        self.assertEqual(out, "好")
        self.assertEqual(len(captured), 1)
        req, timeout = captured[0]
        self.assertEqual(timeout, 12.5)
        self.assertEqual(req.full_url, "http://llm.test/v1/messages")
        self.assertEqual(req.get_method(), "POST")
        headers = {key.lower(): value for key, value in req.headers.items()}
        self.assertEqual(headers["content-type"], "application/json")
        self.assertEqual(headers["x-api-key"], SECRET)
        self.assertEqual(headers["authorization"], f"Bearer {SECRET}")
        self.assertEqual(headers["anthropic-version"], "2023-06-01")
        body = json.loads(req.data)
        self.assertEqual(body["model"], "test-model")
        self.assertEqual(body["system"], "系统")
        self.assertEqual(body["messages"], [{"role": "user", "content": "用户"}])

    def test_default_transport_returns_http_error_status_and_limited_body(self) -> None:
        read_sizes: list[int] = []

        class SpyBytesIO(io.BytesIO):
            def read(self, size: int = -1) -> bytes:
                read_sizes.append(size)
                return super().read(size)

        error_body = "busy " + "x" * 100

        def fake_urlopen(req, timeout):
            raise urllib.error.HTTPError(
                req.full_url, 503, "Service Unavailable", None, SpyBytesIO(error_body.encode("utf-8"))
            )

        request = HTTPRequest(
            method="POST", url="http://llm.test/v1/messages", headers={}, content=b"{}"
        )
        with patch.object(llm_mod.urllib.request, "urlopen", side_effect=fake_urlopen):
            resp = self._transport(request)

        self.assertEqual(resp.status_code, 503)
        self.assertEqual(resp.text, error_body)
        self.assertEqual(read_sizes, [llm_mod.MAX_ERROR_BODY_CHARS + 4096])

    def test_default_transport_normalizes_exceptions(self) -> None:
        cases: list[tuple[BaseException, type[Exception]]] = [
            (TimeoutError("timed out"), HTTPTimeoutError),
            (urllib.error.URLError(TimeoutError("timed out")), HTTPTimeoutError),
            (urllib.error.URLError(ConnectionRefusedError("refused")), HTTPConnectError),
            (urllib.error.URLError("name resolution failed"), HTTPConnectError),
            (http.client.HTTPException("bad status"), HTTPTransportError),
            (ValueError("invalid url"), HTTPTransportError),
            (OSError("reset by peer"), HTTPTransportError),
        ]
        request = HTTPRequest(
            method="POST", url="http://llm.test/v1/messages", headers={}, content=b"{}"
        )
        for error, expected in cases:
            with self.subTest(error=repr(error)):
                with patch.object(
                    llm_mod.urllib.request, "urlopen", side_effect=error
                ):
                    with self.assertRaises(expected) as ctx:
                        self._transport(request)
                self.assertTrue(str(ctx.exception))

    def test_chat_default_transport_maps_and_redacts_errors(self) -> None:
        def timeout_urlopen(req, timeout):
            raise urllib.error.URLError(TimeoutError(""))

        with patch.object(llm_mod.urllib.request, "urlopen", side_effect=timeout_urlopen):
            with self.assertRaises(LLMError) as ctx:
                LLMClient(make_settings()).chat("s", "u")
        self.assertEqual(str(ctx.exception), "请求失败：请求超时")

        def leaky_urlopen(req, timeout):
            raise urllib.error.URLError(f"dial failed for {SECRET}")

        with patch.object(llm_mod.urllib.request, "urlopen", side_effect=leaky_urlopen):
            with self.assertRaises(LLMError) as ctx:
                LLMClient(make_settings()).chat("s", "u")
        msg = str(ctx.exception)
        self.assertTrue(msg.startswith("请求失败："))
        self.assertNotIn(SECRET, msg)
        self.assertIn("***", msg)

    def test_http_request_and_response_json_helpers(self) -> None:
        req = HTTPRequest(
            method="POST",
            url="http://llm.test/v1/messages",
            headers={},
            content='{"a": 1}'.encode("utf-8"),
        )
        self.assertEqual(req.json(), {"a": 1})
        resp = make_response(200, json={"b": "中文"})
        self.assertEqual(resp.json(), {"b": "中文"})
        with self.assertRaises(ValueError):
            HTTPResponse(200, "<html>").json()


# ================================================================ is_valid_ref


def make_changeset() -> ChangeSet:
    return ChangeSet(
        repo="C:/repo",
        scope_type="working",
        head_exists=False,
        files=[
            ChangedFile(
                path="app/a.py",
                status="M",
                added=2,
                deleted=1,
                diff=(
                    "diff --git a/app/a.py b/app/a.py\n"
                    "--- a/app/a.py\n"
                    "+++ b/app/a.py\n"
                    "@@ -20,3 +30,4 @@ def f():\n"
                    " ctx1\n"
                    "-old\n"
                    "+new\n"
                    "+extra\n"
                    " ctx2\n"
                ),
            ),
            ChangedFile(
                path="app/new.py",
                status="A",
                untracked=True,
                added=3,
                diff=(
                    "diff --git a/app/new.py b/app/new.py\n"
                    "new file mode 100644\n"
                    "--- /dev/null\n"
                    "+++ b/app/new.py\n"
                    "@@ -0,0 +1,3 @@\n"
                    "+x = 1\n+y = 2\n+z = 3\n"
                ),
            ),
            ChangedFile(
                path="app/old.py",
                old_path="app/prev.py",
                status="R",
                diff=(
                    "diff --git a/app/prev.py b/app/old.py\n"
                    "similarity index 80%\n"
                    "rename from app/prev.py\n"
                    "rename to app/old.py\n"
                    "--- a/app/prev.py\n"
                    "+++ b/app/old.py\n"
                    "@@ -5,3 +5,4 @@\n"
                    " a\n-b\n+c\n+d\n e\n"
                ),
            ),
            ChangedFile(
                path="app/big.py",
                status="M",
                added=5,
                diff_truncated=True,
                diff=(
                    "diff --git a/app/big.py b/app/big.py\n"
                    "--- a/app/big.py\n"
                    "+++ b/app/big.py\n"
                    "@@ -1,2 +1,3 @@\n"
                    " a\n+b\n"
                    "…（diff 已截断）\n"
                ),
            ),
            ChangedFile(
                path="img/logo.png",
                status="M",
                binary=True,
                diff="Binary files a/img/logo.png and b/img/logo.png differ\n",
            ),
            ChangedFile(path="app/empty.py", status="A", untracked=True, diff=""),
            ChangedFile(
                path="app/gone.py",
                status="D",
                deleted=3,
                diff=(
                    "diff --git a/app/gone.py b/app/gone.py\n"
                    "deleted file mode 100644\n"
                    "--- a/app/gone.py\n"
                    "+++ /dev/null\n"
                    "@@ -5,3 +0,0 @@\n"
                    "-a\n-b\n-c\n"
                ),
            ),
        ],
    )


def make_rule() -> RuleOutput:
    process = ProcessEvidence(
        affected_callers=[
            AffectedCaller(
                symbol="foo",
                defined_in=["app/a.py"],
                callers=[
                    CallerHit(path="app/caller.py", line=42, text="foo()"),
                    CallerHit(path="app/caller.py", line=50, text="foo()"),
                    CallerHit(path="services/b.py", line=7, text="foo()"),
                ],
            )
        ],
        side_effect_hits=[
            SideEffectHit(category="日志", path="app/side.py", line=3, text="logging.info('x')")
        ],
    )
    carrier = CarrierEvidence(
        test_log=LogParse(
            provided=True,
            total_lines=12,
            knowledge_level="看到了输出",
            summary_lines=[LogLine(line_no=3, text="Ran 2 tests in 0.1s")],
        )
    )
    return RuleOutput(carrier=carrier, process=process)


class IsValidRefTest(unittest.TestCase):
    def setUp(self) -> None:
        self.changeset = make_changeset()
        self.rule = make_rule()

    def check(self, ref: Any, expected: bool) -> None:
        with self.subTest(ref=ref):
            self.assertEqual(is_valid_ref(ref, self.changeset, self.rule), expected)

    def test_changed_file_diff_ranges(self) -> None:
        cases = [
            # app/a.py: 旧行 20..22、新行 30..33 → 合并范围 20..33
            ("app/a.py:20", True),
            ("app/a.py:30", True),
            ("app/a.py:33", True),
            ("app/a.py:19", False),
            ("app/a.py:34", False),
            ("app/a.py:0", False),
            # 新增并跟踪的文件 1..3
            ("app/new.py:1", True),
            ("app/new.py:3", True),
            ("app/new.py:4", False),
            # 重命名：新路径与旧路径均可用，范围 5..8
            ("app/old.py:5", True),
            ("app/old.py:8", True),
            ("app/old.py:9", False),
            ("app/prev.py:6", True),
            ("app/prev.py:4", False),
            ("app/prev.py:9", False),
            # 删除文件按旧行号 5..7
            ("app/gone.py:5", True),
            ("app/gone.py:7", True),
            ("app/gone.py:4", False),
            ("app/gone.py:8", False),
        ]
        for ref, expected in cases:
            self.check(ref, expected)

    def test_truncated_binary_and_empty_diff_allow_only_parsed_lines(self) -> None:
        # 截断 diff 只接受已解析前缀内的行号（app/big.py 已解析出第 1、2 行）
        self.check("app/big.py:1", True)
        self.check("app/big.py:2", True)
        self.check("app/big.py:3", False)
        self.check("app/big.py:9999", False)
        self.check("app/big.py:0", False)

        # 二进制文件与空 diff 没有任何合法行号
        self.check("img/logo.png:0", False)
        self.check("img/logo.png:1", False)
        self.check("img/logo.png:999", False)

        self.check("app/empty.py:0", False)
        self.check("app/empty.py:1", False)
        self.check("app/empty.py:999", False)

        # 采集层把整文件 diff 截断清空：同样无任何合法引用
        self.changeset.files.append(
            ChangedFile(path="app/cut.py", status="M", diff_truncated=True, diff="")
        )
        self.check("app/cut.py:1", False)
        self.check("app/cut.py:9999", False)

    def test_hunk_gaps_and_line_offsets_are_not_blanket_allowed(self) -> None:
        changeset = ChangeSet(
            repo="C:/repo",
            files=[
                ChangedFile(
                    path="app/hunks.py",
                    status="M",
                    diff=(
                        "diff --git a/app/hunks.py b/app/hunks.py\n"
                        "--- a/app/hunks.py\n"
                        "+++ b/app/hunks.py\n"
                        "@@ -1,2 +1,2 @@\n"
                        " a\n-b\n+c\n"
                        "@@ -20,2 +20,2 @@\n"
                        " d\n-e\n+f\n"
                    ),
                ),
                ChangedFile(
                    path="app/offset.py",
                    status="M",
                    diff=(
                        "diff --git a/app/offset.py b/app/offset.py\n"
                        "--- a/app/offset.py\n"
                        "+++ b/app/offset.py\n"
                        "@@ -10,2 +30,2 @@\n"
                        " ctx\n-old\n+new\n"
                    ),
                ),
                ChangedFile(
                    path="app/bulk.py",
                    status="D",
                    diff=(
                        "diff --git a/app/bulk.py b/app/bulk.py\n"
                        "deleted file mode 100644\n"
                        "--- a/app/bulk.py\n"
                        "+++ /dev/null\n"
                        "@@ -5,4 +5,1 @@\n"
                        " keep\n-d1\n-d2\n-d3\n"
                    ),
                ),
            ],
        )
        rule = make_rule()
        cases = [
            # 两个 hunk 之间第 3..19 行是空洞，不是 diff 中的真实行
            ("app/hunks.py:1", True),
            ("app/hunks.py:2", True),
            ("app/hunks.py:20", True),
            ("app/hunks.py:21", True),
            ("app/hunks.py:3", False),
            ("app/hunks.py:10", False),
            ("app/hunks.py:19", False),
            ("app/hunks.py:22", False),
            # 旧行 10/11 与新行 30/31 之间存在偏移，空洞行不接受
            ("app/offset.py:10", True),
            ("app/offset.py:11", True),
            ("app/offset.py:30", True),
            ("app/offset.py:31", True),
            ("app/offset.py:15", False),
            ("app/offset.py:20", False),
            ("app/offset.py:32", False),
            # 大段删除只剩 1 行：旧行号按实际解析出的 5..8
            ("app/bulk.py:5", True),
            ("app/bulk.py:8", True),
            ("app/bulk.py:4", False),
            ("app/bulk.py:9", False),
        ]
        for ref, expected in cases:
            with self.subTest(ref=ref):
                self.assertEqual(is_valid_ref(ref, changeset, rule), expected)

    def test_no_hunk_or_binary_text_diff_has_no_valid_lines(self) -> None:
        changeset = ChangeSet(
            repo="C:/repo",
            files=[
                ChangedFile(
                    path="app/nohunk.py",
                    status="M",
                    diff="diff --git a/app/nohunk.py b/app/nohunk.py\n--- a/app/nohunk.py\n+++ b/app/nohunk.py\n",
                ),
                ChangedFile(
                    path="img/x.png",
                    status="M",
                    binary=True,
                    diff="Binary files a/img/x.png and b/img/x.png differ\n",
                ),
            ],
        )
        rule = make_rule()
        self.assertFalse(is_valid_ref("app/nohunk.py:1", changeset, rule))
        self.assertFalse(is_valid_ref("img/x.png:1", changeset, rule))

    def test_caller_files_only_allow_hit_lines(self) -> None:
        for ref, expected in (
            ("app/caller.py:42", True),
            ("app/caller.py:50", True),
            ("app/caller.py:43", False),
            ("app/caller.py:0", False),
            ("services/b.py:7", True),
            ("services/b.py:8", False),
            ("services/missing.py:7", False),
        ):
            self.check(ref, expected)

    def test_side_effect_hit_lines(self) -> None:
        self.check("app/side.py:3", True)
        self.check("app/side.py:4", False)
        self.check("app/side.py:0", False)

    def test_test_log_refs_both_forms(self) -> None:
        # make_rule 的日志只有第 3 行是 summary（可采信）
        for ref, expected in (
            ("测试日志:第3行", True),
            ("测试日志:3", True),
            ("测试日志:第1行", False),
            ("测试日志:第12行", False),
            ("测试日志:1", False),
            ("测试日志:12", False),
            ("测试日志:第13行", False),
            ("测试日志:13", False),
            ("测试日志:0", False),
            ("测试日志:第0行", False),
            ("测试日志:-1", False),
            ("测试日志:第abc行", False),
            ("测试日志:abc", False),
        ):
            self.check(ref, expected)

    def test_test_log_only_trusted_lines_are_valid(self) -> None:
        log = parse_test_log(
            "starting\n"
            "tests/test_a.py::test_x FAILED\n"
            "tests/test_a.py::test_y PASSED\n"
            "3 passed, 1 failed in 0.12s\n"
            "测试通过\n"
        )
        rule = make_rule()
        rule.carrier.test_log = log
        trusted = {
            line.line_no for line in (log.failure_lines + log.summary_lines + log.trace_lines)
        }
        self.assertIn(2, [ln.line_no for ln in log.failure_lines])
        self.assertEqual([ln.line_no for ln in log.summary_lines], [4])
        self.assertEqual([ln.line_no for ln in log.claim_lines], [5])
        self.assertIn(2, trusted)  # 失败行
        self.assertIn(3, trusted)  # trace 行（PASSED）
        self.assertIn(4, trusted)  # summary 行
        self.assertNotIn(1, trusted)  # 普通起始行不可引用
        self.assertNotIn(5, trusted)  # 声称行不可引用
        for line_no in trusted:
            self.assertTrue(is_valid_ref(f"测试日志:第{line_no}行", self.changeset, rule))
        # 任意其它行号（包括日志起始的普通行）都不接受
        for line_no in range(1, log.total_lines + 2):
            if line_no not in trusted:
                self.assertFalse(is_valid_ref(f"测试日志:第{line_no}行", self.changeset, rule))

    def test_claim_lines_are_not_citable_but_summary_lines_are(self) -> None:
        claim_only = parse_test_log("所有测试通过\n")
        self.assertEqual(claim_only.total_lines, 1)
        self.assertEqual([ln.line_no for ln in claim_only.claim_lines], [1])
        rule = make_rule()
        rule.carrier.test_log = claim_only
        self.assertFalse(is_valid_ref("测试日志:第1行", self.changeset, rule))
        self.assertFalse(is_valid_ref("测试日志:1", self.changeset, rule))

        request = ReviewRequest(repo_path="C:/repo", requirements="r")
        _, user = build_prompt(request, self.changeset, rule)
        refs = json.loads(user)["available_refs"]["test_log"]
        self.assertFalse(refs["available"])
        self.assertIn("声称行不可引用", refs["note"])

        # 同一行若同时被判定为 summary（如 3 passed）则可引用
        passed = parse_test_log("3 passed\n")
        self.assertEqual([ln.line_no for ln in passed.summary_lines], [1])
        rule2 = make_rule()
        rule2.carrier.test_log = passed
        self.assertTrue(is_valid_ref("测试日志:第1行", self.changeset, rule2))
        self.assertTrue(is_valid_ref("测试日志:1", self.changeset, rule2))

        _, user2 = build_prompt(request, self.changeset, rule2)
        refs2 = json.loads(user2)["available_refs"]["test_log"]
        self.assertTrue(refs2["available"])
        self.assertEqual(refs2["citable_lines"], [1])
        self.assertIn("声称行不可引用", refs2["note"])

        # 手工构造：同一行同时出现在 summary 与 claim 中，仍按 summary 可采信
        overlap = LogParse(
            provided=True,
            total_lines=1,
            summary_lines=[LogLine(line_no=1, text="3 passed")],
            claim_lines=[LogLine(line_no=1, text="3 passed")],
        )
        rule3 = make_rule()
        rule3.carrier.test_log = overlap
        self.assertTrue(is_valid_ref("测试日志:第1行", self.changeset, rule3))

    def test_allowed_paths_filters_changed_file_refs(self) -> None:
        self.assertFalse(
            is_valid_ref("app/a.py:30", self.changeset, self.rule, allowed_paths={"app/new.py"})
        )
        self.assertTrue(
            is_valid_ref("app/a.py:30", self.changeset, self.rule, allowed_paths={"./app/a.py"})
        )
        self.assertTrue(
            is_valid_ref("app/prev.py:6", self.changeset, self.rule, allowed_paths={"app/old.py", "app/prev.py"})
        )
        self.assertFalse(
            is_valid_ref("app/prev.py:6", self.changeset, self.rule, allowed_paths={"app/old.py"})
        )
        # allowed_paths 为 None 时保持兼容，不按路径过滤
        self.assertTrue(is_valid_ref("app/a.py:30", self.changeset, self.rule))
        # 调用方行不受 allowed_paths 影响
        self.assertTrue(
            is_valid_ref("app/caller.py:42", self.changeset, self.rule, allowed_paths=set())
        )

    def test_test_log_refs_invalid_when_log_not_provided(self) -> None:
        rule = make_rule()
        rule.carrier.test_log = LogParse(provided=False)
        self.assertFalse(is_valid_ref("测试日志:第1行", self.changeset, rule))
        self.assertFalse(is_valid_ref("测试日志:1", self.changeset, rule))
        self.assertTrue(is_valid_ref("app/a.py:30", self.changeset, rule))

        rule2 = make_rule()
        rule2.carrier.test_log = LogParse(provided=True, total_lines=0)
        self.assertFalse(is_valid_ref("测试日志:第1行", self.changeset, rule2))

    def test_malformed_refs(self) -> None:
        malformed: list[Any] = [
            "",
            "   ",
            "app/a.py",
            "app/a.py:",
            "app/a.py:abc",
            "app/a.py:1.5",
            ":30",
            "app/a.py:-1",
            "app/a.py:+30",
            "APP/A.PY:30",
            "app/missing.py:30",
            "app/a.py:30:1",
            "测试日志",
            "测试日志:第 3 行",
            None,
            30,
        ]
        for ref in malformed:
            self.check(ref, False)

    def test_path_normalization_and_whitespace(self) -> None:
        self.check("  app/a.py:30  ", True)
        self.check("./app/a.py:30", True)
        self.check("app\\a.py:30", True)
        self.check(" 测试日志:第3行 ", True)
        self.check(" 测试日志:3 ", True)

    def test_old_and_new_paths_of_renamed_file(self) -> None:
        self.check("app/prev.py:5", True)
        self.check("app/prev.py:8", True)
        self.check("app/prev.py:9", False)


# ================================================================ build_prompt


def prompt_fixture() -> tuple[Any, ChangeSet, RuleOutput]:
    request = ReviewRequest(
        repo_path="C:/repo",
        scope_type="working",
        requirements="新增登录接口\n返回 JSON",
        constraints=["必须加数据库迁移"],
    )
    files = [
        ChangedFile(
            path="app/a.py",
            status="M",
            added=2,
            deleted=1,
            diff=(
                "diff --git a/app/a.py b/app/a.py\n"
                "--- a/app/a.py\n"
                "+++ b/app/a.py\n"
                "@@ -1,2 +1,3 @@\n"
                " def f():\n"
                "-    return 1\n"
                "+    return 2\n"
                "+    # done\n"
            ),
        ),
        ChangedFile(
            path="config.yaml",
            status="A",
            untracked=True,
            added=2,
            diff=(
                "diff --git a/config.yaml b/config.yaml\n"
                "new file mode 100644\n"
                "--- /dev/null\n"
                "+++ b/config.yaml\n"
                "@@ -0,0 +1,2 @@\n"
                "+debug: true\n"
                "+port: 8020\n"
            ),
        ),
    ]
    changeset = ChangeSet(repo="C:/repo", scope_type="working", head="HEAD", files=files)

    form = FormEvidence(
        file_count=2,
        added_total=4,
        deleted_total=1,
        touched_tests=False,
        touched_config=True,
        touched_dependencies=False,
        touched_code=True,
        new_files=1,
        deleted_files=0,
        untracked_files=1,
        binary_files=0,
        files=[
            FormFile(path="app/a.py", status="M", added=2, deleted=1, is_code=True),
            FormFile(
                path="config.yaml",
                status="A",
                added=2,
                deleted=0,
                is_config=True,
                untracked=True,
            ),
        ],
    )
    process = ProcessEvidence(
        affected_callers=[
            AffectedCaller(
                symbol="foo",
                defined_in=["app/a.py"],
                callers=[
                    CallerHit(path="app/caller.py", line=42, text="foo()"),
                    CallerHit(path="app/caller.py", line=50, text="foo()"),
                ],
            )
        ],
        new_dependencies=[
            NewDependency(
                name="requests",
                import_name="requests",
                language="python",
                path="app/a.py",
                line=2,
                registered=False,
                registered_in=None,
                note="未在依赖清单中找到",
            )
        ],
        side_effect_hits=[
            SideEffectHit(category="配置", path="app/a.py", line=2, text="config = True"),
            SideEffectHit(category="日志", path="app/a.py", line=3, text="logging.info('x')"),
        ],
        side_effect_counts={"配置": 1, "日志": 1},
        scanned_files=12,
        notes=["扫描了 12 个文件"],
    )
    log = LogParse(
        provided=True,
        total_lines=20,
        knowledge_level="看到了运行痕迹",
        actually_ran=True,
        has_failures=True,
        counts={"total": 3, "failed": 1},
        summary_lines=[LogLine(line_no=18, text="3 tests, 1 failed")],
        failure_lines=[LogLine(line_no=12, text="FAIL: test_x")],
        claim_lines=[LogLine(line_no=19, text="测试通过")],
        trace_lines=[LogLine(line_no=10, text="tests/test_a.py::test_x FAILED")],
    )
    gaps = [
        GapItem(
            id=1,
            kind="requirement",
            text="新增登录接口",
            status="未实现",
            confidence="可能",
            evidence=[],
            note="关键词未命中",
        ),
        GapItem(
            id=2,
            kind="constraint",
            text="必须加数据库迁移",
            status="未实现",
            confidence="可能",
            evidence=[],
            note="关键词未命中",
        ),
        GapItem(
            id=3,
            kind="requirement",
            text="返回 JSON",
            status="已实现",
            confidence="可能",
            evidence=["app/a.py:2 — return 2"],
            note="命中关键词 json",
        ),
    ]
    rule_findings = [
        Finding(
            lens="form",
            confidence="确定",
            location="app/a.py:1",
            description="改动了配置类文件：config.yaml",
            source="rule",
            evidence_refs=["config.yaml:1"],
        )
    ]
    rule = RuleOutput(
        form=form,
        carrier=CarrierEvidence(files=[], test_log=log),
        process=process,
        gaps=gaps,
        findings=rule_findings,
    )
    return request, changeset, rule


def _many_files(count: int) -> tuple[list[ChangedFile], list[FormFile]]:
    files: list[ChangedFile] = []
    form_files: list[FormFile] = []
    for i in range(count):
        path = f"app/file_{i:04d}.py"
        diff = (
            f"diff --git a/{path} b/{path}\n"
            f"--- a/{path}\n"
            f"+++ b/{path}\n"
            "@@ -1,1 +1,1 @@\n"
            f"-x = {i}\n"
            f"+y = {i}\n"
        )
        files.append(ChangedFile(path=path, status="M", added=1, deleted=1, diff=diff))
        form_files.append(FormFile(path=path, status="M", added=1, deleted=1, is_code=True))
    return files, form_files


class BuildPromptTest(unittest.TestCase):
    def test_system_prompt_states_principles_and_strict_json(self) -> None:
        request, changeset, rule = prompt_fixture()
        system, user = build_prompt(request, changeset, rule)
        for phrase in (
            "信息观审查",
            "不得编造",
            "不采信 AI 的内容层自述",
            "测试通过",
            "结果等价",
            "严格 JSON",
            "不要 markdown 代码块",
            "确定",
            "可能",
            "未验证",
            "测试日志:第N行",
            "available_refs",
            "gaps",
            "findings",
            "open_questions",
            "next_steps",
            "conclusion",
        ):
            with self.subTest(phrase=phrase):
                self.assertIn(phrase, system)
        self.assertNotIn("```", system)
        self.assertTrue(user.strip().startswith("{"))

    def test_user_payload_contains_all_sections(self) -> None:
        request, changeset, rule = prompt_fixture()
        _, user = build_prompt(request, changeset, rule)
        payload = json.loads(user)

        for key in (
            "scope",
            "requirements",
            "form",
            "process",
            "test_log",
            "rule_gap_fallback",
            "rule_findings",
            "available_refs",
            "diffs",
        ):
            self.assertIn(key, payload)

        self.assertEqual(payload["scope"]["repo"], "C:/repo")
        self.assertEqual(payload["scope"]["type"], "working")
        self.assertEqual(payload["scope"]["label"], "未提交改动")

        self.assertEqual(
            payload["requirements"],
            [
                {"id": 1, "kind": "requirement", "text": "新增登录接口"},
                {"id": 2, "kind": "constraint", "text": "必须加数据库迁移"},
                {"id": 3, "kind": "requirement", "text": "返回 JSON"},
            ],
        )

        form = payload["form"]
        self.assertEqual(form["file_count"], 2)
        self.assertTrue(form["touched_config"])
        self.assertEqual(form["files"][0]["path"], "app/a.py")
        self.assertTrue(form["files"][0]["is_code"])
        self.assertTrue(form["files"][1]["is_config"])
        self.assertTrue(form["files"][1]["untracked"])

        process = payload["process"]
        self.assertEqual(process["affected_callers"][0]["symbol"], "foo")
        self.assertEqual(process["affected_callers"][0]["callers"][0]["line"], 42)
        self.assertEqual(process["new_dependencies"][0]["name"], "requests")
        self.assertFalse(process["new_dependencies"][0]["registered"])
        self.assertEqual(process["side_effect_counts"], {"配置": 1, "日志": 1})
        self.assertEqual(len(process["side_effect_hits"]), 2)
        self.assertEqual(process["notes"], ["扫描了 12 个文件"])

        log = payload["test_log"]
        self.assertTrue(log["provided"])
        self.assertEqual(log["knowledge_level"], "看到了运行痕迹")
        self.assertTrue(log["actually_ran"])
        self.assertTrue(log["has_failures"])
        self.assertEqual(log["counts"], {"total": 3, "failed": 1})
        self.assertEqual(log["failure_lines"], [{"line": 12, "text": "FAIL: test_x"}])
        self.assertEqual(log["summary_lines"], [{"line": 18, "text": "3 tests, 1 failed"}])
        self.assertEqual(log["claim_lines"], [{"line": 19, "text": "测试通过"}])
        self.assertEqual(log["trace_lines"], [{"line": 10, "text": "tests/test_a.py::test_x FAILED"}])

        fallback = payload["rule_gap_fallback"]
        self.assertEqual(fallback["summary"], {"已实现": 1, "未实现": 2, "无法判断": 0})
        self.assertEqual([item["id"] for item in fallback["items"]], [1, 2, 3])
        self.assertEqual(fallback["items"][2]["status"], "已实现")

        self.assertEqual(payload["rule_findings"]["count"], 1)
        self.assertEqual(payload["rule_findings"]["items"][0]["lens"], "form")

        diffs = {d["path"]: d for d in payload["diffs"]}
        self.assertIn("return 2", diffs["app/a.py"]["diff"])
        self.assertIn("debug: true", diffs["config.yaml"]["diff"])
        self.assertFalse(diffs["config.yaml"]["truncated"])

        refs = payload["available_refs"]
        self.assertIn({"path": "app/a.py", "lines": "1-3"}, refs["changed_files"])
        self.assertIn({"path": "config.yaml", "lines": "1-2"}, refs["changed_files"])
        self.assertIn({"path": "app/caller.py", "lines": [42, 50]}, refs["caller_files"])
        self.assertTrue(refs["test_log"]["available"])
        self.assertEqual(refs["test_log"]["total_lines"], 20)
        self.assertIn("测试日志:第N行", refs["test_log"]["format"])

    def test_range_scope_label(self) -> None:
        request, changeset, rule = prompt_fixture()
        changeset.scope_type = "range"
        changeset.base = "HEAD~1"
        changeset.head = "HEAD"
        _, user = build_prompt(request, changeset, rule)
        payload = json.loads(user)
        self.assertIn("HEAD~1..HEAD", payload["scope"]["label"])

    def test_side_effect_hits_capped_in_prompt(self) -> None:
        request, changeset, rule = prompt_fixture()
        rule.process.side_effect_hits = [
            SideEffectHit(category="日志", path=f"app/s{i}.py", line=i, text=f"hit {i}")
            for i in range(1, 71)
        ]
        _, user = build_prompt(request, changeset, rule)
        payload = json.loads(user)
        self.assertEqual(len(payload["process"]["side_effect_hits"]), 30)
        self.assertTrue(payload["process"]["side_effect_hits_truncated"])
        self.assertEqual(len(payload["available_refs"]["side_effect_hits"]), 60)
        self.assertTrue(payload["available_refs"]["side_effect_hits_truncated"])

    def test_log_lines_total_budget_and_failure_priority(self) -> None:
        request, changeset, rule = prompt_fixture()
        failure_lines = [LogLine(line_no=i, text=f"FAIL {i}") for i in range(1, 61)]
        summary_lines = [LogLine(line_no=100 + i, text=f"summary {i}") for i in range(1, 61)]
        trace_lines = [LogLine(line_no=200 + i, text=f"trace {i}") for i in range(1, 11)]
        rule.carrier.test_log = LogParse(
            provided=True,
            total_lines=300,
            knowledge_level="看到了运行痕迹",
            actually_ran=True,
            has_failures=True,
            failure_lines=failure_lines,
            summary_lines=summary_lines,
            trace_lines=trace_lines,
            claim_lines=[LogLine(line_no=299, text="测试通过")],
        )
        _, user = build_prompt(request, changeset, rule)
        log = json.loads(user)["test_log"]
        total = sum(len(log[k]) for k in ("failure_lines", "summary_lines", "trace_lines", "claim_lines"))
        self.assertEqual(total, 100)
        self.assertTrue(log["lines_truncated"])
        self.assertEqual(len(log["failure_lines"]), 60)
        self.assertEqual(len(log["summary_lines"]), 40)
        self.assertEqual(len(log["trace_lines"]), 0)
        self.assertEqual(len(log["claim_lines"]), 0)

    def test_unprovided_log_marks_test_log_refs_unavailable(self) -> None:
        request, changeset, rule = prompt_fixture()
        rule.carrier.test_log = LogParse(provided=False)
        _, user = build_prompt(request, changeset, rule)
        payload = json.loads(user)
        self.assertFalse(payload["test_log"]["provided"])
        self.assertEqual(payload["test_log"]["knowledge_level"], "未提供")
        self.assertFalse(payload["available_refs"]["test_log"]["available"])
        self.assertIn("不得引用", payload["available_refs"]["test_log"]["note"])

    def test_diffs_respect_40000_char_budget(self) -> None:
        request, changeset, rule = prompt_fixture()

        def big_diff(name: str, size: int) -> ChangedFile:
            header = f"diff --git a/{name} b/{name}\n--- a/{name}\n+++ b/{name}\n@@ -1,1 +1,1 @@\n+"
            return ChangedFile(path=name, status="M", diff=header + "a" * (size - len(header)))

        files = [
            big_diff("big1.py", 30_000),
            big_diff("big2.py", 20_000),
            big_diff("big3.py", 15_000),
            big_diff("big4.py", 10_000),
            ChangedFile(path="small.py", status="M", diff="diff --git a/small.py b/small.py\n@@ -1,1 +1,1 @@\n+x\n"),
        ]
        self.assertEqual(len(files[0].diff), 30_000)
        self.assertEqual(len(files[1].diff), 20_000)
        changeset.files = files
        # 单独验证 40000 字符的 diff 预算：临时放宽提示词总预算，避免总预算先把 diff 预算压小
        with patch.object(llm_mod, "PROMPT_TOTAL_BUDGET", 100_000):
            _, user = build_prompt(request, changeset, rule)
        payload = json.loads(user)
        diffs = payload["diffs"]

        # 展示优先级：同为代码文件时小文件优先
        self.assertEqual(
            [d["path"] for d in diffs], ["small.py", "big4.py", "big3.py", "big2.py", "big1.py"]
        )

        self.assertFalse(diffs[0]["truncated"])
        self.assertNotIn("note", diffs[0])
        self.assertFalse(diffs[1]["truncated"])
        self.assertEqual(len(diffs[1]["diff"]), 10_000)
        self.assertFalse(diffs[2]["truncated"])
        self.assertEqual(len(diffs[2]["diff"]), 15_000)

        self.assertTrue(diffs[3]["truncated"])
        self.assertEqual(len(diffs[3]["diff"]), 40_000 - len(diffs[0]["diff"]) - 25_000)
        self.assertIn("40000", diffs[3]["note"])
        self.assertIn("已截断", diffs[3]["note"])

        self.assertTrue(diffs[4]["truncated"])
        self.assertEqual(diffs[4]["diff"], "")
        self.assertIn("未展示", diffs[4]["note"])

        self.assertEqual(payload["diffs_omitted"], 1)
        self.assertIn("另有 1 个文件", payload["diffs_note"])
        self.assertIn("big1.py", payload["diffs_note"])
        self.assertIn("优先级", payload["diffs_note"])

        total_diff_chars = sum(len(d["diff"]) for d in diffs)
        self.assertEqual(total_diff_chars, 40_000)

    def test_diff_priority_code_before_config_tests_docs(self) -> None:
        request, changeset, rule = prompt_fixture()

        def diff_for(name: str) -> ChangedFile:
            return ChangedFile(
                path=name,
                status="M",
                diff=f"diff --git a/{name} b/{name}\n@@ -1,1 +1,1 @@\n+x\n",
            )

        changeset.files = [
            diff_for("README.md"),
            diff_for("tests/test_a.py"),
            diff_for("requirements.txt"),
            diff_for("app/core.py"),
        ]
        with patch.object(llm_mod, "PROMPT_TOTAL_BUDGET", 100_000):
            _, user = build_prompt(request, changeset, rule)
        payload = json.loads(user)
        self.assertEqual(
            [d["path"] for d in payload["diffs"]],
            ["app/core.py", "requirements.txt", "tests/test_a.py", "README.md"],
        )

    def test_truncated_binary_and_empty_diffs_noted_in_refs(self) -> None:
        request, changeset, rule = prompt_fixture()
        changeset.files = [
            ChangedFile(
                path="app/big.py",
                status="M",
                diff_truncated=True,
                diff="diff --git a/app/big.py b/app/big.py\n@@ -1,1 +1,2 @@\n+a\n",
            ),
            ChangedFile(
                path="app/cut.py",
                status="M",
                diff_truncated=True,
                diff="",
            ),
            ChangedFile(path="img/a.png", status="M", binary=True, diff=""),
            ChangedFile(path="app/empty.py", status="A", diff=""),
        ]
        _, user = build_prompt(request, changeset, rule)
        payload = json.loads(user)
        diffs = {d["path"]: d for d in payload["diffs"]}
        self.assertTrue(diffs["app/big.py"]["truncated"])
        self.assertIn("采集层已截断", diffs["app/big.py"]["note"])
        self.assertIn("+a", diffs["app/big.py"]["diff"])
        # L8：截断且无内容与普通空 diff 的文案要区分
        self.assertIn("采集层已截断该文件 diff，无展示前缀", diffs["app/cut.py"]["note"])
        self.assertNotIn("无 diff 内容", diffs["app/cut.py"]["note"])
        self.assertIn("二进制文件", diffs["img/a.png"]["note"])
        self.assertEqual(diffs["app/empty.py"]["note"], "无 diff 内容")

        refs = {entry["path"]: entry for entry in payload["available_refs"]["changed_files"]}
        self.assertEqual(refs["app/big.py"]["lines"], "1")
        self.assertIn("已截断", refs["app/big.py"]["note"])
        for name in ("app/cut.py", "img/a.png", "app/empty.py"):
            self.assertEqual(refs[name]["lines"], "无可用行")
            self.assertNotIn("任意正整数行", refs[name]["lines"])
        self.assertIn("无 diff", refs["app/empty.py"]["note"])
        self.assertIn("二进制", refs["img/a.png"]["note"])
        self.assertIn("截断", refs["app/cut.py"]["note"])
        self.assertIn("未展示 diff 的文件不可引用", payload["available_refs"]["note"])

    def test_requirements_capped_at_100_with_omitted_note(self) -> None:
        request, changeset, rule = prompt_fixture()
        rule.gaps = [
            GapItem(id=i, kind="requirement", text=f"需求 {i}", status="未实现")
            for i in range(1, 151)
        ]
        _, user = build_prompt(request, changeset, rule)
        payload = json.loads(user)
        self.assertEqual(len(payload["requirements"]), 100)
        self.assertEqual(payload["requirements"][-1]["id"], 100)
        self.assertEqual(payload["requirements_omitted"], 50)
        self.assertIn("另有 50 条", payload["requirements_note"])
        self.assertLessEqual(len(user), llm_mod.PROMPT_TOTAL_BUDGET)
        self.assertEqual(len(payload["rule_gap_fallback"]["items"]), 100)
        self.assertEqual(payload["rule_gap_fallback"]["items_omitted"], 50)

    def test_2000_files_prompt_within_total_budget(self) -> None:
        request, changeset, rule = prompt_fixture()
        files, form_files = _many_files(2000)
        changeset.files = files
        rule.form.files = form_files
        rule.form.file_count = 2000
        _, user = build_prompt(request, changeset, rule)
        self.assertLessEqual(len(user), llm_mod.PROMPT_TOTAL_BUDGET)
        self.assertIn("另有", user)
        payload = json.loads(user)
        self.assertLessEqual(len(payload["form"]["files"]), 200)
        self.assertGreater(payload["form"]["files_omitted"], 0)
        self.assertIn("另有", payload["form"]["files_note"])
        self.assertGreater(payload.get("diffs_omitted", 0), 0)
        self.assertIn("另有", payload["diffs_note"])
        refs = payload["available_refs"]["changed_files"]
        self.assertGreater(len(refs), 0)
        shown_paths = {entry["path"] for entry in refs}
        self.assertIn("app/file_0000.py", shown_paths)
        self.assertNotIn("app/file_1999.py", shown_paths)

    def test_process_and_fallback_lists_are_capped(self) -> None:
        request, changeset, rule = prompt_fixture()
        rule.process.affected_callers = [
            AffectedCaller(
                symbol=f"sym{i}",
                defined_in=["app/a.py"],
                callers=[
                    CallerHit(path=f"app/caller{i}.py", line=j, text="call")
                    for j in range(1, 16 if i == 0 else 2)
                ],
            )
            for i in range(50)
        ]
        rule.process.side_effect_hits = [
            SideEffectHit(category="日志", path=f"app/s{i}.py", line=i, text="hit")
            for i in range(1, 75)
        ]
        rule.process.new_dependencies = [
            NewDependency(
                name=f"dep{i}",
                import_name=f"dep{i}",
                language="python",
                path="app/a.py",
                line=1,
                registered=False,
            )
            for i in range(1, 121)
        ]
        rule.gaps = [
            GapItem(id=i, kind="requirement", text=f"需求 {i}", status="未实现")
            for i in range(1, 151)
        ]
        rule.findings = [
            Finding(
                lens="form",
                confidence="可能",
                location="app/a.py:1",
                description="d",
                source="rule",
            )
            for _ in range(40)
        ]
        # 单独验证各列表上限（scale=1）：临时放宽总预算，避免总预算触发整体缩放
        with patch.object(llm_mod, "PROMPT_TOTAL_BUDGET", 200_000):
            _, user = build_prompt(request, changeset, rule)
        self.assertLessEqual(len(user), 200_000)
        payload = json.loads(user)
        callers = payload["process"]["affected_callers"]
        self.assertEqual(len(callers), 40)
        self.assertEqual(len(callers[0]["callers"]), 10)
        self.assertIn("另有 10 个受影响符号", payload["process"]["truncation_note"])
        self.assertEqual(len(payload["process"]["new_dependencies"]), 100)
        self.assertEqual(len(payload["process"]["side_effect_hits"]), 30)
        self.assertTrue(payload["process"]["side_effect_hits_truncated"])
        self.assertEqual(len(payload["available_refs"]["caller_files"]), 40)
        self.assertEqual(
            payload["available_refs"]["caller_files"][0],
            {"path": "app/caller0.py", "lines": list(range(1, 11))},
        )
        self.assertTrue(
            all(len(entry["lines"]) == 1 for entry in payload["available_refs"]["caller_files"][1:])
        )
        self.assertEqual(len(payload["available_refs"]["side_effect_hits"]), 60)
        self.assertEqual(len(payload["rule_gap_fallback"]["items"]), 100)
        self.assertEqual(len(payload["rule_findings"]["items"]), 30)
        self.assertEqual(payload["rule_findings"]["items_omitted"], 10)

    def test_no_gaps_produces_empty_requirements_and_zero_summary(self) -> None:
        request, changeset, rule = prompt_fixture()
        rule.gaps = []
        _, user = build_prompt(request, changeset, rule)
        payload = json.loads(user)
        self.assertEqual(payload["requirements"], [])
        self.assertEqual(
            payload["rule_gap_fallback"]["summary"],
            {"已实现": 0, "未实现": 0, "无法判断": 0},
        )


# ================================================================ analyze


def analyze_client(payload: Any, provider: str = "anthropic") -> tuple[LLMClient, list[dict[str, Any]]]:
    """把 JSON 对象或原始文本包装成 mock LLM 响应，返回客户端与捕获的请求体列表。"""
    text = payload if isinstance(payload, str) else json.dumps(payload, ensure_ascii=False)
    captured: list[dict[str, Any]] = []

    def handler(request: HTTPRequest) -> HTTPResponse:
        captured.append(json.loads(request.content))
        if provider == "anthropic":
            return make_response(200, json={"content": [{"type": "text", "text": text}]})
        return make_response(200, json={"choices": [{"message": {"content": text}}]})

    settings = make_settings(provider=provider, base_url="http://llm.test")
    return LLMClient(settings, transport=MockTransport(handler)), captured


class AnalyzeTest(unittest.TestCase):
    def setUp(self) -> None:
        self.request, self.changeset, self.rule = prompt_fixture()

    def run_analyze(self, payload: Any, provider: str = "anthropic"):
        client, captured = analyze_client(payload, provider=provider)
        result = analyze(client, self.request, self.changeset, self.rule)
        return result, captured

    def test_full_valid_payload(self) -> None:
        payload = {
            "gaps": [
                {
                    "id": 1,
                    "status": "已实现",
                    "confidence": "确定",
                    "evidence_refs": ["app/a.py:2", "app/a.py:99", "app/a.py:2"],
                    "note": "有新逻辑",
                },
                {
                    "id": 2,
                    "status": "未实现",
                    "confidence": "可能",
                    "evidence_refs": ["app/a.py:1"],
                    "note": "未见迁移",
                },
                {
                    "id": 3,
                    "status": "无法判断",
                    "confidence": "未验证",
                    "evidence_refs": [],
                    "note": "证据不足",
                },
            ],
            "findings": [
                {
                    "lens": "gap",
                    "confidence": "确定",
                    "location": "",
                    "evidence_refs": ["app/a.py:2"],
                    "description": "返回了 2 而不是 1",
                },
                {
                    "lens": "process",
                    "confidence": "可能",
                    "location": "app/caller.py:42",
                    "evidence_refs": [],
                    "description": "调用方可能未同步",
                },
            ],
            "open_questions": ["登录接口是否已满足验收？", "调用方是否无需同步？"],
            "next_steps": [
                {"text": "补齐登录接口", "kind": "fix"},
                {"text": "为登录接口补测试", "kind": "test"},
                {"text": "核对调用方", "kind": "bogus"},
                "手工验证结果",
            ],
            "conclusion": {
                "result_equivalence": "✗",
                "result_note": "需求 1 未实现",
                "process_equivalence": "?",
                "process_note": "缺少日志",
                "ship": "先修再上",
                "ship_note": "先补齐需求",
            },
        }
        result, captured = self.run_analyze(payload)

        self.assertEqual([g.id for g in result.gaps], [1, 2, 3])
        self.assertEqual(result.gaps[0].status, "已实现")
        self.assertEqual(result.gaps[0].confidence, "确定")
        self.assertEqual(result.gaps[0].evidence_refs, ["app/a.py:2"])
        self.assertEqual(result.gaps[0].note, "有新逻辑")
        self.assertEqual(result.gaps[1].status, "未实现")
        self.assertEqual(result.gaps[1].evidence_refs, ["app/a.py:1"])
        self.assertEqual(result.gaps[2].status, "无法判断")
        self.assertEqual(result.gaps[2].evidence_refs, [])

        self.assertEqual(len(result.findings), 2)
        first, second = result.findings
        self.assertEqual(first.lens, "gap")
        self.assertEqual(first.confidence, "确定")
        self.assertEqual(first.location, "app/a.py:2")
        self.assertEqual(first.evidence_refs, ["app/a.py:2"])
        self.assertEqual(first.source, "llm")
        self.assertEqual(first.description, "返回了 2 而不是 1")
        # 证据为空时把合法 location 提升为证据引用
        self.assertEqual(second.location, "app/caller.py:42")
        self.assertEqual(second.evidence_refs, ["app/caller.py:42"])
        self.assertEqual(second.source, "llm")

        self.assertEqual(result.open_questions, ["登录接口是否已满足验收？", "调用方是否无需同步？"])
        self.assertEqual([s.kind for s in result.next_steps], ["fix", "test", "fix", "fix"])
        self.assertTrue(all(s.source == "llm" for s in result.next_steps))
        self.assertEqual(result.next_steps[3].text, "手工验证结果")

        self.assertIsNotNone(result.conclusion)
        self.assertEqual(result.conclusion.result_equivalence, "✗")
        self.assertEqual(result.conclusion.result_note, "需求 1 未实现")
        self.assertEqual(result.conclusion.process_equivalence, "?")
        self.assertEqual(result.conclusion.process_note, "缺少日志")
        self.assertEqual(result.conclusion.ship, "先修再上")
        self.assertEqual(result.conclusion.ship_note, "先补齐需求")

        self.assertEqual(result.dropped_findings, 0)
        self.assertTrue(any("过滤了 1 条无效证据引用" in w for w in result.warnings))
        self.assertTrue(any("kind 非法" in w for w in result.warnings))

        # 校验提示词确实发给了 LLM
        self.assertEqual(len(captured), 1)
        body = captured[0]
        self.assertIn("不得编造", body["system"])
        prompt_payload = json.loads(body["messages"][0]["content"])
        self.assertEqual(len(prompt_payload["requirements"]), 3)
        self.assertEqual(prompt_payload["requirements"][0]["text"], "新增登录接口")
        self.assertIn("available_refs", prompt_payload)

    def test_json_fence_and_surrounding_text_are_tolerated(self) -> None:
        base = json.dumps(
            {
                "open_questions": ["问题一"],
                "conclusion": {"result_equivalence": "?", "ship": "?"},
            },
            ensure_ascii=False,
        )
        variants = {
            "plain": base,
            "json_fence": f"```json\n{base}\n```",
            "bare_fence_with_text": f"说明文字\n```\n{base}\n```\n",
            "prose_braces": f"结果如下：{base} 以上。",
        }
        for name, raw in variants.items():
            with self.subTest(variant=name):
                result, _ = self.run_analyze(raw)
                self.assertEqual(result.open_questions, ["问题一"])
                self.assertIsNotNone(result.conclusion)
                self.assertEqual(result.conclusion.ship, "?")

    def test_unparseable_json_raises_llm_error(self) -> None:
        for raw in (
            "not json at all",
            '```json\n{"gaps": [\n```',
            "[1, 2, 3]",
            "123",
            "null",
            '{"a": }',
            "```json\n```",
        ):
            with self.subTest(raw=raw):
                client, _ = analyze_client(raw)
                with self.assertRaises(LLMError):
                    analyze(client, self.request, self.changeset, self.rule)

    def test_invalid_refs_filtered_and_no_evidence_findings_dropped(self) -> None:
        payload = {
            "findings": [
                {
                    "lens": "carrier",
                    "confidence": "确定",
                    "location": "app/a.py:2",
                    "evidence_refs": [
                        "app/a.py:2",
                        "app/a.py:99",
                        "app/caller.py:43",
                        "app/missing.py:1",
                    ],
                    "description": "有效发现",
                },
                {
                    "lens": "carrier",
                    "confidence": "可能",
                    "location": "",
                    "evidence_refs": ["app/a.py:99", "app/caller.py:43"],
                    "description": "无有效引用",
                },
                {
                    "lens": "process",
                    "confidence": "可能",
                    "location": "app/missing.py:1",
                    "evidence_refs": [],
                    "description": "location 也无效",
                },
                {
                    "lens": "form",
                    "confidence": "可能",
                    "location": "",
                    "evidence_refs": "app/a.py:2",
                    "description": "evidence_refs 不是列表",
                },
            ],
            "open_questions": ["需要人确认"],
        }
        result, _ = self.run_analyze(payload)

        self.assertEqual(len(result.findings), 1)
        self.assertEqual(result.findings[0].evidence_refs, ["app/a.py:2"])
        self.assertEqual(result.dropped_findings, 3)
        self.assertTrue(any("过滤了 3 条无效证据引用" in w for w in result.warnings))
        self.assertTrue(
            any("丢弃 3 条缺少有效证据引用的 LLM 发现" in w for w in result.warnings)
        )
        self.assertEqual(result.open_questions, ["需要人确认"])

    def test_implemented_gap_without_valid_ref_degrades(self) -> None:
        payload = {
            "gaps": [
                {
                    "id": 1,
                    "status": "已实现",
                    "confidence": "确定",
                    "evidence_refs": ["app/a.py:99"],
                    "note": "看起来实现了",
                },
                {
                    "id": 2,
                    "status": "已实现",
                    "confidence": "确定",
                    "evidence_refs": [],
                    "note": "",
                },
                {
                    "id": 3,
                    "status": "已实现",
                    "confidence": "确定",
                    "evidence_refs": ["app/a.py:2"],
                    "note": "有证据",
                },
            ]
        }
        result, _ = self.run_analyze(payload)
        by_id = {g.id: g for g in result.gaps}

        self.assertEqual(by_id[1].status, "无法判断")
        self.assertEqual(by_id[1].confidence, "未验证")
        self.assertEqual(by_id[1].evidence_refs, [])
        self.assertEqual(by_id[1].note, "看起来实现了（LLM 未给出有效证据定位）")

        self.assertEqual(by_id[2].status, "无法判断")
        self.assertEqual(by_id[2].confidence, "未验证")
        self.assertEqual(by_id[2].note, "（LLM 未给出有效证据定位）")

        self.assertEqual(by_id[3].status, "已实现")
        self.assertEqual(by_id[3].confidence, "确定")
        self.assertEqual(by_id[3].evidence_refs, ["app/a.py:2"])
        self.assertEqual(by_id[3].note, "有证据")

        self.assertEqual(result.dropped_findings, 0)
        self.assertEqual(sum("降级" in w for w in result.warnings), 2)

    def test_missing_gap_ids_left_to_rule_layer_and_bad_gaps_ignored(self) -> None:
        payload = {
            "gaps": [
                {
                    "id": 3,
                    "status": "已实现",
                    "confidence": "确定",
                    "evidence_refs": ["app/a.py:2"],
                    "note": "ok",
                },
                {"id": 3, "status": "未实现", "confidence": "可能", "note": "重复"},
                {"id": "2", "status": "无法判断", "confidence": "未验证", "note": "字符串 id"},
                {"id": 1, "status": "已经完成", "confidence": "确定", "note": "非法状态"},
                {"id": 0, "status": "无法判断", "note": "id 太小的"},
                {"id": 4, "status": "无法判断", "note": "id 越界"},
                {"id": "x", "status": "无法判断", "note": "id 非数字"},
                "not a dict",
            ],
            "open_questions": ["仍需确认"],
        }
        result, _ = self.run_analyze(payload)

        # 只保留 LLM 给出的合法 id；缺失的 id 不在这一层补齐
        self.assertEqual([g.id for g in result.gaps], [3, 2])
        self.assertEqual(result.gaps[0].note, "ok")
        self.assertEqual(result.gaps[1].note, "字符串 id")
        warnings_text = "\n".join(result.warnings)
        self.assertIn("重复", warnings_text)
        self.assertIn("status 非法", warnings_text)
        self.assertIn("id 非法", warnings_text)
        self.assertIn("不是对象", warnings_text)
        self.assertEqual(result.open_questions, ["仍需确认"])

    def test_bad_gap_confidence_defaults_to_possible(self) -> None:
        payload = {
            "gaps": [
                {"id": 1, "status": "无法判断", "confidence": "大概率", "note": "n"},
                {"id": 2, "status": " 未实现 ", "confidence": "可能", "note": "n"},
            ]
        }
        result, _ = self.run_analyze(payload)
        by_id = {g.id: g for g in result.gaps}
        self.assertEqual(by_id[1].confidence, "可能")
        self.assertTrue(any("id=1" in w and "confidence" in w for w in result.warnings))
        self.assertEqual(result.gaps[1].status, "未实现")

    def test_findings_validation_location_and_description_truncation(self) -> None:
        payload = {
            "findings": [
                {
                    "lens": "gap",
                    "confidence": "可能",
                    "location": "not-a-ref",
                    "evidence_refs": ["config.yaml:1", "app/a.py:2"],
                    "description": "长" * 1200,
                },
                {
                    "lens": "form",
                    "confidence": "确定",
                    "location": "测试日志:第12行",
                    "evidence_refs": ["app/a.py:1"],
                    "description": "  trimmed  ",
                },
                {
                    "lens": "carrier",
                    "confidence": "可能",
                    "location": "app/a.py:2",
                    "evidence_refs": "app/a.py:2",
                    "description": "evidence_refs 非列表但 location 可用",
                },
                {
                    "lens": "unknown",
                    "confidence": "可能",
                    "location": "app/a.py:1",
                    "evidence_refs": ["app/a.py:1"],
                    "description": "非法 lens",
                },
                {
                    "lens": "form",
                    "confidence": "很确定",
                    "location": "app/a.py:1",
                    "evidence_refs": ["app/a.py:1"],
                    "description": "非法 confidence",
                },
                {
                    "lens": "form",
                    "confidence": "确定",
                    "location": "app/a.py:1",
                    "evidence_refs": ["app/a.py:1"],
                    "description": "   ",
                },
                {
                    "lens": "gap",
                    "confidence": "可能",
                    "location": "bad-location",
                    "evidence_refs": [],
                    "description": "没有任何有效证据",
                },
                "string finding",
            ],
            "open_questions": ["仍需确认"],
        }
        result, _ = self.run_analyze(payload)
        # dropped_findings 只统计无有效证据的发现；格式无效的发现记在 warnings
        self.assertEqual(result.dropped_findings, 1)
        self.assertEqual(len(result.findings), 3)

        first, second, third = result.findings
        # location 非法时改用首个有效引用；description 截断到 1000 字
        self.assertEqual(first.location, "config.yaml:1")
        self.assertEqual(first.evidence_refs, ["config.yaml:1", "app/a.py:2"])
        self.assertEqual(len(first.description), 1000)

        self.assertEqual(second.location, "测试日志:第12行")
        self.assertEqual(second.evidence_refs, ["app/a.py:1"])
        self.assertEqual(second.description, "trimmed")

        self.assertEqual(third.location, "app/a.py:2")
        self.assertEqual(third.evidence_refs, ["app/a.py:2"])

        warnings_text = "\n".join(result.warnings)
        self.assertIn("location 非法", warnings_text)
        self.assertIn("lens 非法", warnings_text)
        self.assertIn("confidence 非法", warnings_text)
        self.assertIn("description 为空", warnings_text)
        self.assertIn("不是对象", warnings_text)
        self.assertIn("丢弃 4 条格式无效的 LLM 发现", warnings_text)
        self.assertIn("丢弃 1 条缺少有效证据引用的 LLM 发现", warnings_text)

    def test_open_questions_and_next_steps_caps_and_truncation(self) -> None:
        long_question = "问" * 600
        long_step = "步骤" * 400
        payload = {
            "open_questions": [long_question, "   ", 123, ""]
            + [f"问题{i}" for i in range(1, 12)],
            "next_steps": [
                {"text": long_step, "kind": "test"},
                {"text": "  ", "kind": "fix"},
                {"text": "步骤A", "kind": "verify"},
                {"text": "步骤B"},
                {"text": "步骤C", "kind": "FIX"},
                123,
                "字符串步骤1",
                "字符串步骤2",
                "字符串步骤3",
                "字符串步骤4",
                "字符串步骤5",
            ],
        }
        result, _ = self.run_analyze(payload)

        self.assertEqual(len(result.open_questions), 8)
        self.assertEqual(len(result.open_questions[0]), 500)
        self.assertEqual(result.open_questions[1:], [f"问题{i}" for i in range(1, 8)])

        self.assertEqual(len(result.next_steps), 8)
        self.assertEqual(len(result.next_steps[0].text), 500)
        self.assertEqual(
            [s.text for s in result.next_steps[1:]],
            ["步骤A", "步骤B", "步骤C", "字符串步骤1", "字符串步骤2", "字符串步骤3", "字符串步骤4"],
        )
        self.assertEqual(
            [s.kind for s in result.next_steps],
            ["test", "verify", "fix", "fix", "fix", "fix", "fix", "fix"],
        )
        self.assertTrue(all(s.source == "llm" for s in result.next_steps))

        warnings_text = "\n".join(result.warnings)
        self.assertIn("open_questions 超过 8 条", warnings_text)
        self.assertIn("非字符串", warnings_text)
        self.assertIn("next_steps 超过 8 条", warnings_text)
        self.assertIn("kind 非法", warnings_text)
        self.assertIn("类型不支持", warnings_text)
        self.assertIn("缺少 text", warnings_text)

    def test_conclusion_validation(self) -> None:
        # 部分字段合法：其余用模型默认值
        result, _ = self.run_analyze(
            {"conclusion": {"result_equivalence": "✓", "result_note": "有测试覆盖"}}
        )
        self.assertIsNotNone(result.conclusion)
        self.assertEqual(result.conclusion.result_equivalence, "✓")
        self.assertEqual(result.conclusion.result_note, "有测试覆盖")
        self.assertEqual(result.conclusion.process_equivalence, "?")
        self.assertEqual(result.conclusion.ship, "?")

        # 非法枚举值按 ? 处理，并保留 note、记录警告
        result, _ = self.run_analyze(
            {
                "conclusion": {
                    "result_equivalence": "通过",
                    "result_note": "a",
                    "process_equivalence": "✓",
                    "process_note": "b",
                    "ship": "上线",
                    "ship_note": "c",
                }
            }
        )
        self.assertIsNotNone(result.conclusion)
        self.assertEqual(result.conclusion.result_equivalence, "?")
        self.assertEqual(result.conclusion.process_equivalence, "✓")
        self.assertEqual(result.conclusion.ship, "?")
        self.assertEqual(
            (
                result.conclusion.result_note,
                result.conclusion.process_note,
                result.conclusion.ship_note,
            ),
            ("a", "b", "c"),
        )
        warnings_text = "\n".join(result.warnings)
        self.assertIn("conclusion.result_equivalence 值非法", warnings_text)
        self.assertIn("conclusion.ship 值非法", warnings_text)

        # 整体不合法 → None，不算错误，只要还有别的内容
        for bad in (
            "可以上线",
            ["可以"],
            123,
            {},
            {"foo": "bar"},
            {"result_equivalence": "maybe"},
            {"result_note": "只有说明没有判定", "ship_note": "x"},
        ):
            with self.subTest(bad=bad):
                result, _ = self.run_analyze({"conclusion": bad, "open_questions": ["q"]})
                self.assertIsNone(result.conclusion)
                self.assertEqual(result.open_questions, ["q"])
                self.assertTrue(any("conclusion" in w for w in result.warnings))

    def test_all_empty_raises_llm_error(self) -> None:
        payloads: list[Any] = [
            {},
            {
                "gaps": [],
                "findings": [],
                "open_questions": [],
                "next_steps": [],
                "conclusion": None,
            },
            {
                "gaps": "not-list",
                "findings": 1,
                "open_questions": {"q": 1},
                "next_steps": "x",
                "conclusion": "可以",
            },
            {
                "findings": [
                    {
                        "lens": "gap",
                        "confidence": "可能",
                        "location": "",
                        "evidence_refs": ["app/a.py:99"],
                        "description": "无证据",
                    }
                ],
                "conclusion": {},
            },
            {"gaps": [{"id": 99, "status": "已实现", "evidence_refs": ["app/a.py:2"]}]},
            {"conclusion": {"foo": "bar"}},
            {"open_questions": ["   ", 123]},
            {"next_steps": [{"text": ""}, {"text": "   "}]},
        ]
        for payload in payloads:
            with self.subTest(payload=payload):
                client, _ = analyze_client(payload)
                with self.assertRaises(LLMError) as ctx:
                    analyze(client, self.request, self.changeset, self.rule)
                self.assertIn("不含可用内容", str(ctx.exception))

    def test_implemented_gap_with_only_claim_log_ref_degrades(self) -> None:
        self.rule.carrier.test_log = parse_test_log("所有测试通过\n")
        payload = {
            "gaps": [
                {
                    "id": 1,
                    "status": "已实现",
                    "confidence": "确定",
                    "evidence_refs": ["测试日志:第1行"],
                    "note": "据说通过了",
                },
                {
                    "id": 3,
                    "status": "已实现",
                    "confidence": "确定",
                    "evidence_refs": ["app/a.py:2"],
                    "note": "有代码证据",
                },
            ]
        }
        result, _ = self.run_analyze(payload)
        by_id = {g.id: g for g in result.gaps}
        self.assertEqual(by_id[1].status, "无法判断")
        self.assertEqual(by_id[1].confidence, "未验证")
        self.assertEqual(by_id[1].evidence_refs, [])
        self.assertIn("LLM 未给出有效证据定位", by_id[1].note)
        self.assertEqual(by_id[3].status, "已实现")
        warnings_text = "\n".join(result.warnings)
        self.assertIn("过滤了 1 条无效证据引用", warnings_text)
        self.assertIn("降级", warnings_text)

    def test_omitted_diff_file_refs_rejected_by_analyze(self) -> None:
        files, form_files = _many_files(2000)
        self.changeset.files = files
        self.rule.form.files = form_files
        self.rule.form.file_count = len(files)
        _, user = build_prompt(self.request, self.changeset, self.rule)
        payload = json.loads(user)
        shown = {entry["path"] for entry in payload["available_refs"]["changed_files"]}
        self.assertTrue(shown)
        omitted = next(f.path for f in files if f.path not in shown)
        shown_path = next(iter(sorted(shown)))

        # allowed_paths 为 None 时保持兼容；传入实际展示集合后未展示文件被拒绝
        self.assertTrue(is_valid_ref(f"{omitted}:1", self.changeset, self.rule))
        self.assertFalse(is_valid_ref(f"{omitted}:1", self.changeset, self.rule, shown))
        self.assertTrue(is_valid_ref(f"{shown_path}:1", self.changeset, self.rule, shown))

        llm_payload = {
            "gaps": [
                {
                    "id": 1,
                    "status": "已实现",
                    "confidence": "确定",
                    "evidence_refs": [f"{omitted}:1"],
                    "note": "引用未展示文件",
                }
            ],
            "findings": [
                {
                    "lens": "gap",
                    "confidence": "确定",
                    "location": f"{omitted}:1",
                    "evidence_refs": [f"{omitted}:1"],
                    "description": "引用未展示文件",
                }
            ],
        }
        result, _ = self.run_analyze(llm_payload)
        by_id = {g.id: g for g in result.gaps}
        self.assertEqual(by_id[1].status, "无法判断")
        self.assertEqual(result.findings, [])
        self.assertEqual(result.dropped_findings, 1)

    def test_whole_json_with_fence_inside_string_wins(self) -> None:
        payload = {
            "open_questions": ['回答里含 ```json {"gaps": []} ``` 字样'],
            "conclusion": {"result_equivalence": "?", "ship": "?"},
        }
        result, _ = self.run_analyze(payload)
        self.assertEqual(result.open_questions, ['回答里含 ```json {"gaps": []} ``` 字样'])
        self.assertIsNotNone(result.conclusion)
        self.assertEqual(result.conclusion.ship, "?")

    def test_json_extraction_prefers_complete_candidates(self) -> None:
        real = {
            "open_questions": ["真实问题"],
            "next_steps": [{"text": "真实步骤", "kind": "verify"}],
            "conclusion": {"result_equivalence": "?", "ship": "?"},
        }
        real_text = json.dumps(real, ensure_ascii=False)
        example_json = json.dumps({"gaps": [{"id": 1, "status": "无法判断"}]}, ensure_ascii=False)
        variants = {
            "fence_example_before_real_fence": (
                f"格式示例：\n```json\n{example_json}\n```\n真实答案：\n```json\n{real_text}\n```\n"
            ),
            "fence_example_before_bare_real": (
                f"示例 ```json\n{example_json}\n``` 之后是 {real_text}"
            ),
            "prose_braces_before_real": f"结果 {{见下}}: {real_text}",
            "real_before_example_fence": f"{real_text}\n示例：\n```json\n{example_json}\n```\n",
            "strict_json_with_whitespace": f"\n  {real_text}\n  ",
        }
        for name, raw in variants.items():
            with self.subTest(variant=name):
                result, _ = self.run_analyze(raw)
                self.assertEqual(result.open_questions, ["真实问题"])
                self.assertIsNotNone(result.conclusion)
                self.assertEqual(result.conclusion.ship, "?")

        # 期望键数量相同时，取靠后的出现位置
        tie = '{"open_questions": ["旧答案"]} 然后 {"open_questions": ["新答案"]}'
        result, _ = self.run_analyze(tie)
        self.assertEqual(result.open_questions, ["新答案"])

    def test_deeply_nested_response_raises_llm_error(self) -> None:
        raws = [
            "[" * 1500 + "]" * 1500,
            '{"a":' * 1500 + "1" + "}" * 1500,
        ]
        for raw in raws:
            with self.subTest(size=len(raw)):
                client, _ = analyze_client(raw)
                with self.assertRaises(LLMError):
                    analyze(client, self.request, self.changeset, self.rule)

    def test_huge_numeric_tokens_do_not_escape_as_non_llm_error(self) -> None:
        huge = "9" * 5000
        payload = {
            "gaps": [
                {
                    "id": huge,
                    "status": "已实现",
                    "confidence": "确定",
                    "evidence_refs": ["app/a.py:2"],
                }
            ],
            "findings": [
                {
                    "lens": "gap",
                    "confidence": "可能",
                    "location": f"app/a.py:{huge}",
                    "evidence_refs": [f"app/a.py:{huge}"],
                    "description": "超长行号",
                }
            ],
            "open_questions": ["仍需确认"],
        }
        result, _ = self.run_analyze(payload)
        self.assertEqual(result.gaps, [])
        self.assertEqual(result.findings, [])
        self.assertEqual(result.dropped_findings, 1)
        self.assertEqual(result.open_questions, ["仍需确认"])
        warnings_text = "\n".join(result.warnings)
        self.assertIn("id 非法", warnings_text)
        self.assertIn("过滤了 1 条无效证据引用", warnings_text)

        raw_numeric = '{"gaps": [{"id": ' + huge + "}]}"
        client, _ = analyze_client(raw_numeric)
        with self.assertRaises(LLMError):
            analyze(client, self.request, self.changeset, self.rule)

    def test_isolated_surrogates_are_cleaned_before_result(self) -> None:
        payload = {
            "gaps": [
                {
                    "id": 1,
                    "status": "已实现",
                    "confidence": "确定",
                    "evidence_refs": ["app/a.py:2"],
                    "note": "说明\ud800缺口",
                }
            ],
            "findings": [
                {
                    "lens": "gap",
                    "confidence": "可能",
                    "location": "app/a.py:2",
                    "evidence_refs": ["app/a.py:2"],
                    "description": "发现\ud800描述",
                }
            ],
            "open_questions": ["问题\ud800"],
            "next_steps": [{"text": "步骤\ud800", "kind": "fix"}],
            "conclusion": {
                "result_equivalence": "?",
                "result_note": "结果\ud800",
                "process_equivalence": "?",
                "process_note": "过程\ud800",
                "ship": "?",
                "ship_note": "上线\ud800",
            },
        }
        raw = json.dumps(payload, ensure_ascii=True)
        result, _ = self.run_analyze(raw)
        self.assertEqual(result.gaps[0].note, "说明?缺口")
        self.assertEqual(result.findings[0].description, "发现?描述")
        self.assertEqual(result.open_questions, ["问题?"])
        self.assertEqual(result.next_steps[0].text, "步骤?")
        self.assertEqual(result.conclusion.result_note, "结果?")
        self.assertEqual(result.conclusion.process_note, "过程?")
        self.assertEqual(result.conclusion.ship_note, "上线?")
        dumped = result.model_dump_json()
        self.assertNotIn("\\ud800", dumped)
        self.assertNotIn("\ud800", dumped)

    def test_oversized_response_raises_llm_error(self) -> None:
        client, _ = analyze_client("x" * 2_000_001)
        with self.assertRaises(LLMError) as ctx:
            analyze(client, self.request, self.changeset, self.rule)
        self.assertIn("过长", str(ctx.exception))

    def test_llm_http_error_propagates_from_analyze(self) -> None:
        client = LLMClient(
            make_settings(),
            transport=MockTransport(lambda request: make_response(503, text="unavailable")),
        )
        with self.assertRaises(LLMError) as ctx:
            analyze(client, self.request, self.changeset, self.rule)
        self.assertIn("HTTP 503", str(ctx.exception))

    def test_openai_provider_end_to_end(self) -> None:
        payload = {
            "open_questions": ["OpenAI 路径是否可用？"],
            "conclusion": {"result_equivalence": "?", "ship": "?"},
        }
        result, captured = self.run_analyze(payload, provider="openai")
        self.assertEqual(result.open_questions, ["OpenAI 路径是否可用？"])
        self.assertIsNotNone(result.conclusion)
        self.assertEqual(len(captured), 1)
        messages = captured[0]["messages"]
        self.assertEqual([m["role"] for m in messages], ["system", "user"])
        self.assertIn("不得编造", messages[0]["content"])
        self.assertEqual(
            json.loads(messages[1]["content"])["requirements"][0]["text"], "新增登录接口"
        )


if __name__ == "__main__":
    unittest.main()

