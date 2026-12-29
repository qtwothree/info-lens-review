"""git_tools 测试：仓库校验、范围解析、working/range 采集、diff 解析与截断。"""
from __future__ import annotations

import os
import sys
import unittest
from pathlib import Path
from unittest import mock

from info_lens import git_tools
from info_lens.models import GitError
from tests.helpers import cleanup, commit_all, git, init_repo, temp_dir, write


class GitTestBase(unittest.TestCase):
    def make_temp(self) -> Path:
        base = temp_dir()
        self.addCleanup(cleanup, base)
        return base

    def make_repo(self) -> Path:
        return init_repo(self.make_temp() / "repo")


def diff_triples(diff_text: str) -> list[tuple[str, int | None, int | None, str]]:
    return [
        (line.kind, line.old_line, line.new_line, line.text)
        for line in git_tools.parse_diff_lines(diff_text)
    ]


# ---------------------------------------------------------------- validate_repo


class ValidateRepoTests(GitTestBase):
    def test_empty_path_rejected(self) -> None:
        for raw in ("", "   "):
            with self.subTest(raw=raw):
                with self.assertRaises(GitError) as ctx:
                    git_tools.validate_repo(raw)
                self.assertIn("不能为空", str(ctx.exception))

    def test_nonexistent_path_rejected(self) -> None:
        missing = self.make_temp() / "missing"
        with self.assertRaises(GitError) as ctx:
            git_tools.validate_repo(str(missing))
        self.assertIn("不存在", str(ctx.exception))

    def test_file_path_rejected(self) -> None:
        path = write(self.make_temp(), "file.txt", "content\n")
        with self.assertRaises(GitError) as ctx:
            git_tools.validate_repo(str(path))
        self.assertIn("不是目录", str(ctx.exception))

    def test_plain_directory_rejected(self) -> None:
        plain = self.make_temp() / "plain"
        plain.mkdir()
        with self.assertRaises(GitError) as ctx:
            git_tools.validate_repo(str(plain))
        self.assertIn("不是 git 仓库", str(ctx.exception))

    def test_subdirectory_resolves_to_repo_root(self) -> None:
        repo = self.make_repo()
        write(repo, "sub/deep/a.txt", "x\n")
        commit_all(repo, "base")
        sub = repo / "sub" / "deep"
        expected = str(repo.resolve())
        self.assertEqual(git_tools.validate_repo(str(repo)), expected)
        self.assertEqual(git_tools.validate_repo(str(sub)), expected)
        self.assertEqual(git_tools.validate_repo(str(sub) + os.sep), expected)

    def test_chinese_and_space_in_repo_path(self) -> None:
        base = self.make_temp()
        repo = init_repo(base / "中文 仓库")
        write(repo, "文件.txt", "内容\n")
        self.assertEqual(git_tools.validate_repo(str(repo)), str(repo.resolve()))


# ---------------------------------------------------------------- resolve_range


class ResolveRangeTests(GitTestBase):
    def setUp(self) -> None:
        self.repo = self.make_repo()
        write(self.repo, "a.txt", "one\n")
        self.c1 = commit_all(self.repo, "c1")
        write(self.repo, "a.txt", "one\ntwo\n")
        write(self.repo, "b.txt", "b\n")
        self.c2 = commit_all(self.repo, "c2")
        write(self.repo, "c.txt", "c\n")
        self.c3 = commit_all(self.repo, "c3")

    def test_valid_refs_and_shas(self) -> None:
        self.assertEqual(git_tools.resolve_range(str(self.repo), "HEAD~2", "HEAD"), (self.c1, self.c3))
        self.assertEqual(git_tools.resolve_range(str(self.repo), self.c1, self.c2), (self.c1, self.c2))
        self.assertEqual(
            git_tools.resolve_range(str(self.repo), self.c2[:7], self.c3[:7]),
            (self.c2, self.c3),
        )
        self.assertEqual(git_tools.resolve_range(str(self.repo), "main", "HEAD"), (self.c3, self.c3))

    def test_invalid_format_rejected(self) -> None:
        cases = [
            ("", "HEAD"),
            ("HEAD", ""),
            ("   ", "HEAD"),
            ("HEAD~1..HEAD", ""),
            ("HEAD~1..HEAD", "HEAD"),
            ("HEAD", "HEAD~1..HEAD"),
            ("a..b", "HEAD"),
            ("HEAD", "a..b"),
            ("HEAD...HEAD", "HEAD"),
            ("HEAD ~1", "HEAD"),
            ("--output=x", "HEAD"),
            ("HEAD", "-p"),
            ("x" * 201, "HEAD"),
        ]
        for base, head in cases:
            with self.subTest(base=base, head=head):
                with self.assertRaises(GitError) as ctx:
                    git_tools.resolve_range(str(self.repo), base, head)
                self.assertIn("commit 区间格式错误", str(ctx.exception))

    def test_unknown_commit_rejected(self) -> None:
        for base, head, missing in (
            ("no-such-ref", "HEAD", "no-such-ref"),
            ("HEAD", "no-such-ref", "no-such-ref"),
            ("HEAD", f"{self.c3}^{{tree}}", f"{self.c3}^{{tree}}"),
        ):
            with self.subTest(base=base, head=head):
                with self.assertRaises(GitError) as ctx:
                    git_tools.resolve_range(str(self.repo), base, head)
                self.assertIn("无法解析 commit", str(ctx.exception))
                self.assertIn(missing, str(ctx.exception))


# ---------------------------------------------------------------- working 模式


