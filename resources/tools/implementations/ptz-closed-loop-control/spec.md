---
id: ptz-closed-loop-control
name: 云台控制（验收 / 操作）
version: 0.6.0
type: function
language: python
status: active
created: 2026-12-08
updated: 2026-12-23
---

# 云台控制（验收 / 操作）

## 1. 功能概述

面向当前 Adapter（动作适配库）与企业网关的云台测试工具。已移除旧 `robot-tool-bridge` 接线桥，所有网关交互直接经 `resources/tools/_robot` 共享库完成：读显式指定的网关地址/令牌配置 → 生成 V1.1 报文 → 提交网关本地 HTTP 指令接口 → 轮询回执到终态 → 组装 `ToolResult`（统一工具回执）。

两种模式（未显式指定 `mode` 时默认 `operate`；`test` 需显式指定）：

- **test（全功能测试，需显式指定）**：遍历 HM（海康双光谱云台）通道 2/3（`channels` 默认 `2,3`），每通道覆盖当前 Adapter 支持的动作：能力查询 → 开头复位 → 水平双向 → 俯仰双向 → 停止 → 方向短租约 `ptz_move` → 可见光连续变焦 `ptz_zoom`（仅通道 2）→ 回中 `ptz_center` → 可见光/红外拍照 → 结尾复位。
- **operate（按参数操作，默认模式）**：按参数执行单个动作：云台绝对定位（可跟拍）、方向短租约、连续变焦、回中、停止、拍照、单次测温。

本期范围说明：本机当前只有狗本体相机（本地通道 0）与 HM 双光谱云台（可见光通道 2、红外通道 3）；不存在可用的 K40T 通道 1，不测通道 1。`ptz_move`/`ptz_zoom` 为短租约动作（时长 100–500 毫秒），网关到期自动停，Adapter 结束后自动补发一次 `ptz_stop`，单次有效、禁止无限续发、禁止自动重试；`ptz_center` 回设备初始位置（不是改零位），HM 回执不等于到位，必须读实时位置遥测确认稳定。网关地址与令牌从项目根 `.env.robot.local` 的 `ROBOT_GATEWAY_URL` / `ROBOT_TOKEN` 读取（工具每次调用直接读文件，不读进程环境变量），未配置直接报错，不默认连任何网关。

## 2. 模式定义

### 模式 1：全功能测试（test）

需显式指定 `mode=test` 才执行（默认模式为 `operate`，不会自动跑全量）。按通道依次执行串行动作，每步必须等上一步返回终态后再间隔 1 秒发下一步；任一步失败或未返回终态计入断链，先对该步收尾（补发 `ptz_stop`；运动类步骤再尝试回中复原），然后继续执行后续步骤，不中止整个计划；未声明能力的通道其余步骤跳过、不计断链。测试模式下首次成功回中后的稳定位置记为设备初始基准，后续回中同时要求回到该基准；定位要求遥测 `LIVE`。

#### 输入规范

| 参数名 | 类型 | 必填 | 默认值 | 说明 |
|--------|------|------|--------|------|
| channels | string | 否 | 2,3 | 要测的云台通道，逗号分隔；当前仅支持 2=HM 可见光、3=HM 红外 |
| include_photo | bool | 否 | true | 是否测拍照：通道 2 拍可见光+红外镜头，通道 3 拍红外镜头 |
| dry_run | bool | 否 | false | 只生成计划、不读配置、不下发任何指令（可完全离线运行） |
| progress_token | string | 否 | 工具自生成 | 本次运行的进度标识，仅允许 1–80 位字母/数字/`_`/`-`；实时进度写 `progress-<progress_token>.jsonl`，非法值忽略并自生成 |

#### 输出规范

`data` 字段：

