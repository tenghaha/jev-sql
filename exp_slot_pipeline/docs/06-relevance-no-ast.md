# MiniDev 消融：匿名 AST 对表列召回有多少贡献？

在[两阶段相关性实验](05-relevance-minidev.md)中，仅改变题目上下文：对照组使用 query、evidence 和匿名 AST；消融组只使用 query 和 evidence。消融组不解析 GT SQL，也不向 JEV 提供占位 AST、槽位数或角色。GT SQL 只在预测完成后的离线评测阶段用于提取依赖；目标是还原 GT 表列集合，不是生成 SQL。

两组共用表摘要、列卡片、JEV 模型、`noul` 问法、阈值（均为 0.5）以及样例截断长度（80 字符）。列候选均来自本组 Stage 1 选中的表，因此两组的实际列候选可能不同。按 `question_id` 对齐记录，比较表/列 P、R、F1 和列 SRR，不计算 EX。

从仓库根目录限量复现：

```powershell
# 无 AST 单问；输出到 outputs/runs/gt_relevance_no_ast_minidev/<时间戳>/
conda run -n znws python exp_slot_pipeline/scripts/run_gt.py --config exp_slot_pipeline/configs/gt_relevance_no_ast_minidev.yaml --limit 1
# 对照：有 AST；输出到 outputs/runs/gt_relevance_minidev/<时间戳>/
conda run -n znws python exp_slot_pipeline/scripts/run_gt.py --config exp_slot_pipeline/configs/gt_relevance_minidev.yaml --limit 1
```

默认入口已改为[正逆双向提问](07-relevance-bidir.md)（同样不含 AST）；本页两组需显式指定配置。

输出路径相对于 `exp_slot_pipeline/`。消融配置为 `configs/gt_relevance_no_ast_minidev.yaml`；启动日志和 `summary.json` 中的 `relevance.include_slot_ast` 标明实际实验条件。
