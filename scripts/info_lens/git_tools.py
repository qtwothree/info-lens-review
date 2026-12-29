"""git 只读采集：校验仓库、解析审查范围、收集改动文件与逐文件 diff。

只执行只读 git 命令（rev-parse / diff / show / ls-tree / ls-files / merge-base / config / hash-object），
并带 --no-optional-locks，不改动仓库的提交历史与工作区。
diff 统一带 --no-textconv、--no-ext-diff，并清空配置里的 clean/process 过滤器，避免执行外部命令。
"""
from __future__ import annotations

import os
import re
import shutil
import stat
import subprocess
from pathlib import Path

from .models import ChangedFile, ChangeSet, DiffLine, GitError

DIFF_PER_FILE_CHARS = 30_000
DIFF_TOTAL_CHARS = 300_000
MAX_UNTRACKED_BYTES = 2_000_000
GIT_TIMEOUT_SECONDS = 60

_GIT = shutil.which("git") or "git"
_HUNK_RE = re.compile(r"^@@ -(\d+)(?:,(\d+))? \+(\d+)(?:,(\d+))? @@")


def _decode(data: bytes) -> str:
    return data.decode("utf-8", errors="replace")


def _split_lf(text: str) -> list[str]:
    """只按 "\\n" 切行（不按 U+2028、\\x0c、孤立 \\r 切），去掉末尾换行产生的空元素与行尾一个 \\r。"""
    lines = text.split("\n")
    if lines and lines[-1] == "":
        lines.pop()
    return [ln[:-1] if ln.endswith("\r") else ln for ln in lines]


def _apply_config_overrides(env: dict[str, str], pairs: list[tuple[str, str]]) -> None:
    """通过 GIT_CONFIG_COUNT 环境变量追加临时配置（优先级高于仓库/全局配置）。"""
    if not pairs:
        return
    try:
        base = int(env.get("GIT_CONFIG_COUNT", "0") or 0)
    except ValueError:
        base = 0
    for i, (key, value) in enumerate(pairs):
        env[f"GIT_CONFIG_KEY_{base + i}"] = key
        env[f"GIT_CONFIG_VALUE_{base + i}"] = value
    env["GIT_CONFIG_COUNT"] = str(base + len(pairs))


def _run_git(
    repo: str | Path,
    args: list[str],
    *,
    check: bool = True,
    input_bytes: bytes | None = None,
    config_overrides: list[tuple[str, str]] | None = None,
) -> subprocess.CompletedProcess[bytes]:
    cmd = [
        _GIT,
        "--no-pager",
        "-C",
        str(repo),
        "--no-optional-locks",
        # 路径一律按字面解释，避免文件名里的 [ ]、*、: 被当成 pathspec 语法
        "--literal-pathspecs",
        "-c",
        "core.quotepath=false",
        # 仓库配置可让 git 执行 fsmonitor 钩子命令；采集只读期间一律关闭
        "-c",
        "core.fsmonitor=false",
        *args,
    ]
    env = dict(os.environ)
    env["GIT_TERMINAL_PROMPT"] = "0"
    _apply_config_overrides(env, config_overrides or [])
    try:
        proc = subprocess.run(
            cmd,
            input=input_bytes,
            capture_output=True,
            timeout=GIT_TIMEOUT_SECONDS,
            env=env,
        )
    except FileNotFoundError as exc:
        raise GitError("未找到 git 命令，请确认已安装 Git 并在 PATH 中") from exc
    except subprocess.TimeoutExpired as exc:
        raise GitError(f"git 命令超时（{GIT_TIMEOUT_SECONDS}s）") from exc
    if check and proc.returncode != 0:
        err = _decode(proc.stderr).strip()
        if len(err) > 500:
            err = err[:500] + "…"
        raise GitError(f"git 命令失败（{args[0] if args else 'git'}）：{err or '未知错误'}")
    return proc


# ---------------------------------------------------------------- 仓库与范围校验


def validate_repo(path: str) -> str:
    """校验路径存在且是 git 工作区仓库，返回仓库根目录的绝对路径。"""
    raw = (path or "").strip()
    if not raw:
        raise GitError("仓库路径不能为空")
    p = Path(raw).expanduser()
    if not p.exists():
        raise GitError(f"仓库路径不存在：{raw}")
    if not p.is_dir():
        raise GitError(f"仓库路径不是目录：{raw}")
    proc = _run_git(p, ["rev-parse", "--is-inside-work-tree"], check=False)
    if proc.returncode != 0 or _decode(proc.stdout).strip() != "true":
        raise GitError(f"不是 git 仓库：{raw}")
    top = _decode(_run_git(p, ["rev-parse", "--show-toplevel"]).stdout).strip()
    if not top:
        raise GitError(f"不是 git 仓库：{raw}")
    return str(Path(top).resolve())


