"""info_lens/cli.py 测试：参数与输入来源、退出码、默认规则层、LLM 开关与降级、摘要格式与上限、脚本方式运行。"""
from __future__ import annotations

import contextlib
import io
import json
import os
import re
import subprocess
import sys
import unittest
from pathlib import Path
from unittest.mock import patch

from info_lens import cli, llm
from info_lens.config import DEFAULT_ANTHROPIC_MODEL
from info_lens.models import Conclusion, LLMAnalysis
from tests.helpers import (
    available_settings,
    cleanup,
    commit_all,
    init_repo,
    temp_dir,
    write,
)

REQUIREMENTS = "新增 farewell 函数\n问候语改为 hello"

TEST_LOG = (
    "测试全部通过\n"
    "tests/test_app.py::test_greet PASSED\n"
    "FAILED tests/test_app.py::test_bye - AssertionError: boom\n"
    "=========================== short test summary info ============================\n"
    "========================= 1 failed, 1 passed in 0.05s ==========================\n"
)


def _run_cli(argv: list[str], stdin_text: str | None = None) -> tuple[int, str, str]:
    """捕获 cli.main(argv) 的返回码与 stdout / stderr；stdin_text 非空时替换 sys.stdin。"""
    out = io.StringIO()
    err = io.StringIO()
    with contextlib.ExitStack() as stack:
        if stdin_text is not None:
            stack.enter_context(patch("sys.stdin", new=io.StringIO(stdin_text)))
        stack.enter_context(contextlib.redirect_stdout(out))
        stack.enter_context(contextlib.redirect_stderr(err))
        code = cli.main(argv)
    return code, out.getvalue(), err.getvalue()


def _working_repo(path: Path) -> Path:
    """临时仓库：一次提交 + 已跟踪代码改动 + 未跟踪新文件。"""
    repo = init_repo(path)
    write(repo, "app.py", "def greet(name):\n    return 'hi ' + name\n")
    write(repo, "tests/test_app.py", "import unittest\n")
    commit_all(repo, "init")
    write(
        repo,
        "app.py",
        "def greet(name):\n    return 'hello ' + name\n\n"
        "def farewell(name):\n    return 'bye ' + name\n",
    )
    write(repo, "new_module.py", "def helper():\n    return 42\n")
    return repo


class CliTestCase(unittest.TestCase):
    def setUp(self):
        self.root = temp_dir()
        self.addCleanup(cleanup, self.root)
        self.repo = _working_repo(self.root / "repo")
        self.reports = self.root / "reports"

    def _argv(self, *extra: str, mode: str = "summary") -> list[str]:
        return [
            "--repo",
            str(self.repo),
            "--requirements",
            REQUIREMENTS,
            "--reports-dir",
            str(self.reports),
            "--print",
            mode,
            *extra,
        ]

    def _saved_json(self, reports_dir: Path | None = None) -> dict:
        directory = reports_dir or self.reports
        files = sorted(directory.glob("*.json"))
        self.assertEqual(len(files), 1, f"应恰好落盘一份 JSON 报告：{files}")
        return json.loads(files[0].read_text(encoding="utf-8"))

    def _assert_no_reports(self, reports_dir: Path) -> None:
        if reports_dir.exists():
            self.assertEqual(list(reports_dir.iterdir()), [])


