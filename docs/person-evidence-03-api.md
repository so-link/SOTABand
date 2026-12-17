# 目标人证据补全（03 模块）接口文档

- 文档版本：v1.0（对接稿，2026-12-16）
- 适用模块：02 发现层/算法服务、03 目标人证据补全模块、04 动作适配/网关
- 默认设备：**璇玑**。本版接口不携带设备标识字段，03 对 04 的租约申请、动作下发均默认作用于璇玑。
- 约定：UTF-8 JSON；请求体为扁平 JSON；响应统一为 `{"code":0,"message":"success","data":{...}}`；`code=0` 表示成功，非零失败时 `data` 携带 `error_code` 与 `details`，并配合合理的 HTTP 状态码。时间统一为 Unix 毫秒时间戳。

## 1. 链路与边界

```text
02 算法服务
  └─ Observation（对接需求 3.1 结果结构）
        │ POST http://<03>/api/v1/alerts
        ▼
03 目标人证据补全模块 person-evidence-agent
   ├─ 证据校验/存图/画框/几何指标
   ├─ VLM 结构化研判 → 规则决策
   ├─ 若需重拍：申请控制租约（takeover_if_idle）
   ├─ 生成并下发意图级取证指引（不含角度/倍率/步骤）
   └─ 返回 DISPATCHED 或终态；等待 04 回调
        │ 申请/释放租约 + 下发 action
        ▼
04 动作适配/网关（默认作用于璇玑）
   └─ 仅 PTZ + 可见光拍照；完成后回调 03
        │ POST http://<03>/api/v1/alerts/{alert_id}/evidence
        ▼
03 复审 → 释放租约 → EVIDENCE_COMPLETE / MANUAL_REVIEW
        └─ GET /api/v1/alerts/{alert_id} 查询最终 disposition
```

首期边界：
- 03 不下发 PTZ 角度、倍率、通道、动作步骤；只下发“人物居中、全身完整、清晰、可见光”的意图与目标提示。
- 04 禁止移动本体、禁止离开路线、不得抢占人工控制（`CONTROL_OCCUPIED` / `LOCAL_PRIORITY` 立即让渡，不排队）。
- 最多重拍 1 次；重拍后仍不合格或任一异常分支均落 `MANUAL_REVIEW`，不形成循环。
- 本版不做人脸/身份识别；“同一目标”由 VLM 结合首次目标描述做语义一致性判断。
- 03 不实现 06 归档；通过 `disposition` 与证据文件引用交给下游归档/复核。

## 2. 公共约定

### 2.1 统一响应与错误码

响应：
```json
{"code": 0, "message": "success", "data": {}}
```

失败响应：
```json
{
  "code": 42203,
  "message": "未检测到 person 目标",
  "data": {
    "error_code": "NO_PERSON_TARGET",
    "details": {"detections_count": 1}
  }
}
```

| code | HTTP | error_code | 说明 |
|---|---|---|---|
| 0 | 200/202 | - | 成功 |
| 40001 | 400 | INVALID_REQUEST | JSON 格式错误或字段类型错误 |
| 40401 | 404 | ALERT_NOT_FOUND | `alert_id` 不存在 |
| 40901 | 409 | REQUEST_MISMATCH | 回调的 `request_id`/`step_id` 与在途请求不一致 |
| 40902 | 409 | ALERT_TERMINAL | 预警已终态且不是重复回调 |
| 42201 | 422 | INVALID_OBSERVATION | 观测必填字段缺失或非法 |
| 42202 | 422 | IMAGE_DECODE_FAILED | 图片无法解码 |
| 42203 | 422 | NO_PERSON_TARGET | 无 `class_name=person` 的检测目标 |
| 42204 | 422 | BBOX_OUT_OF_BOUNDS | bbox 非法或越界 |
| 42205 | 422 | INVALID_FRAME_TIMESTAMP | 帧时间戳缺失/非法 |
| 42206 | 422 | CALLBACK_PAYLOAD_INVALID | 回调载荷不合法 |
| 50001 | 500 | INTERNAL_ERROR | 03 内部临时错误，04 可用原请求标识重试 |
| 50002 | 500 | STORE_ERROR | 状态存储临时失败，可重试 |

注：业务上的失败结论（如控制权被占、动作执行失败、重拍后仍不达标）不是 HTTP 错误，按 `code=0` + 终态 `disposition` 返回。

### 2.2 标识与幂等

