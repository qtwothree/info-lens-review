"""info_lens/rules.py 的单元与集成测试。"""
from __future__ import annotations

import unittest
from pathlib import Path

from info_lens import rules
from info_lens.git_tools import collect_changes, parse_diff_lines
from info_lens.log_parser import parse_test_log
from info_lens.models import (
    AffectedCaller,
    CallerHit,
    CarrierEvidence,
    ChangeSet,
    ChangedFile,
    Finding,
    FormEvidence,
    GapItem,
    NewDependency,
    ProcessEvidence,
    ReviewRequest,
    SideEffectHit,
)
from tests.helpers import cleanup, commit_all, init_repo, temp_dir, write


# ---------------------------------------------------------------- 测试构造辅助

def cfile(path: str, diff: str = "", **kwargs) -> ChangedFile:
    return ChangedFile(path=path, diff=diff, **kwargs)


def added_diff(path: str, lines: list[str], start: int = 1) -> str:
    """构造只含新增行的 unified diff。"""
    body = "\n".join("+" + line for line in lines)
    return (
        f"diff --git a/{path} b/{path}\n"
        "new file mode 100644\n"
        "--- /dev/null\n"
        f"+++ b/{path}\n"
        f"@@ -0,0 +{start},{len(lines)} @@\n"
        f"{body}\n"
    )


def removed_diff(path: str, lines: list[str], start: int = 1) -> str:
    """构造只含删除行的 unified diff。"""
    body = "\n".join("-" + line for line in lines)
    return (
        f"diff --git a/{path} b/{path}\n"
        f"--- a/{path}\n"
        "+++ /dev/null\n"
        f"@@ -{start},{len(lines)} +0,0 @@\n"
        f"{body}\n"
    )


def gap_item(idx: int, status: str = "未实现", kind: str = "requirement", text: str = "") -> GapItem:
    return GapItem(id=idx, kind=kind, text=text or f"条目 {idx}", status=status)


def carrier_with_log(log_text: str | None) -> CarrierEvidence:
    return CarrierEvidence(test_log=parse_test_log(log_text))


def empty_form() -> FormEvidence:
    return FormEvidence()


def empty_process(**kwargs) -> ProcessEvidence:
    return ProcessEvidence(**kwargs)


class TempRepoCase(unittest.TestCase):
    def make_repo(self) -> Path:
        d = temp_dir()
        self.addCleanup(cleanup, d)
        init_repo(d)
        return d


# ---------------------------------------------------------------- classify_path

class TestClassifyPath(unittest.TestCase):
    def test_test_directories(self) -> None:
        for path in [
            "tests/test_a.py",
            "test/unit.py",
            "__tests__/App.jsx",
            "spec/models/user.rb",
            "pkg/tests/helper.py",
            "web/__tests__/a.test.ts",
        ]:
            with self.subTest(path=path):
                is_test, is_config, is_dep, is_code = rules.classify_path(path)
                self.assertTrue(is_test)
                self.assertFalse(is_config)
                self.assertFalse(is_dep)
                self.assertTrue(is_code)

    def test_test_filenames(self) -> None:
        for path in [
            "test_utils.py",
            "app/parser_test.py",
            "pkg/server_test.go",
            "src/button.test.tsx",
            "src/button.spec.js",
            "conftest.py",
            "nested/conftest.py",
            "tests.py",
            "pkg/tests.py",
        ]:
            with self.subTest(path=path):
                self.assertTrue(rules.classify_path(path)[0])

    def test_not_tests(self) -> None:
        for path in ["test_utils.js", "contest.py", "app/testing/a.py", "latest_spec.py"]:
            with self.subTest(path=path):
                self.assertFalse(rules.classify_path(path)[0])

    def test_dependency_files(self) -> None:
        for path in [
            "requirements.txt",
            "requirements-dev.txt",
            "requirements/base.txt",
            "pyproject.toml",
            "setup.py",
            "setup.cfg",
            "Pipfile",
            "Pipfile.lock",
            "poetry.lock",
            "uv.lock",
            "package.json",
            "package-lock.json",
            "yarn.lock",
            "pnpm-lock.yaml",
            "go.mod",
            "go.sum",
            "Cargo.toml",
            "Cargo.lock",
            "pom.xml",
            "build.gradle",
            "build.gradle.kts",
            "composer.json",
            "Gemfile",
            "Gemfile.lock",
            "environment.yml",
        ]:
            with self.subTest(path=path):
                self.assertTrue(rules.classify_path(path)[2])

    def test_config_files(self) -> None:
        for path in [
            ".env",
            ".env.example",
            "config/settings.ini",
            "setup.cfg",
            "nginx.conf",
            "config.toml",
            "deploy.yaml",
            ".github/workflows/ci.yml",
            "app.properties",
            "package.json",
            "Dockerfile",
            "Dockerfile.prod",
            "start.bat",
            "deploy.sh",
            "run.ps1",
            "Makefile",
            ".gitignore",
            ".github/CODEOWNERS",
            "pytest.ini",
            "vite.config.ts",
            "webpack.config.js",
            "rollup.config.mjs",
            "jest.config.cjs",
            "vitest.config.ts",
            "playwright.config.ts",
            "cypress.config.js",
            "next.config.js",
            "nuxt.config.ts",
            "babel.config.json",
            "eslint.config.mjs",
            "postcss.config.js",
            "tailwind.config.ts",
            "svelte.config.js",
            "astro.config.mjs",
            "tsconfig.json",
            "tsconfig.build.json",
            ".eslintrc",
            ".eslintrc.js",
            ".prettierrc",
            ".prettierrc.json",
        ]:
            with self.subTest(path=path):
                self.assertTrue(rules.classify_path(path)[1])

    def test_config_negative(self) -> None:
        for path in [
            "README.md", "app/main.py", "requirements.txt", "go.mod",
            "myconfig.ts", "config.ts", "vite.config", "tests.py",
        ]:
            with self.subTest(path=path):
                self.assertFalse(rules.classify_path(path)[1])

    def test_overlaps(self) -> None:
        # 依赖清单同时是配置
        self.assertEqual(rules.classify_path("pyproject.toml"), (False, True, True, False))
        self.assertEqual(rules.classify_path("package.json"), (False, True, True, False))
        self.assertEqual(rules.classify_path("setup.cfg"), (False, True, True, False))
        # setup.py 是依赖清单也是代码
        self.assertEqual(rules.classify_path("setup.py"), (False, False, True, True))
        # 测试文件也是代码
        self.assertEqual(rules.classify_path("tests/test_a.py"), (True, False, False, True))
        self.assertEqual(rules.classify_path("requirements/base.txt"), (False, False, True, False))

    def test_code_extensions(self) -> None:
        for path in [
            "a.py", "a.pyi", "a.js", "a.jsx", "a.ts", "a.tsx", "a.mjs", "a.cjs",
            "a.vue", "a.svelte", "A.java", "A.kt", "a.go", "a.rs", "a.rb", "a.php",
            "A.cs", "a.c", "a.h", "a.cpp", "a.hpp", "a.swift",
        ]:
            with self.subTest(path=path):
                self.assertTrue(rules.classify_path(path)[3])
        for path in ["a.md", "a.txt", "a.lock", "Makefile", "a.toml"]:
            with self.subTest(path=path):
                self.assertFalse(rules.classify_path(path)[3])

    def test_windows_separator_and_relative_prefix(self) -> None:
        self.assertEqual(rules.classify_path("tests\\test_a.py"), (True, False, False, True))
        self.assertEqual(rules.classify_path("./src/app.py"), (False, False, False, True))
        self.assertFalse(rules.classify_path("")[0])


# ---------------------------------------------------------------- itemize_requirements

class TestItemizeRequirements(unittest.TestCase):
    def test_markers_and_blank_lines(self) -> None:
        req = ReviewRequest(
            requirements=(
                "\n- 支持导出\n"
                "* 增加重试\n"
                "• 记录日志\n"
                "1. 加数据库迁移\n"
                "2) 补测试\n"
                "（1）更新文档\n"
                "# 标题保留文字\n"
                "\n"
                "  - 缩进条目  \n"
                "支持 C# 导出\n"
            ),
            constraints=[],
        )
        items = rules.itemize_requirements(req)
        self.assertEqual(
            items,
            [
                ("requirement", "支持导出"),
                ("requirement", "增加重试"),
                ("requirement", "记录日志"),
                ("requirement", "加数据库迁移"),
                ("requirement", "补测试"),
                ("requirement", "更新文档"),
                ("requirement", "标题保留文字"),
                ("requirement", "缩进条目"),
                ("requirement", "支持 C# 导出"),
            ],
        )

    def test_constraints_split_and_dedupe(self) -> None:
        req = ReviewRequest(
            requirements="支持导出\n支持导出\n不能跳测试",
            constraints=[
                "必须加数据库迁移\n- 必须加数据库迁移",
                "不能跳测试",  # 与需求文本重复：保留首次出现（requirement）
                "必须加数据库迁移",
                "必须写迁移说明\n* 必须写迁移说明",
            ],
        )
        items = rules.itemize_requirements(req)
        self.assertEqual(
            items,
            [
                ("requirement", "支持导出"),
                ("requirement", "不能跳测试"),
                ("constraint", "必须加数据库迁移"),
                ("constraint", "必须写迁移说明"),
            ],
        )

    def test_empty(self) -> None:
        self.assertEqual(rules.itemize_requirements(ReviewRequest()), [])
        self.assertEqual(
            rules.itemize_requirements(ReviewRequest(requirements=" \n- \n# ")),
            [],
        )

    def test_dash_without_space_is_kept(self) -> None:
        items = rules.itemize_requirements(ReviewRequest(requirements="-foo 支持"))
        self.assertEqual(items, [("requirement", "-foo 支持")])


# ---------------------------------------------------------------- collect_form / collect_carrier

class TestCollectForm(unittest.TestCase):
    def test_summary_and_flags(self) -> None:
        cs = ChangeSet(
            repo="/tmp/x",
            files=[
                cfile("src/app.py", status="M", added=10, deleted=2),
                cfile("tests/test_app.py", status="M", added=5, deleted=1),
                cfile("README.md", status="A", added=3, untracked=True),
                cfile("requirements.txt", status="A", added=1, untracked=True),
                cfile("package.json", status="M", added=2, deleted=1),
                cfile("config.yaml", status="M", added=1, deleted=1),
                cfile("old.py", status="D", deleted=7),
                cfile("logo.png", status="M", binary=True),
                cfile("renamed.py", old_path="was.py", status="R", added=1, deleted=1),
            ],
        )
        form = rules.collect_form(cs)
        paths = [f.path for f in form.files]
        self.assertEqual(paths, sorted(paths))
        self.assertEqual(
            paths,
            [
                "README.md", "config.yaml", "logo.png", "old.py", "package.json",
                "renamed.py", "requirements.txt", "src/app.py", "tests/test_app.py",
            ],
        )
        self.assertEqual(form.file_count, 9)
        self.assertEqual(form.added_total, 10 + 5 + 3 + 1 + 2 + 1 + 0 + 0 + 1)
        self.assertEqual(form.deleted_total, 2 + 1 + 0 + 0 + 1 + 1 + 7 + 0 + 1)
        self.assertTrue(form.touched_tests)
        self.assertTrue(form.touched_config)
        self.assertTrue(form.touched_dependencies)
        self.assertTrue(form.touched_code)
        self.assertEqual(form.new_files, 2)  # README.md + requirements.txt（含 untracked）
        self.assertEqual(form.deleted_files, 1)
        self.assertEqual(form.untracked_files, 2)
        self.assertEqual(form.binary_files, 1)

        by_path = {f.path: f for f in form.files}
        self.assertEqual(by_path["src/app.py"].is_code, True)
        self.assertFalse(by_path["src/app.py"].is_test)
        self.assertTrue(by_path["tests/test_app.py"].is_test)
        self.assertTrue(by_path["tests/test_app.py"].is_code)
        self.assertTrue(by_path["requirements.txt"].is_dependency)
        self.assertTrue(by_path["package.json"].is_config)
        self.assertTrue(by_path["package.json"].is_dependency)
        self.assertTrue(by_path["config.yaml"].is_config)
        self.assertTrue(by_path["README.md"].untracked)
        self.assertEqual(by_path["renamed.py"].old_path, "was.py")

    def test_touched_code_excludes_tests_and_dependency_scripts(self) -> None:
        cs = ChangeSet(
            files=[
                cfile("tests/test_a.py", status="M", added=3),
                cfile("requirements.txt", status="M", added=1),
                cfile("setup.py", status="M", added=1),
                cfile("README.md", status="M", added=1),
            ]
        )
        form = rules.collect_form(cs)
        self.assertTrue(form.touched_tests)
        self.assertTrue(form.touched_dependencies)
        self.assertFalse(form.touched_code)

    def test_code_only_touches_code(self) -> None:
        form = rules.collect_form(ChangeSet(files=[cfile("app/main.py", status="M", added=1)]))
        self.assertTrue(form.touched_code)
        self.assertFalse(form.touched_tests)
        self.assertFalse(form.touched_config)
        self.assertFalse(form.touched_dependencies)