class WorkingModeTests(GitTestBase):
    def test_staged_unstaged_and_untracked_with_gitignore(self) -> None:
        repo = self.make_repo()
        write(repo, ".gitignore", "*.log\nignored_dir/\n")
        write(repo, "staged.txt", "s1\n")
        write(repo, "mixed.txt", "a\nb\n")
        commit_all(repo, "base")

        write(repo, "staged.txt", "s1\ns2\n")
        git(repo, "add", "staged.txt")
        write(repo, "mixed.txt", "a\nB\nc\n")
        git(repo, "add", "mixed.txt")
        write(repo, "mixed.txt", "a\nB\nc\nd\n")

        write(repo, "docs/说明 中文.md", "第一行\n第二行\n")
        write(repo, "debug.log", "忽略我\n")
        write(repo, "ignored_dir/out.txt", "也忽略我\n")

        cs = git_tools.collect_changes(str(repo), "working")
        self.assertEqual(cs.scope_type, "working")
        self.assertIsNone(cs.base)
        self.assertEqual(cs.head, "HEAD")
        self.assertTrue(cs.head_exists)
        self.assertEqual(cs.repo, str(repo.resolve()))

        paths = [f.path for f in cs.files]
        self.assertEqual(paths, sorted(paths))
        self.assertEqual(paths, ["docs/说明 中文.md", "mixed.txt", "staged.txt"])
        self.assertNotIn("debug.log", paths)
        self.assertNotIn("ignored_dir/out.txt", paths)
        by_path = {f.path: f for f in cs.files}

        staged = by_path["staged.txt"]
        self.assertEqual(
            (staged.status, staged.old_path, staged.added, staged.deleted),
            ("M", None, 1, 0),
        )
        self.assertFalse(staged.binary)
        self.assertFalse(staged.untracked)
        self.assertFalse(staged.diff_truncated)
        self.assertIn("+s2", staged.diff)

        mixed = by_path["mixed.txt"]
        self.assertEqual(
            (mixed.status, mixed.old_path, mixed.added, mixed.deleted),
            ("M", None, 3, 1),
        )
        self.assertEqual(
            diff_triples(mixed.diff),
            [
                (" ", 1, 1, "a"),
                ("-", 2, None, "b"),
                ("+", None, 2, "B"),
                ("+", None, 3, "c"),
                ("+", None, 4, "d"),
            ],
        )

        chinese = by_path["docs/说明 中文.md"]
        self.assertEqual(
            (chinese.status, chinese.old_path, chinese.added, chinese.deleted),
            ("A", None, 2, 0),
        )
        self.assertFalse(chinese.binary)
        self.assertTrue(chinese.untracked)
        self.assertIn("new file mode 100644", chinese.diff)
        self.assertIn("--- /dev/null", chinese.diff)
        self.assertIn("+++ b/docs/说明 中文.md", chinese.diff)
        self.assertEqual(
            diff_triples(chinese.diff),
            [("+", None, 1, "第一行"), ("+", None, 2, "第二行")],
        )

    def test_stage_then_modify_again_uses_worktree_content(self) -> None:
        repo = self.make_repo()
        write(repo, "target.txt", "v1\n")
        commit_all(repo, "base")
        write(repo, "target.txt", "v2\n")
        git(repo, "add", "target.txt")
        write(repo, "target.txt", "v3\n")

        cs = git_tools.collect_changes(str(repo), "working")
        self.assertEqual([f.path for f in cs.files], ["target.txt"])
        target = cs.files[0]
        self.assertEqual((target.status, target.added, target.deleted), ("M", 1, 1))
        self.assertEqual(
            diff_triples(target.diff),
            [("-", 1, None, "v1"), ("+", None, 1, "v3")],
        )
        self.assertNotIn("v2", target.diff)

    def test_delete_tracked_file(self) -> None:
        repo = self.make_repo()
        write(repo, "keep.txt", "keep\n")
        write(repo, "drop.txt", "a\nb\n")
        write(repo, "staged_del.txt", "x\n")
        commit_all(repo, "base")
        os.remove(repo / "drop.txt")
        git(repo, "rm", "-q", "staged_del.txt")

        cs = git_tools.collect_changes(str(repo), "working")
        by_path = {f.path: f for f in cs.files}
        self.assertEqual(sorted(by_path), ["drop.txt", "staged_del.txt"])

        drop = by_path["drop.txt"]
        self.assertEqual(
            (drop.status, drop.old_path, drop.added, drop.deleted, drop.untracked),
            ("D", None, 0, 2, False),
        )
        self.assertIn("deleted file mode 100644", drop.diff)
        self.assertIn("--- a/drop.txt", drop.diff)
        self.assertIn("+++ /dev/null", drop.diff)
        self.assertEqual(
            diff_triples(drop.diff),
            [("-", 1, None, "a"), ("-", 2, None, "b")],
        )

        staged_del = by_path["staged_del.txt"]
        self.assertEqual(
            (staged_del.status, staged_del.added, staged_del.deleted),
            ("D", 0, 1),
        )
        self.assertIn("deleted file mode 100644", staged_del.diff)

    def test_rename_with_edit(self) -> None:
        repo = self.make_repo()
        write(repo, "old/name.txt", "l1\nl2\nl3\nl4\nl5\nl6\n")
        commit_all(repo, "base")
        (repo / "new").mkdir()
        git(repo, "mv", "old/name.txt", "new/name.txt")
        write(repo, "new/name.txt", "l1\nl2\nl3\nl4\nl5\nCHANGED\n")

        cs = git_tools.collect_changes(str(repo), "working")
        self.assertEqual(len(cs.files), 1)
        renamed = cs.files[0]
        self.assertEqual(renamed.path, "new/name.txt")
        self.assertEqual(renamed.old_path, "old/name.txt")
        self.assertEqual(renamed.status, "R")
        self.assertEqual((renamed.added, renamed.deleted), (1, 1))
        self.assertFalse(renamed.binary)
        self.assertFalse(renamed.untracked)
        self.assertIn("rename from old/name.txt", renamed.diff)
        self.assertIn("rename to new/name.txt", renamed.diff)
        self.assertIn("similarity index", renamed.diff)
        parsed = diff_triples(renamed.diff)
        self.assertIn(("-", 6, None, "l6"), parsed)
        self.assertIn(("+", None, 6, "CHANGED"), parsed)

    def test_pure_rename_with_chinese_names(self) -> None:
        repo = self.make_repo()
        write(repo, "旧 名字.txt", "a\nb\nc\n")
        commit_all(repo, "base")
        git(repo, "mv", "旧 名字.txt", "新 名字.txt")

        cs = git_tools.collect_changes(str(repo), "working")
        self.assertEqual(len(cs.files), 1)
        renamed = cs.files[0]
        self.assertEqual(renamed.path, "新 名字.txt")
        self.assertEqual(renamed.old_path, "旧 名字.txt")
        self.assertEqual(renamed.status, "R")
        self.assertEqual((renamed.added, renamed.deleted), (0, 0))
        self.assertIn("rename from 旧 名字.txt", renamed.diff)
        self.assertIn("rename to 新 名字.txt", renamed.diff)
        self.assertEqual(git_tools.parse_diff_lines(renamed.diff), [])

    def test_tracked_binary_file(self) -> None:
        repo = self.make_repo()
        write(repo, "image.bin", b"\x00\x01\x02old")
        commit_all(repo, "base")
        write(repo, "image.bin", b"\x00\x01\x03new")

        cs = git_tools.collect_changes(str(repo), "working")
        self.assertEqual([f.path for f in cs.files], ["image.bin"])
        binary = cs.files[0]
        self.assertEqual(binary.status, "M")
        self.assertTrue(binary.binary)
        self.assertEqual((binary.added, binary.deleted), (0, 0))
        self.assertFalse(binary.untracked)
        self.assertIn("Binary files a/image.bin and b/image.bin differ", binary.diff)
        self.assertEqual(git_tools.parse_diff_lines(binary.diff), [])

    def test_untracked_binary_and_empty_file(self) -> None:
        repo = self.make_repo()
        write(repo, "base.txt", "base\n")
        commit_all(repo, "base")
        write(repo, "blob.bin", b"\x00\x01\x02binary")
        write(repo, "empty.txt", "")

        cs = git_tools.collect_changes(str(repo), "working")
        by_path = {f.path: f for f in cs.files}
        self.assertEqual(sorted(by_path), ["blob.bin", "empty.txt"])

        blob = by_path["blob.bin"]
        self.assertEqual((blob.status, blob.added, blob.deleted), ("A", 0, 0))
        self.assertTrue(blob.binary)
        self.assertTrue(blob.untracked)
        self.assertEqual(blob.diff, "")

        empty = by_path["empty.txt"]
        self.assertEqual((empty.status, empty.added, empty.deleted), ("A", 0, 0))
        self.assertFalse(empty.binary)
        self.assertTrue(empty.untracked)
        self.assertIn("new file mode 100644", empty.diff)
        self.assertIn("--- /dev/null", empty.diff)
        self.assertIn("+++ b/empty.txt", empty.diff)
        self.assertEqual(git_tools.parse_diff_lines(empty.diff), [])

    def test_untracked_chinese_filename(self) -> None:
        repo = self.make_repo()
        write(repo, "base.txt", "base\n")
        commit_all(repo, "base")
        write(repo, "说明中文.txt", "你好\n世界\n")

        cs = git_tools.collect_changes(str(repo), "working")
        self.assertEqual([f.path for f in cs.files], ["说明中文.txt"])
        f = cs.files[0]
        self.assertEqual((f.status, f.added, f.deleted), ("A", 2, 0))
        self.assertTrue(f.untracked)
        self.assertFalse(f.binary)
        self.assertEqual(
            diff_triples(f.diff),
            [("+", None, 1, "你好"), ("+", None, 2, "世界")],
        )

    def test_untracked_unicode_separators_and_no_trailing_newline(self) -> None:
        repo = self.make_repo()
        write(repo, "base.txt", "base\n")
        commit_all(repo, "base")
        write(repo, "weird.txt", "a = '\u2028'\nb = '\x0c'\nc\rd\n")
        write(repo, "noeol.txt", "x\ny")

        cs = git_tools.collect_changes(str(repo), "working")
        by_path = {f.path: f for f in cs.files}
        self.assertEqual(sorted(by_path), ["noeol.txt", "weird.txt"])

        weird = by_path["weird.txt"]
        self.assertEqual(weird.added, 3)
        self.assertEqual(
            diff_triples(weird.diff),
            [
                ("+", None, 1, "a = '\u2028'"),
                ("+", None, 2, "b = '\x0c'"),
                ("+", None, 3, "c\rd"),
            ],
        )

        noeol = by_path["noeol.txt"]
        self.assertEqual(noeol.added, 2)
        self.assertEqual(
            diff_triples(noeol.diff),
            [("+", None, 1, "x"), ("+", None, 2, "y")],
        )

    def test_no_changes_including_ignored_only(self) -> None:
        repo = self.make_repo()
        write(repo, ".gitignore", "*.tmp\n")
        write(repo, "tracked.txt", "same\n")
        commit_all(repo, "base")

        cs = git_tools.collect_changes(str(repo), "working")
        self.assertEqual(cs.files, [])
        self.assertTrue(cs.head_exists)
        self.assertEqual(cs.head, "HEAD")

        write(repo, "cache.tmp", "ignored\n")
        cs = git_tools.collect_changes(str(repo), "working")
        self.assertEqual(cs.files, [])

    def test_untracked_diff_with_header_like_content_is_parsed(self) -> None:
        repo = self.make_repo()
        write(repo, "base.txt", "base\n")
        commit_all(repo, "base")
        content = (
            "第一行\n"
            "+++ 不是文件头\n"
            "diff --git a/fake b/fake\n"
            "\\ No newline at end of file\n"
            "\n"
            "最后一行\n"
        )
        write(repo, "payload.txt", content)

        cs = git_tools.collect_changes(str(repo), "working")
        payload = cs.files[0]
        self.assertEqual(payload.added, 6)
        self.assertTrue(payload.untracked)
        self.assertEqual(
            diff_triples(payload.diff),
            [
                ("+", None, 1, "第一行"),
                ("+", None, 2, "+++ 不是文件头"),
                ("+", None, 3, "diff --git a/fake b/fake"),
                ("+", None, 4, "\\ No newline at end of file"),
                ("+", None, 5, ""),
                ("+", None, 6, "最后一行"),
            ],
        )

    def test_bracket_filename_diff_is_not_mixed(self) -> None:
        repo = self.make_repo()
        write(repo, "a[1].txt", "old\n")
        write(repo, "a1.txt", "other\n")
        commit_all(repo, "base")
        write(repo, "a[1].txt", "new\n")
        write(repo, "a1.txt", "changed\n")

        cs = git_tools.collect_changes(str(repo), "working")
        by_path = {f.path: f for f in cs.files}
        self.assertEqual(sorted(by_path), ["a1.txt", "a[1].txt"])
        bracket = by_path["a[1].txt"]
        plain = by_path["a1.txt"]
        self.assertEqual(bracket.diff.count("diff --git "), 1)
        self.assertNotIn("a1.txt", bracket.diff)
        self.assertIn("+new", bracket.diff)
        self.assertEqual(plain.diff.count("diff --git "), 1)
        self.assertNotIn("a[1].txt", plain.diff)
        self.assertIn("+changed", plain.diff)

    def test_subdirectory_input_is_normalized_to_root(self) -> None:
        repo = self.make_repo()
        write(repo, "sub/inner.txt", "old\n")
        write(repo, "top.txt", "old\n")
        commit_all(repo, "base")
        write(repo, "sub/inner.txt", "new\n")
        write(repo, "top.txt", "new\n")

        cs = git_tools.collect_changes(str(repo / "sub"), "working")
        self.assertEqual(cs.repo, str(repo.resolve()))
        by_path = {f.path: f for f in cs.files}
        self.assertEqual(sorted(by_path), ["sub/inner.txt", "top.txt"])
        for f in by_path.values():
            self.assertTrue(f.diff, f.path)
            self.assertIn("+new", f.diff)

    def test_unknown_scope_type_rejected(self) -> None:
        repo = self.make_repo()
        write(repo, "a.txt", "a\n")
        commit_all(repo, "base")
        with self.assertRaises(GitError) as ctx:
            git_tools.collect_changes(str(repo), "other")
        self.assertIn("未知的审查范围类型", str(ctx.exception))


