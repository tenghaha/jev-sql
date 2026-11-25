# 01 · 第一步消融：LLM 直接产 slot-AST 模板 → JEV 填槽 → SQL

代码：`slotpipe/`（`template.py` 生成与校验、`fill.py` 逐 slot 绑定、`render.py` 反解析、`pipeline.py` 编排）。
配置：`configs/step1_bird_dev.yaml`。入口：`scripts/run_step1.py`。
产物：`outputs/runs/<run>/step1_records.jsonl`（每题一条）、`step1_prompts.jsonl`（每题两份 prompt：simple / complex）。

## 1. 这一步要验证什么

零样本（无示例）下把"生成"拆成两段：

| 段 | 谁做 | 输入 | 输出 |
|---|---|---|---|
| 模板 | LLM，**每类各一次**调用（simple / complex） | 问题 + **evidence** + **DB 表级摘要**（无列清单） | 1 个 schema 无关的 slot-AST 模板 |
| 表槽 | JEV `noul` | 问题 + evidence + **整个 slot-AST** + 全部表卡片 | 每个 (表槽, 表) 一个概率 |
| 列槽 | JEV `noul` | 问题 + evidence + **整个 slot-AST** + 单表列级 schema | 每个 (列槽, 列) 一个概率 |
| SQL | 确定性反解析 | 填满的 AST | SQLite 语句（并做只读执行校验） |

两条硬约束：

- **值槽与模板隔离**：数据写在值槽的 `value` 字段，流程立刻抽出成独立 `values` 映射（`sid → 标量`），
  产物里的模板保持"无表名、无列名、无数据"；校验器拒绝任何残留（见 §4）。JEV 阶段拿不到 `values`
  映射本身，只在槽位说明里看到"compared with the value 'Alameda County'"这类文字。
- **多选**：选表、选列都允许多选——`noul ≥ fill.noul_threshold`（默认 0.5）的候选**全部**留在该槽的
  `positives` 里；最后由绑定规则每槽取一个。

## 2. 模板生成：evidence + 简/繁两个模板

prompt 依次是：表卡片 → **evidence 块** → AST 节点清单 → 硬规则 → 本模板的复杂度约束 → 问题。

**evidence 必读**（`_RULES` 第 6 条，原文）：

> Follow the evidence. When the evidence defines how a value is computed (for example
> "eligible free rate = free meal count / enrollment"), reproduce that computation as the
> same arithmetic over MEASURE slots, with FILTER slots for the conditions it mentions.
> Do not replace a defined computation by some other single column, and do not invent a
> computation the evidence does not support.

第 7 条规则专讲 FROM（原文，2024-11 改写）：

> FROM is a plain list of the relations the query needs - never a join tree and never
> a join predicate: the connections are resolved later from the database itself, so
> "which column joins which" is not your decision. Put every relation as one Table
> item of "from", in the order they should be combined. Optionally set "join" on a
> relation when the question needs an outer join (LEFT/RIGHT/FULL) or an explicit
> CROSS; omit it for the usual inner join. Only list relations that the cards say
> exist for this question.

也就是说：**模板只回答"涉及哪些表、按什么顺序"**，`JOINKEY` 槽只保留给"子查询投影键"
（`IN (...)` / `= (SELECT ...)` / `EXISTS`），连接键由 §3.8 用库里的外键事实确定性补齐。

两个模板的约束（`_SIMPLE_RULES` / `_COMPLEX_RULES`）：

| | 约束 |
|---|---|
| **simple** | 只有一条语句：一个 `Query` + 一个 `Select`（无集合运算）；函数只允许 `COUNT/SUM/AVG/MIN/MAX/TOTAL` + 算术与比较；过滤只在 WHERE/HAVING；无 `CASE`；无 CTE；无窗口函数（`OVER`）；子查询嵌套 ≤ 1 层 |
| **complex** | 允许子查询、`IN/EXISTS`、`UNION/INTERSECT/EXCEPT`、CTE、`CASE`、窗口函数，**嵌套不限层数**；允许**多轮生成**（`complex_rounds`） |

生成流程（`generate_templates`）：每类各发一次请求，返回 `{"template": {"type":"Script","stmts":[...]}}`；
校验失败把错误带回重试（simple 默认 2 轮、complex 默认 3 轮）；某一类最终失败记为 `template_failed`，
另一类照常使用。simple 的复杂度约束是**生成后校验**（§4），不满足就重试。