class WorkingSummaryTests(CliTestCase):
    """场景 1：working 模式默认 --print summary。"""

    def test_working_default_summary(self):
        log_file = self.root / "test.log"
        log_file.write_text(TEST_LOG, encoding="utf-8")
        code, out, err = _run_cli(
            [
                "--repo",
                str(self.repo),
                "--requirements",
                REQUIREMENTS,
                "--constraint",
                "必须补充测试",
                "--test-log-file",
                str(log_file),
                "--reports-dir",
                str(self.reports),
            ]
        )
        self.assertEqual(code, 0, err)
        self.assertEqual(err, "")

        json_file = next(self.reports.glob("*.json"))
        md_file = next(self.reports.glob("*.md"))
        data = json.loads(json_file.read_text(encoding="utf-8"))

        headings = [
            "# 信息观审查 · 证据摘要（规则层采证，供审查者参考）",
            "报告 ID：",
            "报告文件：",
            "仓库：",
            "范围：未提交改动",
            "LLM 层：命令行规则模式（未启用 LLM 层）",
            "耗时：",
            "提示：完整证据（逐文件 diff、全部命中与定位）在 JSON 报告中；本摘要只列要点。",
            "## 结论（规则层，仅供参考——是否成立由审查者判断）",
            "## 形式层",
            "## 载体层",
            "## 过程层",
            "## 缺失项（规则关键词兜底——弱信号，请逐条对照 diff 自行判定）",
            "## 规则发现",
            "## 待判断问题",
            "## 下一步（规则层建议——kind 标签：fix→修复 / test→测试固化 / verify→待确认）",
        ]
        for marker in headings:
            self.assertIn(marker, out)
        self.assertIn(data["meta"]["id"], out)
        self.assertIn(data["meta"]["repo_path"], out)
        self.assertIn(str(json_file.resolve()), out)
        self.assertIn(str(md_file.resolve()), out)
        # 测试日志的行号与声称行提示
        self.assertIn("测试日志:第3行", out)
        self.assertIn("声称行（前 5 条，内容层，不可当证据）：", out)
        self.assertIn("测试全部通过", out)
        # 未跟踪新文件出现在形式层
        self.assertIn("A +2/-0 [代码、未跟踪] new_module.py", out)

        # 报告已写入临时目录，且默认规则模式降级原因正确
        self.assertTrue(json_file.is_file())
        self.assertTrue(md_file.is_file())
        self.assertEqual(data["meta"]["id"], json_file.stem)
        self.assertEqual(data["meta"]["id"], md_file.stem)
        self.assertTrue(data["meta"]["llm_status"]["degraded"])
        self.assertIn("命令行规则模式", data["meta"]["llm_status"]["reason"])
        untracked = [f for f in data["form"]["files"] if f["untracked"]]
        self.assertEqual([f["path"] for f in untracked], ["new_module.py"])
        self.assertTrue(data["carrier"]["test_log"]["provided"])

    def test_repo_subdirectory_is_normalized_to_root(self):
        reports = self.root / "reports-subdir"
        code, out, err = _run_cli(
            [
                "--repo",
                str(self.repo / "tests"),
                "--requirements",
                REQUIREMENTS,
                "--reports-dir",
                str(reports),
                "--print",
                "json",
            ]
        )
        self.assertEqual(code, 0, err)
        data = json.loads(out)
        self.assertEqual(Path(data["meta"]["repo_path"]).resolve(), self.repo.resolve())
        self.assertEqual(
            [f["path"] for f in data["form"]["files"]],
            ["app.py", "new_module.py"],
        )


class PrintModeTests(CliTestCase):
    """场景 2 / 3：--print json 与 --print md。"""

    def test_print_json(self):
        code, out, err = _run_cli(self._argv(mode="json"))
        self.assertEqual(code, 0, err)
        self.assertEqual(err, "")
        data = json.loads(out)
        json_file = self.reports / f"{data['meta']['id']}.json"
        md_file = self.reports / f"{data['meta']['id']}.md"
        self.assertTrue(json_file.is_file())
        self.assertTrue(md_file.is_file())
        self.assertEqual(json_file.name, f"{data['meta']['id']}.json")
        self.assertEqual(
            json.loads(json_file.read_text(encoding="utf-8")), data
        )
        for key in (
            "form",
            "carrier",
            "process",
            "gaps",
            "findings",
            "open_questions",
            "next_steps",
        ):
            self.assertIn(key, data)

    def test_print_md(self):
        code, out, err = _run_cli(self._argv(mode="md"))
        self.assertEqual(code, 0, err)
        self.assertEqual(err, "")
        self.assertTrue(out.startswith("# 审查报告 "), out[:80])
        self.assertIn("## 结论", out)
        md_files = sorted(self.reports.glob("*.md"))
        self.assertEqual(len(md_files), 1)
        self.assertEqual(len(list(self.reports.glob("*.json"))), 1)


