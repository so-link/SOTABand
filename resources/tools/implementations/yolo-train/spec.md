---
id: yolo-train
name: YOLO11训练
version: 0.2.5
type: script
language: python
status: active
created: 2026-11-27
---

# YOLO11训练

## 1. 功能概述

用一份已准备好的数据集训练 YOLO11 检测模型。分两种模式：从官方 `yolo11n.pt` 开始的标准训练，和从模型空间已有权重继续的热启动训练。

训练是长任务，提交任务队列执行，不在工具进程里等待。工具本身只做三件事：校验参数、跑只读体检、组装任务请求。

体检与 `dataset-prepare` 共用 `resources/tools/_vision/dataset_preflight.py`：yaml 结构、train/val 子集、标签行格式、类别 id、跨子集泄漏、孤儿标签、损坏图片、失效缓存。判定 `blocked` 时直接失败，不提交任务；`force=true` 可强制放行。

工具全程只读数据集：不生成 `data.yaml`、不复制图片、不重新划分。

## 2. 模式定义

### 模式 1：标准训练（standard）

从官方 `yolo11n.pt` 预训练权重开始，在用户数据集上训练。适合第一次训练这个类别。

| 参数名 | 类型 | 必填 | 默认值 | 说明 |
|--------|------|------|--------|------|
| dataset_id | string | 是 | - | 已注册数据集 id，必须已划分且带 `data.yaml` |
| output_model_name | string | 是 | - | 产出模型名称，存到 `USER_HOME/models/<名称>/` |
| train_options | string | 是 | 默认 | 训练参数，必须先问用户。回「默认」或写覆盖项，如 `epochs=30,device=cpu` |
| force | bool | 否 | false | 体检 `blocked` 时是否强制提交 |

### 模式 2：热启动训练（warm_start）

从模型空间已有的 `.pt` 权重继续训练。适合在原有模型上补类别或补数据。类别表必须与权重一致，不一致会在体检阶段被拦。

| 参数名 | 类型 | 必填 | 默认值 | 说明 |
|--------|------|------|--------|------|
| dataset_id | string | 是 | - | 已注册数据集 id，必须已划分且带 `data.yaml` |
| base_model | string | 是 | - | 模型空间里的模型名称或 id，作为起始权重 |
| output_model_name | string | 是 | - | 产出模型名称 |
| train_options | string | 是 | 默认 | 训练参数，必须先问用户 |
| force | bool | 否 | false | 体检 `blocked` 时是否强制提交 |

### train_options 可选键

| 键 | 默认 | 说明 |
|---|---|---|
| epochs | 20 | 训练轮数。样本少可以 50~100，样本多 20~50 即可 |
| imgsz | 640 | 输入边长。越大越准也越慢，显存不足先降它 |
| batch | 8 | 批大小。显存不够降到 4，够用可加到 16 |
| workers | 4 | 数据加载线程。Windows 建议 2~4；0 表示主进程加载 |
| device | auto | `auto` 按能力矩阵选；`cpu` 强制 CPU；`0` 指定 GPU |
| optimizer | auto | Ultralytics 自动选择；也可 SGD / Adam / AdamW |
| lr0 | 0.01 | 初始学习率。热启动微调建议 0.001 |
| lrf | 0.01 | 末端学习率系数 |
| momentum | 0.937 | SGD 动量 |
| weight_decay | 0.0005 | 权重衰减 |
| patience | 100 | 连续多少轮无提升早停 |
| warmup_epochs | 3 | 预热轮数 |
| close_mosaic | 10 | 最后 N 轮关闭 mosaic |
| cos_lr | false | 余弦学习率调度 |
| hflip / vflip | true / false | 水平 / 垂直翻转增强 |
| mosaic / mixup | true / false | Mosaic / MixUp 增强 |
| extra_args | - | 透传其他 ultralytics 参数 |

`device=auto` 按能力矩阵逐级选择，有 GPU 就尽量用 GPU：

| 环境 / 设备 | 处理 |
|---|---|
| 显卡算力在 torch 编译目标内（有 SASS） | GPU 原生速度 |
| 显卡比所有 SASS 新，但存在更低的 PTX（compute_xx ≤ 算力） | GPU + PTX JIT：首轮现场编译内核，结果写入系统 ComputeCache，第二轮直接命中；本机 RTX 5060 实测首轮 150s、次轮 9s |
| 连兼容 PTX 都没有，或 torch 是 CPU 版 / 驱动与运行时版本不匹配 | CPU |
| 显式 `device=cpu` / `device=0` | 照用，不做降级 |

JIT 模式会调大 `CUDA_CACHE_MAXSIZE`（2 GB），并在初始 `progress.json` 里写一条说明，避免首轮编译时进度条看起来像卡死。

## 3. 输出规范

| 字段 | 类型 | 说明 |
|------|------|------|
| status | string | `success` 或 `failed` |
| message | string | 成功时说明任务已提交；失败时给出首个阻断原因 |
| output_format | string | 成功为 `task`，失败为 `text` |
| data.task_request | dict | 任务请求，`kind=yolo-training`，由任务层执行 |
| data.dataset_ref | dict | 数据集快照：yaml 路径、子集数量、类别校验和、体检结论 |
| data.issues | list | 体检阻断时的问题清单（仅失败时） |