class TestCollectCarrier(unittest.TestCase):
    def test_carrier_fields(self) -> None:
        cs = ChangeSet(
            files=[
                cfile("a.py", diff="d1", status="M"),
                cfile("b.py", diff="diff-trunc", status="A", diff_truncated=True),
                cfile("c.bin", diff="", status="M", binary=True),
            ]
        )
        log_text = "Ran 2 tests in 0.01s\nOK\n"
        carrier = rules.collect_carrier(cs, log_text)
        self.assertEqual([f.path for f in carrier.files], ["a.py", "b.py", "c.bin"])
        self.assertEqual(carrier.files[1].truncated, True)
        self.assertEqual(carrier.files[0].diff, "d1")
        self.assertEqual(carrier.files[1].status, "A")
        self.assertEqual(carrier.truncated_files, ["b.py"])
        self.assertEqual(carrier.diff_total_chars, len("d1") + len("diff-trunc"))
        self.assertTrue(carrier.test_log.provided)
        self.assertEqual(carrier.test_log.knowledge_level, "看到了运行痕迹")

    def test_no_log(self) -> None:
        carrier = rules.collect_carrier(ChangeSet(), None)
        self.assertFalse(carrier.test_log.provided)
        self.assertEqual(carrier.test_log.knowledge_level, "未提供")
        self.assertEqual(carrier.files, [])
        self.assertEqual(carrier.truncated_files, [])
        self.assertEqual(carrier.diff_total_chars, 0)


# ---------------------------------------------------------------- 过程层：副作用扫描

class TestSideEffectScan(unittest.TestCase):
    def test_categories_counts_and_ordering(self) -> None:
        diff = (
            "diff --git a/app/a.py b/app/a.py\n"
            "--- a/app/a.py\n"
            "+++ b/app/a.py\n"
            "@@ -1,2 +1,13 @@\n"
            " import os\n"
            "-os.environ['OLD'] = '1'\n"
            "+os.environ['NEW'] = '1'\n"
            "+process.env.NODE_ENV = 'test'\n"
            "+config = load_config()\n"
            "+feature_flag = True\n"
            "+logger.info('hello')\n"
            "+log.warning('careful')\n"
            "+author = 'alice'\n"
            "+authorize(user)\n"
            "+token = os.getenv('TOKEN')\n"
            "+timeout = 30\n"
            "+global counter\n"
            "+subprocess.run(cmd)\n"
        )
        cs = ChangeSet(repo="", files=[cfile("app/a.py", diff=diff)])
        pe = rules.collect_process(cs)
        self.assertEqual(
            pe.side_effect_counts,
            {"环境变量": 3, "配置": 2, "日志": 2, "权限/鉴权": 2, "超时/重试": 1, "全局状态/进程": 2},
        )
        # 固定类别顺序、再按 path、line 排序
        self.assertEqual(
            [(h.category, h.line) for h in pe.side_effect_hits],
            [
                ("环境变量", 2), ("环境变量", 3), ("环境变量", 10),
                ("配置", 4), ("配置", 5),
                ("日志", 6), ("日志", 7),
                ("权限/鉴权", 9), ("权限/鉴权", 10),
                ("超时/重试", 11),
                ("全局状态/进程", 12), ("全局状态/进程", 13),
            ],
        )
        for hit in pe.side_effect_hits:
            self.assertEqual(hit.path, "app/a.py")
            self.assertFalse(hit.text.startswith(("+", " ")))
        first = pe.side_effect_hits[0]
        self.assertEqual(first.text, "os.environ['NEW'] = '1'")
        self.assertEqual(pe.scanned_files, 0)
        self.assertIn("未提供仓库路径", pe.notes[0])

    def test_more_patterns_and_author_not_auth(self) -> None:
        lines = [
            "console.log('x')",
            "print(x, file=sys.stderr)",
            "time.sleep(1)",
            "password = 'p'",
            "secret_key = 's'",
            "permission = 'admin'",
            "role = 'admin'",
            "acl = []",
            "settings = load()",
            "load('.env')",
            "featureFlag = True",
            "configurations = {}",
            "os.system('ls')",
            "sys.path.append('x')",
            "os.getenv('A')",
            "author_name = 'bob'",
        ]
        cs = ChangeSet(files=[cfile("x.py", diff=added_diff("x.py", lines))])
        pe = rules.collect_process(cs)
        self.assertEqual(pe.side_effect_counts["日志"], 2)
        self.assertEqual(pe.side_effect_counts["超时/重试"], 1)
        self.assertEqual(pe.side_effect_counts["权限/鉴权"], 5)
        self.assertEqual(pe.side_effect_counts["配置"], 3)
        self.assertEqual(pe.side_effect_counts["全局状态/进程"], 2)
        self.assertEqual(pe.side_effect_counts["环境变量"], 1)

    def test_identifier_boundaries_console_warn_and_error(self) -> None:
        lines = [
            "request_timeout = 5",
            "timeouts = []",
            "max_retries = 3",
            "retries = 2",
            "retryable = True",
            "exponential_backoff = 1",
            "refresh_token = get()",
            "oauth2_client = None",
            "unauthorized = True",
            "is_authorized = True",
            "please_authorize(user)",
            "permissions = []",
            "user_role = 'admin'",
            "tokens = []",
            "password_hash = 'x'",
            "client_secret = 'y'",
            "acls = []",
            "console.error('bad')",
            "console.warn('warn')",
            "console.info('info')",
            "log.Printf('x')",
            "log.Println('y')",
            "author = 'x'",
            "author_name = 'y'",
            "authority = 'z'",
            "tokenizer = 1",
            "tokenize(input)",
            "roleplay = 1",
            "configurations = {}",
        ]
        cs = ChangeSet(files=[cfile("x.py", diff=added_diff("x.py", lines))])
        pe = rules.collect_process(cs)
        self.assertEqual(
            pe.side_effect_counts,
            {"日志": 5, "权限/鉴权": 11, "超时/重试": 6},
        )
        hits = {(h.category, h.line) for h in pe.side_effect_hits}
        for line_no in (1, 2, 3, 4, 5, 6):
            self.assertIn(("超时/重试", line_no), hits)
        for line_no in (7, 8, 9, 10, 11, 12, 13, 14, 15, 16, 17):
            self.assertIn(("权限/鉴权", line_no), hits)
        for line_no in (18, 19, 20, 21, 22):
            self.assertIn(("日志", line_no), hits)
        for line_no in (23, 24, 25, 26, 27, 28, 29):
            self.assertNotIn(line_no, {h.line for h in pe.side_effect_hits})

    def test_per_category_hit_cap_keeps_total_count(self) -> None:
        lines = [f'os.environ["K{i}"] = "1"' for i in range(25)]
        cs = ChangeSet(files=[cfile("many.py", diff=added_diff("many.py", lines))])
        pe = rules.collect_process(cs)
        self.assertEqual(pe.side_effect_counts["环境变量"], 25)
        env_hits = [h for h in pe.side_effect_hits if h.category == "环境变量"]
        self.assertEqual(len(env_hits), 20)
        self.assertEqual([h.line for h in env_hits], list(range(1, 21)))
        self.assertEqual(len(pe.side_effect_hits), 20)
        self.assertNotIn("配置", pe.side_effect_counts)
        self.assertEqual(pe.side_effect_counts, {"环境变量": 25})

    def test_hits_sorted_by_path_then_line(self) -> None:
        cs = ChangeSet(
            files=[
                cfile("b.py", diff=added_diff("b.py", ["config = 2"], start=7)),
                cfile("a.py", diff=added_diff("a.py", ["config = 1"], start=3)),
            ]
        )
        pe = rules.collect_process(cs)
        self.assertEqual([(h.path, h.line) for h in pe.side_effect_hits], [("a.py", 3), ("b.py", 7)])
        self.assertEqual(pe.side_effect_counts["配置"], 2)

    def test_text_truncated_to_160(self) -> None:
        long_line = "os.environ['X'] = '" + "a" * 300 + "'"
        cs = ChangeSet(files=[cfile("a.py", diff=added_diff("a.py", [long_line]))])
        pe = rules.collect_process(cs)
        self.assertEqual(len(pe.side_effect_hits[0].text), 160)


# ---------------------------------------------------------------- 过程层：新依赖登记

