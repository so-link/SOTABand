---
id: image-quality-cleaner
name: 图像数据集清洗
version: 0.2.0
type: script
language: python
status: active
created: 2026-11-20
updated: 2026-11-26
---

# 图像数据清洗

## 1. 功能概述

对已注册的图片数据集做规则化质量清洗。所有操作都在**工作副本**（`<源数据集id>--work`）上进行，原始数据集全程只读。

清洗按规则判出质量低下的图片，把它们**连同同名标签一起移动**到副本内的 `_excluded/rejected/`，并写入 `restore.json` 记录原位置，因此剔除是可还原的，不是删除。

支持三种目录形态的输入（平铺 / `images/`+`labels/` / 已划分的 `train|valid|test`），输出统一收敛为 `images/` + `labels/` + `data.yaml`。

## 2. 输入规范

| 参数名 | 类型 | 必填 | 默认值 | 说明 |
|--------|------|------|--------|------|
| mode | string | 否 | clean | `check` 只出预检报告不改文件；`clean` 真正执行清洗；`restore` 按 restore.json 把剔除的图移回原位 |
| dataset | string | 是 | - | 数据集名称 / id / 绝对路径。传原始数据集 id 时会自动定位或创建其工作副本；传 `xxx--work` 则直接在副本上操作 |
| min_size | int | 否 | 64 | 图片短边下限（像素），小于该值剔除；自动钳制到 16–4096 |
| min_brightness | float | 否 | 35 | 灰度亮度均值下限，低于判为过暗剔除 |
| max_brightness | float | 否 | 215 | 灰度亮度均值上限，高于判为过亮剔除 |
| min_contrast | float | 否 | 12 | 灰度标准差下限，低于判为纯色/低信息量剔除（12~20 多为正常图，勿调高） |
| min_edge | float | 否 | 3 | FIND_EDGES 边缘强度均值下限，低于判为模糊剔除（3~6 多为边缘少的清晰图，勿调高） |
| dedupe | bool | 否 | true | 按文件字节 sha256 精确去重，保留先出现的那张；`false`/`0`/`no` 关闭 |
| normalize_exif | bool | 否 | true | 仅当存在 EXIF 旋转标记时才重存；无旋转标记的图片一个字节都不改写 |

### 2.1 已移除的参数

旧会话、旧提示词里可能还带着这两个参数，工具会忽略它们，不报错也不生效：

| 旧参数 | 原用途 | 现在怎么办 |
|---|---|---|
| `output_dataset` | 清洗完成后新建一个数据集，用它命名 | 不再新建数据集。清洗直接作用在源数据集的 `<源id>--work` 工作副本上，原数据集只读 |
| `max_edge` | 最长边超过该值就等比缩小（0 = 不缩放） | 移除。缩放会改写图片字节，和"剔除可还原"冲突——`restore.json` 移回来的就不是原图了。需要统一输入尺寸时用训练侧的 `imgsz` |

## 3. 输出规范

### 3.1 标准输出字段

| 字段 | 类型 | 说明 |
|------|------|------|
| status | string | `success` 或 `failed` |
| message | string | 结果说明，含保留/剔除数量与各规则命中数 |
| output_format | string | `clean` 为 `image`；`check` / `restore` 为 `text` |
| data | dict | 详见 3.2 |

### 3.2 data 字段

| 字段 | 类型 | 说明 |
|------|------|------|
| dataset_id | string | 工作副本的数据集 id（`<源id>--work`） |
| data_path | string | 工作副本目录绝对路径 |
| report_path | string | `clean` 为副本内 `_reports/clean_report.json`；`check` 为用户目录 `data/reports/clean_check_*.json` |
| excluded_path | string | `clean` 时给出 `_excluded/rejected` 绝对路径 |
| total / kept / rejected | int | 输入 / 保留 / 剔除数量 |
| states | dict | 有标签 / 空标签 / 无标签三个计数 |
| by_rule | dict | 各剔除规则命中数量 |
| label_count | int | 保留的图片中带有标签文件的数量 |
| image_path | string | 第一张保留图片路径（仅 `clean`） |
| restored / skipped | int / list | 还原数量与跳过原因（仅 `restore`） |