| 字段 | 类型 | 说明 |
|------|------|------|
| mode | string | 本次模式：test / operate |
| chain_ok | bool | 所有计划步骤都拿到终态且证据达标、未发生让渡中止才为 true |
| aborted | bool | 是否因 LOCAL_PRIORITY / CONTROL_OCCUPIED / SUPERSEDED 让渡中止 |
| budget_exhausted | bool | 是否因整轮时间预算（默认 260 秒）耗尽而中止剩余步骤 |
| planned_only | bool | dry_run 时为 true |
| passed / total / broken | int | 通过步数 / 已尝试步数 / 断链步数 |
| planned_total | int | 计划步数（扣除跳过与未声明通道） |
| used_params | object | 本次实际参数（含默认值） |
| steps | list | 每步含 seq、tool_id、params、channel、ability、completion、doc、skipped、attempted、dispatched、finished、phase、final、evidence、code、result |
| reasons | list | 断链原因或提示 |
| tool_audit | object | 审计摘要（policy_decision=per_step_policy_gate；逐项安全门决策见 steps[].policy，被拒步骤见 result.data.policy） |

#### 处理过程

1. 校验 `channels`（只允许 2/3）与开关，生成步骤计划；`dry_run=true` 直接返回计划。
2. 通过 `_robot.config.load()` 读取网关地址与令牌值；缺失直接返回 failed。
3. 对每步组装上下文，调用 `_robot.handlers.dispatch`：云台定位读实时状态快照确认到位（telemetry），回中读新鲜遥测并确认稳定（telemetry），方向短租约/连续变焦到达终态后自动补发 `ptz_stop`（gateway/sdk/telemetry），拍照拿回执 `file_id`（gateway/server），停止按 SAFE 受理即返回（成功时证据为 gateway，完成判定接受 gateway/sdk/telemetry）。
4. 每步记录完整 `ToolResult`；未声明能力的通道标不适用；每步之间固定间隔 1 秒。
5. 汇总报告，链完整返回 success，有断点返回 failed。

### 模式 2：按参数操作（operate）

默认模式：未传 `mode` 时走本模式。按参数执行单个动作，不跑全量。

#### 输入规范

| 参数名 | 类型 | 必填 | 默认值 | 说明 |
|--------|------|------|--------|------|
| channel | int | 否 | 2 | 云台通道：2=HM 可见光，3=HM 红外；仅 position/move/zoom/center/stop 使用，photo/thermal 忽略该参数（报告 used_params 里为 null） |
| action | string | 否 | position | 动作：position / move / zoom / center / stop / photo / thermal |
| pan_deg | float | 否 | - | 水平角（度），范围 0–360 |
| tilt_deg | float | 否 | - | 俯仰角（度），范围 -90–90 |
| zoom | float | 否 | - | 变焦倍率，仅通道 2，范围 1–32 |
| direction | string | 否 | - | 方向：move 用 up/down/left/right（默认 right）；zoom 用 in/out/stop（默认 in） |
| duration_ms | int | 否 | 300 | move/zoom 短租约时长（毫秒），范围 100–500 |
| speed | int | 否 | 20 | move 速度，范围 1–100 |
| camera_channel | int | 否 | 1 | 拍照镜头：1=HM 可见光，2=HM 红外；0 本期禁用（本机无 K40T） |
| type | string | 否 | - | action=thermal 时必填：point=点测温，region=区域测温 |
| points | list | 否 | - | action=thermal 时必填：归一化坐标 0–1000 整数，point 传 `[x,y]`，region 传 `[x1,y1,x2,y2]` |
| photo_after | bool | 否 | false | action=position 时定位后是否拍照 |
| dry_run | bool | 否 | false | 只生成计划、不读配置、不下发任何指令 |
| progress_token | string | 否 | 工具自生成 | 本次运行的进度标识，仅允许 1–80 位字母/数字/`_`/`-`；实时进度写 `progress-<progress_token>.jsonl`，非法值忽略并自生成 |

`action=position` 时 `pan_deg` / `tilt_deg` / `zoom` 至少填一个；`action=zoom` 仅支持通道 2；`action=thermal` 时 `type` 与 `points` 必填。

#### 输出规范

同「模式 1」的 `data` 字段（`steps` 为 1 步或定位+拍照 2 步）。