class TestNewDependencies(TempRepoCase):
    def test_registered_unregistered_and_skipped(self) -> None:
        repo = self.make_repo()
        write(repo, "requirements.txt", "requests>=2.0\nPyYAML==6.0\npython-dotenv==1.0\nPillow>=10\n")
        write(repo, "pyproject.toml", '[project]\nname = "demo"\ndependencies = ["click>=8"]\n')
        write(repo, "package.json", '{"dependencies": {"lodash": "^4.17.21"}, "devDependencies": {"vitest": "^1.0"}}\n')
        write(repo, "web/package.json", '{"dependencies": {"axios": "^1.6.0"}}\n')
        write(repo, "app/__init__.py", "")
        write(repo, "app/local_mod.py", "x = 1\n")
        write(repo, "helper.py", "x = 1\n")
        write(repo, "src/srcpkg/__init__.py", "")
        commit_all(repo, "base")

        write(repo, "app/main.py", """from __future__ import annotations
import os
import sys
import requests
import yaml
import flask
from dotenv import load_dotenv
import PIL
import click
import app
import app.local_mod
import helper
import srcpkg
from . import relative_mod
from .local_mod import something
""")
        write(repo, "web/src/page.ts", """import React from 'react'
import { merge } from 'lodash/merge'
import { expect } from 'vitest'
import axios from 'axios'
import { x } from './local'
import fs from 'node:fs'
import path from 'path'
import { readFile } from 'fs/promises'
import pkg from '@scope/pkg/sub'
import 'side-effect-pkg'
const _ = require('lodash')
// import fake from 'commented-pkg'
""")
        # 不同祖先链的文件导入同一个包：registered 判定保持一致（汇总祖先清单）
        write(repo, "scripts/tool.js", "import axios from 'axios'\n")
        cs = collect_changes(str(repo), "working")
        pe = rules.collect_process(cs)

        py = [d for d in pe.new_dependencies if d.language == "python"]
        self.assertEqual([(d.import_name, d.name) for d in py], [
            ("requests", "requests"),
            ("yaml", "pyyaml"),
            ("flask", "flask"),
            ("dotenv", "python-dotenv"),
            ("PIL", "pillow"),
            ("click", "click"),
        ])
        by_import = {d.import_name: d for d in py}
        self.assertTrue(by_import["requests"].registered)
        self.assertEqual(by_import["requests"].registered_in, "requirements.txt")
        self.assertTrue(by_import["yaml"].registered)
        self.assertEqual(by_import["yaml"].registered_in, "requirements.txt")
        self.assertTrue(by_import["dotenv"].registered)
        self.assertEqual(by_import["PIL"].name, "pillow")
        self.assertTrue(by_import["click"].registered)
        self.assertEqual(by_import["click"].registered_in, "pyproject.toml")
        self.assertIs(by_import["flask"].registered, False)
        self.assertIsNone(by_import["flask"].registered_in)
        self.assertIn("未找到", by_import["flask"].note)
        self.assertEqual(len(py), 6)  # stdlib、本地模块与相对导入都不算

        js = [d for d in pe.new_dependencies if d.language == "js"]
        # changeset 按路径排序：scripts/tool.js 在 web/src/page.ts 之前
        self.assertEqual(
            [d.import_name for d in js],
            ["axios", "react", "lodash", "vitest", "axios", "@scope/pkg", "side-effect-pkg", "lodash"],
        )
        self.assertEqual(js[0].path, "scripts/tool.js")
        # scripts/tool.js 的祖先链不含 web/package.json，但同一包名判定与 page.ts 一致
        self.assertTrue(js[0].registered)
        self.assertEqual(js[0].registered_in, "web/package.json")
        self.assertIs(js[1].registered, False)  # react 未在任何 package.json 登记
        self.assertEqual(js[2].name, "lodash")
        self.assertTrue(js[2].registered)
        self.assertEqual(js[2].registered_in, "package.json")
        self.assertTrue(js[3].registered)
        self.assertEqual(js[4].path, "web/src/page.ts")
        self.assertTrue(js[4].registered)
        self.assertEqual(js[4].registered_in, "web/package.json")
        self.assertIs(js[5].registered, False)  # @scope/pkg/sub 归约为 @scope/pkg
        self.assertEqual(js[5].name, "@scope/pkg")
        self.assertIs(js[6].registered, False)
        self.assertTrue(js[7].registered)  # 同文件重复导入：保留每个位置，判定一致
        self.assertEqual(js[7].registered_in, "package.json")
        self.assertTrue(all(d.line > 0 for d in js))

    def test_no_manifest_marks_none(self) -> None:
        repo = self.make_repo()
        write(repo, "main.py", "import flask\n")
        write(repo, "web/a.js", "import x from 'left-pad'\n")
        cs = collect_changes(str(repo), "working")
        pe = rules.collect_process(cs)
        py = [d for d in pe.new_dependencies if d.language == "python"]
        js = [d for d in pe.new_dependencies if d.language == "js"]
        self.assertEqual(len(py), 1)
        self.assertIsNone(py[0].registered)
        self.assertIn("未找到", py[0].note)
        self.assertEqual(len(js), 1)
        self.assertIsNone(js[0].registered)
        self.assertIn("package.json", js[0].note)

    def test_changed_manifest_added_lines_count_as_registered(self) -> None:
        repo = self.make_repo()
        cs = ChangeSet(
            repo=str(repo),
            files=[
                cfile("app.py", diff=added_diff("app.py", ["import flask", "import requests"], start=3)),
                cfile("requirements.txt", diff=added_diff("requirements.txt", ["flask>=3.0"])),
                cfile("web/page.js", diff=added_diff("web/page.js", ["import axios from 'axios'"])),
                cfile(
                    "package.json",
                    diff=added_diff(
                        "package.json",
                        ['  "dependencies": {', '    "axios": "^1.0.0",', '    "test": "jest"', '  }'],
                    ),
                ),
            ],
        )
        pe = rules.collect_process(cs)
        by_import = {d.import_name: d for d in pe.new_dependencies}
        self.assertTrue(by_import["flask"].registered)
        self.assertEqual(by_import["flask"].registered_in, "requirements.txt")
        self.assertIs(by_import["requests"].registered, False)
        self.assertTrue(by_import["axios"].registered)
        self.assertEqual(by_import["axios"].registered_in, "package.json")

    def test_local_module_in_src_and_file_dir(self) -> None:
        repo = self.make_repo()
        write(repo, "src/srclib/__init__.py", "")
        write(repo, "pkg/__init__.py", "")
        write(repo, "pkg/neighbor.py", "")
        commit_all(repo, "base")
        write(repo, "pkg/mod.py", "import srclib\nimport neighbor\nimport flask\n")
        cs = collect_changes(str(repo), "working")
        pe = rules.collect_process(cs)
        self.assertEqual([d.import_name for d in pe.new_dependencies], ["flask"])

    def test_js_multiline_imports_aliases_and_builtins(self) -> None:
        lines = [
            "import {",                                      # 1
            "  useState,",                                   # 2
            "} from 'react'",                                # 3
            "export {",                                      # 4
            "  merge,",                                      # 5
            "} from 'lodash'",                               # 6
            "export * from 'left-pad'",                      # 7
            "const lazy = () => import('dayjs')",            # 8
            "import 'side-effect-pkg'",                      # 9
            "export { default as X } from '@scope/pkg/sub'", # 10
            "const _ = require('require-pkg')",              # 11
            "import X from '@/components/X'",
            "import y from '~/local'",
            "import z from '~@/scope/x'",
            "import f from 'file:./x'",
            "import v from 'virtual:foo'",
            "import h from 'https://cdn.example.com/x.js'",
            "import d from 'data:text/js,1'",
            "import i from '#internal'",
            "import m from 'module'",
            "import t from 'timers/promises'",
            "import p from 'process/promises'",
            "import s from 'stream/promises'",
            "import u from 'util/types'",
            "import a from 'assert/strict'",
            "import n from 'node:fs'",
            "import abs from '/abs/path'",
            "// import fake from 'commented-pkg'",
            'const text = "import evil from \'fake-pkg\'"',
        ]
        cs = ChangeSet(files=[cfile("web/page.ts", diff=added_diff("web/page.ts", lines))])
        pe = rules.collect_process(cs)
        self.assertEqual(
            [(d.import_name, d.line) for d in pe.new_dependencies],
            [
                ("react", 1),
                ("lodash", 4),
                ("left-pad", 7),
                ("dayjs", 8),
                ("side-effect-pkg", 9),
                ("@scope/pkg", 10),
                ("require-pkg", 11),
            ],
        )
        self.assertTrue(all(d.registered is None for d in pe.new_dependencies))

    def test_setup_py_dependencies_registered(self) -> None:
        repo = self.make_repo()
        write(
            repo,
            "setup.py",
            "from setuptools import setup\n"
            "setup(\n"
            "    name='demo',\n"
            "    install_requires=[\n"
            "        'requests[socks]>=2; python_version >= \"3.8\"',\n"
            "    ],\n"
            "    extras_require={'dev': ['pytest>=7']},\n"
            ")\n",
        )
        commit_all(repo, "base")
        write(repo, "app.py", "import requests\nimport pytest\n")
        cs = collect_changes(str(repo), "working")
        pe = rules.collect_process(cs)
        by_import = {d.import_name: d for d in pe.new_dependencies}
        self.assertTrue(by_import["requests"].registered)
        self.assertEqual(by_import["requests"].registered_in, "setup.py")
        self.assertTrue(by_import["pytest"].registered)
        self.assertEqual(by_import["pytest"].registered_in, "setup.py")

    def test_poetry_dependencies(self) -> None:
        repo = self.make_repo()
        write(
            repo,
            "pyproject.toml",
            '[tool.poetry.dependencies]\npython = "^3.12"\nrequests = "^2.0"\n\n'
            '[tool.poetry.group.dev.dependencies]\npytest = "^8.0"\n',
        )
        write(repo, "main.py", "import requests\nimport pytest\n")
        cs = collect_changes(str(repo), "working")
        pe = rules.collect_process(cs)
        by_import = {d.import_name: d for d in pe.new_dependencies}
        self.assertTrue(by_import["requests"].registered)
        self.assertTrue(by_import["pytest"].registered)
        self.assertEqual(by_import["requests"].registered_in, "pyproject.toml")


# ---------------------------------------------------------------- setup.py 依赖解析

class TestSetupPyParsing(unittest.TestCase):
    def test_ast_markers_extras_and_variable(self) -> None:
        text = (
            "from setuptools import setup\n"
            "reqs = [\"requests[socks]>=2\", \"pywin32>=1; sys_platform == 'win32'\"]\n"
            "setup(\n"
            "    name=\"demo\",\n"
            "    install_requires=reqs + [\"click>=8; python_version >= '3.8'\"],\n"
            "    setup_requires=[\"setuptools>=61\"],\n"
            "    tests_require=(\"pytest\",),\n"
            "    extras_require={\n"
            "        \"dev\": [\"black>=23\", \"mypy; python_version < '3.9'\"],\n"
            "        \"test\": [\"pytest-cov>=4\"],\n"
            "    },\n"
            ")\n"
        )
        self.assertEqual(
            rules._parse_setup_py(text),
            {
                "requests", "pywin32", "click", "setuptools", "pytest",
                "black", "mypy", "pytest-cov",
            },
        )

    def test_setuptools_attribute_and_extras_variable(self) -> None:
        text = (
            "import setuptools\n"
            "extras = {'dev': ['pytest>=7'], 'docs': ['sphinx>=7']}\n"
            "setuptools.setup(\n"
            "    install_requires=['flask>=3', 'requests[socks]>=2'],\n"
            "    extras_require=extras,\n"
            ")\n"
        )
        self.assertEqual(
            rules._parse_setup_py(text),
            {"flask", "requests", "pytest", "sphinx"},
        )

    def test_star_kwargs_dict(self) -> None:
        text = (
            "kw = {'install_requires': ['a'], 'extras_require': {'dev': ['b']}}\n"
            "setup(**kw)\n"
        )
        self.assertEqual(rules._parse_setup_py(text), {"a", "b"})

    def test_syntax_error_falls_back_to_scanner(self) -> None:
        text = (
            "print 'legacy python 2 syntax'\n"
            "reqs = [\n"
            "    'requests[socks]>=2; python_version < \"3.9\"',\n"
            "    \"pandas>=2\",\n"
            "]\n"
            "extras = {\n"
            "    'dev': ['pytest>=7'],\n"
            "    'docs': ['sphinx', 'myst-parser>=2'],\n"
            "}\n"
            "setup(\n"
            "    install_requires=reqs,\n"
            "    extras_require=extras,\n"
            "    tests_require=['mock'],\n"
            ")\n"
        )
        self.assertEqual(
            rules._parse_setup_py(text),
            {"requests", "pandas", "pytest", "sphinx", "myst-parser", "mock"},
        )

    def test_syntax_error_inline_fallback_nested_brackets(self) -> None:
        text = (
            "def broken(:\n"
            "setup(install_requires=['a>=1', 'b[c]>=2; os_name == \"x\"'],\n"
            "      extras_require={'x': ['d'], 'y': ['e>=2']})\n"
        )
        self.assertEqual(rules._parse_setup_py(text), {"a", "b", "d", "e"})


# ---------------------------------------------------------------- 过程层：range 模式快照来源

