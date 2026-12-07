---
id: dataset-prepare
name: 训练集准备
version: 0.5.0
type: script
language: python
status: active
created: 2026-11-26
---

# 训练集准备（体检 + YAML + 划分）

## 1. 功能概述

把一份目标检测数据集按比例切成 `train / valid / test` 三个子集，并写出 `data.yaml`，使其可以直接交给 Ultralytics 训练。**体检、写 YAML、划分是同一个工具**，一次调用完成。

执行顺序是「先只读体检，再动文件」：yaml 结构、子集路径、标签行格式、类别 id 连续性、跨子集重复、孤儿标签、损坏图片、失效缓存都会先查一遍。体检判定为 `blocked` 时直接失败，**数据集一个字节都不会被移动或改写**；`warn` 则继续，问题写进报告。

只处理通过审核的样本：`_pending_review/`（审核不通过被移出的）与 `_previews/`（带框图）都以 `_` 开头，扫描时整目录跳过，不会进入训练。

工具会先从标签里统计实际用到几个类别，再确定类别名：优先用参数 `names`，其次用现有 `data.yaml` 的 `names`；两处都缺时直接失败，并在消息里列出缺哪几个 id、给出 `names=0:xx,1:yy` 的写法，等用户确认类别名后再调一次即可。不会自动编号。

所有操作都在**工作副本**（`<源数据集id>--work`）上进行，原始数据集全程只读。划分采用**移动**而不是复制（同盘改名级别操作），因此不额外占用磁盘。

已划分过的数据集可以重复划分：工具会先把 `train/valid/test` 里的文件全部收回 `images/`、`labels/`，打乱后重新切分，所以重跑是安全的。

## 2. 输入规范

| 参数名 | 类型 | 必填 | 默认值 | 说明 |
|--------|------|------|--------|------|
| dataset | string | 是 | - | 数据集名称 / id / 绝对路径。传原始数据集 id 时会自动定位或创建其工作副本；传 `xxx--work` 则直接在副本上操作 |
| ratios | string | 是 | - | 划分比例，**必须先与用户确认**。用 `/` 或 `:` 或 `,` 分隔，如 `0.7/0.2/0.1`；两段表示 `train/valid`，三段表示 `train/valid/test`；每段必须大于 0，内部会归一化 |
| seed | int | 否 | 42 | 打乱用的随机种子，相同种子 + 相同文件集合得到相同划分 |
| names | string | 否 | - | 类别表，`0:枸杞,1:白果` 或顺序写 `枸杞,白果`。只在 data.yaml 缺类别名、或要覆盖时使用；缺信息时工具会返回需要确认的具体 id |

## 3. 输出规范

### 3.1 标准输出字段

| 字段 | 类型 | 说明 |
|------|------|------|
| status | string | `success` 或 `failed` |
| message | string | 各子集数量、跳过数量、告警数量 |
| output_format | string | `task`（划分是长任务，同步阶段只做只读校验并提交任务信封） |
| data | dict | 含 `task_request`（任务信封）与 `out_dir`；划分结果在任务完成后由 `prepare_runs/<秒>-<run_id>/result.json` 提供，结构见 3.2 |

### 3.2 data 字段

| 字段 | 类型 | 说明 |
|------|------|------|
| columns / rows | list | 子集、图片数、标签数三列 |
| dataset_id | string | 工作副本的数据集 id |
| data_path | string | 工作副本目录绝对路径 |
| yaml_path | string | 改写后的 `data.yaml` 路径 |
| report_path | string | `_reports/split_report.json` |
| counts | dict | 各子集的图片数量 |
| names | dict | 本次写入 `data.yaml` 的类别表 |
| names_source | string | 类别名来源：`参数` 或 `data.yaml` |
| skipped | int | 因为没有配套标签而被跳过的图片数量 |
| invalid | int | 标签行格式不合法或图片无法读取而被排除的图片数量 |
| verdict | string | 体检结论：`ok` / `warn` / `blocked` |
| issues | list | 体检问题清单，每项含 `level`（block/warn/info）、`code`、`message` |
| check_path | string | `_reports/dataset_check.json`，完整体检报告 |
| retired_cache | int | 被改名作废的 `*.cache` 数量（不删除，改成 `.stale`） |
| warnings | list | 类别在 train 中 0 实例、子集过小、类别无实例等告警 |