**关掉推理模式**：写模板不是推理任务，请求体里带 `"thinking": {"type": "disabled"}`
（配置项 `template_llm.thinking`）。同一 prompt、同一模型（`.env` 的 `deepseek-flash`）实测：

| | 耗时 | completion tokens | content |
|---|---:|---:|---|
| `thinking: disabled` | **1.5 s** | 392 | 完整 JSON |
| 不关（默认） | 7.1 s | 1200（全是 reasoning） | 空 |

模型选择只由 `.env` 决定（`OPENAI_API_MODEL` / `OPENAI_API_BASE` / `OPENAI_API_KEY`），配置文件里不再写 `model`。

## 3. JEV 填槽：每个 slot 一组问题

### 3.1 共享 state

两类请求的 state 都带同一份上下文：

| 字段 | 内容 |
|---|---|
| `context.question` / `context.evidence` | 原问题与 evidence |
| `context.template` | **整个 slot-AST**，序列化成 JSON **字符串**（不是嵌套对象） |
| `slots` | 本次要填的槽及其位置说明（表槽：槽位置；列槽：角色 + 子句 + 聚合 + 是否算术操作数 + 同侧值） |
| `candidates` | 候选（表卡片 / 某表的列） |
| `output_schema` | `{"noul": "probability in [0, 1]"}` |

### 3.2 表槽：一次请求，全部表卡片 × 全部表槽

`qid 0`（`california_schools`，2 个表槽 × 3 张表 = 6 条问题）的实际请求（节选 2 个候选、2 条问题）：

```json
{
  "state": {
    "task": "table_slot_binding",
    "instruction": "Every TABLE slot of the template below must be filled by one database table. Each candidate is a table card (row count, column count, links and a one-line summary; column lists are omitted). Answer, per slot and per candidate, whether that table could fill that slot. Several tables may qualify for the same slot; answer only the provided questions.",
    "context": {
      "database": "california_schools",
      "question": "What is the highest eligible free rate for K-12 students in the schools in Alameda County?",
      "evidence": "Eligible free rate for K-12 = `Free Meal Count (K-12)` / `Enrollment (K-12)`",
      "template": "{\"type\":\"Script\",\"stmts\":[{\"type\":\"Query\",\"body\":{\"type\":\"Select\",\"items\":[{\"type\":\"SelectItem\",\"expr\":{\"type\":\"Func\",\"name\":\"MAX\",\"args\":[{\"type\":\"BinaryOp\",\"op\":\"/\",\"l\":{\"type\":\"Slot\",\"role\":\"MEASURE\",\"kind\":\"column\",\"sid\":1},\"r\":{\"type\":\"Slot\",\"role\":\"MEASURE\",\"kind\":\"column\",\"sid\":2}}]}}],\"from\":[{\"type\":\"Table\",\"name\":{\"type\":\"Slot\",\"role\":\"TABLE\",\"kind\":\"table\",\"sid\":3},\"alias\":\"t1\"},{\"type\":\"Table\",\"name\":{\"type\":\"Slot\",\"role\":\"TABLE\",\"kind\":\"table\",\"sid\":4},\"alias\":\"t2\",\"join\":\"INNER\"}],\"where\":{\"type\":\"BinaryOp\",\"op\":\"=\",\"l\":{\"type\":\"Slot\",\"role\":\"FILTER\",\"kind\":\"column\",\"sid\":5},\"r\":{\"type\":\"Slot\",\"role\":\"FILTER\",\"kind\":\"value\",\"sid\":6}}}}]}"
    },
    "slots": [
      {"slot_id": "s3", "role": "TABLE", "usage": "relation 1 of 2 listed in FROM"},
      {"slot_id": "s4", "role": "TABLE", "usage": "relation 2 of 2 listed in FROM"}
    ],
    "candidates": {
      "t1": {"table_name": "frpm", "rows": 9986, "n_columns": 29, "links_to": ["schools"],
             "summary": "Stores free or reduced-price meal eligibility data for California schools, with one row per school and academic year."},
      "t2": {"table_name": "satscores", "rows": 2269, "n_columns": 11, "links_to": ["schools"],
             "summary": "Stores SAT score and test participation data for California schools, one row per school record."}
    },
    "output_schema": {"noul": "probability in [0, 1]"}
  },
  "questions": {
    "s1_3_t1": {"type": "noul",
                "instructions": "Can table frpm fill slot #3, which is relation 1 of 2 listed in FROM?"},
    "s1_4_t1": {"type": "noul",
                "instructions": "Can table frpm fill slot #4, which is relation 2 of 2 listed in FROM?"}
  }
}
```

