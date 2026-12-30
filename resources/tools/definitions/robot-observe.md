---
id: robot-observe
name: 机器狗只读观测
version: 0.1.0
type: function
language: python
status: active
created: 2026-12-16
updated: 2026-12-23
---

# 机器狗只读观测

## 1. 功能概述

只读查询机器狗网关当前状态，不发任何控制报文、不改变设备状态。对应企业《机器狗智能体工具ToolSchema规范(1).md》的 R0（只读类）工具与《机器狗设备能力与智能体工具接口清单(1).md》的本地只读接口。

四个模式：

- **能力查询（capabilities）**：读取设备实时能力与在线状态，供后续动作做能力门控。
- **视频流状态（streams）**：读取网关本地视频流 `/api/local-streams` 的当前状态（本机当前只有通道 0 本体、2 HM 可见光、3 HM 红外；无 K40T 通道 1）。
- **算法结果（ai_results）**：按编号读取单条识别结果并把图片解码落盘；或读取结果列表元数据。
- **媒体列表（media_files）**：分页查询媒体库文件与上传状态。

所有查询同步返回，完成判定为 `evidence=gateway`（本地 HTTP 只读查询）。

参数边界统一由动作适配层 `resources/tools/_robot/actions.py` 校验（`ai_results`：`result_id` 必须是字符串、`limit` 为 1–200 整数、`model_id`/`task_id`/`route_task_id` 必须是字符串；`media_files`：`page` 必须是正整数、`page_size` 为 1–200 的正整数（本地上限；企业媒体库文档只写了默认 20 条，未给上限）、`task_id`/`request_id` 必须是字符串）；被参数边界拒绝时返回 `REJECTED` + `INVALID_PARAMS`，回执 `data` 带 `reason=invalid_params` 与结构化 `detail`（字段、当前值、期望范围）。`capabilities` / `streams` 无参数。

只读接口的 HTTP 非 200、非 JSON/非对象响应按状态码映射为失败（如 401/403 → `PRECONDITION_FAILED`、429 → `RATE_LIMITED`、503 → `NOT_ONLINE`、504 → `TIMEOUT`），不再把错误响应当成“成功空数据”；网关错误体里的 `detail`/`message`/`error` 会尽量带入消息。响应是 JSON 对象但缺少该动作预期的关键字段（如 `streams`/`items`/`results`）时同样按 `PRECONDITION_FAILED` 拒绝，不返回成功空数据。入口出现不属于当前模式的未知参数名时直接返回 `failed`（消息含「未知参数」），不静默忽略。

## 2. 模式定义

### 模式 1：能力查询（capabilities）

- 模式标识：capabilities
- 描述：读取 `/api/status`，返回设备序列号、已声明控制动作、已声明云台通道、HM 双光谱扩展是否启用、在线状态与获取时间。

#### 输入规范

| 参数名 | 类型 | 必填 | 默认值 | 说明 |
|--------|------|------|--------|------|

#### 输出规范

`data.text` 解析后是 14 字段统一工具回执（`ToolResult`），其中 `data` 字段：

| 字段 | 类型 | 说明 |
|------|------|------|
| sn | string | 设备序列号，缺失为 null |
| control_actions | list | 设备声明的公共控制动作列表 |
| core_actions | list | 核心动作列表（真机状态只有 `capabilities.core.control_actions`，与 control_actions 同源） |
| extensions | object | 设备声明的扩展能力（`capabilities.extensions`） |
| verified_flags | object | 验证标记；真机状态接口没有该字段时返回空对象，不编造验证结论 |
| ptz_channels | list | 设备声明的云台通道编号列表（如 2、3） |
| hmtd_enabled | bool | HM 双光谱扩展是否启用/声明 |
| online | bool | 设备是否在线 |
| fetched_at | int | 本次读取时间（Unix 毫秒） |

#### 处理过程

1. 校验模式标识。
2. 读取网关配置与令牌值，向网关发 `GET /api/status`。
3. 解析能力与在线状态；字段缺失时降级为空列表/false，不编造。
4. 组装 `ToolResult`，写入本地结果表与审计表。
5. 返回外层工具协议结构，`data.text` 为回执 JSON。

### 模式 2：视频流状态（streams）

- 模式标识：streams
- 描述：读取 `/api/local-streams`，返回服务状态与网关实际声明的本地视频流列表（本机当前为通道 0 本体、2 HM 可见光、3 HM 红外；无 K40T 通道 1，不硬编码 4 路）。

#### 输入规范