### 3.3 产物目录结构

```
<USER_HOME>/data/datasets/<源id>--work/
├── data.yaml                 # path / train / valid / test / nc / names
├── images/                   # 划分后只剩未被采用的图（如格式不合法）
├── labels/
├── train/images/  train/labels/
├── valid/images/  valid/labels/
├── test/images/   test/labels/     # ratios 只有两段时不生成
├── _pending_review/          # 审核不通过移出的图与标签，不参与划分
├── _previews/                # 带框图，不参与划分
└── _reports/
    ├── dataset_check.json    # 体检报告（issues / verdict / stats）
    └── split_report.json     # 划分报告（含体检结论、排除清单）
```

`data.yaml` 形如：

```yaml
path: /abs/path/to/<源id>--work
train: train/images
val: valid/images
test: test/images
nc: 2
names:
  0: "Mushroom"
  1: "Agaricus_bisporus"
```

外部 YOLO 工具（LabelImg / Roboflow / Ultralytics 官方脚本）可直接消费该目录。

## 4. 依赖环境

| 依赖 | 版本 | 用途 |
|------|------|------|
| PyYAML | 6.0.2 | 读取源数据集 data.yaml 的 nc/names |
| Pillow | 13.0.0 | 只读打开图片头部，识别 0 字节/损坏文件 |

不调用外部模型，不做整图解码（Pillow 只读头部取尺寸），速度快。

## 5. 运行机制

### 5.1 执行流程

划分是**长任务**：工具进程（同步）只做「必须先问用户才能继续」的只读校验并提交任务信封，真正的写盘全部在任务子进程（`prepare_cli.py`）里完成，因此不会撞 Agent 的 300s 工具上限。

**同步阶段（只读，零写盘）**

1. 解析 `dataset`：名称 / id / 绝对路径，均按当前用户归属过滤；取不到即 failed，不猜。
2. 校验 `ratios` 段数与取值；解析 `seed`。
3. 判定统计范围：工作副本已建好（`meta/work.json` 存在）就按副本统计，否则按源数据集统计——副本可能已被清洗剔除过图，按源统计会高估数量与类别。
4. 扫描并配对（跳过所有 `_` 开头目录），校验标签与图片头部，统计实际用到的类别 id，按「参数 `names` → `data.yaml` 的 `names`」取值。**取不到就同步 failed**，消息里写明缺哪几个 id 及示例写法，等用户确认类别名后再调一次。
5. 组装任务信封（`kind=dataset-prepare`）返回，`metadata` 带 `progress_path` / `result_path` / `run_id`；`command` 用工具自己的 `.venv` 解释器跑 `prepare_cli.py`。

**异步阶段（任务子进程，全部写盘）**