问题 id 规则：`s1_<槽号>_<候选表号>`。槽位说明三选一（由模板结构算出）：
`the relation the query selects from` / `one side of a join; the query compares a key across two relations` /
`the single relation of a subquery`。

### 3.3 列槽：一表一次请求，本表全部列 × 本表相关列槽

表由 §3.2 的绑定结果决定；本模板绑到 `frpm` 与 `schools`，因此两次请求：
`frpm`（5 个列槽 × 29 列 = 145 条问题）、`schools`（5 × 49 = 245 条）。
`frpm` 那次的实际请求（节选 2 个候选、2 条问题）：

```json
{
  "state": {
    "task": "column_slot_binding",
    "instruction": "The template below still has column slots to fill. Only the columns of the focus table are candidates in this request. Answer, per slot and per column, whether that column could fill that slot. Several columns may qualify for the same slot; answer only the provided questions.",
    "context": {
      "database": "california_schools",
      "question": "What is the highest eligible free rate for K-12 students in the schools in Alameda County?",
      "evidence": "Eligible free rate for K-12 = `Free Meal Count (K-12)` / `Enrollment (K-12)`",
      "template": "{\"type\":\"Script\",\"stmts\":[...]}",
      "table_summary": "Stores free or reduced-price meal eligibility data for California schools, with one row per school and academic year."
    },
    "focus_table": {"table_name": "frpm", "primary_key": ["CDSCode"]},
    "slots": [
      {"slot_id": "s1", "role": "MEASURE",
       "usage": "role MEASURE, in the SELECT list, aggregated with MAX, an operand of an arithmetic expression"},
      {"slot_id": "s7", "role": "FILTER",
       "usage": "role FILTER, in the WHERE clause, compared with the value 'Alameda County'"}
    ],
    "candidates": {
      "frpm_c1": {"table_name": "frpm", "column_name": "CDSCode", "dtype": "text",
                  "sample": "01100170109835", "primary_key": true},
      "frpm_c2": {"table_name": "frpm", "column_name": "Academic Year", "dtype": "text",
                  "sample": "2014-2015", "primary_key": false}
    },
    "output_schema": {"noul": "probability in [0, 1]"}
  },
  "questions": {
    "s2_frpm_1_frpm_c1": {"type": "noul",
      "instructions": "Can column frpm.CDSCode (text, e.g. 01100170109835) fill slot #1, which is role MEASURE, in the SELECT list, aggregated with MAX, an operand of an arithmetic expression?"},
    "s2_frpm_1_frpm_c2": {"type": "noul",
      "instructions": "Can column frpm.Academic Year (text, e.g. 2014-2015) fill slot #1, which is role MEASURE, in the SELECT list, aggregated with MAX, an operand of an arithmetic expression?"}
  }
}
```

问题 id 规则：`s2_<表名>_<槽号>_<候选列号>`。槽位说明的组成（`column_slot_usage`）：
角色 → 子句（SELECT/WHERE/GROUP BY/ORDER BY/HAVING/JOIN）→ 聚合函数 → 是否算术操作数 →
若同侧是值槽则写出**该值的文本**。这一句是 measure 能绑对的关键信号。

### 3.4 回答与多选

JEV 每条问题回一个 `noul` 概率：

```json
{"answers": {"s2_frpm_1_frpm_c1": {"type": "noul", "noul": 0.42},
             "s2_frpm_1_frpm_c3": {"type": "noul", "noul": 0.94}},
 "usage": {"input_tokens": 5120, "output_tokens": 1450}}
```

**候选集（表槽和列槽同一套规则）**：`noul ≥ threshold` 的**全部**候选进入该槽 `positives`
（表槽保留 `table/noul`，列槽保留 `table/column/dtype/noul`）；如果一个都没过阈值，就把该槽 `best`
（argmax）作为**唯一**候选放进 `positives` 并打 `fallback: true`——所以只要这个槽被评过分，它的
候选集就不为空。阈值只决定"保留多少备选"（多选候选集），**不决定槽是否存在**。

