---
id: batch-ai-bbox-labeling
name: AI 视觉批量标框
version: 0.6.0
type: script
language: python
status: active
created: 2026-11-23
updated: 2026-12-03
---

# AI 视觉批量标框

## 1. 功能概述

用**视觉大模型**给目标检测数据集中还没有标签的图片补 YOLO 标注框，标签直接写回同一份数据集（工作副本），不新建数据集。

本工具只做「看图出框」这一件事。用本地 `.pt` 权重做推理请走 `yolo-infer` 工具——那里有独立的 ultralytics 环境，这里不重复实现。

平台 Agent 只在「有待补参数」时跨轮记住上下文，一次成功执行后就会清空。因此本工具的参数全部前置为必填，由 Agent 一次问齐、一次执行；`mode=check` 只保留给工具详情页手工预检。

### 1.1 LLM 选择

标注用哪家模型由 `provider` 决定，**默认 DeepSeek V4.1 Flash**。两家都走平台统一的 `api-llm-chat-with-config` 通道，密钥由服务端按 `.env` 里的 `<PROVIDER>_API_KEY` 解析，工具代码全程不接触明文密钥；`.env` 里没有对应 Key 时会直接报错并提示补齐。

| provider | 默认模型 | 说明 |
|---|---|---|
| `deepseek` | `deepseek-flash`（DS4.1f） | 支持图像理解。思考模式默认开启，工具显式传 `thinking.type=disabled` 关掉——不关的话推理链会吃满 `max_tokens`，批量标注速度拖慢数倍 |
| `doubao` | `doubao-seed-2-1-lite-260915` | 火山方舟接入点，需在控制台创建推理接入点。Seed 2.1 默认就是非思考模式，工具仍显式声明一次，防止接入点默认值被改动后行为漂移 |

关闭思考的请求参数按 provider 分键存放在 `_NO_THINKING_KWARGS`。两家的字段形态相同但触发条件不同，改其中一家时不要顺手动另一家。

## 2. 输入规范

| 参数名 | 类型 | 必填 | 默认值 | 说明 |
|--------|------|------|--------|------|
| mode | string | 否 | label | `label` 直接执行标注；`check` 只统计标签情况并给建议、不调用模型（仅手工预检用） |
| dataset | string | 是 | - | 数据集名称 / id / 绝对路径。传原始数据集 id 时自动定位或创建其工作副本 |
| provider | string | 是 | deepseek | 用哪个 LLM 标注：`deepseek`（默认，DS V4.1 Flash）或 `doubao`（豆包 Seed 2.1，需在火山方舟开通接入点） |
| model | string | 否 | deepseek-flash | 视觉模型名，可覆盖默认值。不填时按 provider 取默认：deepseek → deepseek-flash（DS4.1f），doubao → doubao-seed-2-1-lite-260915 |
| class_names | string | 是 | - | 类别表，**推荐三段式** `0:xianggu:香菇,1:pinggu:平菇`（`id:名称:提示`）。三个字段作用：**id** = 写入 YOLO 标签的 class_id；**名称**（如 xianggu）= 写入 `data.yaml` 的正式类别名；**提示**（如 香菇）= 仅用于标注时提示视觉大模型，**不写入标签、不写入 yaml**。视觉 LLM 对中文提示的语义映射远好于拼音/英文，强烈建议提示字段用中文。旧格式（`0:蘑菇,1:香菇`、JSON 数组/对象）仍兼容，提示字段默认等于名称。与 `data.yaml` 的 `names` 不一致时以本参数为准 |
| relabel | string | 是 | - | `missing` 只补没有标签的图；`all` 全部重标，被重标图的旧标签先移到 `_backup/labels/<时间戳>/` |
| max_boxes | int | 否 | 20 | 单张图最多输出多少个框 |
| limit | int | 否 | 100 | 单次最多处理多少张，配合重复调用做断点续跑 |
| concurrency | int | 否 | 4 | 并发调用视觉模型的张数（1-8）。单张要几十秒，串行会撞平台 300s 的调用上限 |
| time_budget_sec | int | 否 | 0 | 本轮最多跑多少秒；0 表示不限时（任务层没有 Agent 那个 300s 上限），填正数则到点停止并返回已完成部分 |

### 2.1 已移除的参数

旧会话、旧提示词里可能还带着这两个参数，工具会忽略它们，不报错也不生效：

| 旧参数 | 原用途 | 现在怎么办 |
|---|---|---|
| `req` | 检测目标描述（如 `"person, car"`），作为提示词传给视觉模型 | 用 `class_names` 三段式的「提示」字段：`0:person:行人,1:car:汽车` |
| `output_dataset` | 标注完成后新建一个数据集，用它命名 | 不再新建数据集。标注直接写回源数据集的 `<源id>--work` 工作副本，原数据集只读 |

## 3. 输出规范

### 3.1 标准输出字段

| 字段 | 类型 | 说明 |
|------|------|------|
| status | string | `success` 或 `failed` |
| message | string | 处理张数、成功/失败、未知类别框数量、备份位置 |
| output_format | string | `check` 为 `text`；`label` 为 `task`（任务卡轮询进度，完成后回传统计与预览图） |
| data | dict | 详见 3.2 |

### 3.2 data 字段