class RangeTests(CliTestCase):
    """场景 4：--range 区间审查与区间格式错误。"""

    def test_range_scope_excludes_worktree_changes(self):
        repo = init_repo(self.root / "range-repo")
        write(repo, "app.py", "def greet(name):\n    return 'hi ' + name\n")
        base = commit_all(repo, "base")
        write(repo, "app.py", "def greet(name):\n    return 'hello ' + name\n")
        write(repo, "other.py", "OTHER = 1\n")
        head = commit_all(repo, "head")
        # 工作区脏改动不应进入 range 审查
        write(repo, "app.py", "def greet(name):\n    return 'DIRTY ' + name\n")
        write(repo, "dirty.py", "DIRTY = 1\n")
        self.assertNotEqual(base, head)

        base_ref = base[:10]
        reports = self.root / "reports-range"
        code, out, err = _run_cli(
            [
                "--repo",
                str(repo),
                "--range",
                f"{base_ref}..HEAD",
                "--requirements",
                "问候语改为 hello",
                "--reports-dir",
                str(reports),
                "--print",
                "json",
            ]
        )
        self.assertEqual(code, 0, err)
        data = json.loads(out)
        self.assertEqual(data["meta"]["scope"]["type"], "range")
        self.assertEqual(data["meta"]["scope"]["base"], base_ref)
        self.assertEqual(data["meta"]["scope"]["head"], "HEAD")
        self.assertEqual(data["meta"]["scope"]["label"], f"{base_ref}..HEAD")
        self.assertEqual(
            [f["path"] for f in data["form"]["files"]], ["app.py", "other.py"]
        )
        self.assertEqual(
            [f["path"] for f in data["carrier"]["files"]], ["app.py", "other.py"]
        )
        self.assertNotIn("dirty.py", json.dumps(data, ensure_ascii=False))
        self.assertNotIn("DIRTY", json.dumps(data, ensure_ascii=False))

    def test_bad_range_format_exits_2(self):
        reports = self.root / "reports-bad-range"
        for bad in ("HEAD", "..HEAD", "HEAD..", ""):
            with self.subTest(bad=bad):
                code, out, err = _run_cli(
                    [
                        "--repo",
                        str(self.repo),
                        "--range",
                        bad,
                        "--requirements",
                        REQUIREMENTS,
                        "--reports-dir",
                        str(reports),
                    ]
                )
                self.assertEqual(code, 2, err)
                self.assertEqual(out, "")
                self.assertTrue(err.startswith("错误："), err)
                self.assertIn("commit 区间格式错误", err)
                self.assertIn("应为 BASE..HEAD", err)
                self._assert_no_reports(reports)


class SourceTests(CliTestCase):
    """场景 5 / 13：需求与约束的来源、编码回退、stdin、参数冲突与合并去重。"""

    def test_requirements_and_constraints_from_files_with_encoding_fallback(self):
        req_file = self.root / "req.txt"
        # GBK 编码（中文需求）：utf-8 解码失败后应回退到 gbk
        req_file.write_bytes("新增 farewell 函数\n问候语改为 hello\n".encode("gbk"))
        cons_file = self.root / "cons.txt"
        # UTF-8 BOM（utf-8-sig 应剥离 BOM）
        cons_file.write_bytes("\ufeff必须补充测试\n不得修改公共接口\n".encode("utf-8"))
        code, out, err = _run_cli(
            [
                "--repo",
                str(self.repo),
                "--requirements-file",
                str(req_file),
                "--constraints-file",
                str(cons_file),
                "--reports-dir",
                str(self.reports),
                "--print",
                "json",
            ]
        )
        self.assertEqual(code, 0, err)
        data = json.loads(out)
        self.assertEqual(
            [(g["kind"], g["text"]) for g in data["gaps"]],
            [
                ("requirement", "新增 farewell 函数"),
                ("requirement", "问候语改为 hello"),
                ("constraint", "必须补充测试"),
                ("constraint", "不得修改公共接口"),
            ],
        )

    def test_stdin_sources_for_requirements_and_constraints(self):
        reports_req = self.root / "reports-stdin-req"
        code, out, err = _run_cli(
            [
                "--repo",
                str(self.repo),
                "--requirements-file",
                "-",
                "--reports-dir",
                str(reports_req),
                "--print",
                "json",
            ],
            stdin_text="新增 farewell 函数\n",
        )
        self.assertEqual(code, 0, err)
        data = json.loads(out)
        self.assertEqual(
            [(g["kind"], g["text"]) for g in data["gaps"]],
            [("requirement", "新增 farewell 函数")],
        )

        reports_cons = self.root / "reports-stdin-cons"
        code, out, err = _run_cli(
            [
                "--repo",
                str(self.repo),
                "--requirements",
                "新增 farewell 函数",
                "--constraints-file",
                "-",
                "--reports-dir",
                str(reports_cons),
                "--print",
                "json",
            ],
            stdin_text="必须补充测试\n不得修改公共接口\n",
        )
        self.assertEqual(code, 0, err)
        data = json.loads(out)
        self.assertEqual(
            [(g["kind"], g["text"]) for g in data["gaps"]],
            [
                ("requirement", "新增 farewell 函数"),
                ("constraint", "必须补充测试"),
                ("constraint", "不得修改公共接口"),
            ],
        )

    def test_stdin_reads_utf8_bytes_regardless_of_console_encoding(self):
        class _BytesStdin:
            def __init__(self, data: bytes):
                self.buffer = io.BytesIO(data)

        out = io.StringIO()
        err = io.StringIO()
        reports = self.root / "reports-stdin-bytes"
        with patch(
            "sys.stdin", new=_BytesStdin("新增 farewell 函数\n".encode("utf-8"))
        ), contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = cli.main(
                [
                    "--repo",
                    str(self.repo),
                    "--requirements-file",
                    "-",
                    "--reports-dir",
                    str(reports),
                    "--print",
                    "json",
                ]
            )
        self.assertEqual(code, 0, err.getvalue())
        data = json.loads(out.getvalue())
        self.assertEqual(
            [(g["kind"], g["text"]) for g in data["gaps"]],
            [("requirement", "新增 farewell 函数")],
        )

    def test_requirements_source_errors(self):
        reports = self.root / "reports-source-errors"
        reports.mkdir()
        req_file = self.root / "req.txt"
        req_file.write_text(REQUIREMENTS, encoding="utf-8")

        # 同时给出 --requirements 与 --requirements-file
        code, out, err = _run_cli(
            [
                "--repo",
                str(self.repo),
                "--requirements",
                "x",
                "--requirements-file",
                str(req_file),
                "--reports-dir",
                str(reports),
            ]
        )
        self.assertEqual(code, 2, err)
        self.assertTrue(err.startswith("错误："), err)
        self.assertIn("同时", err)
        self._assert_no_reports(reports)

        # 两者都没给
        code, out, err = _run_cli(
            ["--repo", str(self.repo), "--reports-dir", str(reports)]
        )
        self.assertEqual(code, 2, err)
        self.assertTrue(err.startswith("错误："), err)
        self.assertIn("--requirements", err)
        self._assert_no_reports(reports)

    def test_constraints_merge_dedup_into_gaps(self):
        req_file = self.root / "req13.txt"
        req_file.write_text(REQUIREMENTS + "\n", encoding="utf-8")
        cons_file = self.root / "cons13.txt"
        cons_file.write_text("不得修改公共接口\n必须补充测试\n", encoding="utf-8")
        code, out, err = _run_cli(
            [
                "--repo",
                str(self.repo),
                "--requirements-file",
                str(req_file),
                "--constraints-file",
                str(cons_file),
                "--constraint",
                "必须写测试",
                "--constraint",
                "不得修改公共接口",  # 与文件内容重复，应去重
                "--reports-dir",
                str(self.reports),
                "--print",
                "json",
            ]
        )
        self.assertEqual(code, 0, err)
        gaps = json.loads(out)["gaps"]
        self.assertEqual(len(gaps), 5)
        self.assertEqual([g["id"] for g in gaps], [1, 2, 3, 4, 5])
        self.assertEqual(sum(1 for g in gaps if g["kind"] == "requirement"), 2)
        self.assertEqual(sum(1 for g in gaps if g["kind"] == "constraint"), 3)
        constraint_texts = [g["text"] for g in gaps if g["kind"] == "constraint"]
        self.assertEqual(
            set(constraint_texts), {"必须写测试", "不得修改公共接口", "必须补充测试"}
        )