### 3.3 产物目录结构

```
<USER_HOME>/data/datasets/<源id>--work/
├── data.yaml                     # path + nc + names（能被外部 YOLO 工具直接读）
├── images/                       # 保留的图片
├── labels/                       # 与图片同 stem 的标签
├── meta/work.json                # 记录来自哪个数据集、创建时间、硬链接/复制统计
├── _excluded/rejected/
│   ├── images/                   # 被剔除的图片
│   ├── labels/                   # 与被剔除图片同 stem 的标签
│   └── ../restore.json           # 每张的原位置与被哪条规则命中
└── _reports/clean_report.json    # 规则快照 + 逐张剔除原因 + 标签告警
```

## 4. 依赖环境

| 依赖 | 版本 | 用途 |
|------|------|------|
| Pillow | 13.0.0 | 图像读取、EXIF 归一、灰度统计、边缘检测 |
| PyYAML | 6.0.2 | 读取源数据集 data.yaml 的 nc/names（读不到则写出的 data.yaml 不含类别名） |

不调用外部 LLM，端点与密钥不经工具进程；清洗规则为确定性规则，无随机性。

## 5. 运行机制

### 5.1 执行流程

1. 解析 `dataset`：依次按名称、id 匹配（平台 API 内部已做归属过滤），仍然匹配不到且传入的是绝对路径时，按 `data_path` 反查注册表；取不到即 failed，不猜。
2. `mode=check`：直接扫源数据集出预检报告，**不创建副本、不改任何文件**。
3. `mode=clean` / `restore`：定位工作副本 `<源id>--work`：不存在则创建（只拷 `images/` 与 `labels/`，同盘优先硬链接、失败回退复制，写完 `meta/work.json` 才视为完成），随后注册为独立数据集。
4. 扫描副本：先定位图片（根目录 → `images/` → `train|valid|test/images/` → 兜底递归），再按四个候选位置找标签（同目录 → 同级 `labels/` → 根 `labels/` → 根平铺）；跳过所有以 `_` 开头的目录。
5. 逐张判定：尺寸 → 亮度 → 对比度 → 边缘强度 → sha256 去重；标签越界 / 宽高为 0 只告警，不删图。
6. 命中规则：图片与同 stem 标签一起 `os.replace` 到 `_excluded/rejected/`，并把原位置追加进 `restore.json`（每 25 条落盘一次）。
7. 写 `_reports/clean_report.json`。
8. `mode=restore`：按 `restore.json` 逐条移回；目标位置已被占用则跳过并记原因。

### 5.2 错误处理

- 缺少 `dataset` → failed，`"缺少参数 dataset（数据集名 / id / 绝对路径）"`。
- 数据集不存在、路径不属于当前用户、目录里没有图片 → failed，消息说明具体缺什么。
- 全部图片未通过清洗 → failed，但 `_excluded/` 与报告仍写出。
- 副本已建好但注册失败 → failed 并给出注册异常原因。
- 单张图片读取异常 → 记入 `rejected`（规则 `unreadable`）并继续，不中断整批。
- `mode=restore` 时 `restore.json` 为空 → failed，`"没有可还原的记录"`。

### 5.3 幂等与重跑

- 副本以 `meta/work.json` 作为完成标记：标记存在时不再从源补齐文件，避免把已剔除的图重新拷回来。
- 同一数据集连续跑两次 `clean`，第二次剔除数应为 0。
- `restore` 后再次 `clean`，会再次剔除同一批图（规则未变），行为可预测。

## 6. 版本历史

| 版本 | 日期 | 变更 |
|------|------|------|
| 0.2.0 | 2026-11-26 | 改为工作副本模型；三种目录形态读取；剔除改为移动进 `_excluded/` 并可 restore；不再重编号/重编码；新增 check 预检 |
| 0.1.0 | 2026-11-20 | 初始版本：规则化清洗、标签同步、清洗报告、新建数据集 |