| 字段 | 类型 | 说明 |
|------|------|------|
| dataset_id | string | 工作副本的数据集 id（`<源id>--work`） |
| data_path | string | 工作副本目录绝对路径 |
| total / labeled / empty / pending | int | 总图数、有标签、空标签、待标注（仅 check） |
| annotated / failed | int | 本次成功写入的图片数与失败数 |
| unknown_class_boxes | int | 模型给出的框里类别不在类别表中的数量 |
| backup_dir | string | `relabel=all` 时旧标签的备份目录 |
| preview_dir | string | 带框预览目录（工作副本内 `_previews/<run_id>/`） |
| report_path | string | 本次标注记录 |
| image_path | string | 首张带框预览图（仅 label） |

### 3.3 产物位置

```
<USER_HOME>/data/datasets/<源id>--work/
├── images/                     # 不动
├── labels/                     # 原地写入/覆盖
├── _previews/<run_id>/         # 带框预览图，留在数据集内部
├── _backup/labels/<时间戳>/    # 仅 relabel=all 时产生
└── _reports/<run_id>.json

所有 `_` 开头的目录都会被扫描跳过，所以预览图既跟着数据集走，也不会被当成训练样本。
```

## 4. 依赖环境

| 依赖 | 版本 | 用途 |
|------|------|------|
| Pillow | 13.0.0 | 读取图片、缩放编码、绘制预览框 |
| PyYAML | 6.0.2 | 读取 data.yaml 的类别名 |

不装 torch/ultralytics：本地模型推理由 `yolo-infer` 负责。

## 5. 运行机制

### 5.1 执行流程

1. 解析 `dataset`（名 / id / 绝对路径，带归属过滤），定位或创建工作副本。
2. 扫描副本，按「同目录 → 同级 labels/ → images 同级 labels/ → 根 labels/」找标签，统计有标签 / 空标签 / 待标注。
3. `mode=check`（手工预检）：返回统计与建议，不调用模型、不写标签。
4. `mode=label`（默认）：校验通过后不在此进程执行，而是组装任务信封交给任务层；真正的跑批在 worker 里由 `annotate_cli.py` 加载本工具并调用同一套逻辑，进度写 `progress.json`，结果写 `result.json`。
   - 确定类别表：`class_names` 优先；与 `data.yaml` 的 `names` 合并，`class_names` 为准。
   - 确定范围：`relabel=missing` 只处理没有标签的图；`relabel=all` 处理全部图，并把**本次要处理的那批图**的旧标签移到 `_backup/labels/<时间戳>/`。
   - 逐张调用视觉模型出框；提示词里逐类枚举，模型只能从给定类别里选。
   - 标签原子写入（临时文件 + `os.replace`）。
   - 每张成功标注的图都生成带框预览，写到工作副本 `_previews/<run_id>/`（`_` 前缀目录会被所有扫描跳过）。
5. 写标注记录，返回统计。

### 5.2 错误处理

- 缺少 `dataset` / 数据集无权访问 → failed。
- `class_names` 为空且 `data.yaml` 没有 `names` → failed，`"缺少类别表"`，不自动编号。
- `relabel` 不是 `missing` / `all` → failed。
- 视觉模型输出的未知类名占比超过 50% → failed（大概率类别表给错），已写入的标签保留。
- 单张失败记入 `failures` 继续，不中断整批。
- `relabel=missing` 且全部图都已有标签 → 返回 `success`，`annotated=0`，提示改用 `relabel=all`。

### 5.3 断点续跑

- `limit` 默认 100：一次只处理 N 张，下次调用自动跳过已标注的（`relabel=missing` 天然幂等）。
- `relabel=all` 分批时每批都会重新取全部图片的前 N 张，建议一次给足 `limit`。

### 5.4 进度与并发契约

- 任务 metadata 显式声明 `progress_path`（`annotate_runs/<秒>-<run_id>/progress.json`），与 CLI 写入位置一致；`run_id` 由命令 `--run-id` 传给 CLI，每帧进度都带上它，任务卡据此忽略上一轮遗留的帧。
- 预览目录 `_previews/<run_id>/` 与报告 `_reports/<run_id>.json` 用同一后缀，同秒两次提交不会互相覆盖；完成钩子从 `result.json` 的 `preview_dir` 取预览，不按固定目录名查找。
- 完成态产物区走通用协议 `result_title` / `result_panels`；产物登记失败会留日志并在卡片标题标注「部分产物未登记」。
- 进度帧 `run_id` 不匹配时提示为通用文案（「进度文件属于另一次任务」），不写死业务词。

## 6. 版本历史

| 版本 | 日期 | 变更 |
|------|------|------|
| 0.6.0 | 2026-12-03 | 合并 `llm-dataset-annotator`（原「豆包视觉批量标框」），两个条目收敛为一个；`provider` 改为必填、由 Agent 询问用户，默认 DeepSeek V4.1 Flash，可选豆包 Seed 2.1；关闭思考参数按 provider 分键存放 |
| 0.5.0 | 2026-12-02 | 类别表改三段式 `id:名称:提示`；清洗阈值调松 |
| 0.4.0 | 2026-11-26 | 改为并发调用（默认 4）并加时间预算（默认 240s），到点返回已完成部分，避免撞上平台 300s 调用上限 |
| 0.3.2 | 2026-11-26 | 移除 `method`/`conf` 与本地 pt 推理分支（与 `yolo-engine` 的 detect 重复）；参数前置为必填，避免 Agent 两段式死循环 |
| 0.3.1 | 2026-11-26 | method/class_names/relabel 改为必填，mode 默认 label |
| 0.3.0 | 2026-11-26 | 改为原地写入工作副本；check/label 两段式；支持 pt 与 vlm；类别表校验；预览移出数据集 |
| 0.1.0 | 2026-11-23 | 初始版本：豆包视觉批量标框，新建数据集 |