#### 处理过程

1. 动作选择与参数校验统一由动作适配层 `resources/tools/_robot/actions.py` 的 `translate_operate` 负责：把 operate 外部参数（`action` + `pan_deg`/`tilt_deg`/`zoom`/`camera_channel`/...）映射为内部动作语义名与规范参数，并做严格类型/范围/通道/镜头校验——非空非法值（如 `channel="abc"`、越界坐标、零宽高矩形）直接返回 `failed`，不再静默回默认值；只有未传、`None` 或空白字符串按未提供取默认值。入口出现未知参数名（模式允许的字段集合之外）直接返回 `failed`（消息含「未知参数」）。与当前 `action` 无关的参数（如拍照时传 `pan_deg`）不解析、不校验，报告 `used_params` 里对应字段为 `null`；只有当前动作实际使用的参数才会被严格校验。
2. `dry_run=true` 时同样逐步骤调用 `actions.validate_detail` 做参数边界校验（不读配置、不连网关），校验通过才返回计划；否则读取显式配置并通过 `_robot.handlers.dispatch` 执行。
3. 单次测温（`action=thermal`）直接下发 `vendor_action / hmtd / temperature_capture`，不预切 `temperature_mode`：HM 专门协议第 10 节（2026-11-06）明确 `temperature_capture` 无需预置位、专家模式或机器人控制权，也不修改设备测温模式和参数（需要 expert 的是 `temperature_rule` 测温规则）。云台定位（`action=position`）的遥测到位确认要求样本 `received_at` 在指令之后推进（读不到前置快照时退化为不比较）。
4. 组装 `ToolResult` 汇总报告并返回。

## 3. 输出规范

统一外层返回：

```json
{
  "status": "success",
  "output_format": "text",
  "message": "云台全功能测试：尝试 24 步 / 通过 24 步 / 断链 0 步，链路完整",
  "data": {"text": "<报告 JSON 字符串>"}
}
```