class TestProcessSourceSnapshot(TempRepoCase):
    def test_range_mode_reads_head_snapshot_not_workspace(self) -> None:
        repo = self.make_repo()
        write(repo, "README.md", "base\n")
        base = commit_all(repo, "base")
        write(repo, "app.py", "import flask\n\ndef target(x):\n    return x\n")
        write(repo, "requirements.txt", "")
        head = commit_all(repo, "head")
        # head 提交后污染工作区：登记依赖、新建调用方
        write(repo, "requirements.txt", "flask>=3\n")
        write(repo, "dirty_caller.py", "from info_lens import target\ntarget(1)\n")

        cs = collect_changes(str(repo), "range", base=base, head=head)
        pe = rules.collect_process(cs)
        deps = [d for d in pe.new_dependencies if d.import_name == "flask"]
        self.assertEqual(len(deps), 1)
        self.assertIs(deps[0].registered, False)
        self.assertIsNone(deps[0].registered_in)
        self.assertEqual(pe.affected_callers, [])  # dirty_caller.py 不在 head 快照
        self.assertIn("range 模式：过程层基于 head 快照", pe.notes)

    def test_range_mode_keeps_head_manifest_and_callers_when_workspace_diverges(self) -> None:
        repo = self.make_repo()
        write(repo, "use.py", "from info_lens import target\ntarget(1)\n")
        base = commit_all(repo, "base")
        write(repo, "app.py", "import flask\n\ndef target(x):\n    return x\n")
        write(repo, "requirements.txt", "flask>=3\n")
        head = commit_all(repo, "head")
        # 工作区删除登记、改写调用方与定义文件
        write(repo, "requirements.txt", "")
        write(repo, "use.py", "# rewritten\n")
        write(repo, "app.py", "# workspace changed\n")

        cs = collect_changes(str(repo), "range", base=base, head=head)
        pe = rules.collect_process(cs)
        deps = [d for d in pe.new_dependencies if d.import_name == "flask"]
        self.assertEqual(len(deps), 1)
        self.assertTrue(deps[0].registered)
        self.assertEqual(deps[0].registered_in, "requirements.txt")
        callers = {
            ac.symbol: [(c.path, c.line) for c in ac.callers]
            for ac in pe.affected_callers
        }
        self.assertEqual(callers.get("target"), [("use.py", 2)])


# ---------------------------------------------------------------- 过程层：定义体修改识别

class TestModifiedDefinitions(TempRepoCase):
    def test_multiline_python_signature_param_added_detects_callers(self) -> None:
        repo = self.make_repo()
        write(repo, "orders.py", "def create_order(\n    user_id,\n    items,\n):\n    return user_id\n")
        write(repo, "caller.py", "from orders import create_order\n\ncreate_order(1, [])\n")
        commit_all(repo, "base")
        write(
            repo,
            "orders.py",
            "def create_order(\n    user_id,\n    items,\n    coupon_code=None,\n):\n    return user_id\n",
        )
        cs = collect_changes(str(repo), "working")
        pe = rules.collect_process(cs)
        by_sym = {ac.symbol: ac for ac in pe.affected_callers}
        self.assertIn("create_order", by_sym)
        self.assertEqual(by_sym["create_order"].defined_in, ["orders.py"])
        self.assertEqual(
            [(c.path, c.line) for c in by_sym["create_order"].callers],
            [("caller.py", 3)],
        )

    def test_pep695_generic_signature_change(self) -> None:
        repo = self.make_repo()
        write(repo, "gen.py", "def transform[T](x: T) -> T:\n    return x\n")
        write(repo, "use_gen.py", "from gen import transform\nresult = transform(1)\n")
        commit_all(repo, "base")
        write(repo, "gen.py", "def transform[T: int](x: T) -> T:\n    return x\n")
        cs = collect_changes(str(repo), "working")
        pe = rules.collect_process(cs)
        by_sym = {ac.symbol: ac for ac in pe.affected_callers}
        self.assertIn("transform", by_sym)
        self.assertEqual(
            [(c.path, c.line) for c in by_sym["transform"].callers],
            [("use_gen.py", 2)],
        )

    def test_ts_generic_function_signature_change(self) -> None:
        repo = self.make_repo()
        write(repo, "web/api.ts", "export function fetchUser<T>(id: T) {\n  return id\n}\n")
        write(repo, "web/use.ts", "import { fetchUser } from './api'\nconst u = fetchUser('1')\n")
        commit_all(repo, "base")
        write(
            repo,
            "web/api.ts",
            "export function fetchUser<T extends string>(id: T) {\n  return id\n}\n",
        )
        cs = collect_changes(str(repo), "working")
        pe = rules.collect_process(cs)
        by_sym = {ac.symbol: ac for ac in pe.affected_callers}
        self.assertIn("fetchUser", by_sym)
        self.assertEqual(by_sym["fetchUser"].defined_in, ["web/api.ts"])
        self.assertEqual(
            [(c.path, c.line) for c in by_sym["fetchUser"].callers],
            [("web/use.ts", 2)],
        )

    def test_body_only_change_and_unrelated_context_definitions(self) -> None:
        diff = (
            "diff --git a/core.py b/core.py\n"
            "--- a/core.py\n"
            "+++ b/core.py\n"
            "@@ -1,7 +1,10 @@\n"
            " def untouched(a):\n"
            "     return a\n"
            " \n"
            "+FLAG = 1\n"
            " \n"
            " def touched(b):\n"
            "-    return b\n"
            "+    return b + 1\n"
            "+    # 注释\n"
            " def after(c):\n"
            "     return c\n"
        )
        defs = rules._extract_definitions([(cfile("core.py", diff=diff), parse_diff_lines(diff))])
        self.assertEqual(defs, {"touched": {"core.py"}})

    def test_multi_hunk_does_not_bleed_body_into_next_hunk(self) -> None:
        diff = (
            "diff --git a/a.py b/a.py\n"
            "--- a/a.py\n"
            "+++ b/a.py\n"
            "@@ -1,4 +1,5 @@\n"
            " x = 1\n"
            "+y = 2\n"
            " def alpha():\n"
            "     return 1\n"
            "@@ -50,4 +51,5 @@\n"
            " def beta():\n"
            "     z = 1\n"
            "+    w = 2\n"
            "     return z\n"
        )
        defs = rules._extract_definitions([(cfile("a.py", diff=diff), parse_diff_lines(diff))])
        self.assertEqual(defs, {"beta": {"a.py"}})

    def test_context_comment_parens_do_not_break_body_boundary(self) -> None:
        diff = (
            "diff --git a/core.py b/core.py\n"
            "--- a/core.py\n"
            "+++ b/core.py\n"
            "@@ -1,6 +1,7 @@\n"
            " def first(x):  # note (unclosed\n"
            "     return x\n"
            " \n"
            "+X = 1\n"
            " \n"
            " def second(y):\n"
            "-    return y\n"
            "+    return y + 1\n"
        )
        defs = rules._extract_definitions([(cfile("core.py", diff=diff), parse_diff_lines(diff))])
        self.assertEqual(defs, {"second": {"core.py"}})

    def test_single_line_arrow_generic_and_js_method(self) -> None:
        cases = [
            (
                "web/a.ts",
                "diff --git a/web/a.ts b/web/a.ts\n"
                "--- a/web/a.ts\n"
                "+++ b/web/a.ts\n"
                "@@ -1,3 +1,3 @@\n"
                "-export const mapItem = (x: number) => {\n"
                "+export const mapItem = <T>(x: T): T => {\n"
                "   return x\n"
                " }\n",
                {"mapItem": {"web/a.ts"}},
            ),
            (
                "web/b.ts",
                "diff --git a/web/b.ts b/web/b.ts\n"
                "--- a/web/b.ts\n"
                "+++ b/web/b.ts\n"
                "@@ -1,5 +1,5 @@\n"
                " export class Widget {\n"
                "-  draw(w: number) {\n"
                "+  draw(w: number, h: number) {\n"
                "     return w\n"
                "   }\n"
                " }\n",
                {"Widget": {"web/b.ts"}, "draw": {"web/b.ts"}},
            ),
            (
                "app/single.py",
                "diff --git a/app/single.py b/app/single.py\n"
                "--- a/app/single.py\n"
                "+++ b/app/single.py\n"
                "@@ -1 +1 @@\n"
                "-def one_line(x): return x\n"
                "+def one_line(x): return x + 1\n",
                {"one_line": {"app/single.py"}},
            ),
        ]
        for path, diff, expected in cases:
            with self.subTest(path=path):
                defs = rules._extract_definitions([(cfile(path, diff=diff), parse_diff_lines(diff))])
                self.assertEqual(defs, expected)


# ---------------------------------------------------------------- 过程层：受影响调用方

class TestAffectedCallers(TempRepoCase):
    def test_python_and_js_callers(self) -> None:
        repo = self.make_repo()
        write(
            repo,
            "app/service.py",
            "def compute_total(items):\n    return sum(items)\n\n"
            "def legacy_api(x):\n    return x\n\n"
            "def get(x):\n    return x\n\n"
            "def _private(x):\n    return x\n",
        )
        write(
            repo,
            "app/caller.py",
            "from app.service import compute_total\n\ndef run():\n    return compute_total([1, 2])\n",
        )
        write(repo, "app/dup.py", "def compute_total(x):\n    return x\n\nvalue = compute_total(3)\n")
        write(repo, "app/legacy_user.py", "from app.service import legacy_api\nresult = legacy_api(1)\n")
        write(repo, "app/other.py", "get(1)\n_private(2)\n")
        write(
            repo,
            "web/widget.js",
            "export function renderWidget(a) {\n  return a\n}\n\n"
            "export const formatCell = (v) => v;\n\n"
            "export class ChartView {\n  draw() {}\n}\n",
        )
        write(
            repo,
            "web/consumer.js",
            "import { renderWidget } from './widget'\nconst x = renderWidget(1)\n"
            "function renderWidget(a) { return a }\nformatCell(2)\nnew ChartView()\n",
        )
        write(repo, "web/another.ts", "renderWidget(2)\n")
        write(repo, "app/store.py", "class UserStore:\n    pass\n")
        write(repo, "app/store_user.py", "UserStore()\n")
        write(repo, "README.md", "renderWidget(3)\n")
        write(repo, "node_modules/pkg/index.js", "renderWidget(9)\n")
        write(repo, "reports/old_caller.py", "renderWidget(10)\n")
        write(repo, ".hidden/caller.py", "renderWidget(11)\n")
        commit_all(repo, "base")

        # 改动定义：修改参数、删除旧定义、改动 JS 函数/箭头函数/类
        write(
            repo,
            "app/service.py",
            "def compute_total(items, weights):\n    return sum(items)\n\n"
            "def legacy_api(x, y):\n    return x + y\n\n"
            "def get(x):\n    return x\n\n"
            "def _private(x):\n    return x\n",
        )
        write(
            repo,
            "web/widget.js",
            "export function renderWidget(a, b) {\n  return a + b\n}\n\n"
            "export const formatCell = (v, w) => v + w;\n\n"
            "export class ChartView { // 视图\n  draw() {}\n}\n",
        )
        write(repo, "app/store.py", "class UserStore(object):\n    pass\n")
        # 改动文件内的引用不计
        write(repo, "app/new_caller.py", "from app.service import compute_total\ncompute_total([1])\n")
        write(repo, "web/new_use.js", "renderWidget(1)\n")

        cs = collect_changes(str(repo), "working")
        pe = rules.collect_process(cs)

        symbols = [ac.symbol for ac in pe.affected_callers]
        self.assertEqual(
            symbols,
            ["ChartView", "UserStore", "compute_total", "formatCell", "legacy_api", "renderWidget"],
        )
        by_sym = {ac.symbol: ac for ac in pe.affected_callers}

        ct = by_sym["compute_total"]
        self.assertEqual(ct.defined_in, ["app/service.py"])
        self.assertEqual([(c.path, c.line) for c in ct.callers], [("app/caller.py", 4), ("app/dup.py", 4)])
        self.assertFalse(ct.truncated)

        legacy = by_sym["legacy_api"]
        self.assertEqual([(c.path, c.line) for c in legacy.callers], [("app/legacy_user.py", 2)])

        rw = by_sym["renderWidget"]
        self.assertEqual(rw.defined_in, ["web/widget.js"])
        # consumer.js 第 3 行是定义行，不计；new_use.js 是改动文件，不计；node_modules/README/隐藏目录不扫描
        self.assertEqual(
            [(c.path, c.line) for c in rw.callers],
            [("web/another.ts", 1), ("web/consumer.js", 2)],
        )
        self.assertEqual([(c.path, c.line) for c in by_sym["formatCell"].callers], [("web/consumer.js", 4)])
        self.assertEqual([(c.path, c.line) for c in by_sym["ChartView"].callers], [("web/consumer.js", 5)])
        self.assertEqual([(c.path, c.line) for c in by_sym["UserStore"].callers], [("app/store_user.py", 1)])

        self.assertEqual(pe.scanned_files, 7)  # 新增 app/store_user.py 计入
        self.assertTrue(pe.notes)
        self.assertIn("7", pe.notes[0])
        self.assertTrue(all(c.path != "app/new_caller.py" for c in ct.callers))
        self.assertTrue(all(c.path not in ("reports/old_caller.py", ".hidden/caller.py") for c in rw.callers))

    def test_removed_definition_is_detected(self) -> None:
        repo = self.make_repo()
        write(repo, "old_mod.py", "def removed_helper(x):\n    return x\n")
        write(repo, "user.py", "removed_helper(1)\n")
        commit_all(repo, "base")
        write(repo, "old_mod.py", "")
        diff = (
            "diff --git a/old_mod.py b/old_mod.py\n"
            "--- a/old_mod.py\n"
            "+++ b/old_mod.py\n"
            "@@ -1,2 +0,0 @@\n"
            "-def removed_helper(x):\n"
            "-    return x\n"
        )
        cs = ChangeSet(repo=str(repo), files=[cfile("old_mod.py", diff=diff, status="M", deleted=2)])
        pe = rules.collect_process(cs)
        self.assertEqual([ac.symbol for ac in pe.affected_callers], ["removed_helper"])
        self.assertEqual(pe.affected_callers[0].defined_in, ["old_mod.py"])
        self.assertEqual(pe.affected_callers[0].callers[0].path, "user.py")

    def test_hit_cap_truncation_and_file_limits(self) -> None:
        repo = self.make_repo()
        write(repo, "many.py", "\n".join(f"target_fn({i})" for i in range(25)) + "\n")
        write(repo, "long.py", "target_fn(" + "x" * 300 + ")\n")
        write(repo, "binary.py", b"target_fn(1)\x00")
        write(repo, "huge.py", "target_fn(1)\n" + "a" * (520 * 1024))
        write(repo, "sub/skip.py", "target_fn(1)\n")
        cs = ChangeSet(
            repo=str(repo),
            files=[cfile("changed.py", diff=added_diff("changed.py", ["def target_fn(x):", "    return x"]))],
        )
        pe = rules.collect_process(cs)
        self.assertEqual([ac.symbol for ac in pe.affected_callers], ["target_fn"])
        ac = pe.affected_callers[0]
        self.assertTrue(ac.truncated)
        self.assertEqual(len(ac.callers), 20)
        paths = {c.path for c in ac.callers}
        self.assertIn("long.py", paths)
        self.assertIn("many.py", paths)
        self.assertNotIn("binary.py", paths)
        self.assertNotIn("huge.py", paths)
        self.assertNotIn("changed.py", paths)
        for hit in ac.callers:
            self.assertLessEqual(len(hit.text), 200)
        long_hit = next(c for c in ac.callers if c.path == "long.py")
        self.assertEqual(len(long_hit.text), 200)
        self.assertEqual(pe.scanned_files, 3)  # long.py、many.py、sub/skip.py