| 标识 | 规则 |
|---|---|
| `alert_id` | 03 生成，如 `alert-person-20261216-0001` |
| `observation_id` | 等于 02 的 `result_id`；重复提交同一 `result_id` 不新建预警 |
| `evidence_id` | 03 生成，如 `ev-obs-0001`、`ev-recheck-01` |
| `request_id` | 重拍请求幂等键，固定 `<alert_id>-cap-01` |
| `step_id` | 固定 `recheck-01` |

幂等规则：
- 重复 `POST /alerts`（相同 `result_id`）：返回 `200`、`duplicate=true` 及原预警摘要，不重复研判、不重复下发。
- 重复回调（相同 `alert_id + request_id + step_id`）：返回当前状态与已有 `disposition`，不重复研判；若已终态仍按幂等成功返回。
- 相同 `request_id` 重复下发动作：04 返回原受理结果，不重复执行；参数不一致时拒绝（`REQUEST_CONFLICT`）。

### 2.3 预警状态

| 状态 | 含义 | 是否终态 |
|---|---|---|
| `RECEIVED` | 已接收并落库 | 否 |
| `JUDGING` | 证据研判中 | 否 |
| `CONTROL_REQUESTING` | 正在申请控制租约 | 否 |
| `DISPATCHED` | 意图已被 04 受理，等待证据回调 | 否 |
| `REEVALUATING` | 已收到新证据，复审中 | 否 |
| `EVIDENCE_COMPLETE` | 证据完整达标 | 是 |
| `MANUAL_REVIEW` | 转人工复核 | 是 |

```text
RECEIVED → JUDGING ─┬→ ACCEPT ────────────────────────→ EVIDENCE_COMPLETE
                    ├→ MANUAL_REVIEW ─────────────────→ MANUAL_REVIEW
                    └→ RECAPTURE → CONTROL_REQUESTING
                                     ├→ 未获租约 → MANUAL_REVIEW
                                     └→ GRANTED → DISPATCHED
                                                     ├→ 回调正常 → REEVALUATING
                                                     │            ├→ ACCEPT → EVIDENCE_COMPLETE
                                                     │            └→ 不达标 → MANUAL_REVIEW
                                                     ├→ FAILED/INTERRUPTED → MANUAL_REVIEW
                                                     └→ 超时 → MANUAL_REVIEW（GET 惰性判定）
```

## 3. 02 → 03：提交观测

`POST /api/v1/alerts`

### 3.1 请求体

字段与《网关与算法服务对接需求-V0.1》3.1 结果结构一致，不新增设备字段：

| 字段 | 类型 | 必填 | 说明 |
|---|---|---|---|
| `result_id` | string | 是 | 结果唯一标识，03 用作 `observation_id` 与去重键 |
| `task_id` | string | 是 | 算法识别任务标识（仅溯源，不等同路线任务） |
| `model_id` | string | 是 | 模型标识 |
| `model_version` | string | 是 | 模型版本 |
| `local_stream_id` | string | 是 | 本地视频流标识 |
| `frame_timestamp` | integer | 是 | 识别帧 Unix 毫秒时间戳 |
| `image` | object | 是 | `{format,width,height,base64}`；`format` 为 `jpeg`/`jpg`，`base64` 不带 `data:` 前缀 |
| `detections` | array | 是 | 元素 `{class_id,class_name,confidence,bbox}`；`bbox` 固定 `[x_min,y_min,x_max,y_max]`，像素坐标 |

示例：
```json
{
  "result_id": "result-task-0001-000001",
  "task_id": "task-0001",
  "model_id": "person_detection",
  "model_version": "1.0.0",
  "local_stream_id": "camera_01",
  "frame_timestamp": 1793923200123,
  "image": {
    "format": "jpeg",
    "width": 1920,
    "height": 1080,
    "base64": "<识别帧 JPEG Base64>"
  },
  "detections": [
    {
      "class_id": 0,
      "class_name": "person",
      "confidence": 0.93,
      "bbox": [320, 180, 640, 900]
    }
  ]
}
```

### 3.2 校验与归一化规则

