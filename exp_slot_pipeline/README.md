# exp_slot_pipeline · 两阶段 schema 相关性实验

EM 式 SQL 生成实验：`scripts/run_em.py`。单库配置 `configs/em_minidev_student_club.yaml`（`student_club`，最多 2 轮），全量配置 `configs/em_bird_minidev.yaml`（11 库、500 题）。JEV 先给宽召回的表列集，LLM 写 SQL，JEV 再评列责任与需求覆盖并反馈重写；逐题记录耗时与 LLM/JEV token。见[方法与复现](docs/08-em-loop.md)。v1.1 在 M 步和 E 步之间增加只读执行检查，并让 JEV 根据检查结果给执行分，使用独立配置 `configs/em11_bird_minidev.yaml`，见[执行反馈实验](docs/09-em-v1.1-execution-feedback.md)。v1.2 在当前需求全部满足后，用不含上一轮 SQL 的 M 步检查清单漏项，并以只增不减方式更新清单，使用 `configs/em12_bird_minidev.yaml`，见[需求扩展实验](docs/10-em-v1.2-requirement-expansion.md)。

完整 schema 的一次性多候选实验使用 `scripts/run_multicandidate.py`，分别让同一模型返回 1/4/8/16 条 SQL，并逐候选评测成本、schema linking 与 EX，见[多候选实验](docs/11-multicandidate-one-shot.md)。

EM v1.3 使用 `scripts/run_em_cluster.py`：E0 复用表/列正逆双向提问并把阈值放宽到 `0.3`；M 步一次生成 4 条候选，并在责任不集中时升到 8 条；确定性执行结果先聚类，JEV 再分开评价结果类和每条 SQL，最终把责任投影到 SQL 决策并反馈下一轮。独立配置为 `configs/em13_cluster_bird_minidev.yaml`，见[结果聚类与责任反馈](docs/12-em-result-cluster.md)和[完整 Pipeline 通俗详解](docs/13-em-v1.3-pipeline-explained.md)。

直接运行 `scripts/run_gt.py` 默认使用 `configs/gt_relevance_bidir_minidev.yaml`：以原问题和 evidence 为题目上下文，每张表、每个候选列各答一正一逆两道 `noul`，只有逆向判无关且正向判不适用时才剔除。无 AST 单问基线为 `configs/gt_relevance_no_ast_minidev.yaml`，带匿名 AST 的对照为 `configs/gt_relevance_minidev.yaml`。均只评测表/列 P、R、F1 和列 SRR。见[双向提问协议与复现命令](docs/07-relevance-bidir.md)。

## 旧版实验（非当前入口）：LLM 生成模板

零样本（无示例）流水线，每题一个 LLM 调用产出 **2 个 schema 无关的 slot-AST 模板**，
再用 JEV 的 `noul` 判定填表槽（表级摘要）与列槽（列级 schema），最后确定性反解析成 SQL。

```
问题 + evidence + 表级摘要（无列清单）
        │
        ├─ LLM（1 次，零样本）────────────► 2 × {template: slot-AST, values: {sid: 值}}
        │                                        └─ 值槽数据被抽出隔离，模板保持无 schema/无数据
        ├─ JEV noul（每题 1 次，表级摘要）───► 表槽：每库每个候选表一个概率 → 取前 n
        ├─ JEV noul（按表，列级 schema）────► 列槽：每列一个概率 → 角色感知贪心绑定
        └─ 确定性反解析 ───────────────────► SQLite 语句 + 只读执行校验（能否跑、几行）
```

## 运行

```powershell
cd D:\JEV\exp_slot_pipeline
python scripts\run_step1.py --config configs\step1_bird_dev.yaml --limit 5
python scripts\run_step1.py --config configs\step1_bird_dev.yaml --limit 12 --offset 3 --resume
```

产物：