# ---------------------------------------------------------------- unborn HEAD


class UnbornHeadTests(GitTestBase):
    def test_unborn_head_with_staged_files(self) -> None:
        repo = self.make_repo()
        write(repo, "a.txt", "one\ntwo\n")
        write(repo, "b.txt", "中文\n")
        git(repo, "add", "-A")

        cs = git_tools.collect_changes(str(repo), "working")
        self.assertFalse(cs.head_exists)
        self.assertIsNone(cs.head)
        self.assertIsNone(cs.base)
        self.assertEqual(cs.scope_type, "working")
        self.assertEqual([f.path for f in cs.files], ["a.txt", "b.txt"])

        a, b = cs.files
        self.assertEqual((a.status, a.untracked, a.added, a.deleted), ("A", False, 2, 0))
        self.assertEqual(
            diff_triples(a.diff),
            [("+", None, 1, "one"), ("+", None, 2, "two")],
        )
        self.assertEqual((b.status, b.untracked, b.added), ("A", False, 1))
        self.assertEqual(diff_triples(b.diff), [("+", None, 1, "中文")])

    def test_unborn_head_stage_then_modify_uses_worktree(self) -> None:
        repo = self.make_repo()
        write(repo, "a.txt", "v1\n")
        git(repo, "add", "a.txt")
        write(repo, "a.txt", "v1\nv2\n")
        write(repo, "new.txt", "untracked\n")

        cs = git_tools.collect_changes(str(repo), "working")
        self.assertFalse(cs.head_exists)
        by_path = {f.path: f for f in cs.files}
        self.assertEqual(sorted(by_path), ["a.txt", "new.txt"])

        staged = by_path["a.txt"]
        self.assertEqual((staged.status, staged.untracked, staged.added), ("A", False, 2))
        self.assertEqual(
            diff_triples(staged.diff),
            [("+", None, 1, "v1"), ("+", None, 2, "v2")],
        )

        new_file = by_path["new.txt"]
        self.assertEqual((new_file.status, new_file.untracked, new_file.added), ("A", True, 1))
        self.assertEqual(diff_triples(new_file.diff), [("+", None, 1, "untracked")])


