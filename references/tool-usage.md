# 配套脚本：信息观审查（CLI）

## 定位

`info-lens-review` 的**可选**规则层采证器：只适用于本地 git 仓库的改动。AI 审查者用它从本地 git 与测试日志里取难伪造的事实证据，再自行判断。它不是裁判——不跑测试、不改代码，结论永远由审查者下。AI 审查者默认只用规则层 + 自己判断，不要为了「让工具给结论」而开 `--llm on`。

**不是强制步骤**：本 skill 的核心审查流程不依赖 git 或本脚本。被审对象不是 git 仓库、没有 Python 环境、或改动很小时，直接手工审查——看 diff / 重读改动文件 / 实跑测试与构建即可。

- 采集：**形式层**（改了哪些文件、增删行、是否动测试 / 配置 / 依赖）、**载体层**（逐文件 diff、测试日志解析）、**过程层**（受影响调用方、新依赖登记、副作用关键词）、**缺失层关键词兜底**（需求 / 硬约束 vs 新增行与文件名）。
- **不采集内容层**：AI 的总结、提交说明不当证据；测试日志里「测试通过」之类的文字只标为「声称行」（`claim_lines`），不提升知识层次。
- 不跑测试，也不判断断言是否测了「真正想要的结果」。

脚本随 skill 分发，入口是 skill 目录下的 `scripts/info_lens.py`。**零第三方 Python 依赖**：只需 Python 3.12+ 标准库 + `git`（建议 ≥ 2.31，以便用 `GIT_CONFIG_COUNT` 中和仓库配置里的过滤器；更老的版本仍可运行），无需 pip 安装任何包。规则层离线、不联网、不花 token；只有显式 `--llm on` 才用标准库 HTTP 直连调用模型（失败自动降级）。默认 `--llm off` 不读 `.env`、不解析环境变量。

## 命令与参数

在任意目录（包括被审仓库外）运行 `python3 "<skill>/scripts/info_lens.py" [选项]`；Windows 用 `py -3.12 "<skill>/scripts/info_lens.py" [选项]`（或 `python`）。`<skill>` 是 skill 加载时给出的 base directory（通常为 `~/.claude/skills/info-lens-review`）。也可在 `scripts/` 目录下用 `python3 -m info_lens.cli [选项]`（Windows：`py -3.12 -m info_lens.cli [选项]`）。先确认 `python3 --version` 是 3.12+（有些系统上 `python` 不存在或指向别的程序）。

| 参数 | 默认 | 说明 |
|---|---|---|
| `--repo PATH` | `.` | 被审 git 仓库（可为子目录，内部归一到仓库根） |
| `--range BASE..HEAD` | 无 | commit 区间；**省略 = 审查未提交改动（含未跟踪新文件）** |
| `--requirements TEXT` / `--requirements-file PATH` | 无 | 二选一必填；文件参数传 `-` 读 stdin；同时给或都没给 → exit 2 |
| `--constraint TEXT`（可重复） | 空 | 过程硬约束，每条一个 |
| `--constraints-file PATH` | 无 | 每行一条；`-` 读 stdin；可与 `--constraint` 同用（合并去重） |
| `--test-log TEXT` / `--test-log-file PATH` | 无 | 可选；文件参数传 `-` 读 stdin；超过 100KB → exit 2 |
| `--llm {off,on}` | `off` | `off` 只跑规则层（不读 `.env` / 环境变量、不联网、不花 token）；`on` 按环境变量 + `.env` 启用内置 LLM 层，失败自动降级 |
| `--env-file PATH` | 无 | `--llm on` 时显式指定 `.env` 文件（默认 `<cwd>/.env`，但被审仓库内的 `.env` 会被忽略；环境变量始终优先） |
| `--reports-dir PATH` | 当前工作目录 | 报告输出目录；不要把报告写进 skill 目录或被审仓库 |
| `--print {summary,json,md}` | `summary` | stdout 输出：精简证据摘要 / 完整报告 JSON / Markdown 文本 |

