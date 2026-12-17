# R1 全量运行与排查

以下为 Linux Bash 分阶段参考。全量阶段须事先获准，调试用 [单卡小样例](../README.md#单卡最小验证)。同一输出目录只允许一个任务写入。先确认现有进程和日志，避免重复调用。

## 1. 工作目录与环境

```bash
cd /home/teng/jev-sql
conda activate jevft
umask 077
if [ ! -e .env ]; then cp .env.example .env; fi
chmod 600 .env
export USE_HUB_KERNELS=NO
R=outputs/rlvr/r1
N=9428
H=200
df -h .
pgrep -u "$USER" -af 'rlvr[.](prepare|calibrate|run|evaluate)|torchrun' || true
```

用编辑器填写 [.env.example](../.env.example) 中的五项。已有配置只补缺项。不要把密钥写入命令、日志或 Git。不要把 SSH 口令复制到服务器。三个入口 prepare、calibrate、run 会调用 `load_dotenv()`，同名进程变量优先。无需 `source .env`。更改后已运行的进程不会自动重载。

- `JEV_API_BASE` 填完整接口，`AI_GATEWAY_API_KEY` 用于 Bearer 鉴权。JEV 负责表相关性及训练时的语义判别，不能接收 Gold SQL 或参考结果。
- `OPENAI_API_BASE` 填兼容基址，程序追加 `/chat/completions`。模型和密钥分别填 `OPENAI_API_MODEL`、`OPENAI_API_KEY`。两位离线裁判会收到问题、证据、DDL 和参考 SQL。可用 `FILTER_1_API_*`、`FILTER_2_API_*` 独立覆盖。默认同模型发两次请求。
- `R`、`N`、`H`、`TAU`、`STEP` 由 Bash 展开。换终端要重新设置。GPU 可见性在启动 torchrun 前 export。README 中的 `TOKENIZER` 仅在命令显式引用时用作模型路径。

以下检查只显示缺项和文件是否存在，不发请求。若各裁判单独配置，则按每项实际回退值检查。

```bash
python - <<'PY'
import os
from dotenv import load_dotenv
from rlvr.data import samples
load_dotenv(".env")
missing = [k for k in ("JEV_API_BASE", "AI_GATEWAY_API_KEY") if not os.getenv(k)]
for i in (1, 2):
    for field in ("BASE", "MODEL", "KEY"):
        k = f"FILTER_{i}_API_{field}"
        if not (os.getenv(k) or os.getenv("OPENAI_API_" + field)):
            missing.append(k)
print("missing", missing)
for split in ("train", "mini"):
    for x in samples("BIRD", split, 2, include_gold=False):
        print(split, x["qid"], x["path"].is_file())
PY
```

## 2. Train 离线筛选与标注

```bash
python -m rlvr.prepare --root BIRD --output "$R/data" --limit "$N" --max-calls "$((2*N))"
```

默认单线程。若需要并发，可在同一命令末尾加 `--workers 2 --rpm 30`。切换前先确认旧进程完全退出，尤其是没有目录锁的旧版本。保留原目录和原始 N。新版 Linux 入口对同一输出目录加进程锁。不要并行启动多个筛选进程。

每个 worker 处理一道题，题内两位裁判依次请求。多 worker 默认全进程每分钟最多 30 次，按至少 2 秒间隔发起，含两位裁判及重试。缓存命中不占额度。启用限速后，429 让全部 worker 按 Retry-After 暂停，缺失时等待 30 秒。已发出的请求可能仍会返回。402 仍会停止。各题可乱序完成，标注按原顺序写入，重启复用已缓存的成功请求。此限速只覆盖当前进程，不限制 Token 消耗或团队总预算。

`--limit` 取原始 Train 前 N 题。先检查 Gold，缺失、解析失败、只读限时执行失败或空结果直接跳过，不发裁判请求。通过后每题两票，双否决记为 `rejected`。18856 是本次进程的裁判请求上限，缓存命中不计，后续 JEV 另算。已有同版本完整裁判清单可改用 `--reuse 文件路径 --max-calls 0`，另开目录。跳过的题可能没有裁判记录，不能把不完整的 reviews.jsonl 当作全覆盖清单复用。

```bash
wc -l "$R/data/train_annotations.jsonl" "$R/data/reviews.jsonl"
ls -l "$R/data/manifest.json"
```

第一项包含淘汰记录，第二项是裁判记录。缺库可能导致两者行数不同。检查进程成功退出、清单已生成，并排查 `missing_db`。训练会核验标注和数据库快照。

裁判生成上限由 `FILTER_MAX_TOKENS` 设置，默认 8192，部分服务会把推理 Token 计入上限。已验证的旧版 2048 上限缓存仍可复用。响应截断、JSON 无效或字段不符时，重试优先请求 JSON 对象模式。只缓存符合格式且正常结束的判决。

连接超时为 10 秒，读取超时为 120 秒。无效响应、连接错误、超时、HTTP 408、429 和 5xx 共用每位裁判两次重试，分别等待 1 秒、2 秒。仍失败则在 train_annotations.jsonl 记录 `review_failed` 和脱敏原因，继续下一题。续跑不会重审已跳过的题。可用 `grep -c review_failed "$R/data/train_annotations.jsonl"` 查看数量。鉴权失败、存储错误和预算耗尽仍停止。每次实际请求都占预算，18856 次可能因重试而提前用尽，续跑可按剩余额度调整 `--max-calls`。

## 3. 校准选表阈值

```bash
python -m rlvr.calibrate --root BIRD --output "$R/cal" --limit "$H"
```

直接读取原始 Train 前 200 题。先由 JEV 打分、按各阈值选表并补桥，再离线对照参考表计算漏表率。阈值从 0 到 1，步长 0.01。允许最多 4 题漏表，优先最小化平均表数，并列取更高阈值。2% 只描述这批校准题。结果打印在终端，缓存位于 `cal/cache.jsonl`。

```bash
read -rp '输入校准输出中的 tau 数值 > ' TAU
echo "${TAU:?请先填写 tau}"
```

确认输出的 `exclude_first` 等于 H。README 的 `CALIBRATED_TAU` 也要手填，使用上面的 read 即可直接得到 TAU。训练排除原始前 H 题，保留 `--limit 9428`，否则会截掉尾部数据。

## 4. 四卡训练参考

先执行 `nvidia-smi`，确认有四张可用卡。正式配置使用 Qwen/Qwen3-4B，须另行确认模型可用、显存及多卡恢复。小样例使用 Qwen3-0.6B 和 smoke.json。若使用本地模型目录，在训练和推理中传相同的 `--model` 路径。

```bash
read -rp '输入四张可用卡的编号，用逗号分隔 > ' GPU_IDS
export CUDA_VISIBLE_DEVICES="${GPU_IDS:?请先选卡}"
torchrun --standalone --nproc-per-node=4 -m rlvr.run train \
  --config configs/train.json --variant A5 --root BIRD \
  --limit "$N" --annotations "$R/data" --exclude-first "$H" \
  --tau "${TAU:?请先校准}" --output "$R/train"
```

- 单机四进程 DDP，每卡一份 BF16 模型，每步每卡一题。A5 沿用 [正式配置](../configs/train.json)，弹性选表，独立探测后冻结空间，每题正式采样 8 条，四卡共 32 条。探测不计入正式组，失败不重抽。
- 提示上限 8192 Token，每条生成共 1024 个采样动作，其中思考最多 256。low=0.05 用于检测探测冲突，tau 控制初始选表。训练优势为执行优势加 0.2 倍语义优势。LoRA 更新 Q、V 投影，学习率 1e-5。
- `steps=null` 时，实际保留且排除校准集后有 M 题，共 ⌈M/4⌉ 步，末批从打乱后的开头补齐。种子 17。每 50 步和最后一步保存。可在 `train/run.json` 查看 count 和实际配置。

```bash
cat "$R/train/latest"
python -m rlvr.report "$R/train"
```

`latest` 为已保存步号，首个保存点前可能不存在。report 汇总训练轨迹。训练成功结束后再取最终检查点。

## 5. MiniDev 验证与独立评测

Dev 未传完时只用 `--split mini`，读取 `BIRD/MINIDEV/mini_dev_sqlite.jsonl`。下面演示用已完成的正式模型抽一题，需有对应模型运行授权。日常小模型调试请用 README 的 0.6B 配套检查点。

```bash
STEP=$(cat "$R/train/latest")
K=1
python -m rlvr.run infer --config configs/train.json --variant A5 \
  --split mini --limit "$K" --tau "${TAU:?请使用训练阈值}" \
  --adapter "$R/train/step${STEP:?缺少检查点}" --output "$R/mini-one"
python -m rlvr.evaluate "$R/mini-one" --limit "$K"
```

单进程使用第一张可见卡。MiniDev 共 500 题，获准全量后将 K 设为 500，推理和评测同步换到新目录。四卡推理可将推理命令的 `python -m` 换成 `torchrun --standalone --nproc-per-node=4 -m`。Dev 完整后另用 README 的 1534 题命令。

推理不读取 Gold，不传 annotations。评测从 run.json 获取 split，使用只读限时 SQLite 执行。EX 只看第一条，Pass@8 看八条中是否至少一条正确。不能据此反选提交 SQL。

## 6. 中断后恢复

先确认旧进程已退出。prepare 和 calibrate 原命令复用缓存。训练和推理原命令追加 `--resume`，保持卡数、输入范围、模型、配置、阈值、快照及目录一致。训练从 latest 恢复 LoRA 和优化器，重放后续已存组，推理跳过完整组。不要手动删除 pending 文件。遇到 `resume mismatch` 先核对 run.json。换变体、权重或数据应使用独立目录。四卡和多步恢复的验证范围见 [实现复核](r1-review.md)。