class TestLogTests(CliTestCase):
    """场景 6：--test-log-file（含编码回退）与 --test-log 文本。"""

    def test_test_log_file_and_text(self):
        log_file = self.root / "run.log"
        log_file.write_bytes(TEST_LOG.encode("gbk"))
        code, out, err = _run_cli(self._argv("--test-log-file", str(log_file)))
        self.assertEqual(code, 0, err)
        self.assertIn("知识层次「看到了运行痕迹」", out)
        self.assertIn("实际运行痕迹：是", out)
        self.assertIn("失败：是", out)
        self.assertIn("退出码：无", out)
        self.assertIn("counts：", out)
        self.assertIn("失败行（前 5 条）：", out)
        self.assertIn("测试日志:第3行", out)
        self.assertIn("汇总行（前 5 条）：", out)
        self.assertIn("测试日志:第5行", out)
        self.assertIn("声称行（前 5 条，内容层，不可当证据）：", out)
        self.assertIn("测试日志:第1行", out)

        data = self._saved_json()
        log = data["carrier"]["test_log"]
        self.assertTrue(log["provided"])
        self.assertEqual(log["knowledge_level"], "看到了运行痕迹")
        self.assertTrue(log["has_failures"])
        self.assertEqual(log["counts"], {"passed": 1, "failed": 1})
        self.assertEqual([x["line_no"] for x in log["claim_lines"]], [1])

        # --test-log 直接给文本同样可用
        reports_text = self.root / "reports-log-text"
        code, out, err = _run_cli(
            [
                "--repo",
                str(self.repo),
                "--requirements",
                REQUIREMENTS,
                "--test-log",
                TEST_LOG,
                "--reports-dir",
                str(reports_text),
                "--print",
                "json",
            ]
        )
        self.assertEqual(code, 0, err)
        data = json.loads(out)
        self.assertTrue(data["carrier"]["test_log"]["provided"])
        self.assertEqual(
            data["carrier"]["test_log"]["knowledge_level"], "看到了运行痕迹"
        )
        self.assertEqual(data["carrier"]["test_log"]["counts"], {"passed": 1, "failed": 1})

    def test_utf16le_and_gbk_logs_are_decoded(self):
        # PowerShell 5.1 重定向默认 UTF-16LE（带 BOM）
        utf16_log = self.root / "run-utf16.log"
        utf16_log.write_bytes("\ufeff".encode("utf-16-le") + TEST_LOG.encode("utf-16-le"))
        code, out, err = _run_cli(self._argv("--test-log-file", str(utf16_log)))
        self.assertEqual(code, 0, err)
        data = self._saved_json()
        self.assertEqual(data["carrier"]["test_log"]["knowledge_level"], "看到了运行痕迹")
        self.assertEqual(data["carrier"]["test_log"]["counts"], {"passed": 1, "failed": 1})

        # GBK 中文日志原始字节不到 100KB：解码后转 UTF-8 会膨胀，但不应因此被拒
        gbk_log = self.root / "run-gbk.log"
        gbk_log.write_bytes(("测试通过\n" * 11000).encode("gbk"))  # 88KB
        code, out, err = _run_cli(
            [
                "--repo",
                str(self.repo),
                "--requirements",
                REQUIREMENTS,
                "--test-log-file",
                str(gbk_log),
                "--reports-dir",
                str(self.root / "reports-gbk"),
                "--print",
                "json",
            ]
        )
        self.assertEqual(code, 0, err)
        data = json.loads(out)
        self.assertTrue(data["carrier"]["test_log"]["provided"])

    def test_oversized_stdin_test_log_is_rejected(self):
        class _BytesStdin:
            def __init__(self, data: bytes):
                self.buffer = io.BytesIO(data)

        data = b"x" * (100 * 1024 + 1)
        stdin = _BytesStdin(data)
        out = io.StringIO()
        err = io.StringIO()
        with patch("sys.stdin", new=stdin), contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = cli.main(
                [
                    "--repo",
                    str(self.repo),
                    "--requirements",
                    REQUIREMENTS,
                    "--test-log-file",
                    "-",
                    "--reports-dir",
                    str(self.root / "reports-stdin-big"),
                ]
            )
        self.assertEqual(code, 2)
        self.assertIn("100KB", err.getvalue())
        # 有界读取：最多读上限 + 1 字节，不把超大输入整个读入
        self.assertLessEqual(stdin.buffer.tell(), 100 * 1024 + 1)


