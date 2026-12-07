---
id: yolo-infer
name: YOLO11推理标注
version: 0.1.1
type: script
language: python
status: active
created: 2026-11-27
---

# YOLO11推理标注

## 1. 功能概述

用模型空间的 `.pt` 权重对一份图片数据集做检测推理。**走工作副本机制**：源数据集只读，推理结果写进 `<源id>--work` 工作副本（与 LLM 标注工具 `batch-ai-bbox-labeling` 一致），可反复补标/重标而不污染原始数据。

推理是长任务：按张推进度，统一提交任务队列。带框预览写在工作副本内部的 `_previews/`，不会被训练扫描。

## 2. 输入规范

| 参数名 | 类型 | 必填 | 默认值 | 说明 |
|--------|------|------|--------|------|
| dataset_id | string | 是 | - | 源数据集名称或 id（只需有图片，不需要标签）。**源数据集只读**——工具会自动创建 `<源id>--work` 工作副本，推理结果写进副本，可反复补标不污染原始数据。可以传源数据集 id，也可以传已存在的 `xxx--work` 副本 id（直接复用） |
| model | string | 是 | - | 模型空间里已有 `.pt` 模型的名称或 id（如 `model-1795769890`）。**不传新权重路径**——工具从模型空间解析权重文件；如果你还没有可用模型，先用「标准训练」训一个 |
| output_dataset | string | 否 | - | 产出数据集名称；留空用工作副本 id `<源id>--work` |
| conf | float | 否 | 0.25 | 置信度阈值 |
| iou | float | 否 | 0.45 | NMS IoU |
| imgsz | int | 否 | 416 | 推理尺寸 |
| device | string | 否 | auto | `auto` / `cpu` / `0` |
| limit | int | 否 | 0 | 处理张数上限，0 表示全部 |
| relabel | string | 是 | 无 | 标注范围确认。直接回复二选一：`missing`（只补没标签的图，空标签是合法未检出不重复推）或 `all`（全部重标，旧标签先备份到 _backup/labels/时间戳）。请明确选择。 |
| class_map | string | 是 | 无 | 类别映射确认。直接回复二者之一：`默认`（标签用模型自己的类别 id 和名称，适用于标完拿同一个模型热训练）或 `0:16:香菇,1:21:平菇`（把模型 class 0 写成标签 16、类别名改成香菇，适用于并入你自己的多类数据集）。格式 模型id:目标id:类别名，多个用逗号分隔。请明确确认。 |

## 3. 输出规范

| 字段 | 类型 | 说明 |
|------|------|------|
| status | string | `success` 或 `failed` |
| message | string | 任务已提交的说明与图片数量 |
| output_format | string | `task` |
| data.task_request | dict | `kind=yolo-inference`，由任务层执行 |
| data.output_dataset | string | 产出数据集名称（工作副本 id） |
| data.work_dataset_id | string | 工作副本数据集 id `<源id>--work` |
| data.out_dir | string | 工作副本目录绝对路径 |
| data.image_count | int | 源图片总数 |

工作副本结构：`images/` + `labels/` + `data.yaml` + `_previews/infer_<run_id>/` + `_reports/` + `meta/work.json`。源数据集只读。

任务完成后由 `yolo-inference` handler 回传：成功张数、未检出张数、失败张数、框总数、首张预览图。默认复用工具侧已注册的工作副本条目，不重复登记；只有显式给了 `output_dataset` 新名字时才登记一条新数据集，登记前查重，名字已被占用则自动加 task 后缀，避免 `api-data-get` 因同名返回 ambiguous。产物登记失败会留日志并在卡片标题标注「部分产物未登记」，不会静默显示空图。

## 4. 依赖环境

| 依赖 | 版本 | 用途 |
|------|------|------|
| requests | 2.32.3 | 调平台 API 解析数据集与模型 |
| Pillow | 13.0.0 | 绘制带框预览 |
| PyYAML | 6.0.2 | 产出 data.yaml |

