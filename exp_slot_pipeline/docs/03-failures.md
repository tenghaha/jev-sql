# 03 · SQL 生成失败的原因分类

脚本：`scripts/analyze_failures.py`（分类逻辑在 `slotpipe/failures.py`，纯离线，不调用任何模型）。
输入：`outputs/runs/<run>/step1_records.jsonl`。
产物：控制台表格 / `--json` 逐题明细 / `--report` markdown。

```powershell
cd D:\JEV\exp_slot_pipeline
python scripts\analyze_failures.py --records outputs\runs\step1_bird_minidev\step1_records.jsonl `
    --json ..\tmp\failures_minidev.json --report ..\tmp\failures_minidev.md
```

## 0. 结论摘要

> 下列数字都来自**修复前**的这批记录（`outputs/runs/step1_bird_minidev`，2026-11-24）。P0 三项
> （编译期异常边界、候选重编号、评测去重）修好后，新跑的数据不会再出现"整题被异常打断"的记录，
> 旧记录重跑评测也会得到 §4.1 的 0.2020 而不是 0.1800。

500 道唯一题里有 449 道至少产出了一个**可执行**的候选；51 道（10.2%）从头到尾没有拿到可执行的 SQL。
这 51 道的成因不是单一的：

| 失败发生的阶段 | 候选数 | 涉及题数（含另一个候选成功的题） | 一句话根因 |
|---|---:|---:|---|
| 模板生成（LLM） | 72 | 66 | 模型写不出完整 JSON / 违反 simple 约束 / 内联字面量 |
| 槽位绑定（JEV） | 7 | 6 | 没有任何候选过阈值；TABLE 槽缺表级 fallback（已修） |
| 连接规划（图算法） | 12 | 8 | 槽位的唯一正例落在被图算法丢弃的表上 |
| 编译（渲染器） | 23 条记录 | 12 | 模型产出畸形 AST，校验放行后渲染器抛异常 |
| 执行（SQLite） | 86 | 74 | 笛卡尔积超预算 / MySQL 方言 / 聚合位置错误 |

同一道题可能同时命中多个阶段（两道候选各错一处），所以"涉及题数"一列不可相加；51 道"从未可执行"的题
只是其中的一个子集。

外加一类**静默失败**：176 个候选执行成功但返回 0 行（占可执行候选的 22%）。

## 1. 口径

- 一条记录 = 一道题的两个候选（simple + complex）。
- 候选状态只有五种：`template_failed`、`compile_failed`（渲染/填充期抛异常，修复后才出现）、
  `unresolved_slots`、`join_invalid`、`ok`；`ok` 的候选再按 `exec.ok` 分成"可执行 / 执行报错 / 0 行"。
- **可执行**（本文件的核心口径）= 至少一个候选渲染出 SQL 且 SQLite 接受它（`exec.ok is True`）。
  0 行仍算可执行，单独统计。
- 记录文件里 511 行、**500 道唯一题**：11 道题被记录了两次（重跑追加，见 §4）。
  默认按题取最后一条记录（`--dedupe last`）。

## 2. 候选级分类（976 个候选）

| 次数 | 阶段 | 原因 |
|---:|---|---|
| 50 | `template` | JSON 对象不完整 |
| 32 | `exec` | 超出执行预算（连接爆炸/笛卡尔积） |
| 18 | `exec` | MySQL 专有函数 `YEAR(...)` |
| 14 | `exec` | 聚合写进 WHERE（应在 HAVING） |
| 11 | `exec` | 没有 GROUP BY 却在 ORDER BY 里用聚合 |
| 10 | `join_plan` | 槽位正例所在表在 FK 图上不可达，被丢弃 |
| 9 | `template` | simple 模板里用了 CASE |
| 8 | `template` | 内联字面量（未用 value 槽） |
| 7 | `exec` | MySQL 专有写法 `CURRENT_TIMESTAMP()` |
| 4 | `slot_fill` | 列槽没有任何候选过阈值 |
| 3 | `slot_fill` | TABLE 槽没有任何候选过阈值（已修：表槽也走 argmax 兜底） |
| 2 | `template` | FROM 为空 |
| 2 | `join_plan` | 重复表被去重后没有可回退的候选 |
| 2 | `exec` | MySQL 专有函数 `MONTH(...)` |
| 2 | `exec` | 其他聚合位置错误 |
| 1 | `template` | simple 模板用了非聚合函数（`DATETIME`） |
| 1 | `template` | 非法 literal kind |
| 1 | `template` | 单个 FROM 列了 5 个关系（上限 4） |

合计 177 个候选失败；其余 799 个可执行（其中 176 个 0 行）。

> 口径：§2 按**候选**计——一个候选同时命中多个原因会在多行各记一次；§3.3 按**槽**计——一个候选丢了
> 几个槽就记几个。两者分母不同，不要相加。

## 3. 逐类说明

### 3.1 模板：JSON 对象不完整（50）

最高频的一类，但**不是**被 `max_tokens` 截断：

| 证据 | 观测 |
|---|---|
| 复跑 50 个失败样本（同样的 prompt，各 1 次） | 31 个复现成"取到内部片段"，19 个首轮就正常 → 约 6 成可复现，模型侧不确定 |
| 复跑时的返回 | `finish_reason = "stop"`，`completion_tokens` 355–842，**远低于 1200 上限** |
| 原始文本的括号配平 | 深度 ±1、±2 都有；`json.loads` 报 `Expecting ',' delimiter` |
| `extract_json` 的返回 | 一个**内部节点**（`{"type":"BinaryOp","l":...,"r":...}` / `{"type":"Query",...}`） |

机制：`extract_json` 在整体 JSON 不平衡时会向后扫描，找到第一个"配平"的**内层对象**并返回它；
`validate_template` 于是只报通用文案 `output must be {"template": {...}}`。真正的错误（JSON 未闭合）
被这条兜底路径吃掉了，重试提示也因此没有信息量（模型无法据此修正）。

`complex` 模板更容易失败：输出要覆盖"完整查询语言"，嵌套层级一深，模型就丢括号。

### 3.2 模板：其余结构性拒绝（22）

| 次数 | 报错 | 含义 |
|---:|---|---|
| 9 | `simple template must not use CASE` | simple 模板的硬约束（提示词已写，模型仍用） |
| 8 | `inline literal ... use a value slot` | 把 `1` / `100` / `'EUR'` 直接写进 AST |
| 2 | `Select without relations` | FROM 列表为空 |
| 1 | `literal kind 'value' is not allowed` | 造了不存在的 literal kind |
| 1 | `simple template must not use function DATETIME` | simple 只允许 6 个聚合函数 |
| 1 | `5 relations in one FROM (limit 4)` | 关系数超上限 |

这一类是**约束遵从**问题，与 3.1 不同：JSON 是完整的，只是内容违规。

### 3.3 槽位绑定与连接规划（19 个候选，丢 27 个槽）

19 个候选（16 个 `unresolved_slots` + 3 个 `join_invalid`）都表现为"某个槽找不到可绑定的对象"；
按**槽**拆开（一个候选可能同时丢几个槽）共 27 个：

| 槽次 | 现象 | 根因 | 归类 |
|---:|---|---|---|
| 16 | 列槽的正例全落在被丢弃的表上 | 该表在 FK 图上是孤立/异连通分量，连接器按规则丢弃它，随后 `rebind_columns` 无表可绑 | `join_plan` |
| 6 | 列槽没有任何正例，兜底的 `best` 也在被丢弃的表上 | 这 6 个的 `best` 都是 `debit_card_specializing.transactions_1k.Date/Price`，而该表被连接器丢弃；**阈值本身不是原因**（见 3.3.1：324 个零正例槽里 308 个被 `best` 兜底绑上了） | `slot_fill` |
| 3 | **唯一**的 TABLE 槽没有正例 → `join_invalid` | 表级绑定当时**没有 argmax 兜底**：空槽会被"另一个槽的首个正例"顶替（观察到 14 次），只有所有表槽都空时才整题失败（**已修**：表槽与列槽同一规则，空槽用自己的 argmax 兜底） | `slot_fill` |
| 2 | 列槽的正例全落在被去重的副本表上 | 模板把同一张表列了两次，连接器去重后，绑在副本上的列槽无处可去 | `join_plan` |

#### 3.3.1 "过不了 0.5"到底影响多少

先把原语说清楚：`noul` 是**逐候选独立的概率**（`output_schema: {"noul": "probability in [0, 1]"}`），
不是在"一个槽的候选集"上归一化的单选分布。记录里的证据：**2817 个槽有 ≥2 个正例**，其中最大的一个槽
有 118 个正例、正例概率和 81.0；若它是归一化分布，每个槽至多一个候选能超过 0.5。
所以 0.5 这个切点是**我们的口径**，不是原语自带的（JEV 另有 `type: "choice"` + `criteria`
用于真正的单选，旧版 `jev/` 用它来选外键列）。

再量化"零正例"：

| 槽类型 | 槽数 | 零正例 | 占比 | 平均正例数 |
|---|---:|---:|---:|---:|
| TABLE | 2006 | 17 | 0.85% | 2.19 |
| 列 | 3741 | 324 | 8.66% | 4.04 |

而零正例**几乎不致命**：列级的 324 个零正例槽里，308 个被 `best` 兜底绑上（`fallback: true`；
现在这个兜底发生在 `bind_column_slots`：零正例的槽直接把 argmax 放进 `positives`，阈值只决定
"留多少备选"），只有 6 个真正丢掉——且全部撞上"被丢弃的表"。表级的 17 个空槽里 14 个被
"复用另一个槽的首个正例"顶替（`_select_tables` 的 `first_positive`；全量里 174/976 个候选出现两个
表槽绑到同一张表，来源还包括模板自己把同一张表列了两次），剩下 3 个整题失败。**已修**：表槽现在也是"零正例则取自己的 argmax"，`first_positive` 的跨槽
借用被删除（它会把两个槽绑到同一张表）；上面这些数字描述的是修复前的记录。

结论：**"过不了 0.5" 是症状，不是主因**。真正要改的是两件事——
① 每个槽都应该先取自己的 argmax（阈值只决定保留多少**备选**，不决定槽是否存在）；列槽已按此改
（`bind_column_slots` 的 fallback 候选），表槽仍未改（`_select_tables` 没有 argmax 兜底）；
② 阈值对列槽其实偏松（平均 4.04 个正例，这是列 precision 只有 0.67 的直接原因），
对表槽（平均 2.19）大致合适。

#### 3.3.2 被丢弃的表和列是 GT 吗

把每个候选的 `dropped_tables` 和绑在这些表上的列槽 `best` 与 gold SQL 的 schema linking 对比
（gold 用 `flatten=False` 解析，含 JOIN 键列；表名/列名按小写比较）：

| 对象 | 在 gold 里需要 | 不在 gold 里 | 需要占比 |
|---|---:|---:|---:|
| 被丢弃的表（31 个实例） | 24 | 7 | **77%** |
| 绑在被丢弃表上的列槽 `best`（42 个实例） | 34 | 8 | **81%** |

也就是说"丢弃孤立表"在这批数据上是**净损失**：约四分之三的丢弃丢掉了 gold 确实要用的表。
集中地还是 `debit_card_specializing`（`transactions_1k` / `gasstations` / `products` / `yearmonth`
之间没有声明外键）和 `card_games`（`cards` 与 `sets ↔ set_translations` 两个分量）。
要救回来只有两条路：引入 FK 之外的连接证据（列名/样例值重叠、共现统计），或者退化成 CROSS JOIN
保留表但语义不可信（笛卡尔积还会放大执行成本）。

**已按第一条修**：`exp_db_summary` 现在用 SQL 从数据里探查外键（父列键性 + 列名证据 + 取值包含），
MINIDEV 的孤立表 **3 → 0**、连通分量 **15 → 11**（`debit_card_specializing` 补上
`transactions_1k.CustomerID/GasStationID/ProductID`，`card_games` 补上 `cards.setCode → sets.code`）。
拿这批记录里**同样的模板和表绑定**重新规划连接：29 个候选原本要丢表，修完全部不丢；
其中 27 个重新编译后 SQL 可执行（`qid 1476/1509/1521/1524` 等以前 `unresolved_slots` 的题直接出 SQL，
`qid 462` 还能返回 3 行）。剩下 1 个是它自己的模板畸形（`KeyError: 'r'`，现在会记 `compile_failed`），
1 个是原本就执行失败（聚合位置错误）。见 `exp_db_summary/docs/01-db-summary.md` §4。

16 + 2 这类失败的集中地在 `debit_card_specializing`（该库 SQLite 里只有 2 条外键约束：
`yearmonth → customers`；`gasstations` / `products` / `transactions_1k` 之间**没有声明外键**，
所以 `transactions_1k` 与 `gasstations` 在图上是孤立点，任何跨表查询都会被丢弃一侧）。
`card_games` 同理：`cards` 只和 `foreign_data/legalities/rulings` 相连，`sets ↔ set_translations`
是另一个分量。

### 3.4 连接规划：schema 图的可信度是前提（横切）

11 个库的边数（**旧**=只用 DDL 声明；**新**=声明 + 数据探查，见 `exp_db_summary` §4.1）：

| 库 | 表数 | 旧：声明边 | 新：声明 + 探查 | 孤立表（旧 → 新） |
|---|---:|---:|---:|---:|
| debit_card_specializing | 5 | 1 | **4** | 3 → **0** |
| card_games | 6 | 4 | **5** | 0 → 0 |
| thrombosis_prediction | 3 | 2 | 2 | 0 → 0 |
| california_schools | 3 | 2 | 2 | 0 → 0 |
| toxicology | 4 | 5 | 5 | 0 → 0 |
| financial | 8 | 8 | 8 | 0 → 0 |
| student_club | 8 | 8 | 8 | 0 → 0 |
| superhero | 10 | 11 | 11 | 0 → 0 |
| codebase_community | 8 | 13 | 13 | 0 → 0 |
| formula_1 | 13 | 19 | 19 | 0 → 0 |
| european_football_2 | 7 | 30 | **31** | 0 → 0 |

BIRD 的部分库（尤其 `debit_card_specializing`、`card_games`）**没有完整外键**，图规划器只能丢弃
不可达的表。这不是实现 bug，而是"用声明外键当连接依据"这一设计的固有上限：把 3.3 里那 12 个候选
救回来需要 FK 之外的连接证据（列名/取值重叠、gold 无关的自监督共现统计等）。

### 3.5 编译：校验放行的畸形 AST（历史 23 条记录 / 18 题 / 12 题最终无解）

> 这一节描述的是**修复前**的行为：当时 `_fill_one` 没有异常边界，渲染器一抛异常，**整道题**
> （两个候选）都被丢弃——即使另一个候选本来是好的。现在编译期异常记成该候选
> `status="compile_failed"` + `error`（另一个候选照常记录），`slotpipe/failures.py` 也把这一类
> 归到 `compile` 阶段，所以新跑的数据里不会再出现"整个问题被异常打断"的记录。

| 次数 | 异常 | 模型的写法 | 崩溃点 |
|---:|---|---|---|
| 12 | `KeyError: 'r'` | `{"type":"Logical","op":"AND","l":{...}}` —— 单臂 AND/BinaryOp | `render.expr` 取 `node["r"]` |
| 5 | `KeyError: 'then'` | `Case.whens` 分支缺 `then` | `render.expr` 的 `branch['then']` |
| 2 | `TypeError: string indices must be integers` | `"with": {"type":"CTE",...}` —— 写成单个对象而非列表；迭代 dict 得到 key 字符串 | `render.query` 的 `c['name']` |
| 2 | `RenderError: bad expression node: None` | `"offset": {"type":"Slot",...}` —— 不包装成 `{"expr": ...}` | `render.query` 取 `offset["expr"]` |
| 2 | `TypeError: '<' not supported between 'NoneType' and 'int'` | Slot 里嵌套 Slot（内层拿不到 sid） | `template._check_template` 的 `sorted(sids)` |

根因是 `_check_shapes` **只看节点类型名**，不校验必填字段与字段类型，于是畸形树一路走到渲染。
6 道题在重跑时换了个模板就成功了，说明这类失败有运气成分；剩下 12 道始终没解。

实测修复后的行为（`qid 1350`，同一个问题、同一个模型）：simple 仍然是单臂 `AND`，但记录成
`index=1 status=compile_failed error="KeyError: 'r'"`，complex 正常产出 SQL，`best=2`。

### 3.6 执行：SQLite 拒绝的 SQL（86）

| 次数 | 子类 | 例子 |
|---:|---|---|
| 32 | 超预算（20 s 未完成） | `FULL JOIN` 默认连接 + 大表笛卡尔积（这批记录跑在`default_join: FULL` 时期；现已改为 `INNER`） |
| 18 | `no such function: YEAR` | `(YEAR(CURRENT_TIMESTAMP()) - YEAR("t1"."Birthday"))` |
| 14 | 聚合进 WHERE | `WHERE (... AND (COUNT("t2"."link_to_member") > 10))` |
| 11 | ORDER BY 里用聚合但无 GROUP BY | `ORDER BY MAX("t2"."spent") DESC LIMIT 1` |
| 7 | `CURRENT_TIMESTAMP()` 带括号 | SQLite 只认 `CURRENT_TIMESTAMP` 或 `strftime` |
| 2 | `no such function: MONTH` | — |
| 2 | 其他聚合位置 | 例如 `SELECT MAX(COUNT(...))` 嵌套聚合 |

两类系统性成因：

1. **方言**：模板 LLM 按 MySQL/T-SQL 写日期函数（`YEAR`/`MONTH`/`CURRENT_TIMESTAMP()`）。
   提示词没有声明目标方言，`render` 也不做函数改写。
2. **聚合语义**：把组级条件写进 WHERE（应在 HAVING），或在无分组的查询里用 `ORDER BY MIN(...)`。
   这是 SQL 语义错误，SQLite 报 `misuse of aggregate` 而不是"结果不对"，所以能被稳定检出。

超预算集中在 `card_games`(11) / `codebase_community`(9) / `european_football_2`(7) / `formula_1`(5)，
都是大表 + 当时的默认 `FULL JOIN` 组合；`fill.default_join` 现已改为 `INNER`，这几类超预算应当显著减少
（需要重跑 pipeline 才能给出新数字）。

现成的对照：`qid 586`（codebase_community）在 `FULL` 下两个候选都撞 20 s 预算，改成 `INNER` 后重跑
是 **0.11 s / 0.45 s**（`rows=0 / rows=2`），`join_plan.default_kind` 记为 `INNER`、
边种类 `['INNER']` / `['INNER', 'INNER']`。

### 3.7 静默失败：0 行（176 个候选）

SQL 能跑但结果为空（176 / 799 个可执行候选）。分布：`formula_1` 13 · `superhero` 12 · `codebase_community` 11 ·
`european_football_2` 10 · `card_games` 9 · `california_schools` 9 · `financial` 8。
这些题在 EX 上必然为 0，但没有被任何"报错"统计捕获——建议在错因里单列 `empty_result` 标签。

## 4. 记录与评测口径的三个缺陷（已修）

1. **重复记录**：`step1_records.jsonl` 511 行 = 500 题 + 11 条重复。18 道题至少崩溃过一次，
   其中 6 道在重跑时成功。评测若不按题去重，这 11 道会被算两遍（一次 EX=0，一次真实值）。
   **修复**：`slotpipe/evaluate.py` 的 `dedupe_records`（CLI `--dedupe last|any|none`，默认 `last`）。
2. **候选 index 全是 1**：`validate_template` 固定返回 `index: 1`，`generate_templates` 不重新编号，
   于是 `best` 恒等于 1，`next(c for c in candidates if c["index"] == best)` 永远返回**第一个**
   （simple）候选。实测 **28 条记录**属于"best 指向的候选不可执行，而另一个候选可执行"——
   即评测实际评测的是 simple 分支，而 pipeline 本来选了 complex。
   **修复**：`generate_templates` 末尾按位置重编号；读取端统一走 `pipeline.resolve_best`
   （旧记录里 index 撞车时退回"可执行优先"规则）。
3. **`no_predicted_sql` 的口径**：评测报告里的 80 个 = 23 条崩溃记录 + 39 条 `best=None`（两个候选都执行失败）
   + 18 条 best 指向**根本没有 SQL** 的候选（缺陷 2 的一个子集；把"SQL 有但执行失败"也算上，选错候选的记录共 28 条）。
   真正"完全没有 SQL"的只有 15 条记录。**修复**：缺陷 2 修好后这个数自动收敛到"从未产出可执行 SQL 的题数"（51）。

### 4.1 修正后的数字

同一个评测脚本（`eval.exec_seconds: 6`）、同一份记录，只改口径：

| 变体 | 题数 | EX | 列 F1 | 列 SRR | 表 F1 | no_predicted_sql | pred_sql_error |
|---|---:|---:|---:|---:|---:|---:|---:|
| 现状（按行评测，best 取第一个候选） | 511 | 0.1800 | 0.6115 | 0.3679 | 0.7156 | 80 | 137 |
| 只按题去重 | 500 | 0.1840 | 0.6250 | 0.3760 | 0.7314 | 69 | 126 |
| 只修候选 index | 511 | 0.1977 | 0.6436 | 0.3855 | 0.7489 | 62 | 115 |
| 去重 + 修 index | 500 | **0.2020** | **0.6578** | **0.3940** | **0.7653** | **51** | 104 |

两条自洽性检查：修好 index 后 `no_predicted_sql` 正好等于 §0 的"从未产出可执行 SQL 的题数"（51）；
分库/整体指标同向上升，说明此前约 2.2 个 EX 点纯粹丢在记录口径上，与 SQL 生成质量无关。

第 1 行是这批记录的"历史数字"；第 2、3 行是拆分两项修复的消融（用一次性脚本量的，未落进仓库）；
第 4 行是修复后 `scripts/evaluate.py` 的默认口径（`--dedupe last` + `resolve_best` 能解读旧记录），
所以拿这批旧记录重跑评测会直接得到 0.2020。

## 5. 修复优先级

P0 三项已落地（`_fill_one` 异常边界 → `compile_failed`、候选重编号 + `resolve_best`、评测 `--dedupe`）；
另外三处也已改：**列槽候选集**（`≥0.5` 全保留，空则用 argmax 兜底，阈值只筛备选）、
**表槽同一规则**（空表槽用自己的 argmax，删除跨槽借用）、**`fill.default_join: INNER`**
（代码与配置的缺省值都改了）。下表保留原始优先级与其余建议。

| 优先级 | 问题 | 影响 | 改动点 | 风险 |
|---|---|---|---|---|
| P0 ✅ | `_fill_one` 无异常边界，一个候选崩掉整道题 | 12 题 | `pipeline._fill_one` 包 try/except → `status="compile_failed"`，另一个候选照常记录 | 无 |
| P0 ✅ | 候选 index 恒为 1，best 选错候选 | 28 条记录 | `template.generate_templates` 末尾重编号；`pipeline.resolve_best` 兼容旧记录 | 低 |
| P0 ✅ | 评测不去重 | 11 题重复计分 | `evaluate.dedupe_records`（CLI `--dedupe`） | 低 |
| P1 | 模板校验只看类型名 | 12 题崩溃 | `_check_shapes` 增加每类节点的必填字段/类型检查（`l`/`r`、`when`/`then`、`with` 必须是列表、`offset` 必须带 `expr`） | 低，可能把畸形模板变成 `template_failed` |
| P1 | `extract_json` 静默返回内部片段 | 50 个候选，且重试提示无效 | 不平衡时直接 `ValueError("unbalanced/truncated JSON")`；重试提示里带上该信息 | 低 |
| P1 | 方言未约束 | 27 个候选 | 提示词写明"SQLite，日期用 `strftime`"，或在 `render` 里把 `YEAR(x)` 改写成 `CAST(STRFTIME('%Y', x) AS INTEGER)` | 中（改写要覆盖 `MONTH`/`DAY`/`NOW`） |
| P1 ✅ | 表级绑定无 fallback | 3 题 | `bind_table_slots` 记录 `best`；零正例时把 argmax 放进 `positives`（`fallback: true`），并删除跨槽借用 `first_positive` | 低 |
| P2 | 聚合位置 | 27 个候选 | 提示词明确"组级条件用 HAVING"；校验器拒绝 WHERE 内的聚合、拒绝无 GROUP BY 的 ORDER BY 聚合 | 中 |
| P2 | 重复表 / 丢弃表的列槽 | 12 个候选 | `rebind_columns` 允许回绑到"仍在 FROM 里的同名表"；FK 图外增加列名/取值重叠的边 | 中 |
| P2 ✅ | 默认 `FULL JOIN` 放大中间结果 | 32 个候选超预算 | 已改 `default_join: INNER`（代码与配置的缺省值都改了）；对超预算候选自动降级重试仍未做 | 低（但改变语义） |

## 6. 复现

```powershell
# 离线分类（无模型调用，秒级）
cd D:\JEV\exp_slot_pipeline
python scripts\analyze_failures.py --records outputs\runs\step1_bird_minidev\step1_records.jsonl
python scripts\analyze_failures.py --records ... --dedupe none     # 按行统计，保留重复
python scripts\analyze_failures.py --records ... --dedupe any      # 任一条成功即算解出
```

下面三项需要模型调用（分析时在 `D:\JEV\tmp\fail\` 里一次性执行，未随仓库保留）：

| 探针 | 作用 | 结果 |
|---|---|---|
| 复跑 50 个"JSON 不完整"样本 | 判断是否截断 | 19 首轮正常 / 31 复现片段；`finish_reason=stop`，completion 355–842 tokens |
| 复跑 23 条崩溃记录 | 取 traceback | 5 类畸形 AST（§3.5） |
| 复跑崩溃题 + JEV mock | 定位崩溃点而不付槽位绑定成本 | 同上 |