| 文件 | 内容 |
|---|---|
| `outputs/runs/<run>/step1_records.jsonl` | 每题一条：2 个候选的模板、表/列 noul 分数、填好的 AST、SQL、执行结果 |
| `outputs/runs/<run>/step1_prompts.jsonl` | 该题模板生成用的完整 prompt（本阶段产物到 prompt 一级也要能查） |

## 依赖的两个上一阶段产物

| 产物 | 由谁生成 | 用途 |
|---|---|---|
| `exp_db_summary/outputs/db_summary/*.json` | `exp_db_summary` 第一步 | 表卡片（LLM 摘要 + 行数 + 外键邻居），给 LLM 与 JEV 表槽 |
| `exp_db_summary/outputs/schema/*.json` | 同上 | 列级 schema（列名/类型/样例/主键），给 JEV 列槽 |

## 目录

```
configs/step1_bird_dev.yaml   一个实验一个配置（数据路径 / 模板数 / 两个模型 / 执行上限）
slotpipe/config.py            配置与 .env 加载
slotpipe/llm.py               OpenAI 兼容 chat + JEV 客户端（都带重试）
slotpipe/template.py          prompt、输出契约、结构校验（拒绝任何真实表名/列名/内联数据）
slotpipe/fill.py              表槽/列槽的 noul 请求、角色过滤、作用域感知的别名绑定
slotpipe/joincheck.py         连接解析（db_summary 的 graph.edges：声明外键 + 数据探查边）
slotpipe/joinsynth.py         连接合成（把关系清单改写成左深 Join 链，ON 用真实外键列对）
slotpipe/evaluate.py          评测：schema linking（SRR/P/R/F1）、EX、错例归因
slotpipe/failures.py         失败分类：模板 / 槽位 / 连接 / 编译 / 执行 五层归因（离线）
slotpipe/render.py            AST → SQLite（保守加括号，标识符一律加引号）
slotpipe/pipeline.py          单题编排 + 只读执行校验 + 候选选择
scripts/run_step1.py          批量运行（--limit / --offset / --resume）
scripts/evaluate.py           评测入口（--records / --limit / 报告路径）
scripts/analyze_failures.py   失败分类入口（--records / --dedupe / --json / --report）
docs/01-step1.md              设计、契约、校验、复现、已知问题
docs/02-eval.md               评测口径：linking 抽取规则、EX 语义、错因分类、限制
docs/03-failures.md           失败分类：五层归因、证据、修复优先级
```

## 本次实跑（BIRD dev 前 24 题）

| 指标 | 值 |
|---|---|
| 指标 | dev 前 10 题 | MINIDEV 前 6 题 |
|---|---|---|
| 候选模板 | 20 | 12 |
| 填满并合成连接 | 19（1 判 `join_invalid`） | 10（2 判 `join_invalid`；表槽补上 argmax 兜底后
这两个不再失败） |
| 能执行 | 18 / 19 | 10 / 10 |
| 返回 ≥1 行 | 17 / 19 | 6 / 10 |
| 带合成 join 的 SQL | 15 / 19 | 2（其余单表） |
| 执行耗时 | 中位 0.01 s | 0.02–0.54 s |
| 单题墙钟 | 中位 11.1 s | 8–137 s（JEV 延迟主导） |

加 evidence 后 measure 绑定直接对上定义式（`qid 0` 产出 `MAX(Free Meal Count (K-12) / Enrollment (K-12))`）。
complex 模板仍几乎不用 CTE/窗口函数——`complex_rounds` 只在失败时重试，没有"加深"指令。

## FROM 只有关系清单，连接在编译前合成

模板的 FROM 是一张**关系清单**（`[Table, Table, ...]`，每项可选 `"join": "LEFT"` 等），不写连接谓词。
JEV 绑定完成后、`fill()` 之前，用 `exp_db_summary` 的 `graph.edges`（`from/to/pairs`，其中
`source=declared` 是 DDL 声明的外键、`source=profiled` 是从数据探查出来的边）**确定性合成**连接：

