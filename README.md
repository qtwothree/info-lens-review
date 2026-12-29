# info-lens-review（信息透镜）

> Claude Code skill：AI 写完代码后的代码审查（code review / review）与交付前自查——先查结果等价与过程等价，再查项目约定与缺失项，按证据强弱区分「确定 / 可能 / 未验证」下结论。

**English:** A Claude Code skill for pre-ship code review / self-review of AI-written code, and for checking claims like "the tests pass" or "is this ready to ship?". It separates *result equivalence* from *process equivalence*, grades evidence into tiers (claim → artifact → hands-on reproduction), classifies findings by severity (blocker / should-fix / suggestion) and confidence (certain / probable / unverified), and ships an optional local-only evidence-gathering CLI (Python stdlib + git, no third-party dependencies).

写完代码不算完成，**确认它正确、规范地满足了需求**才算完成。这个 skill 针对 AI 自审最常见的几个坑：

- 只记得「打算怎么写」，没重读真实 diff
- 只跑了 happy path 就宣布完成
- 测试断言只是复述实现，全绿也只证明自洽
- 顺手改了无关文件却没意识到
- 把「AI 说测试通过了」当成证据

它也用于审查别人 / 别的 AI 写的代码，以及核实「写对了吗 / 能不能上线 / 可信吗」这类声称。

> 说明：中文名「信息透镜」；配套 CLI 与报告标题称「信息观审查」。

## 它和 code-review / simplify / security-review 有什么不同

不是又一个找 bug 的工具，而是**交付前的自查与证据核对**：

| 你想要的 | 用哪个 |
|---|---|
| 「AI 刚写完，交付前帮我自查」/「它说测试过了，可信吗」/「能不能上线」 | 本 skill（`info-lens-review`） |
| 逐行找 bug、审 PR、返回行内评论 | `code-review` |
| 重构、简化、清理改过的代码 | `simplify` |
| 安全审计 | `security-review` |
| 纯格式 / 注释 / 文案改动 | 不需要 skill（3 项快检即可） |

（`code-review` / `simplify` / `security-review` 是 Claude Code 内置 skill；换别的 harness 时忽略这几条交接即可，本 skill 不依赖它们。）

核心概念：

- **结果等价**：用户 / 下游可观察到的行为对不对。
- **过程等价**：内部路径、数据流、调用关系、资源使用对不对——测试看不出来，必须看 diff、追代码、亲手运行。
- **证据三档**：声称（「测试通过」一句话）< 载体（diff、日志、退出码、耗时）< 亲手复现（你刚跑的命令、刚读的代码路径）。
- **发现分级 + 置信度**：阻断 / 应修 / 建议 × 确定 / 可能 / 未验证 → 交付结论：可以交付 / 修复后再交付 / 不能交付 / ?。同一份 diff 换个时间、换个人也能得到一致的结论。
- **没有 git 也能用**：有 diff 看 diff；没有就重读改动文件、实跑验证。

## 安装

仓库根目录就是 skill 根目录，clone 到 skills 目录即可（目录名保持 `info-lens-review`，与 `SKILL.md` 的 `name` 一致）：

```bash
# 全局安装（所有项目可用）
git clone https://github.com/qtwothree/info-lens-review.git ~/.claude/skills/info-lens-review

# 或只装到某个项目
git clone https://github.com/qtwothree/info-lens-review.git .claude/skills/info-lens-review
```

Windows PowerShell：

```powershell
git clone https://github.com/qtwothree/info-lens-review.git "$env:USERPROFILE\.claude\skills\info-lens-review"
```

更新：`git -C ~/.claude/skills/info-lens-review pull`。不需要改任何配置；skill 本体不依赖 Python（配套 CLI 是可选的）。

## 用法

直接用自然语言触发（Claude Code 会根据 `SKILL.md` 的 description 自动加载；也可以直接输入 `/info-lens-review`，取决于你的 Claude Code 版本是否支持 skill 斜杠调用）：

