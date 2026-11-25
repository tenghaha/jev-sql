# 02 · 评测：Schema Linking、EX 与错例分析

脚本：`scripts/evaluate.py`（评测逻辑在 `slotpipe/evaluate.py`）。
输入：`outputs/runs/<run>/step1_records.jsonl`（每题一条，取 `best` 候选作为预测）+ 该数据集的
问题文件（BIRD 的 `SQL` 字段作为 gold）。
产物：markdown 报告 + 每题的明细 JSON。

```powershell
cd D:\JEV\exp_slot_pipeline
python scripts\evaluate.py --config configs\step1_bird_dev.yaml `
    --records outputs\runs\step1_bird_minidev\step1_records.jsonl

# 换问题集 / 换库目录 / 只跑前 N 条
python scripts\evaluate.py --config configs\step1_bird_dev.yaml `
    --records outputs\runs\dev_check_graph.json `
    --questions BIRD/dev_20240627/dev.json --db-dir BIRD/dev_20240627/dev_databases --limit 10
```

| 配置项 | 含义 |
|---|---|
| `eval.sqlite_dir` | 执行用的 BIRD SQLite 目录（默认取 `databases_dir`） |
| `eval.exec_seconds` | 单条语句执行预算（默认 20 s，超时记 `ok=False, aborted=True`） |
| `eval.max_rows` | 每条语句最多取多少行（默认 10000，超出记 `truncated`） |
| `eval.report_file` / `eval.details_file` | 产物路径（相对实验目录） |

`--dedupe last|any|none`（默认 `last`）：重跑会给同一题再追加一行记录，`last` 取该题最新一次尝试，
`any` 取"成功过"的那次，`none` 按行统计。

## 1. Schema Linking

**两侧用同一套抽取**：把 SQL 解析成 AST（`flatten=False`，保留 JOIN），收集所有 `Table` 与
`Column` 节点——**包含 JOIN 谓词里的键列**，因为 gold 的 `ON` 里也有列引用，预测侧的 join 谓词是
合成出来的，必须一起比。

| 情况 | 处理 |
|---|---|
| `t1.col`（带限定符） | 用该 query block 的 alias→table 映射还原成 `table.column` |
| `col`（裸列） | 若当前作用域内**恰好一张表**有这一列（查列级 schema），归到该表；否则记作 `*.col`，仅按列名匹配 |
| `*` / `t.*` | 用列级 schema 展开成对应表的全部列（记 `wildcards`） |
| 限定符无法解析 | 记作 `qualifier.col` 并计入 `unresolved` |

指标（`pred` = 预测 SQL 的集合，`gold` = gold SQL 的集合，均按小写比较）：

| 指标 | 定义 |
|---|---|
| **column SRR**（严格召回率） | 每题：`gold列 ⊆ pred列` 记 1，否则 0；对题取平均 |
| column precision / recall / F1 | 每题算 P/R/F1，再对题取平均（macro） |
| table precision / recall / F1 | 同上，集合是表名 |

报告里同时给出每题缺哪些列、多哪些列（`missing` / `extra`）。

## 2. 执行正确率 EX（仅 BIRD）

- 预测 SQL 与 gold SQL 各自在 `eval.sqlite_dir/<db>/<db>.sqlite` 上只读执行，带 20 s 墙钟预算
  （`set_progress_handler`，超时记 `aborted`）。
- 结果行按**行序无关的多重集**比较，**忽略列名/别名**：每行归一化成 tuple，数字保留 6 位小数
  （`1` 与 `1.0` 视为相等），字符串 `strip()`，`NULL` 单独标记。
- 两侧都执行成功且多重集相等 → EX=1，否则 0；对题取平均。
- gold 或预测执行失败都算 0（预测失败会在错因里标 `pred_sql_error`）。

## 3. 错例分析

对每个 EX=0 的样本，比较 linking 集合与 SQL 形状，按下面的顺序归因（多标签，报告里按频次汇总）：

| 标签 | 触发条件 |
|---|---|
| `no_predicted_sql` | 该题没有可用 SQL（`best=None`） |
| `pred_sql_error` | 预测 SQL 执行失败或超时 |
| `table_missing` / `table_extra` | 表集合缺失 / 多出 |
| `select_column_missing` / `_extra` | SELECT 子句的列差异 |
| `filter_column_missing` / `_extra` | WHERE / HAVING 的列差异 |
| `group_by_column_missing` / `_extra` | GROUP BY 的列差异 |
| `sort_column_missing` / `_extra` | ORDER BY 的列差异 |
| `join_key_missing` / `_extra` | JOIN 谓词里的键列差异 |
| `aggregate_diff` | 聚合函数多重集不同（COUNT/SUM/AVG/MIN/MAX/TOTAL） |
| `filter_count_diff` | 谓词数量不同 |
| `group_by_diff` / `having_diff` / `distinct_diff` | 有无 GROUP BY / HAVING / DISTINCT 不一致 |
| `sort_diff` / `limit_diff` | 排序键数/方向不一致、LIMIT 值不一致 |
| `semantic_mismatch` | 以上都没命中 |

报告结构：总指标表 → 分库表 → 错因频次表 → 最多 20 个 EX=0 案例（问题、gold/pred 的表与列差异、
预测执行状态、两段 SQL 原文）。

## 4. 实跑（BIRD MINIDEV 全量：511 条记录 / 500 道唯一题）

```powershell
python scripts\evaluate.py --config configs\step1_bird_dev.yaml \
    --records outputs\runs\step1_bird_minidev\step1_records.jsonl --exec-seconds 6