# ---------------------------------------------------------------- 关键词兜底

class TestKeywordGapFallback(unittest.TestCase):
    def _changeset(self) -> ChangeSet:
        export_diff = added_diff(
            "app/export.py",
            [
                "def export_csv(rows):",
                '    """导出 CSV 文件"""',
                "    return retry_with_backoff(rows)",
                "x = 1",
            ],
            start=10,
        )
        widgets_diff = added_diff("app/widgets.py", ["x = 1"])
        return ChangeSet(
            files=[
                cfile("app/export.py", diff=export_diff, status="A", added=4),
                cfile("app/widgets.py", diff=widgets_diff, status="A", added=1),
            ]
        )

    def test_chinese_bigram_english_token_and_statuses(self) -> None:
        items = [
            ("requirement", "必须实现导出功能"),          # 中文 2-gram：导出
            ("requirement", "需要 backoff 机制"),          # 英文 token：backoff
            ("requirement", "支持 PDF 报告生成"),          # 关键词均未命中
            ("constraint", "必须实现功能"),                # 全是停用词 → 无法判断
            ("requirement", "the and for with must should add new use"),  # 英文停用词
            ("requirement", "支持 widgets 模块"),          # 只在改动文件路径命中
            ("constraint", "支持导出 CSV"),
        ]
        gaps = rules.keyword_gap_fallback(items, self._changeset())
        self.assertEqual([g.id for g in gaps], list(range(1, 8)))
        self.assertEqual([g.kind for g in gaps], [
            "requirement", "requirement", "requirement", "constraint",
            "requirement", "requirement", "constraint",
        ])
        self.assertTrue(all(g.source == "rule" for g in gaps))

        g1 = gaps[0]
        self.assertEqual((g1.status, g1.confidence), ("已实现", "可能"))
        self.assertIn("命中关键词 `导出`", g1.note)
        self.assertIn("启发式，不代表真正实现", g1.note)
        self.assertEqual(len(g1.evidence), 1)
        self.assertTrue(g1.evidence[0].startswith("app/export.py:11 — "))
        self.assertIn("导出 CSV 文件", g1.evidence[0])

        g2 = gaps[1]
        self.assertEqual((g2.status, g2.confidence), ("已实现", "可能"))
        self.assertIn("命中关键词 `backoff`", g2.note)
        self.assertTrue(g2.evidence[0].startswith("app/export.py:12 — "))

        g3 = gaps[2]
        self.assertEqual((g3.status, g3.confidence), ("未实现", "可能"))
        self.assertEqual(g3.evidence, [])
        self.assertEqual(g3.note, "规则关键词兜底：新增行与文件名中均未命中关键词（启发式，可能漏判）")

        for g in (gaps[3], gaps[4]):
            self.assertEqual((g.status, g.confidence), ("无法判断", "未验证"))
            self.assertEqual(g.evidence, [])
            self.assertIn("无法", g.note)
            self.assertIn("关键词", g.note)

        g6 = gaps[5]
        self.assertEqual((g6.status, g6.confidence), ("已实现", "可能"))
        self.assertIn("命中关键词 `widgets`", g6.note)
        self.assertEqual(g6.evidence, [])  # 仅路径命中，无新增行证据

        g7 = gaps[6]
        self.assertEqual((g7.status, g7.confidence), ("已实现", "可能"))
        self.assertTrue(any(e.startswith("app/export.py:11 — ") for e in g7.evidence))

    def test_evidence_cap_three_and_summary_limit(self) -> None:
        long_line = "导出说明 " + "啊" * 100
        cs = ChangeSet(
            files=[cfile("a.py", diff=added_diff("a.py", ["导出 A", "导出 B", long_line, "导出 D"]))]
        )
        gaps = rules.keyword_gap_fallback([("requirement", "导出")], cs)
        self.assertEqual(gaps[0].status, "已实现")
        self.assertEqual(len(gaps[0].evidence), 3)
        for ev in gaps[0].evidence:
            summary = ev.split(" — ", 1)[1]
            self.assertLessEqual(len(summary), 60)
        self.assertTrue(gaps[0].evidence[2].startswith("a.py:3 — "))
        self.assertTrue(gaps[0].evidence[2].endswith("…"))

    def test_case_insensitive_latin_match(self) -> None:
        cs = ChangeSet(files=[cfile("a.py", diff=added_diff("a.py", ["EXPORT_CSV = True"]))])
        gaps = rules.keyword_gap_fallback([("requirement", "export")], cs)
        self.assertEqual(gaps[0].status, "已实现")
        self.assertIn("命中关键词 `export`", gaps[0].note)

    def test_empty_items_and_no_added_lines(self) -> None:
        self.assertEqual(rules.keyword_gap_fallback([], self._changeset()), [])
        cs = ChangeSet(files=[cfile("a.py", diff=removed_diff("a.py", ["导出"]))])
        gaps = rules.keyword_gap_fallback([("requirement", "导出")], cs)
        self.assertEqual(gaps[0].status, "未实现")

    def test_english_token_boundaries_and_two_char_whitelist(self) -> None:
        cs = ChangeSet(files=[cfile("a.py", diff=added_diff("a.py", ["capital = 1", "rapid = 2", "api_client = 3"]))])
        gaps = rules.keyword_gap_fallback([("requirement", "支持 api 接口")], cs)
        self.assertEqual(gaps[0].status, "已实现")
        self.assertIn("命中关键词 `api`", gaps[0].note)
        self.assertTrue(gaps[0].evidence[0].startswith("a.py:3 — "))

        # api 不应按子串命中 capital / rapid
        cs2 = ChangeSet(files=[cfile("a.py", diff=added_diff("a.py", ["capital = 1", "rapid = 2"]))])
        gaps2 = rules.keyword_gap_fallback([("requirement", "支持 api 接口")], cs2)
        self.assertEqual(gaps2[0].status, "未实现")

        # 2 字符技术词白名单保留，其余 2 字符 token 丢弃
        self.assertEqual(rules._extract_keywords("接入 xy 与 ci"), ["接入", "ci"])
        self.assertIn("ui", rules._extract_keywords("支持 ui"))
        self.assertIn("db", rules._extract_keywords("db 层"))

    def test_two_char_tech_word_and_chinese_ngram_not_broken_by_stopwords(self) -> None:
        cs = ChangeSet(
            files=[
                cfile(".github/workflows/ci.yml", diff=""),
                cfile("docs/rate.py", diff=added_diff("docs/rate.py", ["# 通过率"])),
            ]
        )
        gaps = rules.keyword_gap_fallback(
            [("requirement", "接入 CI"), ("requirement", "统计通过率")],
            cs,
        )
        self.assertEqual(gaps[0].status, "已实现")
        self.assertIn("命中关键词 `ci`", gaps[0].note)
        self.assertEqual(gaps[0].evidence, [])  # 仅路径命中

        self.assertEqual(gaps[1].status, "已实现")
        self.assertIn("命中关键词 `通过率`", gaps[1].note)
        self.assertEqual(gaps[1].evidence, ["docs/rate.py:1 — # 通过率"])

        keywords = rules._extract_keywords("统计通过率")
        for kw in ("通过率", "统计", "计通过"):
            self.assertIn(kw, keywords)


# ---------------------------------------------------------------- 规则发现

