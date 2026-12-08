# 14 · JEV 决策模型微调实验计划（待审阅）

> 状态：仅完成本地只读验证与方案设计，**未安装依赖、未生成训练数据、未启动训练**。所有执行动作待审阅后授权。

## 1 结论摘要

- **框架**：选 DecisionFormer（`FrontiersMindAI/decisionformer`），sysone 作为备选。
- **基座**：主用 `Qwen/Qwen3-1.7B`，放大量级时用 `Qwen3-4B`，`Qwen3-0.6B` 只做冒烟；**暂不用 Qwen3.5 做微调**。
- **任务**：优先训练结果类对齐（当前的 \(A_j\)）和 SQL 整体结构（\(G_i\)）；表/列相关性（E0）做成第二个适配器；逐需求覆盖（\(R_{ir}\)）暂缓。
- **必须先立一个更便宜的对照**：现有结果类卡片上，TF-IDF + 形状特征的逻辑回归已有 **AUC 0.843**，公开 JEV 只有 **0.700**。微调模型必须超过这个基线，而不是只超过公开 JEV，否则应改用轻量校准模型。

## 2 已完成验证（本地，只读）

### 2.1 数据与标签可用性

| 项目 | 结果 |
|---|---|
| BIRD train | 9,428 题、69 库，数据库文件齐全 |
| BIRD minidev | 500 题、11 库 |
| train / minidev 库重叠 | **0**，可做跨库留出 |
| 离线 schema 产物 | `exp_db_summary/outputs/db_summary/bird_train.json` 与 `.../schema/bird_train.json` 均已存在 |
| gold 表列抽取 | 用 `EXPLAIN` + authorizer 在 5 条 train 题上验证通过，能稳定得到表、列与连接键 |

这意味着 E0 的监督标签可以在本地离线构造，不需要额外调用公开 JEV。

### 2.2 当前选择阶段的瓶颈