| 规则 | 处理 |
|---|---|
| 缺少 `result_id` / `detections` / `image.base64` 等必填项 | `42201 INVALID_OBSERVATION` |
| 图片 Base64 无法解码 | `42202 IMAGE_DECODE_FAILED` |
| 实测尺寸与声明不一致 | 以解码后的实际尺寸为准，记录 `declared_size_mismatch` 警告，bbox 按实际尺寸校验 |
| 无 `class_name=="person"` 的检测 | `42203 NO_PERSON_TARGET` |
| bbox 越界或 `x_min>=x_max` / `y_min>=y_max` | `42204 BBOX_OUT_OF_BOUNDS` |
| `frame_timestamp` 缺失/非毫秒整数 | `42205 INVALID_FRAME_TIMESTAMP` |
| 多个 person 目标 | 取 `confidence` 最高者为主目标，所有检测保留在记录中 |
| 帧龄 `now - frame_timestamp > 60000ms` | 标记 `quality_status="STALE"`；该帧不能用于最终 `ACCEPT` |

03 会把原始帧保存为证据文件，并生成带目标框的标注图供展示/归档；研判使用未画框原图 + 主目标 bbox 提示。

### 3.3 响应 `data`

HTTP：产生 `DISPATCHED` 等待回调时返回 `202`；已落终态或重复提交返回 `200`。

| 字段 | 类型 | 说明 |
|---|---|---|
| `alert_id` | string | 预警标识 |
| `observation_id` | string | 等于 `result_id` |
| `duplicate` | boolean | 是否为重复提交 |
| `accepted` | boolean | 是否受理 |
| `can_attempt_takeover` | boolean | 本任务是否允许尝试接管控制（固定 `true`） |
| `takeover_mode` | string | 固定 `takeover_if_idle` |
| `state` | string | 当前预警状态 |
| `decision` | object | `{type: ACCEPT\|RECAPTURE\|MANUAL_REVIEW, reason_codes: [], confidence, evidence_id}` |
| `control` | object/null | 未实际申请时为 `null`；申请后为 `{requested, status, lease_id, expires_at, error_code}` |
| `action` | object/null | 未下发时为 `null`；下发后为 `{request_id, status, action_id, deadline_at}` |
| `disposition` | object/null | 终态时返回最终处置，结构见第 6 章 |
| `query_url` | string | `GET /api/v1/alerts/{alert_id}` |

需要重拍并已下发时：
```json
{
  "code": 0,
  "message": "success",
  "data": {
    "alert_id": "alert-person-20261216-0001",
    "observation_id": "result-task-0001-000001",
    "duplicate": false,
    "accepted": true,
    "can_attempt_takeover": true,
    "takeover_mode": "takeover_if_idle",
    "state": "DISPATCHED",
    "decision": {
      "type": "RECAPTURE",
      "reason_codes": ["BODY_PARTIAL", "OFF_CENTER"],
      "confidence": 0.86,
      "evidence_id": "ev-obs-0001"
    },
    "control": {
      "requested": true,
      "status": "GRANTED",
      "lease_id": "lease-7f21",
      "expires_at": 1793923320000,
      "error_code": null
    },
    "action": {
      "request_id": "alert-person-20261216-0001-cap-01",
      "status": "ACCEPTED",
      "action_id": "act-001",
      "deadline_at": 1793923260123
    },
    "disposition": null,
    "query_url": "/api/v1/alerts/alert-person-20261216-0001"
  }
}
```

若控制权被占（`control.status=CONTROL_OCCUPIED` / `LOCAL_PRIORITY`），`state="MANUAL_REVIEW"`、`action=null`、`disposition` 非空，HTTP `200`。

## 4. 03 → 04：控制租约、意图下发与证据回调

04 网关地址由 03 配置 `PERSON_EVIDENCE_04_BASE_URL` 指定。所有接口默认作用于璇玑，不传设备标识。

### 4.1 申请控制租约

`POST {04_BASE}/api/v1/robot/control/leases`

请求：
```json
{
  "holder": {
    "agent": "person-evidence-agent",
    "alert_id": "alert-person-20261216-0001"
  },
  "mode": "takeover_if_idle",
  "ttl_ms": 120000,
  "required_capabilities": ["ptz", "camera_visible"]
}
```

| 字段 | 类型 | 必填 | 说明 |
|---|---|---|---|
| `holder.agent` | string | 是 | 固定 `person-evidence-agent` |
| `holder.alert_id` | string | 是 | 关联预警 |
| `mode` | string | 是 | 固定 `takeover_if_idle`：仅空闲时接管，不抢占人工 |
| `ttl_ms` | integer | 是 | 租约时长，默认 120000；到期自动失效 |
| `required_capabilities` | array | 是 | 首期固定 `["ptz","camera_visible"]` |