def _validate_ref(ref: str, base: str, head: str) -> None:
    bad = (
        not ref
        or ref.startswith("-")
        or ".." in ref
        or len(ref) > 200
        or any(ch.isspace() or ord(ch) < 32 for ch in ref)
    )
    if bad:
        raise GitError(f"commit 区间格式错误：{base}..{head}")


def resolve_range(repo: str, base: str, head: str) -> tuple[str, str]:
    """把 base / head 解析为 commit SHA；失败时抛 GitError。"""
    base = (base or "").strip()
    head = (head or "").strip()
    if not base or not head or ".." in base or ".." in head:
        raise GitError(
            f"commit 区间格式错误：{base}..{head}（需要 base 与 head 两个 commit，如 HEAD~1..HEAD）"
        )
    _validate_ref(base, base, head)
    _validate_ref(head, base, head)
    shas: list[str] = []
    for ref in (base, head):
        proc = _run_git(repo, ["rev-parse", "--verify", "--quiet", f"{ref}^{{commit}}"], check=False)
        sha = _decode(proc.stdout).strip()
        if proc.returncode != 0 or not sha:
            raise GitError(f"无法解析 commit：{ref}（区间 {base}..{head}）")
        shas.append(sha)
    return shas[0], shas[1]


def _empty_tree(repo: str) -> str:
    # 用 `git hash-object -t tree --stdin`（不带 -w）：不向 .git/objects 写入任何对象，
    # 且对 SHA-1 / SHA-256 仓库都给出正确的空树哈希
    proc = _run_git(repo, ["hash-object", "-t", "tree", "--stdin"], check=False, input_bytes=b"")
    sha = _decode(proc.stdout).strip()
    if proc.returncode == 0 and sha:
        return sha
    # SHA-1 仓库的空树常量
    return "4b825dc642cb6eb9a060e54bf8d69288fbee4904"


def _filter_overrides(repo: str) -> list[tuple[str, str]]:
    """收集仓库/全局配置里的 filter.<n>.clean / .process，生成把它们清空的临时配置。

    `git diff` 在 working 模式读工作区文件时会执行 clean（或 process）过滤器，
    过滤器可执行任意外部命令。用空值覆盖可让 git 跳过它们（同时 required=false，
    避免 required 过滤器被清空后报错）。文本转换（textconv）由 --no-textconv 关闭。
    """
    proc = _run_git(
        repo,
        ["config", "-z", "--name-only", "--get-regexp", r"^filter\..*\.(clean|process)$"],
        check=False,
    )
    if proc.returncode != 0:
        return []
    names: list[str] = []
    for key in _decode(proc.stdout).split("\0"):
        if not key.startswith("filter."):
            continue
        name = None
        for suffix in (".clean", ".process"):
            if key.endswith(suffix):
                name = key[len("filter.") : -len(suffix)]
                break
        if name and name not in names:
            names.append(name)
    pairs: list[tuple[str, str]] = []
    for name in names:
        pairs.append((f"filter.{name}.clean", ""))
        pairs.append((f"filter.{name}.process", ""))
        pairs.append((f"filter.{name}.required", "false"))
    return pairs


def _diff_prefix() -> list[str]:
    """所有 diff 命令共用的安全参数：禁用外部 diff 驱动与 textconv。"""
    return ["diff", "--no-color", "--no-ext-diff", "--no-textconv", "-M"]


def _collect_file_diff(
    repo: str,
    rev_args: list[str],
    path: str,
    old_path: str | None,
    filter_overrides: list[tuple[str, str]],
    *,
    cached: bool = False,
) -> str:
    args = _diff_prefix()
    if cached:
        args.append("--cached")
    args.extend(rev_args)
    args.append("--")
    if old_path:
        args.append(old_path)
    args.append(path)
    proc = _run_git(repo, args, check=False, config_overrides=filter_overrides)
    return _decode(proc.stdout)


# ---------------------------------------------------------------- 按提交快照读取（range 模式的过程层用）


