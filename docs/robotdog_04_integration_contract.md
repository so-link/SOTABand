# 04 动作适配接入契约 · 本地持权版

从 `SOTABand/` 运行。先读 [可运行的方案生成器](../tests/platform_base/mocks/release.py)、[04 子进程](../tests/platform_base/mocks/mock_04_action.py) 和 [模拟 05](../tests/platform_base/mocks/mock_05_gateway.py)。首期只做原地取证。03 给意图，04 决定步骤，宿主裁决并串行派发，05 提供回执和可核对的遥测。

## 调试与部署边界

- **工作台直接执行可能操作真实设备。** `workbench` 的测试、执行和自动调试默认不经过板端 `ToolGateway`。先接模拟 05，勿用真机地址或凭据。受控工具以及 `trusted_boundary` 工具使用一次性进程。即使手工传入代码，也会执行静态扫描并按注册 ID 核验受信代码的 SHA-256。Agent 配置 `use_tool_gateway: true` 可显式走网关，无网关时返回失败。
- 受控或不可重试工具的自动调试、修改并调试至多一轮。此类草稿请使用单次测试。普通工具常驻进程尚未接到请求时允许首次执行，写入管道后失联的不可重试工具禁止回退重跑。请先查单。
- `onboard` 必须通过宿主网关。工具的 `SOTABAND_TOOL_CONTEXT` 包含宿主提供的 `caller_agent_id`、`caller_role`、`tool_id` 和本次任务标识。不要修改身份、模式和资源范围。工具与 Agent 可调用 `api-data-get`、`api-model-get`、`api-tool-list`，只有设备宿主可调用 `api-data-list`。工具捕获拒绝异常后正常返回时，宿主仍按请求记入最多 16 条 `policy_denied`。进程被强杀时无法通过结果回传。
- 板端和禁用在线安装的工作台只使用预装依赖。已有工具虚拟环境按模块存在性探测，`dep_already` 不保证版本满足约束。缺依赖时先在研发环境准备。工作台子进程保留普通业务配置，不转交 `SOTABAND_OPS_TOKEN` 或 `SOTABAND_ONBOARD_CONFIG`。
- 工作台的 Agent 和工具 `save-spec` 接受空白 `spec_md` 加显式 `governance`，仅更新注册表并保留文档。两者都没有时返回 400。修改治理请提交显式字段，文档反推与表格更新沿用已保存治理值。

## 1. 用临时发布目录注册

`release_root` 是资源根。`runtime_dir` 独立可写，放 `host.lock`、`mission.db`、`audit.db` 和 `artifacts/`，不得嵌入发布根。先生成一份可直接检查的 HM2 样例。

```bash
export DEMO="$(mktemp -d)"
./venv/bin/python - <<'PY'
import os
from pathlib import Path
from tests.platform_base.mocks.release import build_release
from tests.platform_base.mocks.mock_05_gateway import Mock05Gateway

base = Path(os.environ["DEMO"])
build_release(base / "release", model="HM2")
Mock05Gateway(base / "run/artifacts").setup("HM2")
PY
```

| 相对发布根的路径 | 约定 |
|---|---|
| `device.json` | 示例 `{"model":"HM2","capabilities":["ptz","visible","ir"]}`。声明安装时具备的能力，运行期由 04 上报完整的新集合 |
| `agents/registry.json`、`tools/registry.json` | 都是数组，每项含 `id` 和 `governance`。`status` 缺省为 `active` |
| `agents/implementations/<id>/agent.py` | 定义一个本模块的 Agent 子类。可选 `spec.md`，治理字段以注册条目优先 |
| `tools/implementations/<id>/tool.py` | 定义同步 `execute(**params) -> dict`。工具子进程读取 `json.loads(os.environ["SOTABAND_TOOL_CONTEXT"])` 获取宿主关联字段 |
| `schemes/garbage.json` | `enabled=true`、`trigger_types=["garbage"]`、`entry_role="entry"`。角色 `entry/judge/dog` 绑定各 Agent，`edges` 仅放行 `entry → judge: judge` 和 `entry → dog: collect`。支持 YAML |
| `trusted_boundaries.json` | 独立签审记录数组。普通资源无需配置 |

04 的 Agent 注册示例和工具注册示例如下，分别写入对应数组。