class TestRuleFindings(unittest.TestCase):
    def test_form_findings_and_order(self) -> None:
        form = rules.collect_form(
            ChangeSet(
                files=[
                    cfile("app/a.py", status="M", added=3),
                    cfile("config.yaml", status="M", added=1),
                    cfile("requirements.txt", status="M", added=1),
                    cfile("old.txt", status="D", deleted=2),
                ]
            )
        )
        fs = rules.build_rule_findings(form, CarrierEvidence(), ProcessEvidence(), [])
        self.assertEqual(len(fs), 4)
        self.assertEqual([f.lens for f in fs], ["form"] * 4)
        self.assertTrue(all(f.source == "rule" for f in fs))

        f0 = fs[0]
        self.assertEqual(f0.confidence, "可能")
        self.assertEqual(f0.description, "代码有改动（1 个代码文件），但未改动任何测试文件")
        self.assertEqual(f0.location, "app/a.py:1")

        f1 = fs[1]
        self.assertEqual(f1.confidence, "确定")
        self.assertEqual(f1.description, "改动了配置/构建类文件：config.yaml")
        self.assertEqual(f1.location, "config.yaml:1")

        f2 = fs[2]
        self.assertEqual(f2.confidence, "确定")
        self.assertEqual(f2.description, "改动了依赖清单文件：requirements.txt")
        self.assertEqual(f2.location, "requirements.txt:1")

        f3 = fs[3]
        self.assertEqual(f3.confidence, "可能")
        self.assertEqual(f3.description, "删除了文件：old.txt")
        self.assertEqual(f3.location, "old.txt:1")

    def test_no_code_without_tests_finding_when_tests_touched(self) -> None:
        form = rules.collect_form(
            ChangeSet(files=[cfile("app/a.py", added=1), cfile("tests/test_a.py", added=1)])
        )
        fs = rules.build_rule_findings(form, CarrierEvidence(), ProcessEvidence(), [])
        self.assertFalse(any("未改动任何测试文件" in f.description for f in fs))

    def test_test_only_change_does_not_trigger_code_finding(self) -> None:
        form = rules.collect_form(ChangeSet(files=[cfile("tests/test_a.py", added=1)]))
        self.assertFalse(form.touched_code)
        fs = rules.build_rule_findings(form, CarrierEvidence(), ProcessEvidence(), [])
        self.assertEqual(fs, [])

    def test_code_count_uses_pure_code_files(self) -> None:
        form = rules.collect_form(
            ChangeSet(
                files=[
                    cfile("app/a.py", added=1),
                    cfile("app/b.py", added=1),
                    cfile("setup.py", added=1),
                    cfile("config.json", added=1),
                ]
            )
        )
        fs = rules.build_rule_findings(form, CarrierEvidence(), ProcessEvidence(), [])
        descs = [f.description for f in fs]
        self.assertIn("代码有改动（2 个代码文件），但未改动任何测试文件", descs)

    def test_carrier_failure_finding(self) -> None:
        log = "Ran 2 tests in 0.01s\nFAIL: test_a (m.T)\nAssertionError: bad\nFAILED (failures=1)\n"
        carrier = CarrierEvidence(test_log=parse_test_log(log))
        fs = rules.build_rule_findings(empty_form(), carrier, empty_process(), [])
        self.assertEqual(len(fs), 1)
        f = fs[0]
        self.assertEqual((f.lens, f.confidence, f.source), ("carrier", "确定", "rule"))
        self.assertEqual(f.location, "测试日志:第2行")
        self.assertIn("FAIL: test_a (m.T)", f.description)
        self.assertIn("共 3 条失败/错误行", f.description)
        self.assertIn("失败计数 1", f.description)
        self.assertEqual(f.evidence_refs[0], "测试日志:第2行")

    def test_carrier_claim_only_finding(self) -> None:
        carrier = carrier_with_log("测试全部通过")
        fs = rules.build_rule_findings(empty_form(), carrier, empty_process(), [])
        self.assertEqual(len(fs), 1)
        f = fs[0]
        self.assertEqual((f.confidence, f.location), ("未验证", "测试日志:第1行"))
        self.assertEqual(f.description, "测试日志只有通过之类的文字声称，未发现运行输出或耗时/计数痕迹")

    def test_carrier_summary_only_finding(self) -> None:
        carrier = carrier_with_log("3 passed")
        self.assertEqual(carrier.test_log.knowledge_level, "看到了输出")
        fs = rules.build_rule_findings(empty_form(), carrier, empty_process(), [])
        self.assertEqual(len(fs), 1)
        f = fs[0]
        self.assertEqual((f.confidence, f.location), ("可能", "测试日志:第1行"))
        self.assertEqual(
            f.description,
            "测试日志为汇总输出，缺少逐条运行痕迹（命令/逐用例结果/耗时），无法确认对应本次改动",
        )

    def test_carrier_trace_pass_has_no_log_finding(self) -> None:
        carrier = carrier_with_log(
            "tests/test_a.py::test_one PASSED\ntests/test_a.py::test_two PASSED\n2 passed in 0.01s\n"
        )
        self.assertEqual(carrier.test_log.knowledge_level, "看到了运行痕迹")
        fs = rules.build_rule_findings(empty_form(), carrier, empty_process(), [])
        self.assertEqual(fs, [])

    def test_carrier_trace_without_summary_is_untrusted_output(self) -> None:
        carrier = carrier_with_log("tests/test_a.py::test_one PASSED\ntests/test_a.py::test_two PASSED\n")
        self.assertEqual(carrier.test_log.knowledge_level, "看到了运行痕迹")
        fs = rules.build_rule_findings(empty_form(), carrier, empty_process(), [])
        self.assertEqual(len(fs), 1)
        self.assertEqual((fs[0].confidence, fs[0].lens), ("可能", "carrier"))
        self.assertEqual(fs[0].description, "测试日志只有收集/准备类输出，未见通过计数或结果汇总")

    def test_carrier_zero_tests_finding(self) -> None:
        carrier = carrier_with_log("Ran 0 tests in 0.000s\nOK\n")
        fs = rules.build_rule_findings(empty_form(), carrier, empty_process(), [])
        self.assertEqual(len(fs), 1)
        f = fs[0]
        self.assertEqual((f.lens, f.confidence, f.location), ("carrier", "确定", "测试日志:第1行"))
        self.assertEqual(f.description, "测试日志显示未执行任何测试（0 个用例）")

    def test_carrier_collected_only_finding(self) -> None:
        carrier = carrier_with_log("collected 5 items\n")
        fs = rules.build_rule_findings(empty_form(), carrier, empty_process(), [])
        self.assertEqual(len(fs), 1)
        f = fs[0]
        self.assertEqual((f.lens, f.confidence, f.location), ("carrier", "可能", "测试日志:第1行"))
        self.assertEqual(f.description, "测试日志只有收集/准备类输出，未见通过计数或结果汇总")

    def test_carrier_truncated_finding(self) -> None:
        carrier = CarrierEvidence(truncated_files=["big.py", "other.py"])
        fs = rules.build_rule_findings(empty_form(), carrier, empty_process(), [])
        self.assertEqual(len(fs), 1)
        f = fs[0]
        self.assertEqual((f.confidence, f.location), ("确定", "big.py:1"))
        self.assertEqual(f.description, "有 2 个文件的 diff 被截断，报告未完整呈现")
        self.assertEqual(f.evidence_refs, ["big.py:1", "other.py:1"])

    def test_process_findings(self) -> None:
        process = ProcessEvidence(
            affected_callers=[
                AffectedCaller(
                    symbol="compute",
                    defined_in=["a.py"],
                    callers=[
                        CallerHit(path="b.py", line=4, text="compute(1)"),
                        CallerHit(path="c.py", line=7, text=""),
                    ],
                )
            ],
            new_dependencies=[
                NewDependency(name="flask", import_name="flask", language="python", path="app/main.py", line=3, registered=False, note=""),
                NewDependency(name="left-pad", import_name="left-pad", language="js", path="web/a.js", line=2, registered=None, note=""),
                NewDependency(name="requests", import_name="requests", language="python", path="app/main.py", line=1, registered=True, registered_in="requirements.txt"),
            ],
            side_effect_counts={"环境变量": 2, "配置": 0, "日志": 1},
            side_effect_hits=[
                SideEffectHit(category="环境变量", path="a.py", line=2, text="os.environ"),
                SideEffectHit(category="环境变量", path="a.py", line=5, text="os.getenv"),
                SideEffectHit(category="日志", path="b.py", line=9, text="logger.info"),
            ],
        )
        fs = rules.build_rule_findings(empty_form(), CarrierEvidence(), process, [])
        self.assertEqual(len(fs), 5)
        self.assertEqual([f.lens for f in fs], ["process"] * 5)

        caller = fs[0]
        self.assertEqual((caller.confidence, caller.location), ("可能", "b.py:4"))
        self.assertEqual(caller.evidence_refs, ["b.py:4", "c.py:7"])
        self.assertIn("符号 `compute`", caller.description)
        self.assertIn("b.py:4, c.py:7", caller.description)
        self.assertIn("可能未同步更新", caller.description)

        dep_false = fs[1]
        self.assertEqual((dep_false.confidence, dep_false.location), ("可能", "app/main.py:3"))
        self.assertEqual(
            dep_false.description,
            "代码新增第三方依赖 `flask`（app/main.py:3），但在依赖清单中未见登记",
        )

        dep_none = fs[2]
        self.assertEqual((dep_none.confidence, dep_none.location), ("未验证", "web/a.js:2"))
        self.assertEqual(dep_none.description, "未找到依赖清单，无法确认新增依赖 `left-pad` 是否登记")

        se_env = fs[3]
        self.assertEqual((se_env.confidence, se_env.location), ("可能", "a.py:2"))
        self.assertIn("副作用扫描命中「环境变量」：2 处", se_env.description)
        self.assertIn("a.py:2 `os.environ`", se_env.description)
        self.assertIn("请确认是否属于本次需求且已声明", se_env.description)
        self.assertEqual(se_env.evidence_refs, ["a.py:2", "a.py:5"])

        se_log = fs[4]
        self.assertEqual(se_log.location, "b.py:9")
        self.assertIn("副作用扫描命中「日志」：1 处", se_log.description)

    def test_gap_findings_cap_ten(self) -> None:
        gaps = [
            gap_item(i, "未实现", "requirement" if i % 2 else "constraint", f"缺失文本{i}")
            for i in range(1, 13)
        ] + [gap_item(13, "已实现"), gap_item(14, "无法判断")]
        fs = rules.build_rule_findings(empty_form(), CarrierEvidence(), empty_process(), gaps)
        self.assertEqual(len(fs), 10)
        self.assertEqual([f.location for f in fs], [f"缺失项 #{i}" for i in range(1, 11)])
        self.assertTrue(all(f.lens == "gap" and f.confidence == "可能" and f.source == "rule" for f in fs))
        self.assertEqual(fs[0].description, "需求「缺失文本1」在本次改动中未找到实现迹象（规则关键词兜底，需人工确认）")
        self.assertIn("硬约束「缺失文本2」", fs[1].description)

    def test_findings_lens_order_form_carrier_process_gap(self) -> None:
        form = rules.collect_form(ChangeSet(files=[cfile("app/a.py", added=1)]))
        carrier = CarrierEvidence(test_log=parse_test_log("FAIL: test_a"))
        process = ProcessEvidence(
            new_dependencies=[
                NewDependency(name="flask", import_name="flask", language="python", path="app/a.py", line=1, registered=False)
            ],
            side_effect_counts={"日志": 1},
            side_effect_hits=[SideEffectHit(category="日志", path="app/a.py", line=1, text="logger.info")],
        )
        gaps = [gap_item(1, "未实现")]
        fs = rules.build_rule_findings(form, carrier, process, gaps)
        self.assertEqual([f.lens for f in fs], ["form", "carrier", "process", "process", "gap"])


# ---------------------------------------------------------------- 待判断问题