6. 定位工作副本 `<源id>--work`：不存在则创建（只拷 `images/` 与 `labels/`，同盘优先硬链接、失败回退复制，写完 `meta/work.json` 才视为完成），随后注册为独立数据集。
7. **只读阶段开始**（此后任何失败都不改文件）：扫描并配对（跳过所有 `_` 开头目录）：图片与同 stem 的标签。
8. 校验每个标签：必须 5 列、类别为非负整数、坐标在 `[0,1]`、宽高大于 0；再只读打开图片头部，0 字节或损坏的排除。不合格的整对排除并在报告里列出 stem 与原因；没有配套标签的图片跳过并计数。
9. 统计可用标签里实际用到的类别 id，必须能连续成 `0..N-1`；再按「参数 `names` → `data.yaml` 的 `names`」取值。
10. 跑只读体检：yaml 是否存在/可解析、`nc` 与 `names` 是否一致、`train`/`val` 路径是否存在、子集是否为空、同一张图是否跨子集重复（同名或同 inode）、孤儿标签、失效缓存。报告写 `_reports/dataset_check.json`。
11. 体检 `blocked` → failed，消息带首个阻断原因，**文件保持原样**；`warn` → 继续，告警并入报告。
12. **只读阶段结束**：若已存在 `train/valid/test` 目录，把其中的图片与标签全部收回 `images/`、`labels/`（同名冲突加 `__N` 序号）。
13. 重新扫描配对，用 `seed` 打乱，按用户给定比例分配数量；保证 `train` 与 `valid` 各至少 1 对，总数等于可用对数。
14. 逐对移动图片与标签到对应子集目录（图与标签必须成对移动，不会出现图走标签留）；每 25 对写一帧进度到 `progress.json`，每帧带本轮 `run_id`。
15. 写出 `data.yaml`：`path` 指向副本绝对路径，键为 `train` / `val` / `test`（目录名保持 `valid`），`nc` 取类别数，`names` 为确认后的类别表。
16. 把残留的 `*.cache` 改名为 `*.cache.stale` 作废（不删除），避免 Ultralytics 读到旧的标注缓存。
17. 统计每个子集的类别实例数，写 `_reports/split_report.json`（含体检结论与排除清单），并把结果写进任务的 `result.json`。

任务完成钩子（`kind=dataset-prepare`）读 `result.json`，把子集计数压成 `result_metrics` 供任务卡产物区渲染。

### 5.2 错误处理

- 缺少 `dataset` → failed，`"缺少参数 dataset（数据集名 / id / 绝对路径）"`。
- 数据集不存在或不属于当前用户 → failed，消息说明具体缺什么。
- 缺少 `ratios` → failed，提示先与用户确认比例，并给出 `0.7/0.2/0.1` 示例。
- 标签用了类别 id，但 `data.yaml` 与 `names` 参数都没给全 → failed，消息列出缺的 id 与写法示例。
- 标签类别 id 不连续（如只有 0 和 2）→ failed，要求先修正标签。
- 只读体检 `blocked`（yaml 损坏、`nc` 与 `names` 不符、跨子集泄漏、孤儿标签等）→ failed，`"体检不通过，未改动任何文件：…"`。
- 可用对数少于 2 → failed，`"可用样本只有 N 对，无法划分"`。
- 没有任何图标签对可用 → failed，分别报告无标签张数与格式不合法张数。
- `ratios` 段数不是 2 或 3、含 0 或负数、无法解析 → failed，消息给出示例。

### 5.3 幂等与重跑

- 同一 `seed` + 同一文件集合 → 划分结果完全一致。
- 重跑会先收回再重分，不会出现「第二次划分只在 train 里打转」的问题。
- 划分是移动操作，`images/` 会被清空（只剩跳过项）；原始数据集始终完整，可随时重建副本。

## 6. 版本历史

| 版本 | 日期 | 变更 |
|------|------|------|
| 0.1.0 | 2026-11-26 | 初始版本：按比例划分、改写 data.yaml、重复划分自动收回、无标签样本跳过并报告 |
| 0.2.0 | 2026-11-26 | `ratios` 改必填（强制先问比例）；新增 `names` 与类别名缺失时的追问；划分前校验标签行格式；只处理通过审核的样本 |
| 0.3.0 | 2026-11-27 | 改名 dataset-prepare；yaml 的验证集键改为 Ultralytics 认可的 `val`；计划合并数据集体检（结构、泄漏、标签格式） |
| 0.4.0 | 2026-11-27 | 合并数据集体检（yaml/子集/泄漏/孤儿标签/损坏图片/缓存）；体检先于任何文件操作，blocked 时不动文件；坏图与坏标签排除；缓存改名作废 |
| 0.5.0 | 2026-12-04 | 长任务化：同步阶段只做只读校验并提交任务信封（`output_format` 由 `table` 改为 `task`），建副本/体检/划分全部移到 `prepare_cli.py`；新增 `dataset-prepare` 完成钩子回传 `result_metrics`；进度帧带 `run_id`；移除同步规模上限（原 5000 张 / 2GiB 预检） |
