# MiniDev：正逆双向提问的保留规则

在[无 AST 相关性实验](06-relevance-no-ast.md)的基础上，把每个候选的判断问题加倍：同一批请求里，每张表、每个候选列各答一道正向题和一道逆向题。题目上下文仍只有 query、evidence 和候选卡片；不含 slot-AST、不含 GT 表列绑定。配置为 `gt_relevance_bidir_minidev.yaml`，除新增 `relevance.bidirectional: true` 外与无 AST 组一致，输出写入独立目录。

| 方向 | 问法 | 阳性含义 |
|---|---|---|
| 正向 | Is the table/column X potentially applicable to answering the question? | 可能相关 |
| 逆向 | Is the table/column X completely unrelated to the question? | 确定无关 |

**保留规则**：只有当逆向判为阳性且正向判为阴性时才剔除，即

```
keep = forward >= threshold or reverse < threshold
```

任一方向表示相关、或两方向都不确定，均保留。阈值沿用 `table_threshold` 与 `column_threshold`（均为 0.5），不引入新的分数变换或 top-k。这样剔除要求两个措辞相反的问题给出同向结论，漏选应当减少；代价是两处都偏保守时容易多选，precision 可能下降，因此需与无 AST 组逐题对齐比较 P/R/F1 与列 SRR。

两阶段各自仍只发一次批量请求，原子问题数翻倍（表级 `2 × 表数`，列级 `2 × 入选列数`），共享 state 不重复。列候选仍来自本组 Stage 1 选中的表。`records.jsonl` 的 `scores` 逐候选记录 `forward`、`reverse`、`kept`，用于区分「正向低但逆向也低」与「两向一致判负」两类情况。

从仓库根目录限量复现：

```powershell
# 默认：双向提问；输出到 outputs/runs/gt_relevance_bidir_minidev/<时间戳>/
conda run -n znws python exp_slot_pipeline/scripts/run_gt.py --limit 1
# 对照：无 AST、单问；输出到 outputs/runs/gt_relevance_no_ast_minidev/<时间戳>/
conda run -n znws python exp_slot_pipeline/scripts/run_gt.py --config exp_slot_pipeline/configs/gt_relevance_no_ast_minidev.yaml --limit 1
```

单题机制抽查 qid 1471：表级 10 题、列级 24 题；`yearmonth` 正向 0.12、逆向 0.77，被剔除；`customers` 正向 0.78、逆向 0.21，被保留。单题只验证规则与请求规模，不代表总体效果。