响应 `data`：
```json
{
  "status": "GRANTED",
  "lease_id": "lease-7f21",
  "expires_at": 1793923320000,
  "error": null
}
```

| 字段 | 类型 | 说明 |
|---|---|---|
| `status` | string | `GRANTED` / `CONTROL_OCCUPIED` / `LOCAL_PRIORITY` / `UNSUPPORTED_CAPABILITY` / `DENIED` |
| `lease_id` | string/null | `GRANTED` 时必填 |
| `expires_at` | integer/null | 租约过期 Unix 毫秒 |
| `error` | object/null | `{code, message}`，非 GRANTED 时可给出原因 |

04 语义要求：
- `takeover_if_idle` 下，人工控制中（`CONTROL_OCCUPIED`）或本地优先（`LOCAL_PRIORITY`）必须立即拒绝，不排队、不抢占。
- `GRANTED` 表示已通过 Policy & Safety 前置校验（在线、能力注册、急停可用等）；03 只在租约有效期内携带 `lease_id` 下发动作。
- 租约到期自动回收；03 在终态会主动释放，释放失败不阻塞终态。

### 4.2 释放控制租约

`DELETE {04_BASE}/api/v1/robot/control/leases/{lease_id}`

响应 `data`：
```json
{"lease_id": "lease-7f21", "released": true, "reason": null}
```

幂等：重复释放、已过期租约返回成功；`released=false` 时给出 `reason`（如 `NOT_FOUND_OR_EXPIRED`）。

### 4.3 下发取证意图

`POST {04_BASE}/api/v1/actions`

请求即 03 生成的意图（不含角度/倍率/步骤/设备标识）：
```json
{
  "request_id": "alert-person-20261216-0001-cap-01",
  "alert_id": "alert-person-20261216-0001",
  "lease_id": "lease-7f21",
  "purpose": "person_evidence_completion",
  "goal": "重新获取目标人的清晰、居中、全身完整照片",
  "target": {
    "type": "person",
    "evidence_id": "ev-obs-0001",
    "bbox_px": [320, 180, 640, 900],
    "bbox_norm": [0.1667, 0.1667, 0.1667, 0.6667],
    "frame_size": [1920, 1080],
    "frame_timestamp": 1793923200123,
    "issues": ["body_partial", "off_center"]
  },
  "need": {
    "modalities": ["visible"],
    "view": "person_centered",
    "require_full_body": true,
    "require_centered": true,
    "require_clear": true,
    "with_context": true
  },
  "budget": {"max_attempts": 1, "timeout_ms": 60000},
  "forbidden": ["move_body", "leave_route", "preempt_manual_control"],
  "callback": {
    "url": "http://<03-host>/api/v1/alerts/alert-person-20261216-0001/evidence",
    "request_id": "alert-person-20261216-0001-cap-01",
    "step_id": "recheck-01"
  }
}
```

字段约束：
- `target.bbox_px` 与 `frame_size` 用于 04 结合当前位姿/PTZ 计算取景调整，03 不给出具体角度/倍率。
- `need` 是意图级要求；04 负责拆成受限动作序列（云台调整 → 可见光拍照等），且必须遵守 `forbidden`。
- `budget.timeout_ms=60000`；`budget.max_attempts` 仅作提示，重拍次数由 03 单点控制。
- 04 下发时须校验 `lease_id` 有效，且不得移动本体或离开路线；无法满足时返回 `REJECTED` + `ACTION_UNSUPPORTED`。

响应 `data`：
```json
{"status": "ACCEPTED", "request_id": "alert-person-20261216-0001-cap-01", "action_id": "act-001", "accepted_at": 1793923205123, "error": null}
```

拒收示例：
```json
{"status": "REJECTED", "request_id": "alert-person-20261216-0001-cap-01", "action_id": null, "accepted_at": null, "error": {"code": "ACTION_UNSUPPORTED", "message": "当前设备无法仅通过 PTZ 完成居中全身取景"}}
```

04 幂等要求：相同 `request_id` + 相同请求体返回原受理结果；相同 `request_id` 不同请求体返回错误 `REQUEST_CONFLICT`。拒收错误码建议：`LEASE_INVALID`、`ACTION_UNSUPPORTED`、`PRECONDITION_FAILED`、`REQUEST_CONFLICT`。

### 4.4 04 → 03：回调新证据

`POST http://<03-host>/api/v1/alerts/{alert_id}/evidence`

