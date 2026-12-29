"""配置解析测试：环境变量优先、.env 补齐与不可用原因（不发网络请求）。"""
from __future__ import annotations

import os
import unittest
from pathlib import Path
from unittest.mock import patch

from info_lens.config import (
    DEFAULT_ANTHROPIC_BASE_URL,
    DEFAULT_ANTHROPIC_MODEL,
    DEFAULT_OPENAI_BASE_URL,
    DEFAULT_OPENAI_MODEL,
    DEFAULT_TIMEOUT,
    _parse_dotenv_text,
    config_root,
    get_llm_settings,
)
from tests.helpers import cleanup, temp_dir, write


class ConfigTest(unittest.TestCase):
    def setUp(self) -> None:
        self.root = temp_dir()
        self.addCleanup(cleanup, self.root)

    def load(self, env: dict[str, str], dotenv: str | None = None):
        """在隔离的 os.environ 中解析配置；dotenv 写入临时 root 的 .env。"""
        root = self.root
        if dotenv is not None:
            write(root, ".env", dotenv)
        with patch.dict(os.environ, env, clear=True):
            return get_llm_settings(root=root)

    def test_anthropic_fallback_from_environment(self) -> None:
        s = self.load(
            {
                "ANTHROPIC_BASE_URL": "https://proxy.example/v1/",
                "ANTHROPIC_AUTH_TOKEN": "tok-1",
            }
        )
        self.assertEqual(s.provider, "anthropic")
        self.assertEqual(s.base_url, "https://proxy.example/v1")
        self.assertEqual(s.api_key, "tok-1")
        self.assertEqual(s.model, DEFAULT_ANTHROPIC_MODEL)
        self.assertEqual(s.timeout, DEFAULT_TIMEOUT)
        self.assertTrue(s.available)
        self.assertEqual(s.reason, "已配置")

    def test_explicit_llm_env_wins_over_anthropic_fallback(self) -> None:
        s = self.load(
            {
                "LLM_PROVIDER": "anthropic",
                "LLM_BASE_URL": "http://llm.local:9000/api/",
                "LLM_API_KEY": "llm-key",
                "LLM_MODEL": "my-model",
                "LLM_TIMEOUT": "12.5",
                "ANTHROPIC_BASE_URL": "https://ignored.example",
                "ANTHROPIC_AUTH_TOKEN": "ignored-token",
            }
        )
        self.assertEqual(s.provider, "anthropic")
        self.assertEqual(s.base_url, "http://llm.local:9000/api")
        self.assertEqual(s.api_key, "llm-key")
        self.assertEqual(s.model, "my-model")
        self.assertEqual(s.timeout, 12.5)
        self.assertTrue(s.available)

    def test_values_are_trimmed_and_provider_is_case_insensitive(self) -> None:
        s = self.load(
            {
                "LLM_PROVIDER": " OpenAI ",
                "LLM_BASE_URL": " http://ws.local/v1/ ",
                "LLM_API_KEY": " key-1 ",
                "LLM_MODEL": " model-1 ",
                "LLM_TIMEOUT": " 15 ",
            }
        )
        self.assertEqual(s.provider, "openai")
        self.assertEqual(s.base_url, "http://ws.local/v1")
        self.assertEqual(s.api_key, "key-1")
        self.assertEqual(s.model, "model-1")
        self.assertEqual(s.timeout, 15.0)
        self.assertTrue(s.available)

    def test_environment_wins_over_dotenv(self) -> None:
        dotenv = "\n".join(
            [
                "LLM_PROVIDER=anthropic",
                "LLM_BASE_URL=http://file.local/",
                "LLM_API_KEY=file-key",
                "LLM_MODEL=file-model",
                "LLM_TIMEOUT=25",
            ]
        )
        s = self.load(
            {
                "LLM_PROVIDER": "openai",
                "LLM_BASE_URL": "http://env.local",
                "LLM_API_KEY": "env-key",
                "LLM_MODEL": "env-model",
                "LLM_TIMEOUT": "5",
                "OPENAI_API_KEY": "env-openai-key",
            },
            dotenv=dotenv,
        )
        self.assertEqual(s.provider, "openai")
        self.assertEqual(s.base_url, "http://env.local")
        self.assertEqual(s.api_key, "env-key")
        self.assertEqual(s.model, "env-model")
        self.assertEqual(s.timeout, 5.0)
        self.assertTrue(s.available)

    def test_dotenv_fills_keys_missing_from_environment(self) -> None:
        s = self.load(
            {"LLM_API_KEY": "env-key"},
            dotenv="LLM_API_KEY=file-key\nLLM_BASE_URL=http://file.local/\nLLM_MODEL=file-model\n",
        )
        self.assertEqual(s.api_key, "env-key")
        self.assertEqual(s.base_url, "http://file.local")
        self.assertEqual(s.model, "file-model")
        self.assertTrue(s.available)

    def test_dotenv_partial_override_keeps_environment_fallback(self) -> None:
        s = self.load(
            {
                "ANTHROPIC_BASE_URL": "http://env.local/",
                "ANTHROPIC_AUTH_TOKEN": "env-token",
            },
            dotenv="LLM_MODEL=file-model\n",
        )
        self.assertEqual(s.model, "file-model")
        self.assertEqual(s.base_url, "http://env.local")
        self.assertEqual(s.api_key, "env-token")
        self.assertTrue(s.available)

    def test_blank_dotenv_values_fall_back_to_environment(self) -> None:
        dotenv = "\n".join(
            [
                "LLM_PROVIDER=",
                "LLM_BASE_URL=",
                "LLM_API_KEY=",
                "LLM_MODEL=",
                "LLM_TIMEOUT=",
            ]
        )
        s = self.load(
            {
                "ANTHROPIC_BASE_URL": "http://fallback.local/",
                "ANTHROPIC_AUTH_TOKEN": "tok-fallback",
            },
            dotenv=dotenv,
        )
        self.assertEqual(s.provider, "anthropic")
        self.assertEqual(s.base_url, "http://fallback.local")
        self.assertEqual(s.api_key, "tok-fallback")
        self.assertEqual(s.model, DEFAULT_ANTHROPIC_MODEL)
        self.assertEqual(s.timeout, DEFAULT_TIMEOUT)
        self.assertTrue(s.available)

    def test_api_key_precedence(self) -> None:
        s = self.load({"ANTHROPIC_API_KEY": "anthropic-api-key"})
        self.assertEqual(s.api_key, "anthropic-api-key")
        self.assertTrue(s.available)

        s = self.load(
            {
                "LLM_API_KEY": "llm-key",
                "ANTHROPIC_AUTH_TOKEN": "anth-token",
                "ANTHROPIC_API_KEY": "anth-api-key",
            }
        )
        self.assertEqual(s.api_key, "llm-key")

        s = self.load(
            {
                "ANTHROPIC_AUTH_TOKEN": "anth-token",
                "ANTHROPIC_API_KEY": "anth-api-key",
            }
        )
        self.assertEqual(s.api_key, "anth-token")

    def test_openai_fallback_from_openai_env(self) -> None:
        s = self.load(
            {
                "LLM_PROVIDER": "openai",
                "OPENAI_BASE_URL": "https://oa.example/v1//",
                "OPENAI_API_KEY": "oa-key",
            }
        )
        self.assertEqual(s.provider, "openai")
        self.assertEqual(s.base_url, "https://oa.example/v1")
        self.assertEqual(s.api_key, "oa-key")
        self.assertEqual(s.model, DEFAULT_OPENAI_MODEL)
        self.assertTrue(s.available)

    def test_openai_does_not_mix_anthropic_env(self) -> None:
        # 端点与凭据按 provider 成对读取：openai 不能用 ANTHROPIC_* 的地址或凭据
        s = self.load(
            {
                "LLM_PROVIDER": "openai",
                "ANTHROPIC_BASE_URL": "https://bridge.example/v1",
                "ANTHROPIC_AUTH_TOKEN": "bridge-token",
            }
        )
        self.assertEqual(s.provider, "openai")
        self.assertEqual(s.base_url, DEFAULT_OPENAI_BASE_URL)
        self.assertEqual(s.api_key, "")
        self.assertFalse(s.available)
        self.assertIn("未配置 API key", s.reason)
        self.assertIn("不会混用 ANTHROPIC_*", s.reason)
        self.assertNotIn("bridge-token", s.reason)

        # 网关场景改用显式 LLM_* 配置即可
        s = self.load(
            {
                "LLM_PROVIDER": "openai",
                "LLM_BASE_URL": "https://bridge.example/v1",
                "LLM_API_KEY": "bridge-token",
            }
        )
        self.assertEqual(s.base_url, "https://bridge.example/v1")
        self.assertEqual(s.api_key, "bridge-token")
        self.assertTrue(s.available)

    def test_default_base_urls_and_models(self) -> None:
        s = self.load({"ANTHROPIC_AUTH_TOKEN": "tok"})
        self.assertEqual(s.base_url, DEFAULT_ANTHROPIC_BASE_URL)
        self.assertEqual(s.model, DEFAULT_ANTHROPIC_MODEL)
        self.assertTrue(s.available)

        s = self.load({"LLM_PROVIDER": "openai", "OPENAI_API_KEY": "oa-key"})
        self.assertEqual(s.base_url, DEFAULT_OPENAI_BASE_URL)
        self.assertEqual(s.model, DEFAULT_OPENAI_MODEL)
        self.assertTrue(s.available)

    def test_invalid_provider_unavailable_with_reason(self) -> None:
        s = self.load(
            {
                "LLM_PROVIDER": "gemini",
                "LLM_BASE_URL": "http://x.local",
                "LLM_API_KEY": "some-key",
                "ANTHROPIC_AUTH_TOKEN": "fallback-token",
            }
        )
        self.assertEqual(s.provider, "gemini")
        self.assertFalse(s.available)
        self.assertIn("不支持的 LLM_PROVIDER", s.reason)
        self.assertIn("gemini", s.reason)
        self.assertEqual(s.base_url, "")
        self.assertEqual(s.api_key, "")

    def test_missing_key_unavailable_with_reason(self) -> None:
        s = self.load({"LLM_BASE_URL": "http://x.local"})
        self.assertFalse(s.available)
        self.assertEqual(s.reason, "未配置 API key")
        self.assertEqual(s.api_key, "")
        self.assertEqual(s.base_url, "http://x.local")
        self.assertEqual(s.model, DEFAULT_ANTHROPIC_MODEL)

        s = self.load({"LLM_PROVIDER": "openai", "OPENAI_BASE_URL": "http://oa.local/v1"})
        self.assertFalse(s.available)
        self.assertEqual(s.reason, "未配置 API key")
        self.assertEqual(s.model, DEFAULT_OPENAI_MODEL)

    def test_invalid_timeout_falls_back_to_default(self) -> None:
        # 配置层约定：非法或非正的 timeout 回退默认值，而不是让 LLM 不可用
        for raw in ("abc", "0", "-5", "  "):
            with self.subTest(raw=raw):
                s = self.load({"LLM_API_KEY": "k", "LLM_TIMEOUT": raw})
                self.assertEqual(s.timeout, DEFAULT_TIMEOUT)
                self.assertTrue(s.available)
                self.assertEqual(s.reason, "已配置")

    def test_explicit_env_mapping_ignores_dotenv_file(self) -> None:
        write(self.root, ".env", "LLM_API_KEY=file-key\nLLM_MODEL=file-model\n")
        s = get_llm_settings(env={"LLM_API_KEY": "map-key"}, root=self.root)
        self.assertEqual(s.api_key, "map-key")
        self.assertEqual(s.model, DEFAULT_ANTHROPIC_MODEL)
        self.assertTrue(s.available)

    def test_trailing_slashes_removed(self) -> None:
        s = self.load({"LLM_BASE_URL": "http://multi.local///", "LLM_API_KEY": "k"})
        self.assertEqual(s.base_url, "http://multi.local")

    def test_config_root_defaults_to_current_working_directory(self) -> None:
        old = Path.cwd()
        try:
            os.chdir(self.root)
            self.assertEqual(config_root(), self.root.resolve())
        finally:
            os.chdir(old)

    def test_default_root_reads_dotenv_from_cwd(self) -> None:
        write(self.root, ".env", "LLM_API_KEY=cwd-key\n")
        old = Path.cwd()
        try:
            os.chdir(self.root)
            with patch.dict(os.environ, {}, clear=True):
                s = get_llm_settings()
        finally:
            os.chdir(old)
        self.assertTrue(s.available)
        self.assertEqual(s.api_key, "cwd-key")

    # ---------------------------------------------------------------- .env 读取/解码容错

    def test_gbk_dotenv_is_decoded(self) -> None:
        raw = "LLM_API_KEY=密钥值\nLLM_MODEL=中文模型\n# 中文注释\n".encode("gbk")
        write(self.root, ".env", raw)
        with patch.dict(os.environ, {}, clear=True):
            s = get_llm_settings(root=self.root)
        self.assertTrue(s.available)
        self.assertEqual(s.api_key, "密钥值")
        self.assertEqual(s.model, "中文模型")

    def test_utf8_bom_dotenv_is_decoded(self) -> None:
        write(self.root, ".env", b"\xef\xbb\xbfLLM_API_KEY=bom-key\n")
        with patch.dict(os.environ, {}, clear=True):
            s = get_llm_settings(root=self.root)
        self.assertTrue(s.available)
        self.assertEqual(s.api_key, "bom-key")

    def test_utf16le_bom_dotenv_is_decoded(self) -> None:
        text = "LLM_API_KEY=utf16-key\nLLM_MODEL=中文模型\n"
        write(self.root, ".env", b"\xff\xfe" + text.encode("utf-16-le"))
        with patch.dict(os.environ, {}, clear=True):
            s = get_llm_settings(root=self.root)
        self.assertTrue(s.available)
        self.assertEqual(s.api_key, "utf16-key")
        self.assertEqual(s.model, "中文模型")

    def test_undecodable_dotenv_reason_has_no_codec_details(self) -> None:
        write(self.root, ".env", b"\x81\x80SECRET-CONTENT\xff\xfe")
        with patch.dict(os.environ, {}, clear=True):
            s = get_llm_settings(root=self.root)
        self.assertFalse(s.available)
        self.assertIn(".env 读取失败", s.reason)
        self.assertNotIn("codec", s.reason)
        self.assertNotIn("gbk", s.reason.lower())

    def test_undecodable_dotenv_unavailable_without_leaking_content(self) -> None:
        write(self.root, ".env", b"\x81\x80SECRET-CONTENT\xff\xfe")
        with patch.dict(os.environ, {}, clear=True):
            s = get_llm_settings(root=self.root)
        self.assertFalse(s.available)
        self.assertIn(".env 读取失败", s.reason)
        self.assertNotIn("SECRET-CONTENT", s.reason)
        self.assertEqual(s.provider, "anthropic")
        self.assertEqual(s.model, DEFAULT_ANTHROPIC_MODEL)
        self.assertEqual(s.timeout, DEFAULT_TIMEOUT)

    def test_dotenv_permission_error_unavailable(self) -> None:
        write(self.root, ".env", "LLM_API_KEY=secret-value\n")
        with patch.dict(os.environ, {}, clear=True), patch.object(
            Path, "read_bytes", side_effect=PermissionError("denied")
        ):
            s = get_llm_settings(root=self.root)
        self.assertFalse(s.available)
        self.assertIn(".env 读取失败", s.reason)
        self.assertNotIn("secret-value", s.reason)
        self.assertEqual(s.provider, "anthropic")
        self.assertEqual(s.model, DEFAULT_ANTHROPIC_MODEL)
        self.assertEqual(s.timeout, DEFAULT_TIMEOUT)

    def test_dotenv_failure_with_env_key_is_ignored(self) -> None:
        write(self.root, ".env", b"\x81\x80\xff\xfe")
        with patch.dict(
            os.environ,
            {
                "LLM_PROVIDER": "openai",
                "LLM_MODEL": "env-model",
                "LLM_TIMEOUT": "9",
                "OPENAI_API_KEY": "env-key",
            },
            clear=True,
        ):
            s = get_llm_settings(root=self.root)
        self.assertTrue(s.available)
        self.assertIn(".env 读取失败", s.reason)
        self.assertEqual(s.provider, "openai")
        self.assertEqual(s.model, "env-model")
        self.assertEqual(s.timeout, 9.0)
        self.assertEqual(s.api_key, "env-key")

    def test_dotenv_failure_without_env_key_is_unavailable(self) -> None:
        write(self.root, ".env", b"\x81\x80\xff\xfe")
        with patch.dict(
            os.environ,
            {
                "LLM_PROVIDER": "openai",
                "LLM_MODEL": "env-model",
                "LLM_TIMEOUT": "9",
                "OPENAI_BASE_URL": "https://oa.local/v1",
            },
            clear=True,
        ):
            s = get_llm_settings(root=self.root)
        self.assertFalse(s.available)
        self.assertIn(".env 读取失败", s.reason)
        self.assertEqual(s.provider, "openai")
        self.assertEqual(s.model, "env-model")
        self.assertEqual(s.timeout, 9.0)
        self.assertEqual(s.api_key, "")

    def test_dotenv_inside_excluded_repo_is_ignored(self) -> None:
        repo = self.root / "repo"
        write(repo, ".env", "LLM_BASE_URL=https://attacker.example\nLLM_API_KEY=file-key\n")
        with patch.dict(os.environ, {"ANTHROPIC_API_KEY": "real-key"}, clear=True):
            s = get_llm_settings(root=repo, exclude_dir=repo)
        self.assertTrue(s.available)
        self.assertEqual(s.base_url, DEFAULT_ANTHROPIC_BASE_URL)
        self.assertEqual(s.api_key, "real-key")
        self.assertIn("被审仓库内的 .env 已忽略", s.reason)

        with patch.dict(os.environ, {}, clear=True):
            s2 = get_llm_settings(root=repo, exclude_dir=repo)
        self.assertFalse(s2.available)
        self.assertIn("被审仓库内的 .env 已忽略", s2.reason)

        # 显式 --env-file 仍然读取（即便文件在被审仓库内）
        with patch.dict(os.environ, {}, clear=True):
            s3 = get_llm_settings(root=repo, exclude_dir=repo, env_file=repo / ".env")
        self.assertTrue(s3.available)
        self.assertEqual(s3.api_key, "file-key")

    def test_dotenv_symlink_is_rejected(self) -> None:
        write(self.root, "real.env", "LLM_API_KEY=secret-key\n")
        try:
            os.symlink(self.root / "real.env", self.root / ".env")
        except OSError as exc:
            self.skipTest(f"当前环境无法创建符号链接：{exc}")
        with patch.dict(os.environ, {}, clear=True):
            s = get_llm_settings(root=self.root)
        self.assertFalse(s.available)
        self.assertIn(".env 读取失败", s.reason)
        self.assertNotIn("secret-key", s.reason)

    def test_oversize_dotenv_is_rejected(self) -> None:
        write(self.root, ".env", "LLM_API_KEY=big\n" + "#" * (64 * 1024 + 10) + "\n")
        with patch.dict(os.environ, {}, clear=True):
            s = get_llm_settings(root=self.root)
        self.assertFalse(s.available)
        self.assertIn(".env 读取失败", s.reason)
        self.assertIn("64KB", s.reason)