```json
[{"id":"mock_04_action","governance":{"lifecycle":"resident","access_mode":"boundary","decision_mode":"rule","state_isolation":"per_mission","trust_level":"standard","boundary_role":"dog_coordinator","capabilities_required":["ptz"],"allowed_http":false}}]
```

```json
[
  {"id":"inspect_bbox","governance":{"tool_class":"software","risk_level":"R0","allowed_callers":["judge"]}},
  {"id":"ptz_position_set","governance":{"tool_class":"hardware_exclusive","risk_level":"R1","allowed_callers":["dog"],"requires_authority":true,"requires_capabilities":["ptz"],"retryable":false,"param_bounds":{"t":{"by_model":{"HM2":[-90,90],"HM3":[-90,90],"K40T":[-90,30]}}},"cooldown_ms":500,"rate_limit_per_min":20}},
  {"id":"robot_stop","governance":{"tool_class":"hardware_exclusive","risk_level":"SAFE","requires_authority":false,"retryable":false}}
]
```

上述冷却、频次是示例值。保留生成器中 `photo_capture` 与 `thermal_measure_once` 的条目。`dog` 角色的 `allowed_tools` 列出实际启用的工具，`max_risk_level` 和 `policy_ceiling.max_risk_level` 都设为 `R1`。只有一个 `dog_coordinator`，两套方案可绑定同一实例。缺必需能力会拒启，无红外机型应在装配时移除依赖该能力的工具。T02 验证的是启动后能力丢失。

**签审**。仅对审核过的适配器把 `governance.trust_level` 设为 `trusted_boundary`。示例命令输出单条候选记录，审核者核对文件和导入范围后合入数组，保留其他记录。变更源码后须重新审核。SHA-256 校验绑定文件内容，发布根和清单的写权限由部署方隔离。

```bash
cd "$DEMO/release"
sha256sum agents/implementations/mock_04_action/agent.py
printf '{"resource_id":"mock_04_action","sha256":"%s","allowed_imports":["socket"]}\n' \
  "$(sha256sum agents/implementations/mock_04_action/agent.py | cut -d' ' -f1)"
cd -
```

模拟实现无需 `socket`。工具需另按其 ID 和 `tool.py` 原始字节计算。签审只批准指定导入，仍执行代码审查和运行时限制。禁止从可写目录导入未审适配代码。

## 2. 03 与 04 的总线契约

`POST /onboard/trigger` 需 `X-Onboard-Ops-Token`。02 必交非空 `observation_id`、`type` 和非空对象列表 `detections`。样例研判还读取 `detections[0].bbox`。已接单 ID 持久去重，重复请求返回 `accepted=false`、`DUPLICATE_REQUEST` 和原任务状态。无匹配返回 `NO_MATCHING_SCHEME`。

03 入口调用 `await self._bus.call_agent("mock_04_action", "collect", {"intent": intent})`，先检查 `reply["ok"]`，再读取 `reply["result"]`。04 在 `execute(self, ctx, intent, **kwargs)` 收到 `kwargs["bus_method"] == "collect"`。下例与模拟方案使用相同字段。

```json
{
  "alert_id":"a1","observation_id":"o1","purpose":"verify_garbage","goal":"原地核验目标",
  "target":{"bbox_hint":[0.42,0.58,0.16,0.12],"bearing":"front-right","distance_band":"near"},
  "need":{"modalities":["visible","ir"],"view":"overhead","with_context":true,"verify_people":true},
  "budget_hint":{"max_iterations":2,"timeout_ms":60000},"forbidden":["move_body","leave_route"]
}
```

- 03 不指定动作序列、角度、倍率或运动时长。由入口单点登记复审，缺能力只降级一次。04 不自行循环或延长预算。
- 04 通过 `yield {"event":"result","data":packet}` 回传。`packet` 包含 `alert_id/observation_id/step_id/request_id`、`status`（`OK/DEGRADED/FAILED/INTERRUPTED`）、`code`、`files`、`pose/ptz/frame_ts`、`model_id/model_version`、`evidence` 和 `tool_results`。文件逐项含 `file_id/file_name/media_type/upload_state/sha256/quality`。真机需核验可读性及真实文件摘要，模拟器只产生元数据。
- 以 `ctx.mission` 的 `mission_id/alert_id/scheme_id/authority_epoch/deadline_ms/req_id` 和 `ctx.caller_agent_id` 为准。`role_id` 表示调用方角色。每步前检查 `ctx.cancel_event.is_set()` 与 `ctx.remaining_budget_ms()`，后者按绝对截止时间返回毫秒，缺截止时间时返回 `None`。
- 派生任务用 `self.spawn_task(coro)`。取消时在 `finally` 释放本次资源并传播 `CancelledError`。`accepted` 只确认开始取消，`stopped` 后才执行 `on_mission_reset(mission_id)` 清理任务缓存。常驻设备监听在 `on_start` 创建。取消不会撤回已经发到设备的指令。