def tree_files(repo: str, ref: str) -> list[str]:
    """列出 ref 提交树中的普通文件路径（相对仓库根，正斜杠）；跳过符号链接与子模块。"""
    out = _run_git(repo, ["ls-tree", "-r", "-z", ref], check=False).stdout
    if not out:
        return []
    files: list[str] = []
    for entry in _decode(out).split("\0"):
        if not entry or "\t" not in entry:
            continue
        meta, path = entry.split("\t", 1)
        parts = meta.split()
        if len(parts) < 3:
            continue
        mode, obj_type = parts[0], parts[1]
        if obj_type != "blob" or mode == "120000":
            continue
        files.append(path)
    return files


def read_files_at_ref(repo: str, ref: str, path: str, max_bytes: int = 512_000) -> str | None:
    """读取 ref 快照中某个文件的内容；二进制、过大、不存在或读取失败返回 None。

    不读工作区，只读提交树（`git cat-file -s` 先查对象大小，超限直接跳过，不拉取大 blob；
    再 `git show ref:path`，两步都受 GIT_TIMEOUT_SECONDS 约束），供 range 审查的过程层使用。
    """
    spec = f"{ref}:{path}"
    size_proc = _run_git(repo, ["cat-file", "-s", spec], check=False)
    if size_proc.returncode != 0:
        return None
    try:
        size = int(_decode(size_proc.stdout).strip())
    except ValueError:
        return None
    if size < 0 or size > max_bytes:
        return None
    proc = _run_git(repo, ["show", spec], check=False)
    if proc.returncode != 0:
        return None
    data = proc.stdout
    if len(data) > max_bytes or b"\x00" in data[:8192]:
        return None
    return _decode(data)


# ---------------------------------------------------------------- 解析器


def _parse_name_status_z(text: str) -> list[tuple[str, str, str | None]]:
    """解析 `git diff --name-status -z` 输出 → [(状态字母, 新路径, 旧路径|None)]。"""
    tokens = text.split("\0")
    entries: list[tuple[str, str, str | None]] = []
    i = 0
    while i < len(tokens):
        token = tokens[i]
        if not token:
            i += 1
            continue
        code = token[0]
        if code in ("R", "C"):
            if i + 2 < len(tokens):
                entries.append((code, tokens[i + 2], tokens[i + 1]))
            i += 3
        else:
            if i + 1 < len(tokens):
                entries.append((code, tokens[i + 1], None))
            i += 2
    return entries


def _parse_numstat_z(text: str) -> dict[str, tuple[int, int, bool]]:
    """解析 `git diff --numstat -z` 输出 → {路径: (新增行, 删除行, 是否二进制)}。"""
    tokens = text.split("\0")
    stats: dict[str, tuple[int, int, bool]] = {}
    i = 0
    while i < len(tokens):
        token = tokens[i]
        if not token:
            i += 1
            continue
        parts = token.split("\t", 2)
        if len(parts) < 3:
            i += 1
            continue
        added_s, deleted_s, path = parts
        binary = added_s == "-" and deleted_s == "-"
        added = int(added_s) if added_s.isdigit() else 0
        deleted = int(deleted_s) if deleted_s.isdigit() else 0
        if path == "" and i + 2 < len(tokens):
            # rename / copy：\<added>\t\<deleted>\t\0old\0new\0
            stats[tokens[i + 2]] = (added, deleted, binary)
            i += 3
        else:
            stats[path] = (added, deleted, binary)
            i += 1
    return stats


def parse_diff_lines(diff_text: str) -> list[DiffLine]:
    """把 unified diff 解析为带新旧行号的逐行列表（可处理多文件拼接的 diff）。"""
    if not diff_text:
        return []
    result: list[DiffLine] = []
    in_hunk = False
    old_no = new_no = 0
    old_left = new_left = 0

    for line in _split_lf(diff_text):
        if line.startswith("diff --git ") or line.startswith("diff --cc "):
            in_hunk = False
            continue
        m = _HUNK_RE.match(line)
        if m:
            old_no = int(m.group(1))
            old_left = int(m.group(2)) if m.group(2) is not None else 1
            new_no = int(m.group(3))
            new_left = int(m.group(4)) if m.group(4) is not None else 1
            in_hunk = True
            continue
        if not in_hunk:
            continue
        if line.startswith("+"):
            result.append(DiffLine(kind="+", new_line=new_no, text=line[1:]))
            new_no += 1
            new_left -= 1
        elif line.startswith("-"):
            result.append(DiffLine(kind="-", old_line=old_no, text=line[1:]))
            old_no += 1
            old_left -= 1
        elif line.startswith(" ") or line == "":
            result.append(
                DiffLine(kind=" ", old_line=old_no, new_line=new_no, text=line[1:] if line else "")
            )
            old_no += 1
            new_no += 1
            old_left -= 1
            new_left -= 1
        elif line.startswith("\\"):
            continue  # \ No newline at end of file
        else:
            continue
        if old_left <= 0 and new_left <= 0:
            in_hunk = False
    return result