- 外层 `status` 表示本次测试/操作是否通过（`chain_ok` 为 true 才是 success）；operate 入口参数非法时返回 `failed`，`reasons` 写明原因。
- 参数边界统一在动作适配层（`resources/tools/_robot/actions.py`）：经 `handlers.dispatch` 的调用被参数边界拒绝时，该步 `result.data` 为 `{"reason": "invalid_params", "detail": {"field": ..., "value": ..., "expected": ...}}`；`p`/`t`/`z` 越界时 `data` 另带 `{"axis": "t", "current": ..., "target": ...}`（`current` 只读一次最新状态快照，读不到为 `null`，`message` 写明“当前值读取失败”与目标值）。
- 拍照回执成功且拿到 `file_id` 即视为拍照完成（ToolSchema T-19/清单 §8.2）；本地下载/哈希失败不再把整步标为 `FAILED`，而是返回成功回执并在 `data` 写 `download_state="FAILED"`、`local_path=null`、`sha256=null`、`download_error`，`warnings` 带 `media_download_failed`。
- 拍照 EXIF 的 `ptz` 若 `valid=false`，不当作拍摄时刻云台角：回退到网关回执/状态快照，并带 `exif_ptz_invalid` 警告。
- 完成判定：每一步要求 `phase=SUCCEEDED`、`final=true`、`code=OK`；云台定位默认要求 `evidence=telemetry`，回中要求 `evidence=telemetry`（注：定位跳过实时到位确认的 `verify=false` 仅在共享库处理器 `resources/tools/_robot/handlers/ptz.py:position()` 直调时支持，会带 `position_not_verified` 警告并接受 `gateway`/`sdk` 受理证据且 `settled=false`；工具 `operate` 入口暂不开放该参数），方向短租约/连续变焦接受 `gateway`/`sdk`/`telemetry`，拍照要求 `gateway` 或 `server`，单次测温按 HM §10.2 要求最终回执 `gateway`（或 `server`），温度数值实际载体另记在 `data.evidence_source`（`vendor_event` / `status_measurement`），能力查询要求 `gateway`；停止成功时证据为 `gateway`（完成判定表接受 `gateway`/`sdk`/`telemetry`）。
- 方向短租约/连续变焦失败时不自动重试（`retryable=false`），且只下发一次、不续发；结束后自动补发 `ptz_stop`。
- 任一步普通失败/超时后，若该步是运动类动作（定位/回中/方向短租约/变焦），收尾会按步骤参数里的 `channel`（`test` 模式用步骤 `channel`，`operate` 模式从 `params.channel` 取）补发 `ptz_stop` 并尝试 `ptz_center` 复原；收尾每次真实下发新请求（不占 60 秒业务幂等键），经安全门执行，不覆盖原步骤的策略记录。
- 让渡例外（PDF 4.2 `abort_on` / 4.5 人工优先）：任一步返回 `LOCAL_PRIORITY`、`CONTROL_OCCUPIED`、`SUPERSEDED` 时立即让渡，**不发送补停/回中等收尾动作**，剩余步骤全部标 `skipped`、报告 `aborted=true`、外层 `failed`；`operate` 模式下前序步骤未成功时不再执行依赖后续动作（如定位失败不再继续 `photo_after` 拍照，剩余步骤标 `skipped`）。
- 整轮时间预算（P3）：每轮设绝对截止时间（`ROUND_BUDGET_S=260` 秒），通过步骤上下文 `deadline` 传给每步与失败收尾（`_deadline_for` 取与单步预算的较小值）；每步开始前检查，预算耗尽后剩余步骤标 `skipped`、报告 `budget_exhausted=true`、外层 `failed`，步间等待不超过剩余预算。
- 资源上限（P2）：媒体下载流最多 64 MiB（超限中止并清理临时文件，报 `MEDIA_FAILED`）；EXIF 只读文件头部最多 4 MiB；算法结果图片 Base64 解码前检查长度上限（解码后最多 32 MiB），超限报 `MEDIA_FAILED`。
- 不返回令牌、下载链接或图片 Base64；拍照步骤的结果数据会包含本地落盘的绝对路径 `local_path` 与 `sha256`。
- 拍照下载后会解析照片 EXIF `ImageDescription`（真机版本化 JSON：pose/ptz/ts/task_id 等）：`pose`/`ptz` 优先取 EXIF 中的拍摄时刻值，无 EXIF 再回退网关回执/状态快照；`data.exif` 保存解析结果。若 EXIF 标记 `synthetic=true`（测试媒体），则 `data.synthetic=true` 且 `warnings` 带 `synthetic_media`，调用方可识别测试媒体。
- 所有报文由 Adapter 生成，业务参数不夹带 `id/ts/ttl_ms/mission_id/step_id/version`。
- 业务幂等：`operate` 模式按 `mode` + 规范化动作步骤（内部动作名 + 规范参数）稳定摘要生成临时 `alert_id`（`adhoc:ptz:operate:<摘要>`）传给处理器（与无关输入字段无关，例如拍照时 `channel` 取 2 或 3 复用同一请求）；`mission_id` 通过 `store.ensure_mission(alert_id)` 与同一业务编号绑定；**上次结果为成功时**相同调用 60 秒内复用原请求编号与结果（步骤结果 warnings 带 `dedup_reused`），**上次结果为失败/超时或拍照 `download_state=FAILED` 等未成功状态时不占用幂等窗口，同参重试下发新请求（新请求编号）**；参数不同则是新请求；`test` 模式每次运行使用一次性 `alert_id`（`adhoc:ptz:test:<时间>`），重复运行会真正重新执行，不复用上次缓存。失败后的收尾 `ptz_stop`/`ptz_center` 不参与 60 秒业务幂等复用，每次真实下发。

## 4. 依赖环境

| 依赖 | 版本 | 用途 |
|------|------|------|
| Python | >=3.11 | 运行环境 |
| requests | >=2.31 | 模板头引入；经 `_robot.local_http` 发本地 HTTP |
| websocket-client | >=0.58,<2 | 临时只读 HM 云台遥测 WebSocket（`_robot/hmtd_ws.py`） |
| 标准库 | 内置 | JSON、哈希、时间、路径 |