| 参数名 | 类型 | 必填 | 默认值 | 说明 |
|--------|------|------|--------|------|

#### 输出规范

`data` 字段：

| 字段 | 类型 | 说明 |
|------|------|------|
| server | object/string | 视频流服务状态，原样透传网关返回值 |
| streams | list | 每路含 channel、name、stream_id、state、rtsp_url、rtmp_url、error、source（ToolSchema T-05） |
| scope | string | 网关返回的 scope（真机为 `loopback`；字段存在时才输出） |
| error | string/null | 网关返回的顶层 error（字段存在时才输出） |

#### 处理过程

1. 校验模式标识。
2. 向网关发 `GET /api/local-streams`。
3. 按 ToolSchema T-05 输出字段透传，不生成任何画面。
4. 组装 `ToolResult` 并落库审计。

### 模式 3：算法结果（ai_results）

- 模式标识：ai_results
- 描述：给 `result_id` 时读取单条算法结果并把图片 Base64 解码落到用户目录；不给 `result_id` 时读取结果列表元数据（最多 `limit` 条，不带图片 Base64）。

#### 输入规范

| 参数名 | 类型 | 必填 | 默认值 | 说明 |
|--------|------|------|--------|------|
| result_id | string | 否 | - | 算法结果编号；给定时返回单条含本地图片路径 |
| model_id | string | 否 | - | 按模型编号过滤（ToolSchema T-08） |
| task_id | string | 否 | - | 按算法实例编号过滤（ToolSchema T-08） |
| route_task_id | string | 否 | - | 按业务路线任务编号过滤（ToolSchema T-08） |
| limit | int | 否 | 10 | 列表模式最多返回条数，范围 1–200 |

#### 输出规范

单条时 `data` 字段：

| 字段 | 类型 | 说明 |
|------|------|------|
| result_id | string | 算法结果编号 |
| task_id | string | 算法实例编号 |
| model_id | string | 模型编号 |
| model_version | string | 模型版本（真机 AI 结果返回；缺失为 null） |
| frame_timestamp | int | 算法读帧时间（Unix 毫秒） |
| detections | list | 识别框列表（类别、置信度、bbox） |
| pose | object | 结果附带位姿；位姿无效时 `valid=false`，坐标不得当真实原点 |
| ptz | object | 结果附带云台角度（水平 p、俯仰 t、变倍 z） |
| image_path | string | 图片解码落盘后的绝对路径（不返回 Base64） |
| synthetic | bool | 是否为合成数据；该字段固定输出，网关未提供合成标记时为 false |

列表时 `data` 字段：

| 字段 | 类型 | 说明 |
|------|------|------|
| count | int | 网关返回的总数（缺失时用返回条数） |
| results | list | 元数据列表，每项含 result_id、task_id、model_id、model_version（存在时）、detections、pose、ptz、frame_timestamp，不含图片 Base64 |

#### 处理过程

1. 校验模式标识与 `result_id` / `model_id` / `task_id` / `route_task_id` / `limit`。
2. 给定 `result_id`：调用 `GET /api/ai/results/{result_id}`，校验图片为 JPEG/PNG 头后写入用户目录 `data/robot/observe/`，返回路径与检测/位姿/云台字段。
3. 未给 `result_id`：调用 `GET /api/ai/results`（带填写的过滤参数），过滤掉图片字段并按 `limit` 截取；真机不带筛选只返回 `groups` 且 `results` 为空时，按分组再查并拼接，调用方传入的过滤条件（`model_id`/`task_id`/`route_task_id` 等）继续生效（只查匹配分组并原样带给网关）。分组回退总预算 20 秒：超预算停止继续查询并加 `ai_groups_budget_exhausted` 警告；若所有已尝试分组查询都失败且无任何结果，按最后错误返回失败（超预算为 `TIMEOUT`、`retryable=true`），不冒充成功空列表。
4. 结果写入本地结果表与审计表。

### 模式 4：媒体列表（media_files）

- 模式标识：media_files
- 描述：分页查询 `/api/media-library`，返回文件列表与任务归属。

#### 输入规范

| 参数名 | 类型 | 必填 | 默认值 | 说明 |
|--------|------|------|--------|------|
| page | int | 否 | 1 | 页码，从 1 开始 |
| page_size | int | 否 | 20 | 每页数量，1–200（本地上限） |
| task_id | string | 否 | - | 按任务编号过滤（ToolSchema T-10）；留空不过滤 |
| request_id | string | 否 | - | 按采集请求编号过滤；留空不过滤 |

#### 输出规范

`data` 字段：