# ---------------------------------------------------------------- 未跟踪文件


def _is_collectable_untracked(full: Path) -> bool:
    """未跟踪路径是否应被采集：普通文件或符号链接（符号链接本身，不跟随）。"""
    try:
        st = os.lstat(full)
    except OSError:
        return False
    return stat.S_ISREG(st.st_mode) or stat.S_ISLNK(st.st_mode)


def _symlink_diff(rel_path: str, target: str) -> str:
    """为未跟踪符号链接合成 git 风格的 120000 新文件 diff（内容仅为链接目标字符串）。"""
    header = (
        f"diff --git a/{rel_path} b/{rel_path}\n"
        "new file mode 120000\n"
        "--- /dev/null\n"
        f"+++ b/{rel_path}\n"
    )
    return header + "@@ -0,0 +1,1 @@\n" + "+" + target + "\n"


def _read_untracked(repo: str, rel_path: str) -> tuple[int, bool, str]:
    """为未跟踪文件合成 unified diff；返回 (新增行数, 是否二进制/过大, diff 文本)。

    符号链接一律不跟随读取目标：按 git 的 120000 模式，只记录链接目标字符串。
    """
    full = Path(repo) / rel_path
    try:
        st = os.lstat(full)
    except OSError:
        return 0, False, ""
    if stat.S_ISLNK(st.st_mode):
        try:
            target = os.readlink(full)
        except OSError:
            return 0, False, ""
        return 1, False, _symlink_diff(rel_path, target)
    if not stat.S_ISREG(st.st_mode):
        return 0, False, ""
    if st.st_size > MAX_UNTRACKED_BYTES:
        return 0, True, ""
    try:
        data = full.read_bytes()
    except OSError:
        return 0, False, ""
    if b"\x00" in data[:8192]:
        return 0, True, ""
    text = data.decode("utf-8", errors="replace")
    lines = _split_lf(text)
    added = len(lines)
    header = (
        f"diff --git a/{rel_path} b/{rel_path}\n"
        "new file mode 100644\n"
        "--- /dev/null\n"
        f"+++ b/{rel_path}\n"
    )
    if added == 0:
        return 0, False, header + "@@ -0,0 +0,0 @@\n"
    body = "\n".join("+" + ln for ln in lines)
    return added, False, header + f"@@ -0,0 +1,{added} @@\n" + body + "\n"


# ---------------------------------------------------------------- 截断


def _apply_truncation(files: list[ChangedFile]) -> None:
    remaining = DIFF_TOTAL_CHARS
    for f in files:
        if not f.diff:
            continue
        limit = min(DIFF_PER_FILE_CHARS, remaining)
        if len(f.diff) <= limit:
            remaining -= len(f.diff)
            continue
        if limit <= 0:
            f.diff = ""
            f.diff_truncated = True
            continue
        cut = f.diff[:limit]
        nl = cut.rfind("\n")
        if nl > limit // 2:
            cut = cut[: nl + 1]
        if cut and not cut.endswith("\n"):
            cut += "\n"
        f.diff = cut + "…（diff 已截断）\n"
        f.diff_truncated = True
        remaining -= len(f.diff)


# ---------------------------------------------------------------- 主入口