class TestRuleOpenQuestions(unittest.TestCase):
    def test_without_log_fixed_two(self) -> None:
        qs = rules.build_rule_open_questions(empty_form(), CarrierEvidence(), empty_process(), [])
        self.assertEqual(
            [q.text for q in qs],
            [
                "未提供测试日志：你打算用什么测试或可复现步骤验证结果等价？",
                "验证需要覆盖哪些你关心的业务场景？",
            ],
        )
        self.assertTrue(all(q.source == "rule" for q in qs))

    def test_with_log_fixed_two(self) -> None:
        qs = rules.build_rule_open_questions(empty_form(), carrier_with_log("3 passed"), empty_process(), [])
        self.assertEqual(
            [q.text for q in qs[:2]],
            [
                "本次测试/日志覆盖的场景，是否覆盖了你关心的业务场景？",
                "测试断言所期望的结果，是否是你真正想要的结果？",
            ],
        )

    def test_conditional_questions(self) -> None:
        carrier = CarrierEvidence(
            truncated_files=["big.py"],
            test_log=parse_test_log("FAIL: test_x\nFAILED (failures=1)"),
        )
        process = ProcessEvidence(
            affected_callers=[AffectedCaller(symbol="compute", callers=[CallerHit(path="b.py", line=4)])],
            new_dependencies=[
                NewDependency(name="flask", import_name="flask", language="python", path="a.py", line=1, registered=False)
            ],
        )
        gaps = [gap_item(1, "未实现"), gap_item(2, "未实现"), gap_item(3, "无法判断")]
        qs = rules.build_rule_open_questions(empty_form(), carrier, process, gaps)
        texts = [q.text for q in qs]
        self.assertEqual(len(qs), 8)  # 2 固定 + 6 条件，上限 8
        self.assertEqual(texts[2], "有 2 条需求/硬约束未找到实现迹象（见缺失项），是遗漏还是有意不做？")
        self.assertEqual(texts[3], "有 1 条需求/硬约束无法用关键词判断，需人工对照 diff 确认")
        self.assertEqual(texts[4], "符号 `compute` 的调用方未出现在改动中：b.py:4，是否无需同步更新？")
        self.assertEqual(texts[5], "新增依赖 flask 未登记依赖清单，是遗漏还是另有管理方式？")
        self.assertEqual(texts[6], "有 1 个文件 diff 被截断，需在本地核对")
        self.assertEqual(texts[7], "测试日志显示失败：是本次改动引入还是既有问题？")

    def test_zero_tests_and_untrusted_output_questions(self) -> None:
        qs = rules.build_rule_open_questions(
            empty_form(), carrier_with_log("collected 5 items\n"), empty_process(), []
        )
        self.assertLessEqual(len(qs), 8)
        self.assertTrue(any("缺少通过的用例计数或结果汇总" in q.text for q in qs))

        qs_zero = rules.build_rule_open_questions(
            empty_form(), carrier_with_log("Ran 0 tests in 0.000s\nOK\n"), empty_process(), []
        )
        self.assertLessEqual(len(qs_zero), 8)
        self.assertTrue(any("未执行任何测试" in q.text for q in qs_zero))


# ---------------------------------------------------------------- 下一步

class TestRuleNextSteps(unittest.TestCase):
    def test_no_triggers_gives_fallback(self) -> None:
        steps = rules.build_rule_next_steps(empty_form(), CarrierEvidence(), empty_process(), [])
        self.assertEqual(len(steps), 1)
        self.assertEqual(steps[0].text, "人工对照 diff 逐条确认需求与硬约束")
        self.assertEqual((steps[0].kind, steps[0].source), ("verify", "rule"))

    def test_failure_first(self) -> None:
        carrier = carrier_with_log("ok\nFAIL: test_a (m.T)\nFAILED (failures=1)\n")
        steps = rules.build_rule_next_steps(empty_form(), carrier, empty_process(), [])
        self.assertEqual(steps[0].kind, "fix")
        self.assertEqual(steps[0].text, "修复测试日志中的失败项（测试日志:第2行），重新运行并保留完整输出")
        self.assertEqual(steps[-1].text, "人工对照 diff 逐条确认需求与硬约束")

    def test_missing_gaps_fix_and_test(self) -> None:
        gaps = [
            gap_item(1, "未实现", "requirement", "支持导出"),
            gap_item(2, "未实现", "constraint", "必须加迁移"),
            gap_item(3, "已实现"),
            gap_item(4, "无法判断"),
        ]
        steps = rules.build_rule_next_steps(empty_form(), CarrierEvidence(), empty_process(), gaps)
        self.assertEqual(
            [(s.kind, s.text) for s in steps],
            [
                ("fix", "确认并补齐需求：支持导出"),
                ("test", "为该条目补一条自动化测试固化"),
                ("fix", "确认并补齐硬约束：必须加迁移"),
                ("test", "为该条目补一条自动化测试固化"),
                ("verify", "人工对照 diff 逐条确认需求与硬约束"),
            ],
        )

    def test_callers_deps_code_and_claim(self) -> None:
        form = rules.collect_form(ChangeSet(files=[cfile("app/a.py", added=1)]))
        carrier = carrier_with_log("测试通过")
        process = ProcessEvidence(
            affected_callers=[
                AffectedCaller(
                    symbol="compute",
                    callers=[CallerHit(path="b.py", line=4), CallerHit(path="c.py", line=7)],
                )
            ],
            new_dependencies=[
                NewDependency(name="flask", import_name="flask", language="python", path="a.py", line=1, registered=False),
                NewDependency(name="flask", import_name="flask", language="python", path="a.py", line=2, registered=False),
                NewDependency(name="left-pad", import_name="left-pad", language="js", path="w.js", line=1, registered=False),
                NewDependency(name="requests", import_name="requests", language="python", path="a.py", line=3, registered=True),
                NewDependency(name="unknown", import_name="unknown", language="python", path="a.py", line=4, registered=None),
            ],
        )
        steps = rules.build_rule_next_steps(form, carrier, process, [])
        texts = [s.text for s in steps]
        self.assertEqual(len(steps), 6)
        self.assertEqual(
            [s.kind for s in steps],
            ["fix", "fix", "verify", "verify", "test", "verify"],
        )
        self.assertEqual(texts[0], "在依赖清单中登记 `flask`（或移除该导入）")
        self.assertEqual(texts.count("在依赖清单中登记 `flask`（或移除该导入）"), 1)
        self.assertEqual(texts[1], "在依赖清单中登记 `left-pad`（或移除该导入）")
        self.assertTrue(texts[2].startswith("核对调用方是否需同步更新："))
        self.assertIn("`compute`", texts[2])
        self.assertIn("b.py:4", texts[2])
        self.assertEqual(texts[3], "重新运行测试并保留真实输出（命令、耗时、退出码）")
        self.assertEqual(texts[4], "为本次代码改动补一条自动化测试（覆盖主要行为与一个边界/失败路径）")
        self.assertEqual(texts[5], "人工对照 diff 逐条确认需求与硬约束")
        self.assertTrue(all(s.source == "rule" for s in steps))

    def test_no_code_test_step_when_tests_touched_or_summary_log(self) -> None:
        form = rules.collect_form(
            ChangeSet(files=[cfile("app/a.py", added=1), cfile("tests/test_a.py", added=1)])
        )
        carrier = carrier_with_log("3 passed")
        steps = rules.build_rule_next_steps(form, carrier, empty_process(), [])
        self.assertEqual([s.text for s in steps], ["人工对照 diff 逐条确认需求与硬约束"])

    def test_max_eight(self) -> None:
        gaps = [gap_item(i, "未实现", "requirement", f"条目{i}") for i in range(1, 7)]
        steps = rules.build_rule_next_steps(empty_form(), CarrierEvidence(), empty_process(), gaps)
        self.assertEqual(len(steps), 8)
        self.assertTrue(all(s.kind in ("fix", "test", "verify") for s in steps))

    def test_global_steps_keep_priority_over_missing_gaps(self) -> None:
        gaps = [gap_item(i, "未实现", "requirement", f"条目{i}") for i in range(1, 6)]
        process = ProcessEvidence(
            affected_callers=[
                AffectedCaller(symbol="compute", callers=[CallerHit(path="b.py", line=4)])
            ],
            new_dependencies=[
                NewDependency(
                    name="flask", import_name="flask", language="python",
                    path="a.py", line=1, registered=False,
                )
            ],
        )
        steps = rules.build_rule_next_steps(empty_form(), CarrierEvidence(), process, gaps)
        texts = [s.text for s in steps]
        self.assertEqual(len(steps), 8)
        # 依赖修复、调用方核对与兜底 verify 都不能被逐条缺失项挤掉
        self.assertIn("在依赖清单中登记 `flask`（或移除该导入）", texts)
        self.assertTrue(any(t.startswith("核对调用方是否需同步更新：") for t in texts))
        self.assertEqual(steps[-1].text, "人工对照 diff 逐条确认需求与硬约束")
        self.assertTrue(any("其余 " in t and "未实现的需求/硬约束见缺失项，请一并确认" in t for t in texts))
        self.assertTrue(any("确认并补齐需求：条目1" == t for t in texts))
        self.assertTrue(any("其余 3 条" in t for t in texts))

    def test_failure_and_fallback_survive_with_many_gaps(self) -> None:
        gaps = [gap_item(i, "未实现", "constraint", f"约束{i}") for i in range(1, 8)]
        carrier = carrier_with_log("FAIL: test_a (m.T)\nFAILED (failures=1)\n")
        steps = rules.build_rule_next_steps(empty_form(), carrier, empty_process(), gaps)
        texts = [s.text for s in steps]
        self.assertEqual(len(steps), 8)
        self.assertEqual(steps[0].kind, "fix")
        self.assertIn("修复测试日志中的失败项", texts[0])
        self.assertEqual(steps[-1].text, "人工对照 diff 逐条确认需求与硬约束")
        self.assertLessEqual(len(steps), 8)
        self.assertTrue(any("其余 " in t for t in texts))


# ---------------------------------------------------------------- 结论