### 3.5 每槽取一个

`_select_tables` / `_select_columns` 按 `(类型是否匹配, 是否已被其它槽占用, -noul)` 排序取第一。
类型匹配只在"聚合要数值 / 算术操作数要数值"时生效（`SUM/AVG/TOTAL/MEDIAN/...` 或 `/ * + -` 的操作数）。
表槽只按 `(是否已被其它槽占用, -noul)` 取第一。

表槽**不再跨槽借用候选**：早前空表槽会被"另一个槽的首个正例"顶替，于是两个槽绑到同一张表；
现在空槽用它**自己**的 argmax 兜底（`qid 1169` 就是这样从 `join_invalid` 变成可执行 SQL 的）。

### 3.6 绑定、别名与作用域

`fill()` 把槽替换成真实节点：表槽 → `Table.name.parts`，列槽 → `Column.parts = [别名, 列名]`，
值槽 → `Literal`（字符串加引号、数字原样）。别名按 query block 分配：

- 同一 FROM 内重复别名会被换成新的 `t{n}`（否则 SQLite 报 `ambiguous column name`）；
- 列只能用它所在 query block（或外层，做相关子查询）可见的别名，否则记 `unresolved_slots` 而不产出 SQL。

### 3.7 请求数与成本

每个候选模板的 JEV 请求数 = **1（表槽）+ 已绑定表数（列槽）**；问题数 ≈ 表槽数 × 表数 +
列槽数 × 各表列数。`qid 0` 的 simple 候选是 3 次请求（6 + 145 + 245 = 396 条问题）；
24 题实测每候选中位 **306** 条问题。

### 3.8 编译前的连接规划：schema 图上的连通性搜索

模板只列出关系（§2 规则 7），连接由 `exp_db_summary` 的 schema 图**确定性推导**，不经过任何模型。
图是**无向图**：节点 = 表，边 = 列对（`{"from":"satscores","to":"schools",
"pairs":[["cds","CDSCode"]],"source":"declared"}`）。

边的来源有两种：`declared`（DDL 用 `PRAGMA foreign_key_list` 声明的外键）和 `profiled`
（`exp_db_summary` 用 SQL 从数据里探查出来的：父列必须是单列主键/唯一索引或数据证明唯一，
列名要有同名/后缀/`<表>_id` 证据，取值抽样后 ≥90% 落在父列里）。这一步很关键——BIRD 有几个库
几乎不声明外键（`debit_card_specializing` 只有 1 条，Spider2 的库干脆没有主键），只用声明边会把
`transactions_1k` 这类 gold 真正需要的表当成孤立点丢掉；探查后 MINIDEV 的孤立表 3 → 0、
连通分量 15 → 11。细节见 `exp_db_summary/docs/01-db-summary.md` §4。

**① `resolve_joins(tables, kinds, db, default_kind)` → 计划**（[`slotpipe/joincheck.py`](exp_slot_pipeline/slotpipe/joincheck.py)）

| 步骤 | 规则 |
|---|---|
| 连通分量 | 在**全图**上做 BFS；第一个关系的分量为主分量 |
| 丢弃 | 落在其它分量的关系**从 FROM 里删掉**（记 `dropped`），不再判整条候选失败 |
| 桥接 | 允许路径经过模板没列出的表：它们成为 `bridges`，被加入 FROM；最短路径优先，`max_bridges` 上限 |
| 顺序 | 以第一个关系为 base，按模板顺序逐个"接入"，每个关系沿最短路径接到已放置集合 |
| 连接种类 | 模板给了 `join` 就用它；**模板没给（含桥接表）用 `default_kind`，默认 `INNER`**（`FULL` 会把两侧不匹配的行全留下，中间结果暴涨，见 §7 第 2 条） |
| 键 | 每条树边用对应外键的列对（复合键 AND） |

```json
{"ok": true, "base": "frpm", "bridges": ["schools"], "dropped": [],
 "plan": [{"left_table": "frpm",  "right_table": "schools",  "kind": "INNER",
           "pairs": [["CDSCode", "CDSCode"]]},
          {"left_table": "schools","right_table": "satscores","kind": "INNER",
           "pairs": [["cds", "CDSCode"]]}]}
```