1. `resolve_joins`：在**全图**（外键作无向边）上做连通性搜索——第一个关系所在分量为主分量，其它分量的
   关系**被丢弃**；主分量内按最短路径接入，路径经过的未列出表成为**桥接表**（`max_bridges` 上限）。
   连接种类取模板的 `join`，**模板未描述（含桥接表）用 `default_join: INNER`**（早前默认 `FULL`，中间结果过大、32 个候选撞上 20 s 执行预算，已改回 `INNER`）。
2. `attach_joins`：把清单改写成左深 `Join` 链（桥接表作为普通 Table 加入），`ON` 用真实外键列对
   （复合键 AND），别名 `t1..tn`；被丢弃表的列槽由 `rebind_columns` 重选。

`fill.join_strategy: synth`（默认）只在桥接超限等真问题时报 `join_invalid`；`cross` 退回逗号 FROM。
执行校验另有 `fill.exec_seconds`（默认 20 s）墙钟预算，防止病态语句跑几百秒。

实测：`qid 1472` 模板未给种类 → `yearmonth INNER JOIN customers ON CustomerID`，执行 0.37 s
（改造前同一题 708 s）；`frpm` + `satscores` 通过桥接 `schools` 连通并可执行。
早前 `qid 1476` 的 `transactions_1k` 因为「无声明外键」被当成孤立点丢弃；`exp_db_summary` 补上
数据探查边后 MINIDEV 的孤立表 3 → 0，用同一批模板重规划：29 个候选不再丢表，27 个重新编译后可执行。

## 评测

```powershell
python scripts\evaluate.py --config configs\step1_bird_dev.yaml \
    --records outputs\runs\step1_bird_minidev\step1_records.jsonl
```

输出 `outputs/reports/eval_report.md`（指标表 + 分库表 + 错因频次 + EX=0 案例）与
`eval_details.json`（每题明细）。MINIDEV 全量：EX **0.2020**、列 SRR 0.3940、列 F1 0.6578、表 F1 0.7653
（`--exec-seconds 6`；`--dedupe last` 按题去重。修复这两个口径前的同一批记录是 0.1800）。
口径见 [docs/02-eval.md](docs/02-eval.md)：

- **Schema Linking**：预测与 gold 都用同一套 AST 抽取（含 JOIN 谓词里的键列），比较
  `table.column` 集合；列 SRR = "gold 列全被召回"的题占比，另给列/表的 P/R/F1（macro）。
- **EX**（仅 BIRD）：两侧都执行，结果按行序无关多重集比较，忽略列名；数字 6 位小数、字符串 strip。
- **错例分析**：按"有无 SQL / 执行失败 / 表差异 / 各子句列差异 / 聚合 / 过滤数 / 分组 / 排序 / LIMIT"
  的顺序给多标签归因。

SQL 一直生成不出来（模板拒绝、槽位绑不上、连接被丢、渲染崩溃、SQLite 拒收）的原因分类见
[docs/03-failures.md](docs/03-failures.md)：500 道唯一题里 51 道从未拿到可执行 SQL，其中模板 JSON
不完整 50 个候选、执行期失败 86 个候选、渲染崩溃 23 条记录（12 题）；另有 176 个候选"能跑但 0 行"。

## 两个必须知道的坑

1. **模板生成要关掉推理模式**：模型由 `.env` 决定（`deepseek-flash`），但请求体里发
   `"thinking": {"type": "disabled"}`（配置项 `template_llm.thinking`）。不关的话它会把这个 prompt 的
   整个 completion 预算花在 reasoning 上、`content` 为空（`finish_reason=length`）；关掉后
   1.5 s、392 tokens 返回完整 JSON。
2. **JEV 网关偶发连接超时**（单次 20 s 上下），客户端重试 3 次；同题两个模板共享表级判定，
   列级判定按 `(表, 角色集合)` 复用，避免重复付费。