## 3. 工具门和结果

调用 `await self.call_tool(tool_id, params, step_id="visible")`。同一 Mission 内相同步骤保持同一 `step_id`，不同拍照通道使用不同步骤。宿主分配 `request_id`，按 `(mission_id, step_id)` 去重。`params` 只含工具业务入参，受控动作禁传 `mission_id/authority_epoch/request_id/step_id/raw_binding/command/topic`，也不要塞入调用方、时间戳、TTL 或原始协议报文。适配器根据剩余预算生成 05 的 `ts/ttl_ms` 并维护 ID 映射。

| 工具 | 边界 |
|---|---|
| `ptz_position_set` | `channel` 为整数 1/2/3，`p/t/z` 至少一个。K40T 水平 −180…180，俯仰 −90…30，倍率 1…160。HM2/3 水平 0…360，俯仰 −90…90。HM2 倍率 1…32，HM 通道 3 与 HM3 均不传 `z` |
| `ptz_move` | `direction` 取 up/down/left/right，`duration_ms` 为 100…500 的整数，缺省 300。HM 的 `speed` 为 1…100，K40T 省略。禁止无限续租，到期确认停止 |
| `photo_capture` | `camera.type=extension`，媒体通道 K40T 为 0，HM 可见光为 1，红外为 2。确认镜头 READY 且取得 `file_id` |
| `thermal_measure_once` | 通过 `request_id` 关联测温事件，仅取 `quality.status=LIVE`。`STALE/INVALID/WAITING` 均不可作证据 |

`ToolGateway` 返回 `ToolResult.model_dump()`，包含 `request_id/mission_id/step_id/tool/phase/final/code/message/evidence/observed_at/data/quality/retryable/warnings`。受控成功要求 `phase=SUCCEEDED`、`final=true` 且 `evidence` 为 `telemetry` 或 `server`。`gateway/sdk` 只表明受理。普通 R1/R2 在出队时再验代次，整机冷却跨任务生效。首期全局上限 R1，R2 不开放，R3 禁止自动执行。SAFE 必须已注册并随方案加载，独立于动作 FIFO 和旧代次，执行后读取设备状态确认。

| 结果 | 04 处理 |
|---|---|
| `POLICY_FORBIDDEN/INVALID_PARAMS/RATE_LIMITED` | 停止本次调用，检查角色、参数或额度 |
| `ACTION_UNSUPPORTED` | 返回 03，由入口去掉红外及测温需求后降级一次 |
| `TIMEOUT/DUPLICATE_REQUEST` | 宿主用原 ID 只读查单，未知保持未确认并交人工，严禁补发物理动作 |
| `CONTROL_OCCUPIED/LOCAL_PRIORITY/ESTOP` | 立即上报，宿主撤权并取消。任务记 `INTERRUPTED`，Outbox 留 `human_review` |
| `EXPIRED/SUPERSEDED/CONTROL_REQUIRED` | 丢弃剩余步骤。宿主硬超时单独记 `TIMED_OUT` |
| `NOT_ONLINE/PRECONDITION_FAILED` | 记录诊断，等待设备恢复。受控动作不自动重跑，Outbox 只补报事实 |

## 4. 接入 05 的两个位置

**子进程**负责意图和设备事件。以下最小骨架演示 HM2 可见光单步，完整取证包按上文链接中的 `Mock04Action` 组装。由设备事件监听器调用 `device_event`，只有人工释放且已核对安全时才传 `released=True`。