请求体（扁平 JSON）：
```json
{
  "alert_id": "alert-person-20261216-0001",
  "request_id": "alert-person-20261216-0001-cap-01",
  "step_id": "recheck-01",
  "status": "OK",
  "captured_at": 1793923240123,
  "files": [
    {
      "media_type": "visible",
      "format": "jpeg",
      "width": 1920,
      "height": 1080,
      "sha256": "<文件 SHA-256（十六进制）>",
      "file_id": "f_9a21",
      "image_base64": null,
      "upload_state": "LOCAL_ONLY",
      "quality": {"status": "LIVE", "age_ms": 1200}
    }
  ],
  "detections": [],
  "pose": {"x": 12.4, "y": 8.1, "yaw": 95, "valid": true},
  "ptz": {"pan": 0, "tilt": -25, "zoom": 4},
  "evidence_source": "telemetry",
  "tool_results": [
    {"tool": "photo_capture", "phase": "SUCCEEDED", "final": true}
  ],
  "error": null
}
```

| 字段 | 类型 | 必填 | 说明 |
|---|---|---|---|
| `alert_id` | string | 是 | 路径中的 `alert_id` 为权威值（宿主以路径参数覆盖 body 同名值）；body 中的 `alert_id` 保留兼容，以路径为准 |
| `request_id` | string | 是 | 必须等于当前在途请求 |
| `step_id` | string | 是 | 固定 `recheck-01` |
| `status` | string | 是 | `OK` / `DEGRADED` / `FAILED` / `INTERRUPTED` |
| `captured_at` | integer | 条件 | 新帧 Unix 毫秒；`status=OK/DEGRADED` 时必填；缺失按 `frame_timestamp` 记 `INVALID` |
| `files` | array | 条件 | `status=OK/DEGRADED` 时至少一个可用可见光文件（`media_type=visible`） |
| `files[].sha256` | string | 是 | 03 重新计算并比对，不一致转人工 |
| `files[].file_id` / `image_base64` | string | 二选一 | 共享平台文件库传 `file_id`；外部部署可直接内联 `image_base64`（不带 `data:` 前缀） |
| `files[].quality` | object | 建议 | `{status: LIVE\|STALE\|INVALID, age_ms}`；不提供时由 03 按 `captured_at` 计算 |
| `detections` | array | 否 | 结构同 02；有则以检测框计算几何指标，无则由 VLM 输出的归一化人物框换算 |
| `pose` / `ptz` / `evidence_source` / `tool_results` | - | 否 | 透传存档，供 06 归档与追溯 |
| `error` | object/null | 否 | 失败时 `{code, message}` |

03 处理规则：
- 回调路径中的 `alert_id` 为权威值；body 中的同名值仅作兼容保留，实现以路径参数为准。
- 回调到达时预警非 `DISPATCHED`：同 `request_id + step_id` 且已有终态 → 幂等返回当前结果；否则 `40902`。
- 回调超时（超过 `action.deadline_at`）：03 落 `MANUAL_REVIEW`（`ACTION_RESULT_TIMEOUT`），不采信迟到证据，统一返回 `code=0` + 当前终态 `disposition`（不触发 04 重试）。
- `status=FAILED` / `INTERRUPTED`：落 `MANUAL_REVIEW`（`ACTION_FAILED` / `ACTION_INTERRUPTED`），不要求可用文件。
- `status=DEGRADED`：有可用可见光文件则继续研判并记录降级；无可用文件按 `RECAPTURE_EVIDENCE_INVALID` 转人工。
- 哈希不一致或图片损坏：`EVIDENCE_INTEGRITY_FAILED` 转人工，返回 `code=0` + 终态处置（业务结论，不重试）。
- 校验通过后调用 VLM 复审，`ACCEPT` → 释放租约 → `EVIDENCE_COMPLETE`；否则（已达重拍上限）→ 释放租约 → `MANUAL_REVIEW`（`MAX_RECAPTURE_REACHED` 等）。
- 03 内部临时错误（状态存储失败等）返回 `50001/50002`；04 对超时、网络错误、5xx 做有限重试并保持 `request_id/step_id/sha256` 不变；4xx 不重试。