# ---------------------------------------------------------------- range 模式


class RangeModeTests(GitTestBase):
    def test_range_only_contains_interval_commits(self) -> None:
        repo = self.make_repo()
        write(repo, "a.txt", "a1\n")
        write(repo, "base.txt", "base\n")
        c1 = commit_all(repo, "c1")
        write(repo, "a.txt", "a1\na2\n")
        write(repo, "b.txt", "b1\n")
        c2 = commit_all(repo, "c2")
        write(repo, "c.txt", "c1\n")
        c3 = commit_all(repo, "c3")

        # 工作区有未提交改动与未跟踪文件，不应进入 range 结果
        write(repo, "a.txt", "a1\na2\nworking\n")
        write(repo, "b.txt", "b1\nworking\n")
        write(repo, "w.txt", "untracked\n")

        cs = git_tools.collect_changes(str(repo), "range", c1, c2)
        self.assertEqual(cs.scope_type, "range")
        self.assertEqual(cs.base, c1)
        self.assertEqual(cs.head, c2)
        self.assertTrue(cs.head_exists)
        self.assertEqual(cs.repo, str(repo.resolve()))

        paths = [f.path for f in cs.files]
        self.assertEqual(paths, ["a.txt", "b.txt"])
        self.assertNotIn("c.txt", paths)
        self.assertNotIn("w.txt", paths)
        by_path = {f.path: f for f in cs.files}
        a = by_path["a.txt"]
        self.assertEqual((a.status, a.added, a.deleted, a.untracked), ("M", 1, 0, False))
        self.assertNotIn("working", a.diff)
        self.assertEqual(
            diff_triples(a.diff),
            [(" ", 1, 1, "a1"), ("+", None, 2, "a2")],
        )
        b = by_path["b.txt"]
        self.assertEqual((b.status, b.added, b.deleted, b.untracked), ("A", 1, 0, False))
        self.assertEqual(diff_triples(b.diff), [("+", None, 1, "b1")])

        cs3 = git_tools.collect_changes(str(repo), "range", c1, c3)
        self.assertEqual([f.path for f in cs3.files], ["a.txt", "b.txt", "c.txt"])
        self.assertNotIn("working", {f.path: f for f in cs3.files}["a.txt"].diff)

        empty = git_tools.collect_changes(str(repo), "range", c1, c1)
        self.assertEqual(empty.files, [])


# ---------------------------------------------------------------- 外部命令中和（G1）