以现有 EM v1.3 minidev 全量结果为准（[summary.json](file:///d:/JEV/exp_slot_pipeline/outputs/runs/em13_cluster_bird_minidev/20261203_153628_808457/summary.json)）：

| 指标 | 值 |
|---|---:|
| ex@1 | 0.501 |
| 候选池 Oracle EX | 0.639 |
| 唯一结果类 | 1,063（正 270 / 负 793） |
| 首轮按责任选出的最高类正确率 | 0.551（250/454） |

生成侧能覆盖 63.9% 的题，但最终只选出 50.1%，选择环节仍有约 14 个点的空间。

### 2.3 公开 JEV 的区分度与校准

对唯一结果类，以“该结果是否与 gold 执行结果一致”为标签：

| 打分 | AUC | Brier | ECE |
|---|---:|---:|---:|
| 公开 JEV 的 \(A_j\) | 0.700 | 0.263 | 0.271 |
| 结果卡片文本 + 形状，逻辑回归（按库留一） | **0.843** | 0.154 | 0.148 |
| 仅形状特征（行数、列数、类大小） | 0.835 | 0.158 | 0.155 |

另有 114 个错误结果类的 \(A_j \ge 0.8\)。这说明公开 JEV 既排序不足，也明显过自信；同时说明大量可用信号就在结果卡片本身。

对 SQL 候选的全局结构分：

| 打分 | AUC |
|---|---:|
| 公开 JEV 的 \(G_i\) | 0.672 |
| SQL 文本 + 问题 + 需求的 TF-IDF 基线（按库留一） | 0.618 |

SQL 结构判断比结果类判断更依赖语义，微调的潜在收益更大。

### 2.4 框架事实

| 维度 | DecisionFormer | sysone |
|---|---|---|
| 定位 | 微调 + 服务一体化，0.2 | 训练与校准库，0.5.2 |
| Qwen3 | 已验证 LoRA 微调 | 支持，QLoRA 默认 |
| Qwen3.5 | 可加载/服务；README 明确说 code_readout 微调尚不稳定 | 未列入支持家族 |
| 多卡 | `torchrun` DDP，支持断点精确续训 | 文档未提多卡 |
| 服务 | `/v1/systemone`，与当前 `jev_call` 请求体一致；可选 vLLM | 同样提供 `/v1/systemone` |
| 依赖 | torch ≥ 2.6、transformers ≥ 5.20，偏新 | 依赖更常规 |

选 DecisionFormer 的核心理由：它同时覆盖“训练、断点续训、服务”三件事，多卡和按步保存能适配“白天训练、晚上关机”的资源约束；Qwen3 路线已有公开验证。sysone 留作依赖冲突或训练不稳定时的退路。

## 3 任务设计

当前在线流程实际调用 JEV 的位置有三处（[relevance.py](file:///d:/JEV/exp_slot_pipeline/slotpipe/relevance.py)、[em_cluster_loop.py](file:///d:/JEV/exp_slot_pipeline/slotpipe/em_cluster_loop.py#L250-L390)）。按“对最终 EX 的影响 / 标签可获得性”排序：

### J1 结果类对齐（替换 \(A_j\)）— 最高优先

- **问题**：`Does result class {id}, based only on its result shape and preview, contain the answer requested by the question and evidence?`
- **输入 state**：question、evidence、每个结果类的候选数、行数、列数、列名、最多 5 行预览；**不含 SQL**。
- **标签**：该结果类与 gold 的执行结果是否一致（现有 `offline_ex` 口径，行序无关多重集）。
- **数据来源**：在 train 库上跑现有 M 步收集候选池；再用 gold SQL 做受控变异，补充错误但形状接近的硬负例。
- **指标**：AUC、Brier、ECE；下游看 ex@1 与“正确类是否被选中”。

### J2 SQL 整体结构（替换 \(G_i\)）— 高优先

- **问题**：`Does candidate {id} fully answer the question, including every condition and requested output?`
- **输入 state**：question、evidence、冻结需求、候选 SQL、所属结果类、执行状态；**不含结果值**。
- **标签**：该候选是否与 gold 执行结果一致。
- **数据来源**：与 J1 共用候选池。
- **指标**：AUC、Brier、ECE；它同时影响 \(q_i\) 和最终类内选 SQL。

### J3 逐需求覆盖（替换 \(R_{ir}\)）— 暂缓

现有需求文本由 LLM 生成，和 gold AST 子句没有稳定的一一对应，直接用 EX 只能标到整条 SQL，标不到单条需求。两个候选方案：

- **A（推荐）**：用 gold AST 的可判定特征（表、列、过滤、聚合、分组、排序、LIMIT）构造需求级弱标签，先人工抽查 50 条再决定是否训练。
- **B**：把公开 JEV 的 \(R_{ir}\) 当教师做蒸馏。实现快，但会把它的偏差带入新模型。

在 A 的方案验证前，先保留公开 JEV 的 \(R_{ir}\)，只替换 J1/J2。

### J4 E0 表/列相关性（正逆双向）— 第二适配器

- **问题**：沿用 [relevance.py](file:///d:/JEV/exp_slot_pipeline/slotpipe/relevance.py#L26-L36) 的正向与逆向措辞，每题一正一反。
- **标签**：正向 = 该表/列是否被 gold SQL 实际读取（含连接键）；逆向 = 相反。
- **数据来源**：BIRD train，全部正例 + 困难负例（同库、名称/类型相近、正例表的兄弟列、曾被过滤但实际无关的列）。
- **指标**：表/列 P、R、F1 与列 SRR；阈值仍沿用 0.3，不改规则。
- **注意**：表级 state 可能包含几十张表的卡片，必须单独评估 token 长度，训练时 `max_length` 预计要 4096。

### J5 结果类直接选择（可选消融）

在同一个 state 上改成 `choice` 题，直接选一个结果类，和现有“\(A_j + Q_j + \sqrt{n_j}\) 再 softmax”的公式对比。它可能更准，但会改变责任公式；先作为消融，不进入第一版。

> 旧的模板填槽（`fill.py`）与 `gt_fill.py` 的 `choice` 任务不在当前 EM v1.3 主路径，不纳入本轮。

## 4 数据构造

### 4.1 切分

- 以 `db_id` 为 family 分组切分，避免同库泄漏。
- train 69 库中留出约 10% 作 dev、10% 作校准；minidev 的 11 库完全留出，只做最终评测。
- 训练集允许重采样平衡正负；**校准集必须保持真实先验**，否则概率校准会失真。

### 4.2 E0 数据规模

train 全量约有 110,964 个表级问题；列级若按全部列是 725,854 个，实际推理只覆盖入选表，规模会小很多。第一版计划：

- 表级约 3–4 万条；
- 列级约 5–8 万条；
- 每条保留全部正例，按 1:2 到 1:3 采样困难负例。

以上是估算，P1 用 20 题试跑后按实际 token 与正负比修正。

### 4.3 J1/J2 数据规模

- 在 train 库中选 400–800 题跑 M 步，得到真实候选池；
- 每题执行、按指纹聚类、用 gold 计算 EX；
- 另用 gold SQL 做受控变异（换列、换连接、去过滤、改聚合、改分组），补 2–4 倍硬负例；
- 目标约 1 万个结果类样本、3–5 万个 SQL 候选样本；
- 去重按结果指纹和 SQL 文本，避免同题变体跨 split。

### 4.4 标签边界

- gold SQL 只用于离线构造标签和最终评测，不进入 state、不进入训练输入。
- 转换脚本增加字段白名单，确保 state 只含 question、evidence、schema 卡片、结果卡片、候选 SQL，不含 `gold`、`question_id`、`db_id` 以外的评测字段。

### 4.5 训练记录格式

DecisionFormer 每条记录是“一个 state + 多个问题 + 每个问题的 gold”：

```json
{"id":"train-0-t1","family":"movie_platform",
 "state":{"question":"...","evidence":"...","candidates":{"t1":{...}},"task":"..."},
 "questions":{"t1":{"type":"noul","instructions":"Is the table X potentially applicable to answering the question?"}},
 "gold":{"t1":true}}
```

J1 把 `questions` 换成结果类问题，state 换成结果卡片；J2 用候选 SQL 卡片。一个 state 内的多个问题共享一次前向，和线上批量调用方式一致。

## 5 训练方案

### 5.1 基座与训练方式

- 冒烟：`Qwen3-0.6B`，LoRA，少量步数，只验证数据与流程。
- 主实验：`Qwen3-1.7B`，LoRA，bf16，causal attention，`code_readout` head。
- 放大：`Qwen3-4B`，LoRA；显存不足时改 QLoRA。
- 不使用 bidirectional attention：DecisionFormer 的公开对比中，双向注意力会让因果预训练模型明显退化。
- 暂不使用 Qwen3.5：其 code_readout 微调在官方基准里尚未稳定；等 Qwen3 路线跑通后再评估。

### 5.2 初始超参

```yaml
model:
  backbone: Qwen/Qwen3-1.7B
  attention: causal
  head: {type: code_readout}
finetune:
  mode: lora
  lora: {r: 16, lora_alpha: 32, lora_dropout: 0.05, target_modules: all-linear}
data:
  train: data/combined/train.jsonl
  calibration: data/combined/calibration.jsonl
  eval: {dev: data/combined/dev.jsonl}
  max_length: 4096
train:
  output_dir: runs/jev-qwen3-1.7b
  micro_batch_size: 4
  token_budget: 4096
  lr: 2e-4
  max_steps: 3000
  save_every: 250
  resume: auto
```

其余按 DecisionFormer recipe 默认；prompt 用 `d3`，chat template 固定 `enable_thinking: false`。先各任务单独训练小适配器（J1、J2、J4 各一次），确认标签和收益后，再决定是否合并成一个多任务适配器部署。

### 5.3 白天窗口与断点

- 默认只用 1–2 张卡，最终一次全量训练再申请 4 卡。
- 每 250 步保存；外层脚本设墙钟上限，到点停止，次日 `resume: auto` 继续。
- 训练与服务分开：训练完把 `best` 导出，服务进程只加载推理，避免占着训练卡。

### 5.4 环境

GPU 节点上单独建训练环境（例如 `jevft`），固定 torch、transformers、decisionformer 版本；本地 `znws` 与现有流水线环境不动。这一步与“默认使用 znws”的约定不同，需要单独确认。

## 6 评测方案

### 6.1 离线

- 按库留一（LODO）在 train 上评估，minidev 只做最终留出。
- 每个任务报 AUC、Brier、ECE，以及固定阈值下的 precision/recall。
- 对照：公开 JEV、TF-IDF + 形状逻辑回归、Qwen3 零样本、只训 head、LoRA。

### 6.2 下游

- J1/J2 替换后，用同一份 `em13` 配置跑 minidev；先 `--limit 20`，再申请全量 500。
- 指标：ex@1、Oracle EX、停止原因分布、平均 \(A_j\)、最高类责任、首轮选类正确率。
- J4 单独跑 E0 的表/列 P/R/F1 与列 SRR，确认没有召回回退。

### 6.3 通过门槛

| 项目 | 门槛 |
|---|---|
| J1 AUC | ≥ 0.86，且 ECE ≤ 0.08（必须超过 0.843 的轻量基线） |
| J2 AUC | ≥ 0.75（公开 JEV 为 0.672） |
| 下游 ex@1 | ≥ 0.55，且 Oracle EX 不低于 0.639 |
| E0 | 表 F1、列 SRR 不低于现有基线 |

任一门槛未达到，就停在离线评测，不替换线上 JEV；若轻量基线仍然最好，则建议先用轻量校准模型，而不是继续加大模型。

## 7 实施阶段

| 阶段 | 内容 | 产出 | 门禁 |
|---|---|---|---|
| P0 环境与契约 | 在 GPU 节点安装 DecisionFormer，跑 20 步冒烟，启服务，用一条真实 E0 请求验证 `/v1/systemone` 与 `jev_call` 兼容；测 token 长度分布与吞吐 | 环境清单、吞吐与长度分布 | 训练-保存-加载-服务全链路成功 |
| P1 数据管道 | 新建 `exp_jev_ft`，写记录转换、切分、去重、字段白名单；20 题试跑 | 数据脚本与样例 | 人工抽查 20 条，无 gold 泄漏 |
| P2 数据生成 | E0 标签、train 候选池、gold 变异硬负例 | 三个任务的 JSONL 与统计 | 正负比、规模、重复率达标 |
| P3 训练 | 0.6B 冒烟 → 1.7B 单任务 → 合并适配器 | checkpoint、训练曲线 | dev 指标达到阶段目标 |
| P4 离线评测 | LODO + minidev 决策指标；与两个基线对比 | 评测报告 | 达到 6.3 门槛 |
| P5 集成 | 复制 `em13` 配置指向本地服务，先 20 题；申请后再全量 | 对照实验报告 | 下游 ex@1 提升且 Oracle 不回退 |

## 8 风险与对策

| 风险 | 对策 |
|---|---|
| EX 标签噪声或结果预览泄漏 | 用与评测完全相同的 EX 函数；按库留出；抽查错例 |
| 训练分布与线上候选池不一致 | 真实候选池 + gold 变异硬负例混合；按库留一评估 |
| E0 state 超过训练长度 | P0 先测 p95；设 4096；仍超长则按表分批，并保留公开 JEV 兜底 |
| DecisionFormer 依赖过新 | 固定版本；P0 冒烟失败则切 sysone |
| Qwen3.5 微调不稳定 | 第一版只用 Qwen3；Qwen3.5 只做加载/服务评估 |
| 共享卡被抢占或晚上关机 | 每 250 步保存、墙钟上限、次日续训；默认少用卡 |
| 轻量基线已经足够好 | 把 0.843 AUC 作为硬门槛；达不到就不替换 |
| 改动影响现有实验 | 新实验放 `exp_jev_ft`；现有配置、基线输出不改；集成只新增配置副本 |

## 9 需要确认的事项

1. GPU 节点是 Linux 还是 Windows，单卡 A100 是 40GB 还是 80GB。
2. 目标是只替换 E 步的 \(A_j/G_i\)，还是一并替换 E0 的表列相关性。
3. \(R_{ir}\) 是否接受先用 gold AST 弱标签；若不接受，是否允许把公开 JEV 当教师。
4. 是否允许在 GPU 节点单独建训练环境，不动 `znws`。
5. 最终全量训练是否可以使用 4 张卡，还是始终限制在 1–2 张。

## 10 计划中的代码改动（批准后才做）

- 新增 `exp_jev_ft/`：数据转换、标签构造、切分、训练配置、评测脚本；独立输出目录。
- 新增 `exp_slot_pipeline/configs/em13_ft_bird_minidev.yaml`：只改 `jev` 的 endpoint/model 与 `output_dir`，不覆盖现有基线。
- 不改 `relevance.py`、`em_cluster_loop.py` 的判定逻辑与公式；第一版只替换打分模型。
- 若 J5 消融需要直接选类，再单独加开关，默认关闭。
