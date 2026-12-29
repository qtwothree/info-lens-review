# 示例：审查报告、自查交付说明与常见误区

不确定怎么下笔时对照这里。完整流程与结论规则见 `SKILL.md`，模板见 `references/report-template.md`。

## 示例 1：一段 diff 的审查报告（审查模式）

需求：「订单列表支持按状态筛选，结果缓存 5 分钟」；硬约束：「更新 `tests/test_orders.py` 覆盖状态筛选」。

看真实 diff（节选）：

```diff
--- a/api/orders.py
+++ b/api/orders.py
@@ -1,4 +1,10 @@
-CACHE_KEY = "orders"
-def list_orders(user_id, status):
-    rows = db.query("SELECT * FROM orders WHERE user_id = %s", user_id)
-    return rows
+CACHE_KEY = "orders:{}"
+def list_orders(user_id, status):
+    key = CACHE_KEY.format(user_id)
+    cached = cache.get(key)
+    if cached is not None:
+        return cached
+    rows = db.query("SELECT * FROM orders WHERE user_id = %s", user_id)
+    result = [r for r in rows if r["status"] == status]
+    cache.set(key, result, ttl=300)
+    return result
```

对照第 1–7 步（读 diff → 跑测试 → 追数据流 / 调用方 → 查规范 → 查缺失 → 下结论）得到的报告：

```markdown
## 结论
- 结果等价：✗ —— 同一用户先查 status=paid、再查 status=pending 会命中同一份缓存，返回的订单状态不对
- 过程等价：✗ —— 缓存 key 缺 status 维度；筛选在内存做（拉全量再过滤）
- 能否交付 / 合并：不能交付（依据：阻断项 1）

## 证据（我实际看了什么）
- 载体：`git diff HEAD` 共 1 个文件 `api/orders.py`（+10/−4）；`git status` 无未跟踪新文件；`tests/test_orders.py` 未改动
- 测试：未提供测试日志；改动后我没有运行环境（缺 DB 连接串），未跑测试
- 我没看到的 / 未验证的：`db.query` 返回值结构（`api/db.py:41` 看起来是 dict 行）；缓存后端的并发行为

## 发现
- [阻断][确定] 缓存 key 只含 `user_id` 不含 `status`（`api/orders.py:1,3-4`）：换筛选条件命中同一份缓存，会把上一次的结果返给不同状态的查询 —— 证据：`api/orders.py:1`、`api/orders.py:3-4`
- [应修][确定] 筛选在内存做：`db.query` 只按 `user_id` 拉全量订单，再在 Python 里过滤（`api/orders.py:7-8`）；数据量大时内存与延迟都会放大 —— 证据：`api/orders.py:7-8`（对照 `references/checklist.md`「常见过程陷阱」第 1 行）
- [应修][确定] `cache.set` 缓存并返回同一个 list 对象（`api/orders.py:9-10`）；调用方若原地修改会污染缓存 —— 证据：`api/orders.py:9-10`（调用方 `api/views.py:88` 现在只读，但不可依赖）
- [建议][确定] `CACHE_KEY.format(...)` 可改成 f-string，与同文件其余写法一致 —— 依据：`api/orders.py:1`、`api/views.py:12`

## 缺失发现
- 硬约束「更新 `tests/test_orders.py` 覆盖状态筛选」没有改动 —— 依据：需求 / 硬约束 + 文件清单里没有 `tests/test_orders.py`
- 没有处理 `status` 为空 / 非法值的用例或校验 —— 依据：需求场景「按状态筛选」的边界

## 需要人判断的两个问题
- 覆盖：我关心的业务场景（多状态切换、空结果、缓存过期），现有测试用例有没有充分覆盖？（目前没有新用例）
- 预期：这些测试用例所期望的结果，是不是我真正想要的结果？

## 下一步
1. [阻断] 缓存 key 加入全部查询维度（如 `orders:{user_id}:{status}`），并加一条「同用户不同状态互不串缓存」的测试
2. [应修] 把状态过滤下推到 SQL（`WHERE user_id = %s AND status = %s`），缓存 key 同步更新
3. [应修] 缓存返回副本，或改为不可变结构
4. [缺失] 补 `tests/test_orders.py` 的状态筛选用例（含空 status 与无匹配两类）
```

## 示例 2：自查交付说明（自查模式）