响应 `data`（`code=0` 时）：
```json
{
  "alert_id": "alert-person-20261216-0001",
  "state": "EVIDENCE_COMPLETE",
  "decision": {
    "type": "ACCEPT",
    "reason_codes": ["RECAPTURE_SUCCEEDED"],
    "confidence": 0.91,
    "evidence_id": "ev-recheck-01"
  },
  "control": {"lease_id": "lease-7f21", "released": true},
  "disposition": {
    "disposition_id": "disp-alert-person-20261216-0001",
    "decision": "ACCEPT",
    "verdict": "target_person_evidence_complete",
    "confidence": 0.91,
    "reason_codes": ["RECAPTURE_SUCCEEDED"],
    "reason": "重拍后目标人全身完整、居中且清晰",
    "primary_evidence_id": "ev-recheck-01",
    "evidence_ids": ["ev-obs-0001", "ev-recheck-01"],
    "files": [],
    "control": {"lease_id": "lease-7f21", "released": true},
    "finished_at": 1793923246000
  }
}
```

## 5. 查询预警

`GET /api/v1/alerts/{alert_id}`

响应 `data`：
```json
{
  "alert_id": "alert-person-20261216-0001",
  "observation_id": "result-task-0001-000001",
  "state": "EVIDENCE_COMPLETE",
  "takeover_policy": "takeover_if_idle",
  "can_attempt_takeover": true,
  "attempts": {"used": 1, "max": 1},
  "source": {
    "task_id": "task-0001",
    "model_id": "person_detection",
    "model_version": "1.0.0",
    "local_stream_id": "camera_01",
    "frame_timestamp": 1793923200123
  },
  "decision_history": [
    {"attempt": 0, "decision": "RECAPTURE", "reason_codes": ["BODY_PARTIAL", "OFF_CENTER"], "confidence": 0.86, "evidence_id": "ev-obs-0001", "judged_at": 1793923202000},
    {"attempt": 1, "decision": "ACCEPT", "reason_codes": ["RECAPTURE_SUCCEEDED"], "confidence": 0.91, "evidence_id": "ev-recheck-01", "judged_at": 1793923245000}
  ],
  "evidence": [
    {
      "evidence_id": "ev-obs-0001",
      "role": "initial",
      "image_path": "...",
      "annotated_image_path": "...",
      "file_id": "f_...",
      "sha256": "...",
      "frame_timestamp": 1793923200123,
      "quality_status": "LIVE",
      "target": {"bbox_px": [320, 180, 640, 900], "bbox_norm": [0.1667, 0.1667, 0.1667, 0.6667]},
      "judgment": {"body_visibility": "partial", "framing": "off_center", "clarity": "clear", "evidence_complete": false, "issues": ["body_partial", "off_center"], "confidence": 0.86}
    }
  ],
  "control": {"lease_id": "lease-7f21", "requested": true, "status": "GRANTED", "expires_at": 1793923320000, "released": true},
  "action": {"request_id": "alert-person-20261216-0001-cap-01", "status": "ACCEPTED", "action_id": "act-001", "dispatched_at": 1793923205123, "deadline_at": 1793923265123},
  "disposition": {
    "disposition_id": "disp-alert-person-20261216-0001",
    "decision": "ACCEPT",
    "verdict": "target_person_evidence_complete",
    "confidence": 0.91,
    "reason_codes": ["RECAPTURE_SUCCEEDED"],
    "reason": "重拍后目标人全身完整、居中且清晰",
    "primary_evidence_id": "ev-recheck-01",
    "evidence_ids": ["ev-obs-0001", "ev-recheck-01"],
    "files": [],
    "control": {"lease_id": "lease-7f21", "released": true},
    "finished_at": 1793923246000
  },
  "last_error": null,
  "created_at": 1793923201000,
  "updated_at": 1793923246000
}
```

超时兜底：若 `state=DISPATCHED` 且当前时间 `>= action.deadline_at`，本次 `GET` 会将其惰性落为 `MANUAL_REVIEW`，`reason_codes=["ACTION_RESULT_TIMEOUT"]`，并尝试释放租约，随后返回最新状态。

## 6. 终态处置 `disposition`

```json
{
  "disposition_id": "disp-alert-person-20261216-0001",
  "decision": "ACCEPT",
  "verdict": "target_person_evidence_complete",
  "confidence": 0.91,
  "reason_codes": ["RECAPTURE_SUCCEEDED"],
  "reason": "重拍后目标人全身完整、居中且清晰",
  "primary_evidence_id": "ev-recheck-01",
  "evidence_ids": ["ev-obs-0001", "ev-recheck-01"],
  "files": [
    {"evidence_id": "ev-obs-0001", "role": "initial", "file_id": "f_...", "image_path": "...", "annotated_image_path": "...", "sha256": "..."},
    {"evidence_id": "ev-recheck-01", "role": "recapture", "file_id": "f_...", "image_path": "...", "annotated_image_path": "...", "sha256": "..."}
  ],
  "control": {"lease_id": "lease-7f21", "released": true},
  "finished_at": 1793923246000
}
```