- 文本编码：文件与 stdin 都按字节读入解码，依次识别 UTF-16 / UTF-32 BOM（PowerShell 5.1 重定向默认 UTF-16LE）、`utf-8-sig`、`gbk`，最后 `utf-8`（非法字节替换）。文件不存在 / 不可读（如目录）→ exit 2（`错误：无法读取文件：<path>`）。
- 输入大小上限：`--test-log-file` 与 stdin 测试日志按**原始字节**有界读取（最多读 100KB + 1 字节，不把超大输入整个读入），解码后的文本按**字符数**检查（≤ 102400 字符）；超过 → exit 2。所以 GBK 编码、原始不到 100KB 的中文日志不会被误拒。`--test-log` 直接传文本时按字符数计。需求 / 约束文本（文件或 stdin）原始字节上限 10MB，超过 → exit 2（`输入过大：…`）。
- 退出码：`0` 成功（报告已落盘并打印）；`2` 输入 / git 错误（stderr `错误：…`，不留下报告文件）；`1` 未预期错误（stderr `内部错误：…`）。
- `--llm on` 的配置读取顺序（**环境变量优先**；`.env` 只补未设置或为空的键）：
  - `.env` 位置：默认 `<cwd>/.env`；若该文件位于 `--repo` 指向的被审仓库内（含 `--repo` 指向仓库子目录的情形），默认**忽略**（防止仓库里的文件劫持 LLM 端点），可用 `--env-file PATH` 显式指定（显式指定时总是读取）。`.env` 只接受普通文件（拒绝符号链接）且不超过 64KB；编码支持 UTF-16 / UTF-32 BOM、UTF-8（含 BOM）与 GBK。
  - 可用键：`LLM_PROVIDER`（`anthropic`，默认；或 `openai`）、`LLM_BASE_URL`、`LLM_API_KEY`、`LLM_MODEL`、`LLM_TIMEOUT`（秒，默认 60）。`.env` 语法：`KEY=VALUE`，支持 `export` 前缀、引号、行内注释（空白 + `#` 起）。
  - 回退（按 provider 成对读取，**不跨 provider 混用**）：anthropic 取 `ANTHROPIC_BASE_URL`、`ANTHROPIC_AUTH_TOKEN` / `ANTHROPIC_API_KEY`；openai 取 `OPENAI_BASE_URL`、`OPENAI_API_KEY`。网关场景用 `LLM_PROVIDER` + `LLM_BASE_URL` + `LLM_API_KEY` 显式配置。
  - `.env` 读取失败（不可解码、不是普通文件、过大等）：环境变量里有可用的 key 时忽略 `.env` 并照常启用（原因里会写明）；没有 key 时不可用并给出原因（`未配置 API key（.env 读取失败：…）`，不暴露编码细节或文件内容）。`.env` 只影响 LLM 层，`--llm off` 根本不读它。

示例（macOS / Linux 写法；Windows 下把 `python3` 换成 `py -3.12`，`/path/to/repo` 换成仓库路径，`/tmp/info-lens-report` 换成 `%TEMP%\info-lens-report`）：

    # 1) 最小：审查未提交改动（含未跟踪新文件），报告写到仓库外的临时目录
    python3 "<skill>/scripts/info_lens.py" --repo /path/to/repo --requirements-file req.txt --reports-dir /tmp/info-lens-report

    # 2) 审查 commit 区间 + 硬约束 + 测试日志（默认摘要输出）
    python3 "<skill>/scripts/info_lens.py" --repo /path/to/repo --range HEAD~1..HEAD --requirements-file req.txt --constraints-file constraints.txt --test-log-file test.log --reports-dir /tmp/info-lens-report

    # 3) 需求从 stdin 字节流读，stdout 直接输出完整 JSON（可自行重定向到文件）
    python3 "<skill>/scripts/info_lens.py" --repo . --requirements-file - --print json --reports-dir /tmp/info-lens-report

## stdout 摘要