```markdown
## 改了什么
- `src/billing/price.py`：`format_price` 改用 `Decimal(...).quantize(Decimal("0.01"), ROUND_HALF_UP)`，修正浮点下 2.675 输出 2.67 的问题
- `tests/test_price.py`：新增 4 个用例（2.675 / 负数 / 0 / 大额）

## 我验证了什么
- `pytest tests/test_price.py -q` → `4 passed in 0.03s`（exit 0）；读了断言：检查的是输出字符串（如 `"2.68"`），不是复述实现
- `pytest -q` → `128 passed in 2.41s`（exit 0）
- `git grep -n "format_price("` → 只有 `api/price_view.py:27` 与测试；签名未变，调用方无需同步

## 结论
- 结果等价：✓ —— 需求场景（四舍五入到分）由新增用例与手工计算核对
- 过程等价：✓ —— 只改了 `price.py` 与对应测试；无新依赖、无其他调用方受影响、无无关改动
- 能否交付：可以交付

## 发现
- [建议][确定] `api/price_view.py:27` 仍向 `format_price` 传 float，上游的表示误差本次没改 —— 证据：`api/price_view.py:27`

## 确定与可能
- [确定] 四舍五入行为符合预期 —— 证据：`tests/test_price.py:12-15` + 上面的 pytest 输出
- [可能] 上游若传 `0.1 + 0.2` 这类计算结果，转 Decimal 后仍带浮点误差 —— 依据：`api/price_view.py:27`；未确认上游是否先转字符串

## 缺失与未验证
- 未测 `NaN` / `Infinity`（原实现同样未定义，本次不扩大范围）
- 未启动服务实测接口返回；测试覆盖的是函数级行为

## 下一步
1. 无阻断项；建议另开任务把 `api/price_view.py` 的入参改成 Decimal 字符串
2. 已为 `2.675` 边界补回归测试（本次改动内完成）
```

## 示例 3：强 / 弱证据写法对照

| 弱（别这样写） | 强（这样写） |
|---|---|
| 「测试都通过了，应该没问题」 | 「`pytest tests/test_price.py -q` → 4 passed in 0.03s（exit 0）；断言在 `tests/test_price.py:12-15` 检查输出字符串 `"2.68"`」 |
| 「我检查了调用方，没有影响」 | 「`git grep -n "format_price("` 只命中 `api/price_view.py:27` 与测试；签名未变，入参仍是字符串」 |
| 「改完性能更好了」 | 「本机 `python3 -m timeit` 改动前后各 3 次：1.2ms → 1.1ms（样本小，仅参考；未在生产规模验证）」 |
| 「应该不会被缓存串数据」 | 「`api/orders.py:1` 的缓存 key 只有 `user_id`，同一用户查 `paid` 与 `pending` 会命中同一 key —— 这是确定的问题」 |
| 「我没来得及测」 | 「未运行测试：环境缺 `DATABASE_URL`（`config.py:9` 读取）；以 `pytest tests/test_orders.py` 复现阻塞，结果标「未验证」」 |

## 示例 4：什么话触发什么模式

| 用户说的话 | 走法 |
|---|---|
| 「我刚改完分页接口，交付前帮我自查一下」 | 自查模式：读真实 diff → 跑测试 → 按 7 步检查 → 修 → 出交付说明 |
| 「看看这个 PR，AI 说都改好了、测试也过了」 | 审查模式：先拿 diff / 日志载体，核对声称属于哪一档；只报告不改代码 |
| 「这个改动能不能上线？」 | 审查模式；按「怎么下结论」给交付结论与依据 |
| 「改一下 README 的错别字」 | 平凡改动，3 项快检即可（或不需要本 skill） |
| 「帮我 review 这个 diff，重点找 bug」 | 交给 `code-review`（本 skill 负责交付前自查与证据核对） |
| 「把这个函数重构得简洁点」 | 交给 `simplify` |
| 「解释一下这段代码做了什么」 | 直接回答，不需要本 skill |

## 示例 5：硬情况的一条处理链

1. 用户说「测试都过了」，你拿到 30 行日志：只有一行「所有测试通过」——→ 知识层次是「仅有声称」，属内容层，请对方给真实输出（命令、退出码、计数）。
2. 拿到 pytest 输出 `1 failed, 14 passed in 0.4s`：先在 `BASE`（改动前）上跑同一用例——也失败 → 标为「既有失败」，不计入本次引入；在 `BASE` 上通过 → 标「本次引入」，升级为阻断。
3. 跑不了测试：写出原命令与阻塞原因，标「未验证」，不要写「测试应该没问题」。
4. 需求写「不引入新依赖」，diff 里没有新增 import：关键词兜底会把这句判成「未实现」，以人工核对为准，在报告里写明「已核对：无新增依赖」。
5. diff 有 1800 行：按风险先看入口 / 认证 / 数据读写 / 迁移，列出未读的文件，发现数量控制在最关键的几条。

## 反模式清单（审查者常犯）

- 凭记忆写结论、不重读 diff；只贴 CLI 摘要下结论，不核对 `gaps` 命中行和调用方命中行。
- 把既有失败 / 抖动失败算到本次头上；或拿「本来就红」放过本次引入的失败。
- 把「测试全绿」当结果等价的证明；不读断言内容。
- 把个人风格偏好当成项目规范（先找项目自己的规范判据）。
- 为了显得认真堆一堆未分级的 nit，或编造问题；「建议」不该阻塞交付。
- 审查模式顺手改代码 / 重构；自查模式顺手扩大改动范围。
- 用「应该」「大概」「看起来」代替证据；不确定的不标「可能 / 未验证」。