- 网关地址与令牌从项目根 `.env.robot.local` 的 `ROBOT_GATEWAY_URL` / `ROBOT_TOKEN` 读取（工具每次调用直接读文件，不读进程环境变量）；未配置直接报错，不区分模拟/真实环境。
- 配置模板：`resources/tools/_robot/.env.robot.local.example`（复制到仓库根为 `.env.robot.local`，已被 `.gitignore` 忽略）：
  ```dotenv
  ROBOT_GATEWAY_URL=http://127.0.0.1:8088
  ROBOT_TOKEN=<网关令牌值>
  ```
- 产物与 SQLite 落 `SOTABAND_USER_HOME/data/robot/`。

## 5. 运行机制

### 5.1 执行流程

1. 解析模式与参数，生成步骤计划；dry_run 离线返回。
2. 读取配置，创建网关客户端、SQLite 存储、能力缓存与占位任务编号。
3. 逐步调用 Adapter handlers；每步等待终态；步间固定间隔 1 秒；同通道未声明能力时跳过剩余步骤。
4. 汇总 `chain_ok`、通过/断链计数与每步 `ToolResult`。

### 5.2 错误处理

- 未配置网关地址/令牌（配置错误）：外层 `failed`，不自动连任何网关。
- 参数非法或动作不支持：外层 `failed` 并说明范围。
- 设备未声明通道：该通道标不适用（`unavailable=true`），不计断链也不计入 `not_run`；仅某动作或 `media_library` 媒体能力未声明时仅当前步标不适用，不牵连该通道后续回中复原步骤。
- 回执普通失败/超时（非让渡码）：记录该步 `phase/code/evidence` 与原因，计入断链；`test` 模式运动类步骤失败后先补停并尝试回中复原，再继续后续步骤，不中止整个计划；`operate` 模式前序失败则跳过后续依赖步骤；不无限重试。

## 6. 版本历史

| 版本 | 日期 | 变更 |
|------|------|------|
| 0.6.0 | 2026-12-16 | 并入原 `robot-capture` 的拍照/测温能力：operate 新增 `action=thermal`（`type`/`points`）；云台控制工具成为云台动作、拍照、测温的唯一入口。2026-12-23 修订：operate 外部参数映射与边界校验统一搬到动作适配层 `actions.py`，入口与 `dry_run` 同样严格校验；参数拒绝 `data` 带结构化 `detail`，`p/t/z` 越界带 `axis/current/target`；网关配置收口到项目根 `.env.robot.local`（`ROBOT_GATEWAY_URL` / `ROBOT_TOKEN`），不读进程环境变量、不经命令行传令牌 |
| 0.5.0 | 2026-12-16 | 补齐 `ptz_move` / `ptz_zoom` / `ptz_center` 测试与操作动作；短租约动作结束后自动补发 `ptz_stop`、禁止续发与自动重试；回中读新鲜遥测确认稳定 |
| 0.4.0 | 2026-12-16 | 改为直接经 Adapter 共享库与本地 HTTP 执行，移除桥；支持网关配置切换（后统一为网关地址+令牌）；支持拍照回执兜底（后已移除）；动作范围对齐当前 Adapter（position/stop/photo） |
| 0.3.1 | 2026-12-10 | test 模式默认遍历 1/2/3 全部通道；文档没提供的能力（通道 3 变焦）不生成步骤；新增 channels 参数；模式更名「全功能测试」 |
| 0.3.0 | 2026-12-10 | 拆成 test / operate 双模式；test 开头复位 + 全量覆盖 + 结尾复位（含变倍，红外除外）；operate 支持六种动作 |
| 0.2.0 | 2026-12-08 | 单工具、参数全可选、有默认值 |
| 0.1.0 | 2026-12-08 | 首版四模式闭环测试工具 |