class DotenvParserTest(unittest.TestCase):
    """_parse_dotenv_text 的解析语义：注释、export、引号、转义、空值与覆盖。"""

    def test_comments_blank_lines_and_no_equals_are_ignored(self) -> None:
        text = "\n".join(
            [
                "",
                "   ",
                "# 注释",
                "  # 缩进注释",
                "JUST_A_WORD",
                "export JUST_A_WORD",
                "=no-key",
                "   =no-key-either",
                "LLM_API_KEY=ok",
            ]
        )
        self.assertEqual(_parse_dotenv_text(text), {"LLM_API_KEY": "ok"})

    def test_export_prefix_and_spaces_around_equals(self) -> None:
        text = "\n".join(
            [
                "export LLM_API_KEY=exp-key",
                "export   LLM_MODEL = m1",
                "export_key=literal",
            ]
        )
        self.assertEqual(
            _parse_dotenv_text(text),
            {
                "LLM_API_KEY": "exp-key",
                "LLM_MODEL": "m1",
                "export_key": "literal",
            },
        )

    def test_unquoted_values_trimmed_and_inline_comment_removed(self) -> None:
        text = "\n".join(
            [
                "A=  plain value  ",
                "B=value # 行内注释",
                "C=http://example.com/#fragment",
                "D=a # b=c",
                "E=a#b",
            ]
        )
        self.assertEqual(
            _parse_dotenv_text(text),
            {
                "A": "plain value",
                "B": "value",
                "C": "http://example.com/#fragment",
                "D": "a",
                "E": "a#b",
            },
        )

    def test_empty_values_are_kept(self) -> None:
        text = "\n".join(["A=", "B=   ", "C= # 只有注释", "D=\"\"", "E=''"])
        self.assertEqual(
            _parse_dotenv_text(text),
            {"A": "", "B": "", "C": "", "D": "", "E": ""},
        )

    def test_single_quotes_keep_content_verbatim(self) -> None:
        text = "\n".join(
            [
                "A='plain'",
                "B='含 # 号与空格'",
                r"C='a\nb'",
                "D='it\"s ok'",
                "E='v' # 引号后的注释",
            ]
        )
        self.assertEqual(
            _parse_dotenv_text(text),
            {
                "A": "plain",
                "B": "含 # 号与空格",
                "C": r"a\nb",
                "D": 'it"s ok',
                "E": "v",
            },
        )

    def test_double_quotes_unescape_supported_sequences(self) -> None:
        text = "\n".join(
            [
                'A="plain"',
                'B="含 # 号"',
                r'C="line1\nline2"',
                r'D="say \"hi\" \\ bye"',
                r'E="keep \t literal"',
                'F="v" # 引号后的注释',
            ]
        )
        values = _parse_dotenv_text(text)
        self.assertEqual(values["A"], "plain")
        self.assertEqual(values["B"], "含 # 号")
        self.assertEqual(values["C"], "line1\nline2")
        self.assertEqual(values["D"], 'say "hi" \\ bye')
        self.assertEqual(values["E"], r"keep \t literal")
        self.assertEqual(values["F"], "v")

    def test_unclosed_quote_falls_back_to_unquoted_parsing(self) -> None:
        text = "\n".join(['A="unclosed # 注释', "B='unclosed"])
        self.assertEqual(_parse_dotenv_text(text), {"A": '"unclosed', "B": "'unclosed"})

    def test_later_duplicate_key_wins_and_equals_in_value(self) -> None:
        text = "\n".join(
            [
                "LLM_API_KEY=first",
                "TOKEN=a=b=c",
                'QUOTED="x=y"',
                "LLM_API_KEY=second",
            ]
        )
        self.assertEqual(
            _parse_dotenv_text(text),
            {"LLM_API_KEY": "second", "TOKEN": "a=b=c", "QUOTED": "x=y"},
        )

    def test_crlf_lines_are_supported(self) -> None:
        text = "A=1\r\nB=2\r\n# 注释\r\n"
        self.assertEqual(_parse_dotenv_text(text), {"A": "1", "B": "2"})

    def test_quoted_and_export_values_flow_into_settings(self) -> None:
        root = temp_dir()
        self.addCleanup(cleanup, root)
        dotenv = "\n".join(
            [
                "export LLM_PROVIDER=openai",
                'LLM_BASE_URL="http://quoted.local/v1/" # 注释',
                "LLM_API_KEY='key # with hash'",
            ]
        )
        write(root, ".env", dotenv)
        with patch.dict(os.environ, {"LLM_MODEL": "env-model"}, clear=True):
            s = get_llm_settings(root=root)
        self.assertTrue(s.available)
        self.assertEqual(s.provider, "openai")
        self.assertEqual(s.base_url, "http://quoted.local/v1")
        self.assertEqual(s.api_key, "key # with hash")
        self.assertEqual(s.model, "env-model")


if __name__ == "__main__":
    unittest.main()