- `decision` 终态仅 `ACCEPT` 或 `MANUAL_REVIEW`。
- `verdict`：`target_person_evidence_complete`（证据完整）或 `unresolved`（转人工）。
- 转为人工时 `reason_codes` 非空，`reason` 给出可读说明。

### 6.1 原因码

研判/证据问题码：
`BODY_PARTIAL`、`OFF_CENTER`、`EDGE_CUT`、`BLURRY`、`OCCLUDED`、`TOO_SMALL`、`STALE_FRAME`、`SAME_TARGET_UNVERIFIED`（仅警告）。

终态原因码：
`EVIDENCE_COMPLETE`、`RECAPTURE_SUCCEEDED`、`TARGET_NOT_CONFIRMED`、`TARGET_MISMATCH`、`MAX_RECAPTURE_REACHED`、`VLM_UNAVAILABLE`、`CONTROL_OCCUPIED`、`LOCAL_PRIORITY`、`CONTROL_UNSUPPORTED`、`CONTROL_DENIED`、`CONTROL_GATEWAY_UNAVAILABLE`、`ACTION_UNSUPPORTED`、`ACTION_REJECTED`、`ACTION_GATEWAY_UNAVAILABLE`、`ACTION_FAILED`、`ACTION_INTERRUPTED`、`ACTION_RESULT_TIMEOUT`、`RECAPTURE_EVIDENCE_INVALID`、`EVIDENCE_INTEGRITY_FAILED`、`INTERNAL_ERROR`。

## 7. 内部实现约定（03 模块内部，供实现方；不改变外部契约）

### 7.1 组成

- 单个 Web 服务 Agent：`person-evidence-agent`，对外暴露：
  - `POST /api/v1/alerts`
  - `POST /api/v1/alerts/{alert_id}/evidence`
  - `GET /api/v1/alerts/{alert_id}`
- 内部 7 个原子工具：

| 工具 id | 作用 | 关键输入 | 关键输出 |
|---|---|---|---|
| `alert-store` | 预警状态持久化与乐观锁 | `op=create/get/update`、`patch`、`expected_version` | alert 记录、`version` |
| `evidence-ingest` | 校验、存图、画框、计算几何指标 | `source=observation/recapture`、`image`、`detections`、`frame_timestamp`、`sha256` | `evidence_id`、`image_path`、`annotated_image_path`、`sha256`、`target`/指标 |
| `evidence-judge` | VLM 严格 JSON 研判 | `evidence_id`、`image_path`、`target`、`context`、模型配置 | `judgment`、模型信息 |
| `evidence-decide` | 规则融合决策 | `judgment`、指标、`quality_status`、`attempt_no`、`max_attempts`、`is_recapture` | `decision`、`reason_codes`、`recapture_need` |
| `evidence-intent-build` | 生成 03→04 意图 | `alert_id`、`lease_id`、`evidence`、`recapture_need`、`request_id`、`callback_url` | 4.3 的 intent |
| `robot-control-lease` | 申请/释放璇玑控制租约 | `mode=acquire/release`、`holder.alert_id`、`ttl_ms`、`lease_id` | 租约状态、`lease_id`、`expires_at` |
| `action-dispatch` | 向 04 下发意图 | `intent` | `status`、`action_id`、错误码 |

持久化布局约定（实现期）：
- 预警状态存 `user_home()/person-evidence/alerts.json`，复用 `core.resource.registry.json_store.update_json_list` 做跨进程原子读写；alert JSON 中只存文件路径/哈希/指标，不保存 Base64。
- 证据图存 `user_home()/person-evidence/<alert_id>/`，命名 `raw_<evidence_id>.jpg`、`annotated_<evidence_id>.jpg`；工具返回 `*_path`，由平台自动登记 `*_path_id`。

### 7.2 VLM 输出结构（`evidence-judge` 强校验）

```json
{
  "schema_version": "1.0",
  "target_person_present": true,
  "is_person": true,
  "same_target": null,
  "target_description": "穿深色外套、背双肩包的人",
  "body_visibility": "partial",
  "framing": "off_center",
  "clarity": "clear",
  "occluded": false,
  "issues": ["body_partial", "off_center"],
  "evidence_complete": false,
  "confidence": 0.86,
  "person_box_norm": [0.17, 0.17, 0.33, 0.83],
  "suggested_recheck": "recapture_person_centered",
  "reason": "画面下缘截断人物下半身，人物偏左未居中"
}
```