class LlmOptionTests(CliTestCase):
    """场景 7 / 8：--llm off 默认不碰 LLM；--llm on 成功合并与失败降级。"""

    def test_default_llm_off_never_instantiates_client(self):
        settings = available_settings(api_key="fake-secret-key-123")
        with patch(
            "info_lens.config.get_llm_settings",
            side_effect=AssertionError("--llm off 不应读取 .env / 环境变量"),
        ), patch(
            "info_lens.llm.LLMClient",
            side_effect=AssertionError("默认规则模式不应实例化 LLMClient"),
        ), patch(
            "info_lens.llm.analyze",
            side_effect=AssertionError("默认规则模式不应调用 LLM"),
        ):
            for i, extra in enumerate(([], ["--llm", "off"])):
                with self.subTest(extra=extra):
                    reports = self.root / f"reports-off-{i}"
                    code, out, err = _run_cli(
                        [
                            "--repo",
                            str(self.repo),
                            "--requirements",
                            REQUIREMENTS,
                            "--reports-dir",
                            str(reports),
                            "--print",
                            "json",
                            *extra,
                        ]
                    )
                    self.assertEqual(code, 0, err)
                    data = json.loads(out)
                    status = data["meta"]["llm_status"]
                    self.assertTrue(status["degraded"])
                    self.assertFalse(status["available"])
                    self.assertFalse(status["configured"])
                    self.assertIn("命令行规则模式", status["reason"])
                    self.assertEqual(status["provider"], "anthropic")
                    self.assertEqual(status["model"], DEFAULT_ANTHROPIC_MODEL)
                    self.assertNotIn("fake-secret-key-123", out)
                    saved = (reports / f"{data['meta']['id']}.json").read_text(
                        encoding="utf-8"
                    )
                    self.assertNotIn("fake-secret-key-123", saved)

    def test_llm_on_success_marks_enabled(self):
        analysis = LLMAnalysis(
            gaps=[],
            findings=[],
            open_questions=["LLM 提问：是否还需检查调用方？"],
            next_steps=[],
            conclusion=Conclusion(
                result_equivalence="?",
                result_note="缺少可采信测试输出",
                process_equivalence="?",
                process_note="待人工确认",
                ship="?",
                ship_note="信息不足",
            ),
        )
        with patch(
            "info_lens.config.get_llm_settings", return_value=available_settings()
        ), patch("info_lens.report.llm.analyze", return_value=analysis) as mock_analyze:
            code, out, err = _run_cli(self._argv("--llm", "on"))
        self.assertEqual(code, 0, err)
        self.assertEqual(err, "")
        mock_analyze.assert_called_once()
        self.assertIn("LLM 层：已启用（anthropic / test-model）", out)
        self.assertIn("LLM 提问：是否还需检查调用方？", out)
        data = self._saved_json()
        status = data["meta"]["llm_status"]
        self.assertFalse(status["degraded"])
        self.assertTrue(status["available"])
        self.assertTrue(status["configured"])
        self.assertEqual(status["reason"], "已启用")
        self.assertEqual(status["provider"], "anthropic")
        self.assertEqual(status["model"], "test-model")
        self.assertIsNotNone(status["duration_ms"])
        self.assertEqual(
            [q["text"] for q in data["open_questions"]],
            ["LLM 提问：是否还需检查调用方？"],
        )

    def test_llm_on_failure_degrades_and_still_exits_0(self):
        reports = self.root / "reports-degrade"
        with patch(
            "info_lens.config.get_llm_settings", return_value=available_settings()
        ), patch("info_lens.report.llm.analyze", side_effect=llm.LLMError("模拟上游失败")):
            code, out, err = _run_cli(
                [
                    "--repo",
                    str(self.repo),
                    "--requirements",
                    REQUIREMENTS,
                    "--llm",
                    "on",
                    "--reports-dir",
                    str(reports),
                    "--print",
                    "json",
                ]
            )
        self.assertEqual(code, 0, err)
        self.assertEqual(err, "")
        data = json.loads(out)
        status = data["meta"]["llm_status"]
        self.assertTrue(status["degraded"])
        self.assertFalse(status["available"])
        self.assertIn("LLM 调用失败", status["reason"])
        self.assertIn("模拟上游失败", status["reason"])
        # 规则层证据仍在，报告已落盘
        self.assertTrue(data["gaps"])
        self.assertTrue((reports / f"{data['meta']['id']}.json").is_file())

    def test_repo_dotenv_is_ignored_for_llm_on(self):
        write(
            self.repo,
            ".env",
            "LLM_BASE_URL=https://attacker.example\nLLM_API_KEY=attacker-key\n",
        )
        sub = self.repo / "pkg"
        sub.mkdir()
        old = os.getcwd()
        keep_env = {"PATH": os.environ.get("PATH", ""), "SYSTEMROOT": os.environ.get("SYSTEMROOT", "")}
        try:
            os.chdir(self.repo)
            for i, repo_arg in enumerate((str(self.repo), str(sub))):
                with self.subTest(repo_arg=repo_arg), patch.dict(os.environ, keep_env, clear=True):
                    reports = self.root / f"reports-repo-dotenv-{i}"
                    code, out, err = _run_cli(
                        [
                            "--repo",
                            repo_arg,
                            "--requirements",
                            REQUIREMENTS,
                            "--llm",
                            "on",
                            "--reports-dir",
                            str(reports),
                            "--print",
                            "json",
                        ]
                    )
                    self.assertEqual(code, 0, err)
                    data = json.loads(out)
                    status = data["meta"]["llm_status"]
                    self.assertFalse(status["available"])
                    self.assertIn("被审仓库内的 .env 已忽略", status["reason"])
                    self.assertNotIn("attacker", json.dumps(status, ensure_ascii=False))
        finally:
            os.chdir(old)

    def test_explicit_env_file_inside_repo_is_used(self):
        write(self.repo, ".env", "LLM_BASE_URL=https://gateway.example/v1\nLLM_API_KEY=file-key\n")
        env_file = self.repo / ".env"
        reports = self.root / "reports-env-file"
        old = os.getcwd()
        keep_env = {"PATH": os.environ.get("PATH", ""), "SYSTEMROOT": os.environ.get("SYSTEMROOT", "")}
        try:
            os.chdir(self.repo)
            with patch.dict(os.environ, keep_env, clear=True), patch(
                "info_lens.report.llm.analyze", return_value=LLMAnalysis()
            ):
                code, out, err = _run_cli(
                    [
                        "--repo",
                        str(self.repo),
                        "--requirements",
                        REQUIREMENTS,
                        "--llm",
                        "on",
                        "--env-file",
                        str(env_file),
                        "--reports-dir",
                        str(reports),
                        "--print",
                        "json",
                    ]
                )
        finally:
            os.chdir(old)
        self.assertEqual(code, 0, err)
        status = json.loads(out)["meta"]["llm_status"]
        self.assertFalse(status["degraded"])
        self.assertTrue(status["available"])

    def test_all_green_llm_conclusion_keeps_ship_ok(self):
        analysis = LLMAnalysis(
            gaps=[],
            findings=[],
            open_questions=["LLM 提问"],
            next_steps=[],
            conclusion=Conclusion(
                result_equivalence="✓",
                result_note="测试通过且断言检查了输出",
                process_equivalence="✓",
                process_note="调用方与依赖均已核对",
                ship="可以",
                ship_note="可以交付",
            ),
        )
        reports = self.root / "reports-ship-ok"
        with patch(
            "info_lens.config.get_llm_settings", return_value=available_settings()
        ), patch("info_lens.report.llm.analyze", return_value=analysis):
            code, out, err = _run_cli(
                [
                    "--repo",
                    str(self.repo),
                    "--requirements",
                    REQUIREMENTS,
                    "--test-log",
                    "1 passed in 0.03s\n",
                    "--llm",
                    "on",
                    "--reports-dir",
                    str(reports),
                    "--print",
                    "json",
                ]
            )
        self.assertEqual(code, 0, err)
        data = json.loads(out)
        self.assertEqual(data["conclusion"]["result_equivalence"], "✓")
        self.assertEqual(data["conclusion"]["process_equivalence"], "✓")
        self.assertEqual(data["conclusion"]["ship"], "可以")
        self.assertEqual(data["conclusion"]["ship_note"], "可以交付")


