# MiniDev：两阶段 JEV 相关性判断

本实验给定脱敏 GT 查询结构，验证是否能找全回答问题所需的表和物理列，不要求确定表列对应哪个 sid。配置 `gt_relevance_minidev.yaml` 从 `gt_role_choice_minidev.yaml` 复制，复用相同的数据、摘要和模型，使用独立输出目录。

| 阶段 | 共享 state | 批内的原子问题 |
|---|---|---|
| 选表 | 原问题、evidence、匿名 slot-AST、全库表卡片 | 每张表一道 `noul`：“表 X 是否与回答问题相关？” |
| 选列 | 同一问题、evidence、匿名 slot-AST、入选表的所有列卡片 | 每个 `表.列` 一道 `noul`：“列 X 是否与回答问题相关？” |

各阶段将全部候选一次提交，每个候选独立得分，连接键等间接依赖也属于相关元素。默认两级阈值均为 `>= 0.5`，由 `relevance.table_threshold` 和 `column_threshold` 分别控制；不取 top-k，不强制保留最高分。列卡片含类型和最多 80 字符的样例。无表入选时预测列集为空，跳过第二次请求。模型不读取 GT SQL、真实槽位标注或评测集合。

## 评测与输出

只用 SQLite 只读连接在 `EXPLAIN` 编译 GT SQL 时，通过 authorizer 提取物理依赖，不执行 GT 查询、不生成预测 SQL、不计算 EX。表名和 `(表, 列)` 对分别忽略大小写、去重后计算逐题 P/R/F1，再取宏平均。预测与 GT 均为空时对应 P/R/F1 为 1，只有一侧为空时均为 0。

列 SRR 定义为 **GT 列集非空的题中，GT 列集是预测列集子集的题数占比**；多选不影响 SRR，但影响 precision。GT 无列题不计入 SRR 分母。推理失败保留已完成阶段，未完成阶段按空预测计分；GT 编译失败则标记 `eval_failed`，不混入有效分母。

限量运行：

```powershell
conda run -n znws python exp_slot_pipeline/scripts/run_gt.py --config exp_slot_pipeline/configs/gt_relevance_minidev.yaml --limit 1
```

`outputs/runs/gt_relevance_minidev/<时间戳>/records.jsonl` 保存候选得分、预测和 GT 集合、逐题指标及调用规模；`summary.json` 保存阈值、各状态计数、有效分母与七项指标。全量运行使用同一入口，移除 `--limit`。