class FilterAndTextconvSafetyTests(GitTestBase):
    def _script(self, base: Path, name: str, body: str) -> Path:
        script = base / name
        script.write_text(body, encoding="utf-8")
        return script

    def _cmd(self, script: Path) -> str:
        # 用运行测试的同一个解释器（双引号同时兼容含空格的 Windows 路径与 POSIX /bin/sh），
        # 不依赖 Windows 专有的 py 启动器
        return f'"{Path(sys.executable).as_posix()}" "{script.as_posix()}"'

    def test_textconv_not_executed(self) -> None:
        base = self.make_temp()
        repo = init_repo(base / "repo")
        marker = base / "textconv.marker"
        script = self._script(
            base,
            "tc.py",
            "import pathlib, sys\n"
            f"pathlib.Path({marker.as_posix()!r}).write_text('ran', encoding='utf-8')\n"
            "sys.stdout.write('CONVERTED\\n')\n",
        )
        write(repo, ".gitattributes", "*.txt diff=myconv\n")
        write(repo, "a.txt", "one\n")
        commit_all(repo, "base")
        write(repo, "a.txt", "two\n")
        git(repo, "config", "diff.myconv.textconv", self._cmd(script))

        # 前置确认：普通 git diff 会执行 textconv
        git(repo, "diff", "a.txt")
        self.assertTrue(marker.exists(), "前置条件不成立：textconv 未被触发")
        marker.unlink()

        cs = git_tools.collect_changes(str(repo), "working")
        self.assertFalse(marker.exists(), "collect_changes 不应执行 textconv")
        a = {f.path: f for f in cs.files}["a.txt"]
        self.assertEqual((a.added, a.deleted), (1, 1))
        self.assertIn("-one\n+two\n", a.diff)
        self.assertNotIn("CONVERTED", a.diff)

        # range 模式同样不执行
        commit_all(repo, "c2")
        marker.unlink(missing_ok=True)
        git(repo, "diff", "HEAD~1", "HEAD")
        self.assertTrue(marker.exists(), "前置条件不成立：range 普通 diff 未触发 textconv")
        marker.unlink()
        cs2 = git_tools.collect_changes(str(repo), "range", "HEAD~1", "HEAD")
        self.assertFalse(marker.exists(), "range diff 不应执行 textconv")
        self.assertIn("-one\n+two\n", {f.path: f for f in cs2.files}["a.txt"].diff)

    def test_clean_filter_not_executed_in_working_diff(self) -> None:
        base = self.make_temp()
        repo = init_repo(base / "repo")
        marker = base / "clean.marker"
        script = self._script(
            base,
            "clean.py",
            "import pathlib, sys\n"
            f"pathlib.Path({marker.as_posix()!r}).write_text('ran', encoding='utf-8')\n"
            "sys.stdout.buffer.write(sys.stdin.buffer.read())\n",
        )
        write(repo, ".gitattributes", "*.txt filter=evil\n")
        write(repo, "a.txt", "one\n")
        commit_all(repo, "base")
        write(repo, "a.txt", "two\n")
        git(repo, "config", "filter.evil.clean", self._cmd(script))
        git(repo, "config", "filter.evil.required", "true")

        # 前置确认：普通 git diff 读工作区时会执行 clean 过滤器
        git(repo, "diff", "a.txt")
        self.assertTrue(marker.exists(), "前置条件不成立：clean 过滤器未被触发")
        marker.unlink()

        cs = git_tools.collect_changes(str(repo), "working")
        self.assertFalse(marker.exists(), "collect_changes 不应执行 clean 过滤器")
        a = {f.path: f for f in cs.files}["a.txt"]
        self.assertEqual((a.added, a.deleted), (1, 1))
        self.assertIn("-one\n+two\n", a.diff)

    def test_fsmonitor_hook_not_executed(self) -> None:
        base = self.make_temp()
        repo = init_repo(base / "repo")
        marker = base / "fsmonitor.marker"
        script = self._script(
            base,
            "fs.py",
            "import pathlib, sys\n"
            f"pathlib.Path({marker.as_posix()!r}).write_text('ran', encoding='utf-8')\n"
            "print('0')\n",
        )
        write(repo, "a.txt", "one\n")
        commit_all(repo, "base")
        write(repo, "a.txt", "two\n")
        git(repo, "config", "core.fsmonitor", self._cmd(script))

        # 前置确认：仓库配置的 fsmonitor 命令会被普通 git diff 执行
        git(repo, "diff", "HEAD", check=False)
        self.assertTrue(marker.exists(), "前置条件不成立：fsmonitor 未被触发")
        marker.unlink()

        cs = git_tools.collect_changes(str(repo), "working")
        self.assertFalse(marker.exists(), "collect_changes 不应执行 fsmonitor 钩子")
        self.assertIn("-one\n+two\n", {f.path: f for f in cs.files}["a.txt"].diff)

    def test_process_filter_not_executed_in_working_diff(self) -> None:
        base = self.make_temp()
        repo = init_repo(base / "repo")
        marker = base / "process.marker"
        script = self._script(
            base,
            "process.py",
            "import pathlib, sys\n"
            f"pathlib.Path({marker.as_posix()!r}).write_text('ran', encoding='utf-8')\n"
            "sys.exit(1)\n",
        )
        write(repo, ".gitattributes", "*.txt filter=evil\n")
        write(repo, "a.txt", "one\n")
        commit_all(repo, "base")
        write(repo, "a.txt", "two\n")
        git(repo, "config", "filter.evil.process", self._cmd(script))
        git(repo, "config", "filter.evil.required", "true")

        # 前置确认：普通 git diff 会执行 process 过滤器（且拿不到 diff 内容）
        git(repo, "diff", "a.txt", check=False)
        self.assertTrue(marker.exists(), "前置条件不成立：process 过滤器未被触发")
        marker.unlink()

        cs = git_tools.collect_changes(str(repo), "working")
        self.assertFalse(marker.exists(), "collect_changes 不应执行 process 过滤器")
        a = {f.path: f for f in cs.files}["a.txt"]
        self.assertIn("-one\n+two\n", a.diff)


# ---------------------------------------------------------------- 未跟踪符号链接（G2）

class UntrackedSymlinkTests(GitTestBase):
    def test_symlinks_not_followed(self) -> None:
        base = self.make_temp()
        repo = init_repo(base / "repo")
        outside = base / "outside"
        outside.mkdir()
        (outside / "secret.txt").write_text("TOP-SECRET-CONTENT\n", encoding="utf-8")
        write(repo, "base.txt", "base\n")
        commit_all(repo, "base")

        targets = {
            "link.txt": "../outside/secret.txt",
            "broken.txt": "../outside/missing.txt",
            "dirlink": "../outside",
        }
        try:
            for name, target in targets.items():
                os.symlink(target, repo / name)
            # 绝对路径链接：Windows 上 os.readlink 可能带 \\?\ 前缀，按原样记录目标字符串
            os.symlink(str(outside / "secret.txt"), repo / "abs_link.txt")
            targets["abs_link.txt"] = os.readlink(repo / "abs_link.txt")
        except (OSError, NotImplementedError) as exc:
            self.skipTest(f"当前环境无法创建符号链接：{exc}")

        cs = git_tools.collect_changes(str(repo), "working")
        by_path = {f.path: f for f in cs.files}
        self.assertEqual(sorted(by_path), sorted(targets))
        for name, target in targets.items():
            with self.subTest(name=name):
                f = by_path[name]
                self.assertEqual(f.status, "A")
                self.assertTrue(f.untracked)
                self.assertEqual((f.added, f.deleted, f.binary), (1, 0, False))
                self.assertIn("new file mode 120000", f.diff)
                self.assertNotIn("TOP-SECRET-CONTENT", f.diff)
                self.assertEqual(diff_triples(f.diff), [("+", None, 1, target)])