**② `attach_joins` → FROM 子树**（[`slotpipe/joinsynth.py`](exp_slot_pipeline/slotpipe/joinsynth.py)）：把每个
`Select`（含子查询 / CTE）的清单改写成左深 `Join` 链，桥接表作为普通 `Table` 节点加入，别名统一分配
（`t1..tn`）。最终 FROM 一定是一棵连通树：

```sql
FROM ("frpm" AS "t1" INNER JOIN "schools" AS "t3" ON ("t1"."CDSCode" = "t3"."CDSCode"))
     INNER JOIN "satscores" AS "t2" ON ("t3"."CDSCode" = "t2"."cds")
```

**③ 表被丢弃之后**：绑定到该表的列槽用 `rebind_columns()` 从同槽的其它阳性候选里重选（记 `rebound`）；
一个都没有就删掉该槽、候选判 `unresolved_slots`——不会引用一个不存在的表。

**④ 策略开关**

| 配置 | 行为 |
|---|---|
| `join_strategy: synth`（默认） | 按上面的图算法合成 FROM 子树；`join_check: strict` 只在"桥接数超限"等真问题上判 `join_invalid` |
| `join_strategy: cross` | 不合成，直接渲染逗号 FROM（笛卡尔积），仅供对照；仍有 `exec_seconds` 预算兜底 |
| `default_join` | 模板未描述的关系（含桥接表）使用的连接种类，默认 `INNER`（改配置即可换回 `FULL`） |

**实测**（SQLite 3.41 支持 `FULL JOIN`）：

| 场景 | 结果 |
|---|---|
| `frpm` + `satscores`（二者相隔一跳） | 桥接 `schools`；`frpm INNER JOIN schools INNER JOIN satscores` 可执行（0.14 s） |
| MINIDEV `qid 1476`（`transactions_1k` + `yearmonth`） | `transactions_1k` 无任何声明外键 → **被丢弃**，列槽 `transactions_1k.Amount` 重选为 `yearmonth.Consumption`，SQL 可执行（0.14 s） |
| MINIDEV `qid 1472` | 模板未给种类 → `yearmonth INNER JOIN customers ON CustomerID`，0.37 s（改造前同一题 708 s） |

## 4. 校验（模板必须与 schema 无关）

`slotpipe/template.py` 在绑定之前逐项拒绝：

| 检查 | 拒绝条件 |
|---|---|
| 顶层结构 | 不是 `Script`，或 `stmts` 为空 |
| 节点类型 | 不在允许集合内（少量同义词归一，如 `Aggregate → Func`）；无 `type` 的空对象视为普通容器 |
| 槽合法性 | role 不在 6 种内、kind 不在 4 种内 |
| 表引用 | `Table.name` 不是 `kind=table` 的槽 → 写了真实表名 |
| 列引用 | 出现 `Column` 节点 → 写了真实列名 |
| 内联数据 | `Literal` 的 kind 是 `string`/`number` → 没把值放进值槽 |
| 值完整性 | 值槽没有 `value` 字段 |
| 复杂度（simple） | 语句数 ≠ 1、有集合运算、有 CTE、有 `CASE`、函数不在白名单、有 `OVER`、子查询嵌套 > 1 |
| FROM 形状 | 出现 `Join` 节点、FROM 项带 `on`/`using`/`natural`、`join` 不在 `INNER/LEFT/RIGHT/FULL/CROSS` 内、首项带 join 种类、关系数 > `fill.max_relations` |
| 连接（编译前，§3.8） | 桥接表数超过 `max_bridges`；非连通的关系会被**丢弃**而不是判失败（记 `dropped`） |

`pipeline.py` 在渲染前还要求所有槽都已解析，否则该候选判 `unresolved_slots`。

## 5. 复现

```powershell
cd D:\JEV\exp_slot_pipeline
python scripts\run_step1.py --config configs\step1_bird_dev.yaml --limit 5
python scripts\run_step1.py --config configs\step1_bird_dev.yaml --limit 24 --offset 24 --resume
```

