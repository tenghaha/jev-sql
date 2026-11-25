# MiniDev：给定 GT 查询结构，两阶段 JEV 能否还原表和列？

本实验测量**已知查询结构与字面量时的填槽能力**，不是端到端 NL2SQL。数据为 BIRD MiniDev SQLite 的 500 题。数据库摘要与列级 schema 沿用 `exp_db_summary`，不重建。配置从 `step1_bird_dev.yaml` 派生为 `configs/gt_bird_minidev.yaml`。

## 输入与隔离

1. `gt_ast.mask` 用 SQLGlot 28.10.1 读取 SQLite。保留 FROM、JOIN 类型、ON 谓词树、子查询和作用域；不压平、不补桥表、不合成 JOIN。还原是等价 SQL 的目标，不要求字符串相同。
2. 物理表、物理列和字面量逐位置替换为 `{type:"Slot",role,kind,sid}`。JOIN 条件中的列为 `JOINKEY`；表别名、CTE 和派生输出别名规范化；引用派生输出不是物理列槽。此实现面向 MiniDev；遇到尚未支持的 `USING` 标识符或显式 CTE 列表会报错，不带原名放行。
3. 模型共享 state 为用户问题、evidence、slot-AST。GT 表列绑定和字面量单独存放在记录的 `offline` 中，不传给 JEV。只在组装预测 AST 时恢复 GT 字面量，表、列一律使用模型绑定。

## 基线：每列选择一个槽

| 阶段 | 候选与问法 | 解码 |
|---|---|---|
| 表槽 | 提供全库表卡片；每个 TABLE sid 发一道 `choice`，同批提交 | 每槽取一表；允许自连接选同表 |
| 列槽 | 仅枚举已选表，物理列去重。每列给出表名、列名、类型和最多 80 字符的样例，问“该列最适合哪个槽？” | `criteria` 为 `none` 加**全部列 sid**；`none` 不绑定。多列投同槽时，仅保留可见关系中的最高置信度列，同分按表、列名字排序 |

默认合并所有列。以紧凑 JSON 的 UTF-8 字节数作为保守的 token 上界，预算分别为整批 64000、共享 state 加单题 32000；预检超限或网关报告上下文超限，先按表拆分，单表仍超长再按列拆分。单列请求仍超限则记录失败。超时、鉴权等其他错误不触发分批。

## 默认协议：每个槽选择列 ID

新配置 `gt_slot_choice_minidev.yaml` 保持选表、槽位和评测口径不变，仅将 `fill.direction` 设为 `slot_to_column`，结果写入独立目录。Stage 2 的共享 state 用 `c0`、`c1` 等 ID 索引列卡片（所属表、列名、类型和最多 80 字符的样例）。每个列 sid 提一道 `choice`：选项为该槽作用域内的列 ID 和 `none`。不同槽可复用同一 ID，选 `none` 则保留空槽。

默认一次提交所有槽。超限后按槽二分，每批只携带其候选列的卡片，不删减任一槽的候选；单槽仍超限则记录失败。复现重复列样例：

```powershell
conda run -n znws python exp_slot_pipeline/scripts/run_gt.py --config exp_slot_pipeline/configs/gt_slot_choice_minidev.yaml --limit 1
```

真实 JEV 抽查 qid 1471：两种配置均选中 `customers`。新配置一次列请求提交两题，sid 2、3 均绑定 `customers.Currency`，没有空槽。表、列 F1 仍均为 1，EX 从基线的 0 变为 1；这是单题机制验证，不代表总体提升。

## 输出与评测

从仓库根目录运行：

不带 `--config` 默认运行 `gt_role_choice_minidev.yaml`（`fill.role_guidance: true`）。每个列槽的英文问题说明其角色（度量、筛选、连接键、分组或排序），给出由公开模板提取的 AST 路径，并要求结合整个 AST、原问题与 evidence 判断。例如 `Select.expressions[0] > Count.this > Column.this` 表明此处选择的是 COUNT 的输入列。路径不含 GT 绑定或字面量；Stage 1、候选集、解码和评测均不变。

无角色提示对照用 `--config exp_slot_pipeline/configs/gt_slot_choice_minidev.yaml`；旧列选槽基线用 `--config exp_slot_pipeline/configs/gt_bird_minidev.yaml`。各配置使用独立输出目录。

```powershell
conda run -n znws python exp_slot_pipeline/scripts/run_gt.py --prepare-only
conda run -n znws python exp_slot_pipeline/scripts/run_gt.py --offset 53 --limit 1
```

第一条仅生成全体模板，不访问模型。第二条真实填槽并评测一题；获准全量评测后移除 `--limit` 和 `--offset`。结果保存在配置的 `output_dir/<时间戳>/`；`records.jsonl` 为逐题绑定、空槽、调用、SQL 和指标，`summary.json` 为计数与逐题宏平均。`prepared` 不表示 SQL 已执行。

表、列 linking 按集合计算 P/R/F1。GT 依赖用只读 SQLite authorizer 在 `EXPLAIN` 时提取；有预测 SQL 时用相同方式提取预测依赖，未产出 SQL 时评估已绑定的部分集合。EX 在独立进程中以只读连接和 progress-handler 超时执行，比较完整结果行的无序多重集，不比较别名、不截取前缀。不完整、错误或超时均不得 EX 分；错误信息保留在记录里。这里的 EX 是本实验口径。

## 首轮可行性观察

- 500/500 条 GT 已成功生成模板。247/500 题在不同位置引用同一物理列，因此当前“每列只投一个 sid”协议下，**精确恢复全部 GT 绑定的题数上限为 253/500（50.6%）**。这不是 EX 上限，因为不同 SQL 可能返回相同结果。
- 真实 JEV 单题：`SELECT MAX(spent) FROM budget` 表、列 F1 和 EX 都为 1；qid 1471 的 `Currency` 重复两次，表、列 F1 都为 1，但有一个空槽，EX 为 0。这两题不用于估计总体性能。
- 另选含 JOIN、CTE、派生表的三题（1472、944、1032），仅以离线标注回填，三题与原 SQL 执行结果一致。这验证的是 AST 往返，不是 JEV 表现。