默认 `--print summary` 输出以 `# 信息观审查 · 证据摘要（规则层采证，供审查者参考）` 开头的精简文本，依次含：报告 ID 与 JSON / MD 绝对路径、仓库、范围、LLM 层状态、耗时；提示「这些是采证结果，不是审查结论」。各节标题：`## 结论（规则层，仅供参考——是否成立由审查者判断）`、`## 形式层`、`## 载体层`、`## 过程层`、`## 缺失项（规则关键词兜底——弱信号，请逐条对照 diff 自行判定）`、`## 规则发现（N 条）`、`## 待判断问题`、`## 下一步（规则层建议——kind 标签：fix→修复 / test→测试固化 / verify→待确认）`。

摘要上限：文件 80、缺失项 60、规则发现 40、调用方符号 20（每符号最多列 8 条命中）、新依赖 20、测试日志各分组 5 行、副作用每类示例 3 条（被截断文件路径列前 10 个）。超限时多数列表追加一行 `…（共 N 条，仅列前 k 条，其余 N−k 条完整见 JSON <字段路径>）`；例外：调用方符号的单位是 `个`；每符号命中超 8 条用行内 `, …`；副作用示例与截断文件路径用行内说明（`示例最多 3 条` / `等 N 个`），不另外追加溢出行。完整证据在报告目录（默认当前工作目录，或 `--reports-dir`）下的 `<id>.json` 与 `<id>.md`；`--print json` 输出完整 JSON。

**关于 `<id>.md` 与 `--print md`**：Markdown 是给人看的口径，有比 JSON 更低的上限——逐文件 diff 每文件最多 4,000 字符、总计 40,000 字符（超出的写「Markdown 中此 diff 已截断」/「超出 Markdown 总长度上限，未展开」）；测试日志各分组最多 20 行（超出写「仅列前 20 条」）；调用方每符号最多 8 条命中；副作用每类最多 5 条示例；发现的证据引用最多 10 条（超出写「等 N 条」）。所以 `--print md` 不是 JSON 的无损全文；要完整证据（单文件 30,000 / 总计 300,000 字符以内）以 JSON 为准。

## 报告 JSON 字段

| 字段 | 内容 |
|---|---|
| `meta` | `id`、`created_at`、`repo_path`、`scope{type, base, head, label}`、`llm_status{configured, available, degraded, provider, model, reason, duration_ms, notes}`、`duration_ms`、`tool_version` |
| `conclusion` | `result_equivalence` / `result_note`、`process_equivalence` / `process_note`（`✓` / `✗` / `?`）、`ship` / `ship_note`（`可以` / `先修再上` / `不能上` / `?`） |
| `form` | `file_count`、`added_total`、`deleted_total`、`touched_tests` / `touched_config` / `touched_dependencies` / `touched_code`、`new_files` / `deleted_files` / `untracked_files` / `binary_files`、`files[]`（`path`、`old_path`、`status`、`added`、`deleted`、`binary`、`untracked`、`is_test`、`is_config`、`is_dependency`、`is_code`） |
| `carrier` | `files[]`（`path`、`status`、`diff`、`truncated`）、`truncated_files[]`、`diff_total_chars`；`test_log`：`provided`、`size_bytes`、`total_lines`、`knowledge_level`（`未提供` / `仅有声称` / `看到了输出` / `看到了运行痕迹`）、`actually_ran`、`has_failures`、`exit_code`、`ran_zero`、`counts`（`total` / `passed` / `failed` / `errors` / `skipped`）、`failure_lines` / `summary_lines` / `trace_lines` / `claim_lines`（各为 `line_no` + `text`） |
| `process` | `affected_callers[]`（`symbol`、`defined_in[]`、`callers[]{path, line, text}`、`truncated`）、`new_dependencies[]`（`name`、`import_name`、`language`、`path`、`line`、`registered`：`true` / `false` / `null`、`registered_in`、`note`）、`side_effect_hits[]`（`category`、`path`、`line`、`text`）、`side_effect_counts`、`scanned_files`、`notes[]` |
| `gaps` | `id`、`kind`（`requirement` / `constraint`）、`text`、`status`（`已实现` / `未实现` / `无法判断`）、`source`（`rule` / `llm`）、`confidence`（`确定` / `可能` / `未验证`）、`evidence[]`、`note` |
| `findings` | `lens`（`form` / `carrier` / `process` / `gap`）、`confidence`、`location`、`description`、`source`（`rule` / `llm`）、`evidence_refs[]` |
| `open_questions` | `text`、`source` |
| `next_steps` | `text`、`kind`（`fix` / `test` / `verify`）、`source` |