```

| 指标 | 修复口径前（按行、best 取第一个候选） | 修复后（按题去重 + `resolve_best`） |
|---|---:|---:|
| EX | 0.1800 | **0.2020** |
| column SRR（严格召回） | 0.3679 | **0.3940** |
| column precision / recall / F1 | 0.6235 / 0.6305 / 0.6115 | **0.6712 / 0.6763 / 0.6578** |
| table precision / recall / F1 | 0.7567 / 0.7147 / 0.7156 | **0.8105 / 0.7628 / 0.7653** |

两列的差别只来自记录口径（11 题重复计分 + 候选 index 撞车），SQL 生成逻辑没有变；细节见
[docs/03-failures.md](03-failures.md) §4.1。当前脚本的默认口径就是右列，产物在
`outputs/reports/eval_minidev_full.{md,json}`。

分库（EX，修复口径后）：`student_club` 0.48 · `superhero` 0.35 · `european_football_2` 0.24
· `california_schools` 0.23 · `codebase_community` 0.20 · `formula_1` 0.18 · `thrombosis_prediction` 0.14
· `card_games` 0.13 · `toxicology` 0.10 · `debit_card_specializing` 0.033 · `financial` 0.000。

错因（399 个 EX=0）：`select_column_missing` 224 · `join_key_missing` 191 · `filter_column_extra` 189 ·
`table_missing` 188 · `filter_column_missing` 185 · `select_column_extra` 182 · `filter_count_diff` 175 ·
`aggregate_diff` 144 · `pred_sql_error` 104 · `no_predicted_sql` 51。

> 这批记录产生于"连接合成"连续几次改动之前（部分 SQL 还是 22 条 FK 谓词 AND 的旧合成结果），
> 因此上表是**该快照**的基线；改动后应重跑 pipeline 再评测。

## 5. 已知限制

1. **只评测 `best` 候选**：多候选投票还没做；`best=None` 的题直接计 EX=0。
2. **裸列归因**：多表查询里裸列若有歧义只能按列名匹配（`*.col`），会略微高估 column recall。
3. **EX 的严格性**：BIRD 官方 EX 是"结果集完全一致"，这里一致；但**没有**做数值容差的模糊匹配
   （只保留 6 位小数），浮点累积误差可能造成个别误判。
4. **列名忽略**：符合要求（列名文本差异不计），但也意味着 `SELECT a` 与 `SELECT a AS b` 视为相同。
5. **记录版本**：`records` 必须与当前 SQL 生成逻辑对应；SQL 生成逻辑改动后应重跑再评测。
6. gold SQL 解析失败（`status=gold_parse_error`）的题会被跳过并在 `skipped` 里计数。
7. **记录口径**：`records` 里 11 道题被记录了两次、每个成功候选的 `index` 都是 1（旧版本），现在
   `evaluate` 默认按题去重并走 `pipeline.resolve_best` 解析候选，所以拿旧记录重跑也能得到正确口径
   （EX 0.1800 → 0.2020）。旧的"按行 + 取第一个候选"结果只能当历史基线参考。