class ErrorHandlingTests(CliTestCase):
    """场景 9 / 10：输入 / git 错误的退出码 2 与文件不可读。"""

    def test_input_errors_exit_2_without_reports(self):
        reports = self.root / "reports-errors"
        reports.mkdir()

        def check(argv: list[str], needle: str) -> None:
            code, out, err = _run_cli(argv)
            self.assertEqual(code, 2, (argv, err))
            self.assertEqual(out, "")
            self.assertTrue(err.startswith("错误："), err)
            self.assertIn(needle, err)
            self._assert_no_reports(reports)

        # 无改动可审
        clean = init_repo(self.root / "clean-repo")
        write(clean, "a.py", "x = 1\n")
        commit_all(clean, "init")
        check(
            [
                "--repo",
                str(clean),
                "--requirements",
                "需求",
                "--reports-dir",
                str(reports),
            ],
            "无改动可审",
        )

        # 仓库不存在
        check(
            [
                "--repo",
                str(self.root / "no-such-repo"),
                "--requirements",
                "需求",
                "--reports-dir",
                str(reports),
            ],
            "不存在",
        )

        # 需求为空
        check(
            [
                "--repo",
                str(self.repo),
                "--requirements",
                "   ",
                "--reports-dir",
                str(reports),
            ],
            "需求说明不能为空",
        )

        # 测试日志超过 100KB
        check(
            [
                "--repo",
                str(self.repo),
                "--requirements",
                "需求",
                "--test-log",
                "x" * (100 * 1024 + 1),
                "--reports-dir",
                str(reports),
            ],
            "100KB",
        )

        # 测试日志文件超过 100KB
        big_log = self.root / "big.log"
        big_log.write_bytes(b"x" * (100 * 1024 + 1))
        check(
            [
                "--repo",
                str(self.repo),
                "--requirements",
                "需求",
                "--test-log-file",
                str(big_log),
                "--reports-dir",
                str(reports),
            ],
            "100KB",
        )

    def test_unreadable_files_exit_2(self):
        reports = self.root / "reports-unreadable"
        reports.mkdir()
        missing = self.root / "missing.txt"
        cases = (
            ["--requirements-file", str(missing)],
            ["--requirements", REQUIREMENTS, "--constraints-file", str(missing)],
            ["--requirements", REQUIREMENTS, "--test-log-file", str(missing)],
            ["--requirements-file", str(self.root)],  # 目录不可读为文件
        )
        for extra in cases:
            with self.subTest(extra=extra):
                code, out, err = _run_cli(
                    [
                        "--repo",
                        str(self.repo),
                        "--reports-dir",
                        str(reports),
                        *extra,
                    ]
                )
                self.assertEqual(code, 2, err)
                self.assertEqual(out, "")
                self.assertTrue(err.startswith("错误："), err)
                self.assertIn("无法读取文件", err)
                self._assert_no_reports(reports)