# ---------------------------------------------------------------- range merge-base（G3）

class MergeBaseRangeTests(GitTestBase):
    def test_diverged_base_does_not_include_base_side_changes(self) -> None:
        repo = self.make_repo()
        write(repo, "base.txt", "base\n")
        commit_all(repo, "base")
        git(repo, "checkout", "-q", "-b", "feature")
        write(repo, "feature.txt", "feat\n")
        commit_all(repo, "feat")
        git(repo, "checkout", "-q", "main")
        write(repo, "main_only.txt", "main\n")
        commit_all(repo, "main")

        cs = git_tools.collect_changes(str(repo), "range", "main", "feature")
        self.assertEqual(cs.base, "main")
        self.assertEqual(cs.head, "feature")
        by_path = {f.path: f for f in cs.files}
        self.assertEqual(sorted(by_path), ["feature.txt"])
        self.assertEqual(by_path["feature.txt"].status, "A")
        self.assertNotIn("main_only.txt", by_path["feature.txt"].diff)

    def test_base_is_ancestor(self) -> None:
        repo = self.make_repo()
        write(repo, "base.txt", "base\n")
        c1 = commit_all(repo, "c1")
        write(repo, "b.txt", "b\n")
        c2 = commit_all(repo, "c2")
        cs = git_tools.collect_changes(str(repo), "range", c1, c2)
        self.assertEqual([(f.path, f.status) for f in cs.files], [("b.txt", "A")])

    def test_base_equals_head_is_empty(self) -> None:
        repo = self.make_repo()
        write(repo, "base.txt", "base\n")
        commit_all(repo, "c1")
        cs = git_tools.collect_changes(str(repo), "range", "main", "main")
        self.assertEqual(cs.files, [])
        self.assertEqual((cs.base, cs.head), ("main", "main"))

    def test_no_common_ancestor_falls_back_to_two_trees(self) -> None:
        repo = self.make_repo()
        write(repo, "base.txt", "base\n")
        commit_all(repo, "base")
        git(repo, "checkout", "-q", "--orphan", "other")
        git(repo, "rm", "-rf", "-q", ".")
        write(repo, "other.txt", "other\n")
        commit_all(repo, "orphan")
        git(repo, "checkout", "-q", "main")

        cs = git_tools.collect_changes(str(repo), "range", "main", "other")
        by_path = {f.path: f for f in cs.files}
        self.assertEqual(
            sorted((p, f.status) for p, f in by_path.items()),
            [("base.txt", "D"), ("other.txt", "A")],
        )


# ---------------------------------------------------------------- 只暂存改动（G4）

class StagedOnlyChangeTests(GitTestBase):
    def test_add_then_delete_in_worktree_is_collected(self) -> None:
        repo = self.make_repo()
        write(repo, "base.txt", "base\n")
        commit_all(repo, "base")
        write(repo, "new.txt", "hello\nworld\n")
        git(repo, "add", "new.txt")
        os.remove(repo / "new.txt")
        # 净结果为空
        self.assertEqual(git(repo, "diff", "HEAD", "--name-only"), "")

        cs = git_tools.collect_changes(str(repo), "working")
        self.assertEqual([f.path for f in cs.files], ["new.txt"])
        f = cs.files[0]
        self.assertEqual((f.status, f.added, f.deleted, f.untracked), ("A", 2, 0, False))
        self.assertEqual(
            diff_triples(f.diff),
            [("+", None, 1, "hello"), ("+", None, 2, "world")],
        )

    def test_staged_modification_reverted_in_worktree_is_collected(self) -> None:
        repo = self.make_repo()
        write(repo, "tracked.txt", "v1\n")
        commit_all(repo, "base")
        write(repo, "tracked.txt", "v2\n")
        git(repo, "add", "tracked.txt")
        # --worktree 默认从 index 还原；--source=HEAD 才是「工作区回退到 HEAD、暂存保留」
        git(repo, "restore", "--worktree", "--source=HEAD", "tracked.txt")
        self.assertEqual(git(repo, "diff", "HEAD", "--name-only"), "")

        cs = git_tools.collect_changes(str(repo), "working")
        self.assertEqual([f.path for f in cs.files], ["tracked.txt"])
        f = cs.files[0]
        self.assertEqual((f.status, f.added, f.deleted, f.untracked), ("M", 1, 1, False))
        self.assertEqual(
            diff_triples(f.diff),
            [("-", 1, None, "v1"), ("+", None, 1, "v2")],
        )

    def test_staged_rename_with_worktree_new_removed_is_collected(self) -> None:
        repo = self.make_repo()
        write(repo, "old/name.txt", "l1\nl2\nl3\n")
        commit_all(repo, "base")
        (repo / "new").mkdir()
        git(repo, "mv", "old/name.txt", "new/name.txt")
        os.remove(repo / "new/name.txt")

        cs = git_tools.collect_changes(str(repo), "working")
        by_path = {f.path: f for f in cs.files}
        self.assertEqual(sorted(by_path), ["new/name.txt", "old/name.txt"])
        renamed = by_path["new/name.txt"]
        self.assertEqual(
            (renamed.old_path, renamed.status, renamed.untracked),
            ("old/name.txt", "R", False),
        )
        self.assertIn("rename from old/name.txt", renamed.diff)
        self.assertIn("rename to new/name.txt", renamed.diff)
        self.assertEqual(
            (by_path["old/name.txt"].status, by_path["old/name.txt"].deleted),
            ("D", 3),
        )

    def test_unborn_head_add_then_delete_is_collected(self) -> None:
        repo = self.make_repo()
        write(repo, "a.txt", "one\ntwo\n")
        git(repo, "add", "a.txt")
        os.remove(repo / "a.txt")

        cs = git_tools.collect_changes(str(repo), "working")
        self.assertFalse(cs.head_exists)
        self.assertEqual([f.path for f in cs.files], ["a.txt"])
        f = cs.files[0]
        self.assertEqual((f.status, f.added, f.deleted, f.untracked), ("A", 2, 0, False))
        self.assertEqual(
            diff_triples(f.diff),
            [("+", None, 1, "one"), ("+", None, 2, "two")],
        )

    def test_staged_and_worktree_changes_not_duplicated(self) -> None:
        repo = self.make_repo()
        write(repo, "s.txt", "a\n")
        write(repo, "m.txt", "a\n")
        commit_all(repo, "base")
        write(repo, "s.txt", "b\n")
        git(repo, "add", "s.txt")
        write(repo, "m.txt", "b\n")
        git(repo, "add", "m.txt")
        write(repo, "m.txt", "c\n")
        write(repo, "u.txt", "u\n")

        cs = git_tools.collect_changes(str(repo), "working")
        paths = [f.path for f in cs.files]
        self.assertEqual(paths, ["m.txt", "s.txt", "u.txt"])
        self.assertEqual(len(paths), len(set(paths)))