| 配置项 | 值 / 含义 |
|---|---|
| `db_summary_path` / `schema_path` | 上一阶段两份产物（表卡片 / 列级 schema） |
| `questions_path` / `databases_dir` | BIRD 问题与库文件（`<db>/<db>.sqlite`） |
| `templates.simple_rounds` / `complex_rounds` | 2 / 3，两类模板各自允许的生成轮数 |
| `template_llm.thinking` | `disabled`：模型仍由 `.env` 的 `OPENAI_API_MODEL` 决定，但请求体里发 `"thinking": {"type": "disabled"}` 关掉推理模式 |
| `template_llm.max_tokens` / `timeout` | 1200 / 180 s |
| `jev.model` / `timeout` / `retries` | `typesafe-ai/jev`；45 s；2 次（端点 `JEV_API_BASE`、密钥 `AI_GATEWAY_API_KEY`） |
| `fill.noul_threshold` / `max_rows` | 0.5（阳性阈值）/ 1000（执行校验最多读 1000 行） |
| `fill.join_strategy` / `join_check` | `synth`（图算法合成 FROM 子树）/ `strict`（真连不上才判 `join_invalid`） |
| `fill.default_join` / `max_bridges` | 模板未描述的关系用 `INNER`（默认）；路径最多引入 4 张桥接表 |
| `fill.max_relations` / `exec_seconds` | 单个 FROM 最多 4 个关系 / 执行校验 20 s 墙钟预算 |

## 6. 实跑（图算法合成 FROM 之后）

### 6.1 BIRD dev 前 10 题（`california_schools`，全部需要 join）

| 指标 | 值 |
|---|---|
| 候选模板 | 20（10 题 × simple/complex） |
| 编译成功 | **20 / 20**（`join_invalid` 为 0） |
| 能执行 | **16 / 20** |
| 返回 ≥ 1 行 | 14 / 20；按 best 计 **8 / 10** |
| 连接种类分布 | `FULL` 21 条边（**当次**默认是 `FULL`；模板几乎不给 `join`，按规则落到 `default_join`。现在默认已改为 `INNER`） |
| 桥接 | 2 次（都引入 `schools`） |
| 丢弃 | 0 |
| 执行耗时 | 中位 **0.02 s** |
| 单题墙钟 | 中位 11.1 s（JEV 调用主导） |

4 个执行失败全部与连接无关，是**模板/绑定**的问题：`qid 7` 的 complex 把 `COUNT()` 放进 WHERE
（`misuse of aggregate`）、`qid 8` 的两个候选把外层列写进子查询的 `ORDER BY`（`no such column`，
已知限制）、`qid 3` 的 complex 深嵌套子查询被执行预算在 20 s 处中断（`exec.aborted`，符合预期）。

### 6.2 MINIDEV 定点验证（`debit_card_specializing`，38 万行级大表）

| 场景 | 结果 |
|---|---|
| `qid 1472`（`yearmonth` + `customers`，模板未给种类） | `yearmonth INNER JOIN customers ON CustomerID`（当时默认 `FULL`，等价耗时），0.37 s（改造前同一题 **708 s**） |
| `qid 1476`（`transactions_1k` + `yearmonth`） | `transactions_1k` 无任何声明外键 → **丢弃**，列槽 `transactions_1k.Amount` 重选为 `yearmonth.Consumption`，0.14 s |
| `frpm` + `satscores`（相隔一跳，人工构造） | 桥接 `schools`：`(frpm INNER JOIN schools) INNER JOIN satscores`，0.14 s |

### 6.3 两种算法的对比（dev 前 10 题）

| | 两两连接（旧） | 图算法（新） |
|---|---|---|
| 编译成功 | 19 / 20 | **20 / 20** |
| 能执行 | 18 / 19 | 16 / 20 |
| 返回 ≥1 行 | 17 / 19 | 14 / 20 |
| 连接种类 | 模板给什么就是什么，缺省 `INNER` | 缺省 `FULL`（当次测量；**行数变多**，BIRD gold 基本都是 INNER，现已改回 `INNER`） |

> `default_join` 现在就是 `INNER`：回到旧的行数语义，其余图算法行为不变。

加 evidence 后 measure 的绑定直接对上定义式：`qid 0` 的两个候选都产出
`MAX("Free Meal Count (K-12)" / "Enrollment (K-12)")`，join 键由 §3.8 的图算法取
`frpm.CDSCode = schools.CDSCode`。

记录格式（`step1_records.jsonl`，每题一条，节选）：