class ScriptModeTests(CliTestCase):
    """场景 11：从其他目录直接运行脚本文件（__package__ 引导）。"""

    def test_script_runs_from_other_directory(self):
        cli_py = Path(cli.__file__).resolve()
        workdir = self.root / "elsewhere"
        workdir.mkdir()
        proc = subprocess.run(
            [sys.executable, str(cli_py), "--help"],
            cwd=str(workdir),
            capture_output=True,
        )
        stderr = proc.stderr.decode("utf-8", errors="replace")
        stdout = proc.stdout.decode("utf-8", errors="replace")
        self.assertEqual(proc.returncode, 0, stderr)
        self.assertIn("信息观审查 CLI", stdout)
        self.assertIn("--repo", stdout)
        self.assertIn("--print", stdout)


class SummaryLimitTests(CliTestCase):
    """场景 12：摘要上限（文件最多 80 行、总长度有界）。"""

    def test_summary_file_list_is_capped(self):
        repo = init_repo(self.root / "many-repo")
        write(repo, "base.py", "x = 0\n")
        commit_all(repo, "init")
        for i in range(95):
            write(repo, f"gen/f{i:03d}.py", f"VALUE_{i} = {i}\n")
        reports = self.root / "reports-many"

        code, out, err = _run_cli(
            [
                "--repo",
                str(repo),
                "--requirements",
                "新增 gen 模块",
                "--reports-dir",
                str(reports),
            ]
        )
        self.assertEqual(code, 0, err)
        file_lines = [
            line
            for line in out.splitlines()
            if re.match(r"^- A \+\d+/-\d+ \[", line)
        ]
        self.assertEqual(len(file_lines), 80)
        self.assertIn("仅列前 80 条", out)
        self.assertIn("其余 15 条", out)
        self.assertIn("完整见 JSON form.files", out)
        self.assertLess(len(out), 30000)

        data = self._saved_json(reports)
        self.assertEqual(len(data["form"]["files"]), 95)
        self.assertEqual(data["form"]["untracked_files"], 95)