| 字段 | 类型 | 说明 |
|------|------|------|
| total | int | 文件总数 |
| files | list | 每项含 file_name、type、camera、state、task_id、created_at、size_bytes（ToolSchema T-10），并补充真机文件编号 `file_id`（取自网关 `id`）、`upload_state`、`request_id`；测试媒体带 `synthetic` 标记时原样附带 |

#### 处理过程

1. 校验模式标识与分页/过滤参数。
2. 向网关发 `GET /api/media-library`，仅透传填写的过滤参数。
3. 保留 ToolSchema T-10 字段，并附加真机返回的 `file_id`（`id`）/`upload_state`/`request_id`（及测试媒体的 `synthetic` 标记），组装 `ToolResult` 并落库审计。

## 3. 输出规范

所有模式统一外层返回：

```json
{
  "status": "success",
  "output_format": "text",
  "message": "只读查询完成：capabilities",
  "data": {"text": "<ToolResult JSON 字符串>"}
}
```

- 外层 `status` 与内层回执联动：仅当内层 `ToolResult` 满足 `phase=SUCCEEDED` 且 `code=OK` 时为 `success`，其余配置缺失、网关异常/鉴权失败或参数拒绝均返回 `failed`（错误细节在 `data.text` 回执的 `phase/code/message`）。
- `data.text` 解析后是 14 字段 `ToolResult`（request_id、mission_id、step_id、tool、phase、final、code、message、evidence、observed_at、data、quality、retryable、warnings）。
- 只读查询成功时 `phase=SUCCEEDED`、`final=true`、`code=OK`、`evidence=gateway`。
- `mission_id` 由适配层生成占位编号，`warnings` 含 `mission_placeholder`。
- 不返回令牌、下载链接、图片 Base64。

## 4. 依赖环境

| 依赖 | 版本 | 用途 |
|------|------|------|
| Python | >=3.11 | 运行环境 |
| requests | >=2.31 | 模板头引入；经 `_robot.local_http` 发本地 HTTP |
| 标准库 | 内置 | JSON、路径、时间 |

- 网关地址与令牌从项目根 `.env.robot.local` 的 `ROBOT_GATEWAY_URL` / `ROBOT_TOKEN` 读取（工具每次调用直接读文件，不读进程环境变量）；未配置时直接报错，不默认连任何网关。只读观测仅走本地 HTTP，不启用 HM 云台遥测只读 WebSocket 叠加（`hmtd_ws=False`），也不依赖 `websocket-client`。
- 配置模板：`resources/tools/_robot/.env.robot.local.example`（复制到仓库根为 `.env.robot.local`，已被 `.gitignore` 忽略）：
  ```dotenv
  ROBOT_GATEWAY_URL=http://127.0.0.1:8088
  ROBOT_TOKEN=<网关令牌值>
  ```
- 产物落 `SOTABAND_USER_HOME/data/robot/`，不写项目根目录。

## 5. 运行机制

### 5.1 执行流程

1. 读取 `mode`，校验是否为四个模式之一；未知模式返回外层 `failed`。
2. 通过 `_robot.config.load()` 读取网关地址与令牌值；缺失直接报错。
3. 组装上下文（网关客户端、SQLite 存储、能力缓存、占位任务编号）。
4. 按模式调用 `_robot.handlers.dispatch`。
5. 把回执写入本地 `tool_results` 与 `audit` 表。

### 5.2 错误处理

- 参数不合法：`phase=REJECTED`、`code=INVALID_PARAMS`，不发起网关请求。
- 网关不可达/断网：`phase=FAILED`、`code=NOT_ONLINE`（只读可按 `retryable=true` 重试）。
- 能力/鉴权/回执格式异常：`code=PRECONDITION_FAILED`，提示检查令牌或部署位置。
- 算法结果图片缺失、Base64 损坏或过大（解码后超过 32 MiB）：`code=MEDIA_FAILED`，不落盘损坏内容。
- 媒体下载流超过 64 MiB、EXIF 读取超过 4 MiB 上限：下载中止并清理临时文件报 `MEDIA_FAILED`；EXIF 只读文件头部，不整文件读入。

## 6. 版本历史

| 版本 | 日期 | 变更 |
|------|------|------|
| 0.1.0 | 2026-12-16 | 初始版本：能力查询、视频流、算法结果、媒体列表四个只读模式。2026-12-23 修订：网关配置收口到项目根 `.env.robot.local`（`ROBOT_GATEWAY_URL` / `ROBOT_TOKEN`），不读进程环境变量、不经命令行传令牌 |