- `same_target` 仅重拍轮填写：`true/false/null`；`false` → `MANUAL_REVIEW(TARGET_MISMATCH)`；`null` 记录 `SAME_TARGET_UNVERIFIED` 不单独否决。
- 模型调用走平台 `api-llm-chat-with-config`，密钥只从 `.env` 的 provider key 读取；解析失败内部重试 1 次，仍失败则 `VLM_UNAVAILABLE` 转人工（fail-closed）。

### 7.3 决策规则（`evidence-decide`）

按顺序：
1. `target_person_present=false` 或 `is_person=false` 或 `confidence<0.6` → `MANUAL_REVIEW`（`TARGET_NOT_CONFIRMED`）。
2. 重拍轮且 `same_target=false` → `MANUAL_REVIEW`（`TARGET_MISMATCH`）。
3. 重拍轮（`attempt_no>=max_attempts`）且证据仍不达标 → `MANUAL_REVIEW`（`MAX_RECAPTURE_REACHED` + 具体问题码）。
4. 任一硬伤：`body_visibility!=full`、`framing` 非居中、`clarity!=clear`、`occluded=true`、`issues` 非空、几何指标触边/中心偏移超阈值、`evidence_complete=false` → `RECAPTURE`。
5. `quality_status=STALE`：不能 `ACCEPT`；有重拍额度则 `RECAPTURE(STALE_FRAME)`，否则 `MANUAL_REVIEW`。
6. 全部通过且 `LIVE` → `ACCEPT`（`EVIDENCE_COMPLETE`）。

VLM 判断为主，几何指标（bbox 距边缘 ≤2px 视为触边、框中心相对画面中心偏移阈值默认 0.12）保留否决权。

## 8. 配置项

| 配置 | 默认 | 说明 |
|---|---|---|
| `PERSON_EVIDENCE_04_BASE_URL` | - | 04 网关地址 |
| `PERSON_EVIDENCE_CALLBACK_BASE_URL` | - | 生成 `callback.url` 的 03 外部可达地址 |
| `EVIDENCE_VLM_PROVIDER` / `EVIDENCE_VLM_MODEL` | 视觉可用模型（如 deepseek/deepseek-flash） | VLM 配置；Key 沿用 `.env` 同 provider 的 key |
| `EVIDENCE_VLM_BASE_URL` | - | 可选：自建/本地假 VLM 的 OpenAI 兼容端点；不填时按 provider 解析 |
| `EVIDENCE_VLM_API_KEY` | - | 可选：配合 `EVIDENCE_VLM_BASE_URL` 使用的 Key；不写入日志或返回值，不填时沿用 `.env` provider key |
| `EVIDENCE_ACTION_TIMEOUT_MS` | 60000 | 下发后等待回调截止时间 |
| `EVIDENCE_LEASE_TTL_MS` | 120000 | 控制租约时长，应大于动作超时 |
| `EVIDENCE_MAX_RECAPTURE` | 1 | 最大重拍次数 |
| `EVIDENCE_MAX_FRAME_AGE_MS` | 60000 | 初始帧超过该龄标记 STALE |
| `EVIDENCE_CENTER_OFFSET_MAX` | 0.12 | 居中判定阈值（归一化偏移） |

本版不提供设备标识配置，默认目标固定为璇玑。

## 9. 完整时序摘要

1. 02 `POST /api/v1/alerts`（半身目标人观测）→ 03 校验存图、VLM 研判为 `RECAPTURE(BODY_PARTIAL, OFF_CENTER)`。
2. 03 申请租约 → 04 返回 `GRANTED`；03 下发意图 `request_id=<alert_id>-cap-01` → 04 返回 `ACCEPTED`；03 返回 `202`、`state=DISPATCHED`、`can_attempt_takeover=true`。
3. 04 仅通过 PTZ 调整 + 可见光拍照完成重拍，`POST /api/v1/alerts/{alert_id}/evidence` 回调新证据（`status=OK`、`sha256`、`quality=LIVE`）。
4. 03 校验并复审为 `ACCEPT` → 释放租约 → 返回 `state=EVIDENCE_COMPLETE` 与 `disposition`；调用方/06 `GET /api/v1/alerts/{alert_id}` 获取最终证据与结论。