```python
import asyncio
from core.runtime.boundaries.dog_coordinator_base import DogCoordinatorBase

class Action04(DogCoordinatorBase):
    async def on_start(self):
        await super().on_start()
        await self._bus.subscribe(["gateway.events"])

    async def device_event(self, *, signal=None, capabilities=None, released=False):
        if signal in {"CONTROL_OCCUPIED", "LOCAL_PRIORITY", "ESTOP"}:
            await self.report_signal(signal)
            return
        if capabilities is not None:
            await self.report_capabilities(capabilities)
        if released:
            await self.report_local_release()

    async def execute(self, ctx, intent, **kwargs):
        if ctx.cancel_event.is_set() or not ctx.remaining_budget_ms():
            raise asyncio.CancelledError
        result = await self.call_tool(
            "photo_capture", {"camera": {"type": "extension", "channel": 1}},
            step_id="visible",
        )
        ok = result["phase"] == "SUCCEEDED" and result["final"]
        yield {"event": "result", "data": {
            "alert_id": ctx.mission["alert_id"], "observation_id": intent["observation_id"],
            "step_id": result["step_id"], "request_id": result["request_id"],
            "status": "OK" if ok else "FAILED", "code": result["code"],
            "files": [result["data"]] if ok else [], "tool_results": [result],
        }}

    async def on_mission_reset(self, mission_id):
        await super().on_mission_reset(mission_id)
```

**宿主进程**持有 FIFO 和只读查单入口。仅覆盖子进程的 `query_status` 不会改变宿主行为。通过 `coordinator=` 注入下例，`gateway.query_status(id)` 是有超时的同步只读查询，返回原始结果字典或 `None`。若 05 已提供异步客户端，直接 `await`。

```python
import asyncio
from core.runtime.boundaries.dog_coordinator_base import DogCoordinatorBase
from core.runtime.host import DefaultOnboardRuntimeHost

class Coordinator05(DogCoordinatorBase):
    def __init__(self, gateway):
        super().__init__()
        self.gateway = gateway

    async def query_status(self, request_id):
        return await asyncio.to_thread(self.gateway.query_status, request_id)

def make_host(runtime, gateway):
    return DefaultOnboardRuntimeHost(runtime, coordinator=Coordinator05(gateway))
```

用 `app.onboard.main(host_factory=...)` 时工厂签名为 `(runtime, scheme_dir)`，构造宿主时透传 `scheme_dir`。默认 CLI 没有实现真机查单。05 适配工具保留 `execute(**params)`，按关联 ID 返回诸如 `{"phase":"SUCCEEDED","final":true,"code":"OK","evidence":"telemetry","quality":{"status":"LIVE"},"data":{"file_id":"f1","file_name":"visible.jpg"}}` 的原始字典交门面归一化。只有收到对应证据时才能返回该终态。

## 5. 联调与交付前检查

板端验收套件 `tests/platform_base` 需要 Linux，其他系统收集时会跳过。工作台和离线策略可单独运行 `python -m pytest -q tests/unit/test_workbench_tool_policy.py tests/unit/test_offline_dependency_policy.py tests/unit/test_child_runtime_env.py tests/unit/test_governance_persistence.py`。

```bash
SOTABAND_HOME="$(mktemp -d)" ./venv/bin/python -m pytest -q tests/platform_base/test_p0_runtime_closure.py
SOTABAND_HOME="$(mktemp -d)" ./venv/bin/python -m pytest -q tests/platform_base
./venv/bin/python -m core.security.code_scan
./venv/bin/ruff check tests/platform_base
```

先保持 `Mock05Gateway`，在临时发布根替换 `agent.py`，确认正常取证、无红外降级、强收、迟到回包、重启和断联。接着用 05 的离线录制回执替换工具侧 `Mock05Gateway().execute` 和宿主侧 `query_status`，保留真实总线、策略门和签审。内置扫描只覆盖 58 个内置工具，另用下列命令对实际候选目录执行加载预检，替换 `DEMO` 为对应父目录。

```bash
SOTABAND_MODE=onboard ./venv/bin/python -c 'import sys; from core.runtime.release import LocalWorkspaceReleaseLoader; print(LocalWorkspaceReleaseLoader(sys.argv[1]).load().release_id)' "$DEMO/release"
```

本地测试不接真狗、不连接云端。T03–T05 只验证本地拒执、互斥、幂等和移交预留接口。真实 05 时序、媒体可读性、设备急停反馈和云端移交仍需分别联调，完成前不要将模拟通过当作实机发令许可。