## 结论与确信度怎么读

- **规则层结论不给「通过」**：`result_equivalence` 只有测试日志明确失败时才是 `✗`，其余为 `?`（即使测试显示通过也只给 `?`）；`process_equivalence` 恒为 `?`；`ship` 只在测试失败或有关键词兜底未实现时给「先修再上」，否则 `?`。它是「先看哪里」的提示，不是审查结论。
- **LLM 层的结论有确定性守卫**：测试失败 → 结果等价只能 `✗`；有失败 / 结果或过程为 `✗` / 未实现缺口 → 上线至少「先修再上」（`可以` 和 `?` 都会被抬到「先修再上」，更保守的 `不能上` 保持不变）；缺少可采信测试输出（`has_trusted_output` 为假）→ 结果等价不能是 `✓`；有未实现缺口 → 过程等价不能是 `✓`；「可以」必须同时满足：无阻断、有可采信测试输出、有通过证据（`shows_pass`：通过计数，或 `OK` / `passed` / `ok pkg` 这类汇总；只有 `collected N items`、只有 `exit code: 0`、或只有逐条 `PASSED` 痕迹而没有汇总都不算）、结果等价 `✓`。LLM 给出的上线结论不能比规则层依据更乐观——规则层为「先修再上」或「不能上」时会被抬到同档（被纠正时 note 里带「校验纠正」）；规则层的 `?` 只表示「规则层信息不足」，不覆盖 LLM 基于证据给出的结论。只含说明、没有有效判定字段的 `conclusion` 会被忽略并回退规则层结论。
- **`gaps` 是启发式**：对每个条目提取中文 2–4 字 n-gram 与英文 token，去匹配新增行与改动路径；命中 → `已实现`（`confidence` 恒为 `可能`），没命中 → `未实现`，提不出关键词 → `无法判断` / `未验证`。双向都可能是错的（负向约束尤其容易误判），必须逐条对照 diff 亲自判定。
- **`findings` 的 `confidence`**：`确定` 表示「有这个事实」（如改了配置、测试日志存在失败、diff 被截断），`可能` 是单侧信号（如未改测试、调用方可能未同步、关键词未命中），`未验证` 是缺证据（如只有声称、没有依赖清单）。`确定` 也不等于需求正确。
- **测试日志**：`knowledge_level` 从低到高为 `未提供` → `仅有声称` → `看到了输出` → `看到了运行痕迹`；`actually_ran` 只在最高层为 `true`。`has_failures` 由失败行 / `failed`·`errors` 计数 / 非零退出码任一得出；`ran_zero` 表示确实执行了 0 个用例——只认成熟的框架输出形态（pytest / unittest 的 `collected 0 items`、`Ran 0 tests`、`no tests ran`、`no tests were collected`；jest / vitest 的 `Tests: 0 total`、`No test files found`；go test 的 `[no tests to run]`、`[no test files]`、`testing: warning: no tests to run`；cargo 的 `running 0 tests`、`test result: ok. 0 passed`；以及 `0 passed` 汇总），且只在可采信的失败 / 汇总行（及 Go 的逐包无测试痕迹行）上识别，行首普通句子（如 `no tests were run`）和测试名里的字样都不算；**多套件 / 多包日志里只要存在正向执行证据（有失败行、有 `N passed` 计数、`ok pkg Xs`、`--- PASS:`、`✓` 通过痕迹等）就不算 0 用例**（如 cargo 单元测试通过 + doc-tests 为 0、Go 部分包 `[no test files]` 但别的包通过）。Go 的 `ok pkg (cached)` 算「看到了输出」而不是声称。`exit_code` 取日志中提取的退出码（出现非 0 时取最后一个非 0）。知识层次最高也只说明日志里有运行形态，不等于测的是真正想要的结果。

