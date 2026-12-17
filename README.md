# Elastic-CFG · BIRD SQL RLVR

R1 在问题相关的子图上生成 SQL，独立探测后冻结搜索空间，用 Training EX 与九维 JEV 反馈更新 LoRA。推理不读取训练标注。方法和边界见 [方法说明](docs/method.md)，服务器实测见 [最小验证](docs/smoke.md)。

## 环境

[离线数据库摘要生成工具](exp_db_summary/README.md) 保留表卡片、连接图及列级 Schema 生成能力。它是独立工具，R1 默认仍直接读取 SQLite。单库验证可执行以下命令。

```bash
conda run -n jevft python exp_db_summary/scripts/build_db_summary.py --config exp_db_summary/configs/bird_minidev_shared_key.yaml --db student_club --summarizer template
```

在 Linux 服务器上的仓库根目录运行。需要 Python 3.11、CUDA 版本的 PyTorch 和与模型匹配的分词器。

```bash
conda activate jevft
python -m pip install -r requirements.txt
export USE_HUB_KERNELS=NO
export TOKENIZER=$PWD/outputs/models/Qwen3-0.6B
python -m unittest discover -s tests -v
```

将 JEV_API_BASE、AI_GATEWAY_API_KEY、OPENAI_API_BASE、OPENAI_API_MODEL、OPENAI_API_KEY 设置在进程环境或权限为 600 的 .env。JEV 地址为完整接口，LLM 地址为 OpenAI 兼容基址。两位裁判可分别指定 FILTER_1_API_BASE、FILTER_1_API_MODEL、FILTER_1_API_KEY 和 FILTER_2 的对应三项，未指定时各自回退到 OPENAI 配置。筛选会向裁判提供问题、证据、DDL 和参考 SQL。JEV 接收问题、证据、Schema 及待判断的候选，不接收参考 SQL 或结果。

BIRD 下按 train/train.json、MINIDEV/mini_dev_sqlite.jsonl、dev_20240627/dev.json 读取，支持同名 json 和 jsonl。数据库位于各自的 train_databases 或 dev_databases 下，文件名为 db_id/db_id.sqlite。可用 --root 指定 BIRD 目录。

## 单卡最小验证

详见 [R1 实现复核](docs/r1-review.md)。新版运行清单校验 Evidence、数据库快照和文法等信息。早期运行记录缺少这些字段，请使用新输出目录。已有 LoRA 检查点可通过 --adapter 加载。

训练与验证分别使用两道 Train 输入和一道 MiniDev 输入。先检查占用并选择有余量的卡。训练默认一轮正式组，两个候选，最多一步。每次新实验使用新目录。

```bash
nvidia-smi
export CUDA_VISIBLE_DEVICES="${GPU_ID:?select a GPU after checking usage}"
R=outputs/rlvr/smoke
python -m rlvr.prepare --output "$R/data" --limit 2 --max-calls 4
python -m rlvr.run train --model "$TOKENIZER" --annotations "$R/data" --output "$R/train"
python -m rlvr.report "$R/train"
python -m rlvr.run infer --model "$TOKENIZER" --adapter "$R/train/step1" --limit 1 --output "$R/mini"
python -m rlvr.evaluate "$R/mini" --limit 1
```

## 全量运行参考（需另行授权）

见 [分阶段命令、环境配置和断点排查](docs/full-run.md) 及 [.env.example](.env.example)。Dev 上传完成前，验证仅使用 Train 和 MiniDev。下方的 Dev 命令留待数据完整后使用。

以下命令仅作运行说明。先准备 Qwen3-4B，确保四张卡可用，核对上下文长度和存储空间。正式参数尚未实测。以单轮训练、保留前 200 条 Train 作独立阈值校准为例。校准输出的 tau 要传给训练与推理。校准仅检查表覆盖，2% 是经验目标。

```bash
R=outputs/rlvr/r1
N=9428
python -m rlvr.prepare --output "$R/data" --limit "$N" --max-calls 18856
python -m rlvr.calibrate --output "$R/cal" --limit 200
export TAU="${CALIBRATED_TAU:?set from calibration}"
export CUDA_VISIBLE_DEVICES=0,1,2,3
torchrun --standalone --nproc-per-node=4 -m rlvr.run train \
  --config configs/train.json --limit "$N" --annotations "$R/data" \
  --exclude-first 200 --tau "$TAU" --variant A5 --output "$R/train"
STEP=$(cat "$R/train/latest")
torchrun --standalone --nproc-per-node=4 -m rlvr.run infer \
  --config configs/train.json --limit 1534 --split dev --tau "$TAU" \
  --adapter "$R/train/step$STEP" --output "$R/dev"
python -m rlvr.evaluate "$R/dev" --limit 1534
python -m rlvr.report "$R/train"
```

- 筛选原命令续跑，已完成的题和请求会复用。已有 Reasoning-SQL 清单用 --reuse 文件路径和 --max-calls 0，须覆盖同一批 Train。原格式只能核验 qid 和 db_id，复用前需确认数据版本。保留项仍经过离线标注和空结果检查。
- 训练或推理在相同命令后加 --resume。训练从 latest 对应的 LoRA 和优化器恢复，未提交的步会重新计算。推理跳过已落盘的完整组。四卡训练末批不足时从头补齐。不要跨配置、权重或数据库快照复用目录。
- configs/variants.json 给出 A0～A5、B1～B3 和静态子图。A0 仅推理，省略 --adapter。B1 另用 --skip 筛选到新目录。B2 全维判别，EX 仍使用原 rank。B3 固定补一张表。--mode full、free、elastic 可覆盖推理模式，比较时控制检查点、题目和预算。
- 推理每题保留全部原始候选。BMK EX 使用第一个候选，Pass@K 统计组内任一命中。不要按参考结果挑选提交 SQL。