# ---------------------------------------------------------------- -z 解析


class ZFormatParserTests(unittest.TestCase):
    def test_name_status_z_with_rename_copy_and_chinese(self) -> None:
        text = (
            "M\0a.txt\0"
            "R100\0old name.txt\0new name.txt\0"
            "C090\0src.py\0dst.py\0"
            "A\0中文 文件.txt\0"
        )
        self.assertEqual(
            git_tools._parse_name_status_z(text),
            [
                ("M", "a.txt", None),
                ("R", "new name.txt", "old name.txt"),
                ("C", "dst.py", "src.py"),
                ("A", "中文 文件.txt", None),
            ],
        )

    def test_numstat_z_with_binary_and_rename(self) -> None:
        text = (
            "3\t1\ta.txt\0"
            "-\t-\tbin.dat\0"
            "2\t0\t\0old name.txt\0new name.txt\0"
        )
        self.assertEqual(
            git_tools._parse_numstat_z(text),
            {
                "a.txt": (3, 1, False),
                "bin.dat": (0, 0, True),
                "new name.txt": (2, 0, False),
            },
        )


# ---------------------------------------------------------------- parse_diff_lines


class ParseDiffLinesTests(unittest.TestCase):
    def test_context_add_delete_line_numbers(self) -> None:
        diff_text = "\n".join(
            [
                "diff --git a/sample.py b/sample.py",
                "index 1111111..2222222 100644",
                "--- a/sample.py",
                "+++ b/sample.py",
                "@@ -1,4 +1,5 @@",
                " def f():",
                "-    return 1",
                "+    x = 1",
                "+    return x",
                " ",
                "     # end",
            ]
        ) + "\n"
        self.assertEqual(
            diff_triples(diff_text),
            [
                (" ", 1, 1, "def f():"),
                ("-", 2, None, "    return 1"),
                ("+", None, 2, "    x = 1"),
                ("+", None, 3, "    return x"),
                (" ", 3, 4, ""),
                (" ", 4, 5, "    # end"),
            ],
        )

    def test_multiple_hunks(self) -> None:
        diff_text = "\n".join(
            [
                "diff --git a/many.txt b/many.txt",
                "--- a/many.txt",
                "+++ b/many.txt",
                "@@ -1,2 +1,3 @@",
                " first",
                "+added",
                " second",
                "@@ -20,2 +21,3 @@ def tail():",
                " keep",
                "+added2",
                " tail",
            ]
        ) + "\n"
        self.assertEqual(
            diff_triples(diff_text),
            [
                (" ", 1, 1, "first"),
                ("+", None, 2, "added"),
                (" ", 2, 3, "second"),
                (" ", 20, 21, "keep"),
                ("+", None, 22, "added2"),
                (" ", 21, 23, "tail"),
            ],
        )

    def test_unicode_line_separators_are_not_split(self) -> None:
        diff_text = (
            "diff --git a/x.py b/x.py\n"
            "--- a/x.py\n"
            "+++ b/x.py\n"
            "@@ -1,3 +1,3 @@\n"
            " a = '\u2028'; b = 1\n"
            "-c = '\x0c'\n"
            "+c = 'x'\n"
            " d = 2\n"
        )
        self.assertEqual(
            diff_triples(diff_text),
            [
                (" ", 1, 1, "a = '\u2028'; b = 1"),
                ("-", 2, None, "c = '\x0c'"),
                ("+", None, 2, "c = 'x'"),
                (" ", 3, 3, "d = 2"),
            ],
        )

    def test_crlf_line_endings_trimmed(self) -> None:
        diff_text = "@@ -1 +1 @@\r\n-old\r\n+new\r\n"
        self.assertEqual(
            diff_triples(diff_text),
            [("-", 1, None, "old"), ("+", None, 1, "new")],
        )

    def test_concatenated_multi_file_diff(self) -> None:
        first = "\n".join(
            [
                "diff --git a/a.py b/a.py",
                "--- a/a.py",
                "+++ b/a.py",
                "@@ -1,2 +1,2 @@",
                " a",
                "-b",
                "+B",
            ]
        ) + "\n"
        second = "\n".join(
            [
                "diff --git a/b.py b/b.py",
                "--- a/b.py",
                "+++ b/b.py",
                "@@ -1 +1,2 @@",
                " x",
                "+y",
            ]
        ) + "\n"
        self.assertEqual(
            diff_triples(first + second),
            [
                (" ", 1, 1, "a"),
                ("-", 2, None, "b"),
                ("+", None, 2, "B"),
                (" ", 1, 1, "x"),
                ("+", None, 2, "y"),
            ],
        )

    def test_no_newline_marker_ignored(self) -> None:
        diff_text = "\n".join(
            [
                "diff --git a/x.txt b/x.txt",
                "--- a/x.txt",
                "+++ b/x.txt",
                "@@ -1,2 +1,2 @@",
                " a",
                "-b",
                "\\ No newline at end of file",
                "+b",
                "\\ No newline at end of file",
            ]
        ) + "\n"
        self.assertEqual(
            diff_triples(diff_text),
            [(" ", 1, 1, "a"), ("-", 2, None, "b"), ("+", None, 2, "b")],
        )

    def test_new_and_deleted_file_zero_ranges(self) -> None:
        new_diff = "@@ -0,0 +1,2 @@\n+one\n+two\n"
        deleted_diff = "@@ -1,2 +0,0 @@\n-one\n-two\n"
        self.assertEqual(
            diff_triples(new_diff),
            [("+", None, 1, "one"), ("+", None, 2, "two")],
        )
        self.assertEqual(
            diff_triples(deleted_diff),
            [("-", 1, None, "one"), ("-", 2, None, "two")],
        )

    def test_omitted_count_in_hunk_header(self) -> None:
        self.assertEqual(
            diff_triples("@@ -5 +7 @@\n-old\n+new\n"),
            [("-", 5, None, "old"), ("+", None, 7, "new")],
        )

    def test_empty_and_header_only_diffs(self) -> None:
        self.assertEqual(git_tools.parse_diff_lines(""), [])
        header_only = (
            "diff --git a/bin b/bin\n"
            "Binary files a/bin and b/bin differ\n"
            "diff --git a/renamed b/renamed\n"
            "similarity index 100%\n"
            "rename from old\n"
            "rename to renamed\n"
        )
        self.assertEqual(git_tools.parse_diff_lines(header_only), [])