## 已知限制

- **范围**：只读本地 git（不写对象、不改工作区）。working = 相对 `HEAD`（暂存 + 未暂存 + 未跟踪新文件，排除 `.gitignore` 忽略项；尚无提交时对比空树）；range = `merge-base(base, head)..head`，无公共祖先退回 `base..head` 两树差分。
- **diff 截断**：单文件 30,000 字符、总计 300,000 字符；被截断的文件采证时标记 `diff_truncated=true`，报告里体现在 `carrier.files[].truncated` / `carrier.truncated_files`；保留部分内容的文件末尾带 `…（diff 已截断）`，超出总预算的后续文件 diff 为空。请自己 `git diff` / 读源文件补全。Markdown 输出的上限更低（见上节）。
- **未跟踪文件**：超过 2MB 或二进制标记 `binary=true`（diff 为空）；符号链接只记录链接目标，不跟随。
- **测试日志**：文件 / stdin 原始 ≤ 100KB，文本 ≤ 102400 字符；每个行列表最多 50 条；单行超过 2000 字符只在行首 2000 字符内做正则匹配，保存的文本截为前 300 字符。主要识别 pytest / unittest、jest / vitest、go test（含 `[no tests to run]`、`[no test files]`、`(cached)`）、cargo test 等常见形态，其它格式可能提取不到。
- **调用方扫描**：只扫改动文件之外的代码文件；跳过隐藏目录、常见产物目录（`.git`、`node_modules`、`__pycache__`、`.venv`、`venv`、`dist`、`build`、`.idea`、`.vscode`、`reports`）、二进制、符号链接与 >512KB 的文件；最多 5000 个文件；每个符号最多 20 条命中（超出置 `truncated=true`）。定义只在 `.py` 与 JS/TS 改动里识别（函数 / 类 / 方法），靠 diff 上下文识别；多行签名会尝试合并识别，其它语言可能漏检；`_` 开头的私有名与常见通用名（`get` / `set` / `run` / `main` / `parse` / `format` / `check` / `validate` / `handle` / `build` / `start` / `stop` 等）会被跳过以减少误报——所以「受影响调用方：无」不代表一定没有。调用方是文本 `符号(` 匹配，可能有同名误报。行号只按 `\n` 计行（与 diff 一致）。
- **新依赖登记**：只扫改动里的 `.py` 与 JS / TS 新增导入；Python 查 `requirements*.txt`、`pyproject.toml`、`setup.py`、`setup.cfg`、`Pipfile`，JS 查所在目录及祖先 `package.json`。`registered=null` 表示没有找到对应依赖清单、无法判断（不是未登记）；range 模式按 head 快照查。
- **副作用扫描**：对新增行做关键词启发式，6 类：环境变量、配置、日志、权限 / 鉴权、超时 / 重试、全局状态 / 进程；每类最多保留 20 条命中。同义噪声大，只是「请确认是否已声明」的线索。
- `open_questions` 与 `next_steps` 各最多 8 条，均为规则层启发式；`next_steps` 末尾固定保留一条「人工对照 diff 逐条确认需求与硬约束」。

## 怎么读报告（省上下文）

- 先看 stdout 摘要；需要细节时只从 JSON 里取要用的那一节（把 `<id>.json` 换成摘要里打印的报告路径），例如：

      python3 -c "import json;r=json.load(open('<id>.json',encoding='utf-8'));print(json.dumps(r['gaps'],ensure_ascii=False,indent=2))"
      python3 -c "import json;r=json.load(open('<id>.json',encoding='utf-8'));print(r['carrier']['files'][0]['diff'])"

  （Windows 用 `py -3.12 -c ...`。）