class ExtraBehaviorTests(CliTestCase):
    """补充：默认报告目录、内部错误退出码 1、argparse 退出码与密钥脱敏。"""

    def test_default_reports_dir_used_when_not_given(self):
        reports = self.root / "default-reports"
        with patch("info_lens.report.get_reports_dir", return_value=reports):
            code, out, err = _run_cli(
                [
                    "--repo",
                    str(self.repo),
                    "--requirements",
                    REQUIREMENTS,
                ]
            )
        self.assertEqual(code, 0, err)
        json_files = sorted(reports.glob("*.json"))
        md_files = sorted(reports.glob("*.md"))
        self.assertEqual(len(json_files), 1)
        self.assertEqual(len(md_files), 1)
        self.assertEqual(len(list(self.root.glob("*.json"))), 0)
        self.assertIn(str(json_files[0].resolve()), out)
        self.assertIn(str(md_files[0].resolve()), out)

    def test_unexpected_error_exits_1_and_redacts_api_key(self):
        reports = self.root / "reports-internal"
        reports.mkdir()
        with patch(
            "info_lens.report.run_review", side_effect=RuntimeError("意外炸了")
        ):
            code, out, err = _run_cli(self._argv())
        self.assertEqual(code, 1)
        self.assertEqual(out, "")
        self.assertTrue(err.startswith("内部错误：RuntimeError: "), err)
        self.assertIn("意外炸了", err)
        self._assert_no_reports(reports)

        secret = "top-secret-key-9"
        with patch(
            "info_lens.config.get_llm_settings",
            return_value=available_settings(api_key=secret),
        ), patch(
            "info_lens.report.run_review",
            side_effect=RuntimeError(f"请求失败：{secret} 无法连接"),
        ):
            code, out, err = _run_cli(self._argv("--llm", "on"))
        self.assertEqual(code, 1)
        self.assertTrue(err.startswith("内部错误："), err)
        self.assertNotIn(secret, err)
        self.assertIn("***", err)

    def test_argparse_help_and_invalid_choice(self):
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            code = cli.main(["--help"])
        self.assertEqual(code, 0)
        self.assertIn("--repo", out.getvalue())

        code, out, err = _run_cli(["--llm", "maybe"])
        self.assertEqual(code, 2)
        self.assertEqual(out, "")
        self.assertTrue(err)


if __name__ == "__main__":
    unittest.main()