# ---------------------------------------------------------------- 截断


class TruncationTests(GitTestBase):
    def test_per_file_limit(self) -> None:
        repo = self.make_repo()
        write(repo, "short.txt", "old\n")
        write(repo, "long.txt", "".join(f"old{i:03d}\n" for i in range(80)))
        commit_all(repo, "base")
        write(repo, "short.txt", "new\n")
        write(repo, "long.txt", "".join(f"NEW{i:03d}\n" for i in range(80)))

        with mock.patch.object(git_tools, "DIFF_PER_FILE_CHARS", 300), mock.patch.object(
            git_tools, "DIFF_TOTAL_CHARS", 100_000
        ):
            cs = git_tools.collect_changes(str(repo), "working")

        by_path = {f.path: f for f in cs.files}
        short = by_path["short.txt"]
        self.assertFalse(short.diff_truncated)
        self.assertNotIn("…（diff 已截断）", short.diff)
        self.assertIn("+new", short.diff)

        long = by_path["long.txt"]
        self.assertTrue(long.diff_truncated)
        self.assertTrue(long.diff.endswith("…（diff 已截断）\n"))
        self.assertTrue(long.diff[: -len("…（diff 已截断）\n")].endswith("\n"))
        parsed = diff_triples(long.diff)
        self.assertGreater(len(parsed), 0)
        self.assertTrue(all(kind in (" ", "+", "-") for kind, _, _, _ in parsed))

    def test_marker_is_on_its_own_line_when_cut_mid_line(self) -> None:
        repo = self.make_repo()
        write(repo, "base.txt", "base\n")
        commit_all(repo, "base")
        write(repo, "longline.txt", "A" * 600 + "\n")

        with mock.patch.object(git_tools, "DIFF_PER_FILE_CHARS", 250), mock.patch.object(
            git_tools, "DIFF_TOTAL_CHARS", 100_000
        ):
            cs = git_tools.collect_changes(str(repo), "working")

        f = cs.files[0]
        self.assertTrue(f.diff_truncated)
        marker = "…（diff 已截断）\n"
        self.assertTrue(f.diff.endswith(marker))
        self.assertTrue(f.diff[: -len(marker)].endswith("\n"))
        parsed = diff_triples(f.diff)
        self.assertEqual(len(parsed), 1)
        kind, old_line, new_line, text = parsed[0]
        self.assertEqual((kind, old_line, new_line), ("+", None, 1))
        self.assertGreater(len(text), 0)
        self.assertEqual(set(text), {"A"})
        self.assertLess(len(text), 600)

    def test_total_budget_truncates_remaining_files(self) -> None:
        repo = self.make_repo()
        write(repo, "a.txt", "small\n")
        write(repo, "b.txt", "".join(f"old{i:03d}\n" for i in range(80)))
        write(repo, "c.txt", "tiny\n")
        commit_all(repo, "base")
        write(repo, "a.txt", "SMALL\n")
        write(repo, "b.txt", "".join(f"NEW{i:03d}\n" for i in range(80)))
        write(repo, "c.txt", "TINY\n")

        with mock.patch.object(git_tools, "DIFF_PER_FILE_CHARS", 1000), mock.patch.object(
            git_tools, "DIFF_TOTAL_CHARS", 400
        ):
            cs = git_tools.collect_changes(str(repo), "working")

        by_path = {f.path: f for f in cs.files}
        a = by_path["a.txt"]
        b = by_path["b.txt"]
        c = by_path["c.txt"]
        self.assertFalse(a.diff_truncated)
        self.assertIn("+SMALL", a.diff)
        self.assertTrue(b.diff_truncated)
        self.assertTrue(b.diff.endswith("…（diff 已截断）\n"))
        self.assertGreater(len(b.diff), 0)
        self.assertTrue(c.diff_truncated)
        self.assertEqual(c.diff, "")


# ---------------------------------------------------------------- 只读保证与按快照有界读取


def _loose_objects(repo: Path) -> set[str]:
    objects = repo / ".git" / "objects"
    return {
        p.relative_to(objects).as_posix()
        for p in objects.rglob("*")
        if p.is_file() and p.parent.name not in ("info", "pack")
    }


class ReadOnlyHintTests(GitTestBase):
    def test_unborn_head_does_not_write_git_objects(self) -> None:
        repo = self.make_repo()
        write(repo, "a.py", "x = 1\n")
        git(repo, "add", "a.py")
        before = _loose_objects(repo)
        cs = git_tools.collect_changes(str(repo), "working")
        self.assertEqual([f.path for f in cs.files], ["a.py"])
        self.assertEqual(_loose_objects(repo), before)
        self.assertEqual(git_tools._empty_tree(str(repo)), "4b825dc642cb6eb9a060e54bf8d69288fbee4904")


class ReadAtRefTests(GitTestBase):
    def test_small_large_binary_and_missing(self) -> None:
        repo = self.make_repo()
        write(repo, "small.py", "x = 1\n")
        write(repo, "large.py", "x = 1\n" * 1000)
        write(repo, "bin.dat", b"a\x00b")
        sha = commit_all(repo)
        self.assertEqual(
            git_tools.read_files_at_ref(str(repo), sha, "small.py", max_bytes=100), "x = 1\n"
        )
        self.assertIsNone(git_tools.read_files_at_ref(str(repo), sha, "large.py", max_bytes=100))
        self.assertIsNone(git_tools.read_files_at_ref(str(repo), sha, "bin.dat", max_bytes=100))
        self.assertIsNone(git_tools.read_files_at_ref(str(repo), sha, "missing.py", max_bytes=100))

    def test_tree_files_skips_symlinks(self) -> None:
        repo = self.make_repo()
        write(repo, "real.py", "x = 1\n")
        try:
            os.symlink(repo / "real.py", repo / "link.py")
        except OSError as exc:
            self.skipTest(f"当前环境无法创建符号链接：{exc}")
        sha = commit_all(repo)
        self.assertEqual(git_tools.tree_files(str(repo), sha), ["real.py"])


if __name__ == "__main__":
    unittest.main()