任务成功后由 `yolo-training` handler 登记模型、指标与图表，训练结果直接看任务卡。

## 4. 依赖环境

| 依赖 | 版本 | 用途 |
|------|------|------|
| requests | 2.32.3 | 调平台 API 解析数据集与模型 |
| Pillow | 13.0.0 | 体检时只读图片头部 |
| PyYAML | 6.0.2 | 读取 data.yaml |

训练本身跑在 `PROJECT_ROOT/envs/yolo`（torch + ultralytics），与工具 venv 隔离。

**该环境与权重都不在仓库里**（`envs/`、`*.pt` 均被 .gitignore 忽略），新机器必须先准备，
否则工具在提交任务前就会返回 failed：

```bash
# 1) 创建 envs/yolo（CPU 版；有 CUDA 时脚本会提示换 GPU 版）
python scripts/setup_yolo_env.py

# 2) 拉预训练权重到 resources/models/pretrained/yolo11n.pt
#    热启动模式还需要模型空间里已有 .pt，走训练产出或模型注册
python scripts/fetch_yolo11_weights.py
```

依赖版本见 `scripts/yolo_requirements.txt` / `scripts/yolo_requirements_gpu.txt`。
`envs/yolo` 解释器缺失时 `_submit_train` 直接失败并提示上述命令，不会把任务丢进队列后半途而废；
`yolo11n.pt` 缺失时 `_pretrained()` 解析不到路径，同样在提交前失败。

## 5. 运行机制

### 5.1 执行流程

1. 校验 `dataset_id`、`output_model_name`、`train_options`；热启动额外校验 `base_model`。
2. 解析数据集目录与 `data.yaml`，确认 `train` 与 `val` 都存在且有图片，`nc` 与 `names` 一致。
   `train/val/test` 按「数据集根 → yaml 的 path → 原绝对路径」顺序解析：上传或搬家后 `path` 常残留原机器的绝对路径，此时优先用数据集根里的同名子集，避免读到旧目录。
   标签按官方布局查找：图片同目录、同级 `labels/`、子集 `labels/`、根 `labels/`，不限制必须在数据集根内。
3. 跑只读体检（`strict=True`）。`blocked` 且未 `force` → 失败并返回 issues。
4. 解析 `train_options`，只覆盖用户显式给出的键；`device=auto` 按算力决定 GPU/CPU。
5. 组装训练 CLI：数据 yaml、起始权重（官方或模型空间）、epochs/imgsz/batch/device、类别表、高级参数。
6. 在 `models/<名称>/` 写一份 `data.resolved.yaml`：`path` 强制指向数据集根，`train/val/test` 写成相对根的子目录，避免 Ultralytics 按 yaml 里残留的旧绝对路径训练。同时写 `dataset_ref.json`，记录原始 yaml、修正后 yaml 与体检结论。
7. 返回 `task_request`（`kind=yolo-training`），由任务层异步执行并登记结果。

### 5.2 错误处理

- 缺少 `dataset_id` / `output_model_name` / `train_options` → failed，提示缺哪个。
- 热启动缺少 `base_model` → failed。
- 数据集没有 `data.yaml`、缺 `train`/`val`、`nc` 与 `names` 不一致 → failed，提示先用 `dataset-prepare`。
- 体检 `blocked` → failed，返回 `issues`，不提交任务。
- 训练进程异常 → 任务层记录 `result.json` 与原因；被手动停止时退出码为 4294967295（-1），属正常停止。

## 6. 版本历史

| 版本 | 日期 | 变更 |
|------|------|------|
| 0.1.0 | 2026-11-27 | 从 yolo-engine 拆出：只负责训练与热启动；提交前跑只读体检 |
| 0.1.1 | 2026-11-27 | `train_options` 改回必填；`auto` 设备在算力不受支持时自动落 CPU |
| 0.2.0 | 2026-11-27 | 恢复「标准训练 / 热启动训练」两个模式，由用户选择；热启动模式下 `base_model` 必填 |
| 0.2.1 | 2026-11-27 | 设备选择改为能力矩阵：原生 SASS → GPU；仅有兼容 PTX → GPU + JIT 缓存；都不支持才 CPU；显式 device 不降级 |
| 0.2.2 | 2026-11-27 | 新增 workers 参数（默认 4）；批次进度补 batch_label 与明细；日志展示前剥离 ANSI 颜色码；补全 train_options 参数说明 |
| 0.2.3 | 2026-11-27 | 兼容上传数据集：yaml 的绝对 path 失效时回退到数据集根；标签查找不再限制在根内；有 names 时类别 id 允许有空缺 |
| 0.2.4 | 2026-11-27 | 训练前生成 data.resolved.yaml 修正 path；总进度改为「完成轮次 + 当前轮批次」的百分比；明细恢复指标值 |
| 0.2.5 | 2026-12-04 | 提交前拦截同名并发训练：两个任务共用 `models/<name>/progress.json` 时 run_id 互相不匹配，两张任务卡都读不到自己的进度，`best.pt` 也会互相覆盖 |