推理本身跑在 `PROJECT_ROOT/envs/yolo`（torch + ultralytics），与工具 venv 隔离。

**该环境不在仓库里**（`envs/` 被 .gitignore 忽略），新机器必须先准备，否则工具在
提交任务前就返回 failed：

```bash
# 1) 创建 envs/yolo（CPU 版；有 CUDA 时脚本会提示换 GPU 版）
python scripts/setup_yolo_env.py
```

推理不依赖预训练权重：`model` 参数要的是模型空间里已注册的 `.pt`（`model-xxxx` 或名称），
由 `yolo-train` 产出后注册。依赖版本见 `scripts/yolo_requirements.txt` / `scripts/yolo_requirements_gpu.txt`。

`device=auto` 按能力矩阵选择：原生 SASS → GPU；仅有兼容 PTX → GPU + JIT 缓存；都不支持才 CPU；
显式 `device=0` / `device=cpu` 照用。

`device=auto` 同样按能力矩阵选择：原生 SASS → GPU；仅有兼容 PTX → GPU + JIT 缓存；都不支持才 CPU；显式 `device=0` / `device=cpu` 照用。

## 5. 运行机制

### 5.1 执行流程

1. 校验 `dataset_id`、`model`、`relabel`；解析模型权重路径。
2. `_ensure_work_copy(dataset_id)`：源只读，硬链/复制图片与旧标签到 `<源id>--work`，从源 yaml 读 names 写入副本 data.yaml，注册工作副本数据集（`meta/work.json` 幂等标记）。
3. CLI 按 `relabel` 选目标：`missing` 只推无 `.txt` 的图（空 txt 视为已完成的合法「未检出」）；`all` 全推并先备份旧标签到 `_backup/labels/<stamp>/`。
4. CLI 在工作副本内原地推理（source==out 不回写图片），原子写标签；names 优先副本已有 data.yaml。
5. 任务执行中：CLI 每 10 张写一次 `progress.json`（每帧带本轮 `run_id`），任务卡按 `run_id` 忽略上一轮遗留的帧。
6. 任务结束后：CLI 写 `_reports/infer_result.json`，`progress.json` 保留在工作副本根目录不再搬走（finalizing 阶段仍在轮询）；handler 回传计数与预览图（默认复用工作副本条目，显式命名时才新登记）。

### 5.2 错误处理

- 缺少 `dataset_id` / `model` → failed。
- 模型不存在、数据集目录不可读、目录里没有图片 → failed。
- YOLO 环境缺失 → failed，提示环境路径。
- 单张推理失败 → 记入 `failures`，继续处理其余图片。
- 全部失败 → 任务失败，`result.json` 保留首个原因。

### 5.3 进度与并发契约

- metadata 显式声明 `progress_path`（工作副本根目录），与 CLI 写入位置一致；`run_id` 由命令 `--run-id` 传给 CLI，每帧进度都带上它。
- 提交前按 `kind=yolo-inference` + `work_dataset_id` 检查同一工作副本是否已有推理任务在跑，避免两个任务共用 `progress.json` 与 `_reports/infer_result.json`。
- 预览目录按本轮 `run_id` 命名；`progress.json` 收尾不搬走，finalizing 阶段仍能读到进度。
- 完成态产物区走通用协议 `result_title` / `result_metrics` / `result_panels`；旧业务字段 `yolo_infer_*` / `infer_preview_path` 仅为兼容保留。
- 同一工作副本重复推理或进度帧 `run_id` 不匹配时，提示为通用文案，不写死「训练」。

## 6. 版本历史

| 版本 | 日期 | 变更 |
|------|------|------|
| 0.1.0 | 2026-11-27 | 从 yolo-engine 拆出：只负责推理；改为任务队列执行；预览移入产出数据集 `_previews/`；新增结果文件与进度文件 |
| 0.1.1 | 2026-11-27 | 设备选择改为能力矩阵，支持 PTX JIT 缓存 |