class TestRuleConclusion(unittest.TestCase):
    def test_failure(self) -> None:
        carrier = carrier_with_log("ok\nFAIL: test_a (m.T)\n")
        c = rules.build_rule_conclusion(empty_form(), carrier, empty_process(), [], [])
        self.assertEqual(c.result_equivalence, "✗")
        self.assertIn("第2行", c.result_note)
        self.assertEqual(c.process_equivalence, "?")
        self.assertEqual(c.ship, "先修再上")
        self.assertIn("失败", c.ship_note)
        self.assertIn("第2行", c.ship_note)

    def test_failure_with_missing_gaps_mentions_both(self) -> None:
        carrier = carrier_with_log("FAIL: test_a\n")
        gaps = [gap_item(1, "未实现")]
        c = rules.build_rule_conclusion(empty_form(), carrier, empty_process(), gaps, [])
        self.assertEqual(c.result_equivalence, "✗")
        self.assertEqual(c.ship, "先修再上")
        self.assertIn("失败", c.ship_note)
        self.assertIn("未找到实现迹象", c.ship_note)

    def test_summary_pass(self) -> None:
        carrier = carrier_with_log("3 passed")
        c = rules.build_rule_conclusion(empty_form(), carrier, empty_process(), [], [])
        self.assertEqual(c.result_equivalence, "?")
        self.assertEqual(
            c.result_note,
            "测试显示通过，但「通过」只说明符合已写下的断言，不等于结果等价",
        )
        self.assertEqual(c.process_equivalence, "?")
        self.assertIn("规则层给出 0 条线索", c.process_note)
        self.assertEqual(c.ship, "?")
        self.assertEqual(c.ship_note, "规则层无法给出可以上线的结论，请人工结合发现与待判断问题判断")

    def test_trace_pass(self) -> None:
        carrier = carrier_with_log("tests/test_a.py::test_one PASSED\n1 passed in 0.01s\n")
        self.assertEqual(carrier.test_log.knowledge_level, "看到了运行痕迹")
        c = rules.build_rule_conclusion(empty_form(), carrier, empty_process(), [], [])
        self.assertEqual(c.result_equivalence, "?")
        self.assertEqual(
            c.result_note,
            "测试显示通过，但「通过」只说明符合已写下的断言，不等于结果等价",
        )
        self.assertEqual(c.ship, "?")

    def test_trace_without_summary_is_not_displayed_as_pass(self) -> None:
        carrier = carrier_with_log("tests/test_a.py::test_one PASSED\n")
        c = rules.build_rule_conclusion(empty_form(), carrier, empty_process(), [], [])
        self.assertEqual(c.result_equivalence, "?")
        self.assertNotIn("测试显示通过", c.result_note)
        self.assertEqual(c.result_note, "测试日志缺少通过的用例计数或汇总结果，无法判断结果等价")
        self.assertEqual(c.ship, "?")

    def test_collected_only_log_is_not_pass(self) -> None:
        carrier = carrier_with_log("collected 5 items\n")
        c = rules.build_rule_conclusion(empty_form(), carrier, empty_process(), [], [])
        self.assertEqual(c.result_equivalence, "?")
        self.assertNotIn("测试显示通过", c.result_note)
        self.assertEqual(c.result_note, "测试日志缺少通过的用例计数或汇总结果，无法判断结果等价")
        self.assertEqual(c.ship, "?")

    def test_zero_tests_log_is_not_pass(self) -> None:
        carrier = carrier_with_log("Ran 0 tests in 0.000s\nOK\n")
        c = rules.build_rule_conclusion(empty_form(), carrier, empty_process(), [], [])
        self.assertEqual(c.result_equivalence, "?")
        self.assertNotIn("测试显示通过", c.result_note)
        self.assertEqual(c.result_note, "测试日志显示未运行任何测试（0 个用例），不能视为通过")
        self.assertEqual(c.ship, "?")

    def test_ran_tests_ok_shows_pass(self) -> None:
        carrier = carrier_with_log("Ran 3 tests in 0.01s\nOK\n")
        c = rules.build_rule_conclusion(empty_form(), carrier, empty_process(), [], [])
        self.assertEqual(c.result_equivalence, "?")
        self.assertIn("测试显示通过", c.result_note)
        self.assertEqual(c.ship, "?")

    def test_passed_summary_shows_pass(self) -> None:
        carrier = carrier_with_log("1 passed in 0.03s\n")
        c = rules.build_rule_conclusion(empty_form(), carrier, empty_process(), [], [])
        self.assertEqual(c.result_equivalence, "?")
        self.assertIn("测试显示通过", c.result_note)
        self.assertEqual(c.ship, "?")

    def test_exit_code_nonzero_fails(self) -> None:
        carrier = carrier_with_log("exit code: 1\n")
        c = rules.build_rule_conclusion(empty_form(), carrier, empty_process(), [], [])
        self.assertEqual(c.result_equivalence, "✗")
        self.assertIn("失败", c.result_note)
        self.assertEqual(c.ship, "先修再上")
        fs = rules.build_rule_findings(empty_form(), carrier, empty_process(), [])
        self.assertEqual(len(fs), 1)
        self.assertEqual((fs[0].lens, fs[0].confidence), ("carrier", "确定"))
        self.assertIn("测试日志存在失败", fs[0].description)

    def test_claim_only(self) -> None:
        carrier = carrier_with_log("测试全部通过")
        c = rules.build_rule_conclusion(empty_form(), carrier, empty_process(), [], [])
        self.assertEqual(c.result_equivalence, "?")
        self.assertIn("文字声称", c.result_note)
        self.assertEqual(c.ship, "?")

    def test_no_log(self) -> None:
        c = rules.build_rule_conclusion(empty_form(), CarrierEvidence(), empty_process(), [], [])
        self.assertEqual(c.result_equivalence, "?")
        self.assertIn("未提供测试日志", c.result_note)
        self.assertEqual(c.ship, "?")
        self.assertIn("规则层给出 0 条线索", c.process_note)

    def test_missing_gap_ship(self) -> None:
        gaps = [gap_item(1, "未实现", text="支持导出"), gap_item(2, "已实现")]
        findings = [Finding(lens="gap", confidence="可能", location="缺失项 #1", description="x")]
        c = rules.build_rule_conclusion(empty_form(), CarrierEvidence(), empty_process(), gaps, findings)
        self.assertEqual(c.result_equivalence, "?")
        self.assertEqual(c.process_equivalence, "?")
        self.assertIn("1 条需求/硬约束未找到实现迹象", c.process_note)
        self.assertEqual(c.ship, "先修再上")
        self.assertIn("兜底", c.ship_note)
        self.assertIn("确认", c.ship_note)

    def test_process_note_callers_and_clue_count(self) -> None:
        process = ProcessEvidence(
            affected_callers=[
                AffectedCaller(symbol="a", callers=[CallerHit(path="b.py", line=1)]),
                AffectedCaller(symbol="c", callers=[CallerHit(path="d.py", line=2)]),
            ]
        )
        c = rules.build_rule_conclusion(empty_form(), CarrierEvidence(), process, [], [])
        self.assertEqual(c.process_equivalence, "?")
        self.assertIn("2 个符号存在未同步调用方", c.process_note)

        gaps = [gap_item(1, "未实现")]
        c_both = rules.build_rule_conclusion(empty_form(), CarrierEvidence(), process, gaps, [])
        self.assertIn("1 条需求/硬约束未找到实现迹象", c_both.process_note)
        self.assertIn("2 个符号存在未同步调用方", c_both.process_note)

        findings = [
            Finding(lens="form", confidence="可能", location="x:1", description="d"),
            Finding(lens="process", confidence="可能", location="y:1", description="d"),
        ]
        c_clues = rules.build_rule_conclusion(empty_form(), CarrierEvidence(), empty_process(), [], findings)
        self.assertIn("规则层给出 2 条线索", c_clues.process_note)


# ---------------------------------------------------------------- collect_all 集成

class TestCollectAll(TempRepoCase):
    def test_end_to_end_working_changes(self) -> None:
        repo = self.make_repo()
        write(repo, "app/__init__.py", "")
        write(repo, "app/core.py", "def compute(x):\n    return x\n")
        write(repo, "app/use.py", "from app.core import compute\nprint(compute(1))\n")
        write(repo, "requirements.txt", "requests>=2.0\n")
        commit_all(repo, "base")

        write(repo, "app/core.py", "import flask\n\ndef compute(x, y):\n    return x + y\n")
        write(repo, "app/new.py", "from app.core import compute\nprint(compute(2, 3))\n")
        write(repo, "app/job.py", "import os\nos.environ['A'] = '1'\n")
        write(repo, "README.md", "新增说明\n")

        cs = collect_changes(str(repo), "working")
        req = ReviewRequest(
            repo_path=str(repo),
            requirements="- 导出 CSV\n- 必须增加 compute 参数\n",
            constraints=["增加测试覆盖"],
            test_log="3 passed",
        )
        out = rules.collect_all(cs, req)

        self.assertEqual(out.form.file_count, 4)
        self.assertEqual(out.form.untracked_files, 3)
        self.assertTrue(out.form.touched_code)
        self.assertEqual(out.carrier.test_log.knowledge_level, "看到了输出")
        self.assertEqual(out.process.side_effect_counts["环境变量"], 1)
        self.assertEqual([d.name for d in out.process.new_dependencies], ["flask"])
        self.assertIs(out.process.new_dependencies[0].registered, False)

        self.assertEqual([g.id for g in out.gaps], [1, 2, 3])
        self.assertEqual([g.status for g in out.gaps], ["未实现", "已实现", "未实现"])

        self.assertEqual(
            [(ac.symbol, [(c.path, c.line) for c in ac.callers]) for ac in out.process.affected_callers],
            [("compute", [("app/use.py", 2)])],
        )

        order = {"form": 0, "carrier": 1, "process": 2, "gap": 3}
        lenses = [order[f.lens] for f in out.findings]
        self.assertEqual(lenses, sorted(lenses))
        self.assertEqual(
            [f.lens for f in out.findings],
            ["form", "carrier", "process", "process", "process", "gap", "gap"],
        )
        self.assertTrue(all(f.source == "rule" for f in out.findings))
        # 未跟踪新文件的副作用也被扫描到
        se_findings = [f for f in out.findings if "副作用扫描命中" in f.description]
        self.assertEqual(len(se_findings), 1)
        self.assertEqual(se_findings[0].location, "app/job.py:2")

        carrier_findings = [f for f in out.findings if f.lens == "carrier"]
        self.assertEqual(len(carrier_findings), 1)
        self.assertEqual(carrier_findings[0].confidence, "可能")

        self.assertEqual(out.conclusion.result_equivalence, "?")
        self.assertEqual(out.conclusion.process_equivalence, "?")
        self.assertEqual(out.conclusion.ship, "先修再上")
        self.assertTrue(2 <= len(out.open_questions) <= 8)
        self.assertTrue(1 <= len(out.next_steps) <= 8)
        self.assertEqual(out.open_questions[0].text, "本次测试/日志覆盖的场景，是否覆盖了你关心的业务场景？")

        # 规则层确定性：相同输入重复运行结果一致
        out2 = rules.collect_all(cs, req)
        self.assertEqual(out.model_dump(), out2.model_dump())

    def test_collect_all_without_log_with_clean_form(self) -> None:
        repo = self.make_repo()
        write(repo, "README.md", "base\n")
        commit_all(repo, "base")
        write(repo, "README.md", "base\nmore\n")
        write(repo, "tests/test_doc.py", "def test_doc():\n    assert True\n")
        cs = collect_changes(str(repo), "working")
        req = ReviewRequest(requirements="更新 test_doc 用例", constraints=[], test_log=None)
        out = rules.collect_all(cs, req)
        self.assertTrue(out.form.touched_tests)
        self.assertFalse(out.form.touched_code)
        self.assertEqual(out.gaps[0].status, "已实现")
        self.assertIn("`test_doc`", out.gaps[0].note)
        self.assertEqual(out.conclusion.result_equivalence, "?")
        self.assertEqual(out.conclusion.ship, "?")
        self.assertEqual(
            out.open_questions[0].text,
            "未提供测试日志：你打算用什么测试或可复现步骤验证结果等价？",
        )


class CallerReadBoundaryTests(TempRepoCase):
    def test_symlinked_file_outside_repo_is_not_read(self) -> None:
        import os

        repo = self.make_repo()
        write(repo, "app.py", "def helper():\n    return 1\n")
        commit_all(repo, "base")
        outside = temp_dir()
        self.addCleanup(cleanup, outside)
        write(outside, "victim.py", "helper()  # line from OUTSIDE repo\n")
        try:
            os.symlink(outside / "victim.py", repo / "link.py")
        except OSError as exc:
            self.skipTest(f"当前环境无法创建符号链接：{exc}")
        commit_all(repo, "link")
        write(repo, "app.py", "def helper():\n    return 2\n")

        self.assertIsNone(rules._read_text(repo / "link.py", 1024))
        cs = collect_changes(str(repo), "working")
        out = rules.collect_process(cs)
        refs = [f"{h.path}:{h.line}" for ac in out.affected_callers for h in ac.callers]
        self.assertEqual(refs, [])

    def test_caller_line_numbers_ignore_unicode_separators(self) -> None:
        repo = self.make_repo()
        write(repo, "app.py", "def helper():\n    return 1\n")
        write(repo, "use.py", 'x = "a\u2028b"\nhelper()\n')
        commit_all(repo, "base")
        write(repo, "app.py", "def helper():\n    return 2\n")
        cs = collect_changes(str(repo), "working")
        out = rules.collect_process(cs)
        hits = [(h.path, h.line) for ac in out.affected_callers for h in ac.callers]
        self.assertIn(("use.py", 2), hits)

    def test_range_mode_symlinked_file_is_not_scanned(self) -> None:
        import os

        repo = self.make_repo()
        outside = temp_dir()
        self.addCleanup(cleanup, outside)
        write(outside, "victim.py", "helper()  # line from OUTSIDE repo\n")
        write(repo, "app.py", "def helper():\n    return 1\n")
        commit_all(repo, "base")
        try:
            os.symlink(outside / "victim.py", repo / "link.py")
        except OSError as exc:
            self.skipTest(f"当前环境无法创建符号链接：{exc}")
        commit_all(repo, "link")
        write(repo, "app.py", "def helper():\n    return 2\n")
        commit_all(repo, "change")

        cs = collect_changes(str(repo), "range", "HEAD~2", "HEAD")
        out = rules.collect_process(cs)
        refs = [f"{h.path}:{h.line}" for ac in out.affected_callers for h in ac.callers]
        self.assertEqual(refs, [])