def collect_changes(
    repo: str,
    scope_type: str,
    base: str | None = None,
    head: str | None = None,
) -> ChangeSet:
    """采集改动：working = 工作区相对 HEAD（含暂存+未暂存+只暂存+未跟踪）；range = merge-base..head。"""
    # 传入子目录时也统一到仓库根，保证路径与 per-file diff 的 pathspec 一致
    repo = validate_repo(str(repo))
    if scope_type == "range":
        base_ref = (base or "").strip()
        head_ref = (head or "").strip()
        base_sha, head_sha = resolve_range(repo, base_ref, head_ref)
        # 三分支分叉时 base 可能已前进：以 merge-base 为起点，避免把 base 侧新增改动反向计成删除
        mb_proc = _run_git(repo, ["merge-base", base_sha, head_sha], check=False)
        merge_base = _decode(mb_proc.stdout).strip() if mb_proc.returncode == 0 else ""
        if merge_base:
            rev_args = [merge_base, head_sha]
        else:
            # 无公共祖先：回退两树对比
            rev_args = [base_sha, head_sha]
        changeset = ChangeSet(
            repo=repo, scope_type="range", base=base_ref, head=head_ref, head_exists=True
        )
        rev = ""
    elif scope_type == "working":
        head_proc = _run_git(repo, ["rev-parse", "--verify", "--quiet", "HEAD^{commit}"], check=False)
        head_exists = head_proc.returncode == 0 and bool(_decode(head_proc.stdout).strip())
        rev = "HEAD" if head_exists else _empty_tree(repo)
        rev_args = [rev]
        changeset = ChangeSet(
            repo=repo,
            scope_type="working",
            base=None,
            head="HEAD" if head_exists else None,
            head_exists=head_exists,
        )
    else:
        raise GitError(f"未知的审查范围类型：{scope_type}")

    # 中和仓库/全局配置里的 clean/process 过滤器（git diff 读工作区时会执行它们）
    filter_overrides = _filter_overrides(repo)

    name_status = _decode(
        _run_git(
            repo,
            [*_diff_prefix(), "--name-status", "-z", *rev_args],
            config_overrides=filter_overrides,
        ).stdout
    )
    entries = _parse_name_status_z(name_status)
    numstat = _parse_numstat_z(
        _decode(
            _run_git(
                repo,
                [*_diff_prefix(), "--numstat", "-z", *rev_args],
                config_overrides=filter_overrides,
            ).stdout
        )
    )

    files: list[ChangedFile] = []
    net_paths: set[str] = set()
    for code, path, old_path in entries:
        net_paths.add(path)
        if old_path:
            net_paths.add(old_path)
        added, deleted, binary = numstat.get(path, (0, 0, False))
        diff_text = _collect_file_diff(repo, rev_args, path, old_path, filter_overrides)
        files.append(
            ChangedFile(
                path=path,
                old_path=old_path,
                status=code,
                added=added,
                deleted=deleted,
                binary=binary,
                diff=diff_text,
            )
        )

    if scope_type == "working":
        # 只暂存、但工作区又还原/删除的改动（如 add 后 rm → AD，或暂存后 restore → MM）
        # 在 `git diff HEAD` 的净结果里看不到，需要单独对比 index 与 HEAD 补齐。
        staged_ns = _decode(
            _run_git(
                repo,
                [*_diff_prefix(), "--cached", "--name-status", "-z", rev],
                check=False,
                config_overrides=filter_overrides,
            ).stdout
        )
        staged_numstat = _parse_numstat_z(
            _decode(
                _run_git(
                    repo,
                    [*_diff_prefix(), "--cached", "--numstat", "-z", rev],
                    check=False,
                    config_overrides=filter_overrides,
                ).stdout
            )
        )
        for code, path, old_path in _parse_name_status_z(staged_ns):
            if path in net_paths:
                continue
            added, deleted, binary = staged_numstat.get(path, (0, 0, False))
            diff_text = _collect_file_diff(
                repo, [rev], path, old_path, filter_overrides, cached=True
            )
            files.append(
                ChangedFile(
                    path=path,
                    old_path=old_path,
                    status=code,
                    added=added,
                    deleted=deleted,
                    binary=binary,
                    diff=diff_text,
                )
            )

        untracked_raw = _decode(
            _run_git(repo, ["ls-files", "--others", "--exclude-standard", "-z"]).stdout
        )
        for rel in (p for p in untracked_raw.split("\0") if p):
            full = Path(repo) / rel
            if not _is_collectable_untracked(full):
                continue
            added, binary, diff_text = _read_untracked(repo, rel)
            files.append(
                ChangedFile(
                    path=rel,
                    old_path=None,
                    status="A",
                    added=added,
                    deleted=0,
                    binary=binary,
                    untracked=True,
                    diff=diff_text,
                )
            )

    files.sort(key=lambda f: f.path)
    _apply_truncation(files)
    changeset.files = files
    return changeset