```json
{"question_id": 0, "db_id": "california_schools", "status": "ok", "best": 1,
 "candidates": [
   {"index": 1, "kind": "simple", "status": "ok", "rounds": 1,
    "template": {"type": "Script", "stmts": ["..."]},
    "values": {"6": "Alameda County"},
    "tables": {"selected": {"3": "frpm", "4": "schools"}, "num_questions": 6},
    "columns": {"selected": {"1": {"table": "frpm", "column": "Free Meal Count (K-12)", "noul": 0.94},
                             "5": {"table": "schools", "column": "County", "noul": 0.32, "fallback": true}},
                "rebound": []},
    "join_plan": {"strategy": "synth", "default_kind": "INNER", "ok": true,
                  "dropped_tables": [], "bridges": [],
                  "plans": [{"path": "stmts[0].body", "base": "frpm",
                             "tables": ["frpm", "schools"],
                             "edges": [{"left_table": "frpm", "right_table": "schools",
                                        "kind": "INNER", "pairs": [["CDSCode", "CDSCode"]]}],
                             "dropped_duplicates": []}]},
    "sql": "SELECT MAX(...) ...;",
    "exec": {"ok": true, "rows": 1, "truncated": false, "seconds": 0.02}}]}
```

## 7. 已知问题

1. **列绑定仍是主要错误源**：`qid 11`（"total enrollment over 500"）被填成
   `Charter + Magnet > 500`——两个 MEASURE 槽都在算术表达式里，阳性候选里 `Magnet` 分数更高就被选中。
2. **`default_join` 已改为 `INNER`**：早前默认 `FULL` 时，模板几乎不给 `join`，dev 抽样的 21 条边
   全是 `FULL`，返回行数从旧算法的 17/19 掉到 14/20，MINIDEV 上还出现 32 个候选超过 20 s 执行预算
   （`FULL` 保留两侧不匹配行，中间结果暴涨）。现在默认 `INNER`，需要外连接时由模板在关系上写 `"join"`。
3. **桥接表按"模板未描述"处理**，因此也用 `default_join`（现在 `INNER`）。
4. **被丢弃的表会削弱语义**：无声明外键的表（Spider2 本地 20/30 个库、`transactions_1k` 这类）
   会被移出 FROM，绑定到它的列槽改从其它阳性候选重选（`rebound`）；重选不到则该候选
   `unresolved_slots`。
5. **complex 没有真的变复杂**：`complex_rounds` 只在校验失败时重试，抽样的 complex 模板里几乎没有
   CTE / 窗口函数。
6. **相关子查询的 `ORDER BY`**：把外层列写进子查询的 `ORDER BY` 会被 SQLite 拒绝（`no such column`），
   dev 抽样里 2 个候选因此执行失败；这是模板形状问题，不是连接或反解析的问题。
7. **执行预算会中断病态语句**：`exec_seconds`（默认 20 s）触发时记 `exec.aborted`，dev 抽样 1 例。
8. **已修的两个反解析 bug**：① 同一 FROM 内重复别名；② 链式 join 缺括号。
9. **已修的三个记录层缺陷**（详见 `docs/03-failures.md` §4）：
   ① `_fill_one` 没有异常边界，一个畸形模板（单臂 `AND`、`Case` 缺 `then`、`with` 写成对象、
   `offset` 不包 `expr`、Slot 套 Slot）会让**整道题**抛异常、两个候选一起丢；现在编译期异常记成
   该候选 `status="compile_failed"` + `error`，另一个候选照常记录；
   ② 每个成功候选的 `index` 都是 `1`（校验器不知道自己在第几个），`best` 因此永远解析到第一个候选；
   现在 `generate_templates` 末尾按位置重编号，读取端用 `pipeline.resolve_best` 兼容旧记录；
   ③ 重跑会把同一题再追加一行（`--resume` 只跳过已成功的题），评测端默认按题去重（`--dedupe last`）。

## 8. 与下一步的关系

本步回答"零样本下模板能不能生成、槽能不能按 slot 填、SQL 能不能拼出来"。加 evidence 后 measure
的绑定明显改善（`qid 0` 直接产出 `Free Meal Count / Enrollment`）；第 2 步加示例检索，
第 3 步把列绑定从"单槽是否适用"改成"该槽在这些候选里选哪个"的对比式判定。