| 你会说的话 | 走法 |
|---|---|
| 「我刚改完分页接口，交付前帮我自查一下」 | **自查模式**（默认）：读真实 diff → 跑测试 → 按 7 步检查 → 发现问题直接修并复验 → 给出交付自查说明 |
| 「看看这个 PR，AI 说都改好了、测试也过了」 | **审查模式**：先拿 diff / 日志载体，核对声称属于哪一档；只报告，不擅自改代码 |
| 「这个改动能不能上线？」 | **审查模式**：按结论规则给出交付结论与依据 |
| 「改一下 README 的错别字」 | 平凡改动，3 项快检即可 |

流程 7 步：**定对象与判据 → 取真实改动 → 结果等价 → 过程等价 → 规范审查 → 缺失审查 → 验证、修复与出结论**。有硬情况时降级处理（测试失败先分本次引入还是既有、跑不了测试标「未验证」、大 diff 按风险排序等）。

输出长这样（完整示例见 [`references/examples.md`](references/examples.md)）：

```markdown
## 结论
- 结果等价：✗ —— 同一用户先查 status=paid、再查 status=pending 会命中同一份缓存，返回的订单状态不对
- 过程等价：✗ —— 缓存 key 缺 status 维度；筛选在内存做（拉全量再过滤）
- 能否交付 / 合并：不能交付（依据：阻断项 1）

## 发现
- [阻断][确定] 缓存 key 只含 `user_id` 不含 `status`（`api/orders.py:1,3-4`）：换筛选条件命中同一份缓存，会把上一次的结果返给不同状态的查询
- [应修][确定] 筛选在内存做：`db.query` 只按 `user_id` 拉全量订单，再在 Python 里过滤（`api/orders.py:7-8`）
```

## 可选配套 CLI：信息观审查

skill 自带一套规则层采证脚本（`scripts/info_lens.py`）：从本地 git 改动与测试日志里确定性地采集**难伪造的事实证据**，落盘 JSON + Markdown 报告：

- **形式层**：改了哪些文件、增删行数、是否动了测试 / 配置 / 依赖
- **载体层**：逐文件 diff、测试日志解析（知识层次：`仅有声称` / `看到了输出` / `看到了运行痕迹`）
- **过程层**：受影响调用方、新依赖登记、副作用关键词命中
- **缺失层**：需求 / 硬约束的关键词兜底（弱信号，需人工判定）

要点：

- **不是强制步骤**——非 git 仓库、没有 Python 环境、或改动很小，直接按流程手工查即可。
- **它是采集器，不是裁判**：结论永远由审查者（Claude / 你）下；规则层从不下「通过」。
- **零第三方依赖**：Python 3.12+ 标准库 + `git`（建议 ≥ 2.31），无需 `pip install`。
- **默认离线**：`--llm off` 不联网、不读 `.env`、不花 token；只有显式 `--llm on` 才调用模型（失败自动降级为纯规则模式）。

### 快速开始

```bash
# macOS / Linux（Windows 用 py -3.12 代替 python3）
python3 ~/.claude/skills/info-lens-review/scripts/info_lens.py \
  --repo /path/to/repo \
  --requirements-file req.txt \
  --reports-dir /tmp/info-lens-report
```

```powershell
# Windows
py -3.12 "$env:USERPROFILE\.claude\skills\info-lens-review\scripts\info_lens.py" `
  --repo C:\path\to\repo `
  --requirements-file req.txt `
  --reports-dir "$env:TEMP\info-lens-report"