- 不要整份打印 300KB 的 JSON；被截断的文件读源文件或用 `git diff`。
- `<id>.md` 是给人看的口径（有上述上限），可直接附在审查报告里。

## 故障排查

- exit 2 常见消息（stderr 以 `错误：` 开头）：`无改动可审：…`、`仓库路径不存在：…`、`仓库路径不是目录：…`、`不是 git 仓库：…`、`commit 区间格式错误：…`、`无法解析 commit：<ref>…`、`需求说明不能为空`、`测试日志超过 100KB 上限…`、`无法读取文件：<path>`、`未找到 git 命令，请确认已安装 Git 并在 PATH 中`。`--range` 缺 `..` 或某侧为空、`--requirements` 与 `--requirements-file` 同时给或都没给、`--test-log` 与 `--test-log-file` 同时给，也是 exit 2。
- `--llm on` 调用失败会自动降级：看 `meta.llm_status.degraded` 与 `reason`（如「LLM 调用失败，已降级为纯规则模式：…」），报告仍可用。
- 默认 `--llm off` 时 `meta.llm_status.degraded=true`、`reason="命令行规则模式（未启用 LLM 层）"` 属正常，不是故障。
- `--llm on` 提示 `未配置 API key（被审仓库内的 .env 已忽略；…）`：把 `.env` 移出被审仓库，或用环境变量 / `--env-file` 指定仓库外的文件。
- `--llm on` 提示 `未配置 API key（LLM_PROVIDER=openai 只使用 OPENAI_API_KEY / LLM_API_KEY…）`：不要跨 provider 借用 `ANTHROPIC_*`；需要网关时显式设 `LLM_BASE_URL` + `LLM_API_KEY`。
- `--llm on` 提示 `.env 读取失败：…`：检查 `.env` 是否符号链接、是否超过 64KB、编码是否可解；环境变量里有 key 时 `.env` 失败会被忽略并在 `reason` 里注明。
- 注意：`config.get_llm_settings(env=...)`（库调用）传入 `env` 映射时只使用该映射、不读 `.env`；CLI 总是传 `env=None`（走环境变量 + `.env`）。

## 注意

- `--repo` 指向被审仓库（不是 skill 目录）；含中文 / 空格时加引号（PowerShell 下同样）。
- 未提交模式会纳入未跟踪新文件（`form.untracked_files`）；仓库里有大量未跟踪临时文件时，先清理或改用 `--range`。需求 / 约束 / 测试日志文件不要放进被审仓库，否则会被当成未跟踪改动（关键词兜底还可能「自己命中自己」）。
- 报告默认写到**当前工作目录**下的 `<id>.json` 与 `<id>.md`，不默认写进 skill 目录；当前目录就是被审仓库时，报告文件会成为仓库的未跟踪文件（下一次未提交审查会被当成新增文件，也会污染工作区）——建议从被审仓库外运行，或用 `--reports-dir` 指到仓库外（如临时目录）。
- `.env` 也从当前工作目录读取（被审仓库内的默认忽略，见上）；若 `.env` 在被审仓库里且明知可信，用 `--env-file` 显式指定；更推荐用环境变量提供密钥。
- **隐私**：报告 JSON / MD 内含原始 diff 与副作用命中行，可能夹带密钥、token、连接串或个人数据——只写到仓库外的临时目录（`--reports-dir`），引用前对敏感值打码，用完删除。默认 `--llm off` 不联网、不读 `.env`；对私有代码不要开 `--llm on`——它会把 diff、需求 / 硬约束、测试日志解析行（最多 100 行）、调用方与副作用命中的源码片段（`text` 截断前 200 / 160 字符）、文件路径与依赖信息发往配置的模型 API。
- **`gaps` 误命中**：关键词命中注释、未使用的常量名或变量名也会判 `已实现`（例如定义了 `MAX_PAGE_SIZE` 却从未用于校验），必须核对命中行是否在执行路径上。