```

常用参数：

| 参数 | 说明 |
|---|---|
| `--repo PATH` | 被审 git 仓库（默认当前目录） |
| `--range BASE..HEAD` | 审查 commit 区间；省略 = 审查未提交改动（含未跟踪新文件） |
| `--requirements TEXT` / `--requirements-file PATH` | 需求说明（二选一必填；`-` 读 stdin） |
| `--constraint TEXT` / `--constraints-file PATH` | 过程硬约束，每行一条（可选） |
| `--test-log TEXT` / `--test-log-file PATH` | 测试日志（可选，≤ 100KB） |
| `--llm off\|on` | 默认 `off`；`on` 按环境变量 + `.env` 启用内置 LLM 层 |
| `--env-file PATH` | `--llm on` 时显式指定 `.env`（默认 `<cwd>/.env`，被审仓库内的 `.env` 会被忽略） |
| `--reports-dir PATH` | 报告输出目录（默认当前工作目录；建议指向仓库外的临时目录） |
| `--print summary\|json\|md` | stdout 输出：证据摘要（默认）/ 完整 JSON / Markdown 报告 |

报告写到 `<reports-dir>/<id>.json` 与 `<id>.md`，stdout 默认打印精简证据摘要（这些是采证结果，不是审查结论）。完整参数、报告字段、结论与确信度怎么读、故障排查见 [`references/tool-usage.md`](references/tool-usage.md)。

### 隐私与安全

- **默认只在本机运行**：`--llm off` 不联网、不读 `.env`、不解析环境变量。
- **`--llm on` 会外发**：diff、需求 / 硬约束、测试日志解析行、调用方与副作用命中的源码片段、文件与依赖路径会发往你配置的模型 API。私有代码保持 `off`。
- **不读被审仓库里的 `.env`**：防止被审仓库的文件劫持 LLM 端点；环境变量优先于 `.env`；端点与凭据按 provider 成对读取，不跨 provider 混用。需要显式指定时用 `--env-file`。
- **报告含原始 diff**：可能夹带密钥、token、连接串等，写到仓库外（`--reports-dir`），引用前脱敏，用完删除。
- **只读 git**：不写对象、不改工作区；中和仓库配置里的 clean / process / textconv 过滤器与 fsmonitor。

## 已知限制

- **规则层是启发式**：`gaps` 靠关键词兜底（`已实现` 只表示命中关键词；负向约束如「不引入新依赖」常被误判），`受影响调用方` 只扫 `.py` / JS / TS 定义并跳过 `_` 开头与常见通用名，`副作用` 是关键词命中——全部要人工对照 diff 判定。
- **测试日志**：只解析日志文本，不跑测试；覆盖 pytest / unittest / jest / vitest / go test / cargo test 常见形态，其它格式可能提取不到。
- **POSIX 边缘**：非 UTF-8 文件名（Linux 上 Latin-1 / GBK 文件名）会被替换字符后在报告里找不到；除 `--repo` 外的路径参数不展开 `~`（请用 shell 展开或写绝对路径）；macOS 的 NFC / NFD 文件名可能对不上。
- **`references/workbench.md`** 只是「复杂改动时让 agent 手写单文件 HTML 工作台」的设计要点，没有生成器脚本。
- **`--llm on` 默认值**：`LLM_PROVIDER=anthropic`、`LLM_MODEL=claude-sonnet-5-6`、`LLM_TIMEOUT=60`；可用环境变量或 `.env` 覆盖（见 `references/tool-usage.md`）。

## 开发与测试

只需 Python 3.12+ 与 `git`；测试全部离线（LLM 调用全部 mock，不发真实请求），约 1–1.5 分钟：

```bash
# 在仓库根目录
python3 -m unittest discover -s scripts/tests -t scripts
# 或
cd scripts && python3 -m unittest discover -s tests -t .
```

（Windows 用 `py -3.12` 代替 `python3`。注意必须带 `-t scripts`，否则 `tests` 包无法导入。当前共 404 个测试。）

CI 配置在 [`.github/workflows/tests.yml`](.github/workflows/tests.yml)：ubuntu / windows / macOS × Python 3.12。

## 仓库结构

```
info-lens-review/
├── SKILL.md                 # skill 入口（给 Claude 读）：流程、结论规则、硬情况、完成标准
├── references/
│   ├── checklist.md         # 逐项核对清单（正确性 / 规范 / 缺失）+ 常见过程陷阱
│   ├── examples.md          # 示例：审查报告、自查交付说明、强 / 弱证据、触发示例、反模式
│   ├── report-template.md   # 输出模板 + 写作规则
│   ├── tool-usage.md        # CLI 完整用法、报告字段、已知限制
│   └── workbench.md         # 可选：多维审查工作台设计要点
├── scripts/
│   ├── info_lens.py         # CLI 入口
│   ├── info_lens/           # 规则层 + 可选 LLM 层（纯标准库）
│   └── tests/               # 404 个 unittest
└── .github/workflows/tests.yml
```

## 许可证

[MIT](LICENSE) © 2026 qtwothree
