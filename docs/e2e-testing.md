# wxbit 全量 E2E 测试

> 目标：真实浏览器 + 真实后端 + 真实前端 + 确定性假 LLM，验证「接口返回的数据真的被页面消费」，并用 OpenAPI 覆盖台账防止新功能漏测。
>
> 2026-12-26 合并验证。分支 `refactor/onboard-domain-decoupling`（`f7c930f`）合入主仓 `main`（`3ee6339`，PR #34），共同基点为 `46f9903`。各历史章节保留当时的路由数与测试结果。

## 0. 当前基线

| 项 | 结果 |
|---|---|
| 浏览器 E2E | **83 通过，0 失败，0 跳过**，运行 `20261226-201615-019`。默认排除 2 项依赖真实 LLM 的 `e2e_live` 用例 |
| 路由覆盖 | **184 个操作，136 / 136 应覆盖（100%）**，48 项显式排除，未匹配请求 0 |
| 工具静态冒烟 | **58 / 58 通过** |
| 工具执行回归（fast） | **4 / 4 通过** |
| 生产锚点改动 | 台账登记 28 处，均为 `data-testid` |
| 前端构建 | `npm run build` 通过（`tsc -b && vite build`） |
| 后端回归 | 单元、集成及其他非 API/非 E2E 用例 902 项通过，API 用例 178 项通过 |
| 测试环境 | WSL Linux、Chromium Headless Shell 161、假 LLM、独立用户目录、系统字体 |

本次验证覆盖通用 Run 工作台（`test_20`、`test_21` 各 2 项）和 PR #34 的聊天交互（`test_23` 共 20 项）。完整浏览器回归采用仅开放回环接口的网络环境，命令如下。

```bash
SOTABAND_E2E_OFFLINE_FONTS=1 ./venv/bin/python scripts/e2e/run_e2e.py --tool-profile fast
```

- 正常联网运行时曾出现 Chromium 的 `ERR_NETWORK_CHANGED`。上述开关仅让测试浏览器使用系统字体，替代 Google Fonts 样式表。默认关闭，页面错误、请求检查和超时设置保持原样。
- 若仓库副本位于系统临时目录下，需为测试进程单独设置指向仓库外独立目录的 `TMPDIR`。否则 `test_runtime_write_guard_blocks_out_of_home_path` 的测试目标也位于允许写入的临时目录内。

## 1. 快速开始

```powershell
cd C:\path\to\SOTABand

# 首次：创建 venv + 安装 dev/e2e 依赖 + Chromium
python -m venv venv
.\venv\Scripts\python.exe -m pip install -e ".[dev,e2e]"
.\venv\Scripts\python.exe -m playwright install chromium

# 全量（临时 SB-USER、假 LLM、后端、前端、pytest、覆盖门禁、工具冒烟）
.\venv\Scripts\python.exe scripts\e2e\run_e2e.py

# 按需工具执行回归
.\venv\Scripts\python.exe scripts\e2e\run_e2e.py --only tools --tool-profile fast
.\venv\Scripts\python.exe scripts\e2e\run_e2e.py --only tools --tools calculate-circle-area,calc-square

# 只跑匹配的浏览器用例（ASCII 关键词，避免 cmd 编码问题）
.\venv\Scripts\python.exe scripts\e2e\run_e2e.py --grep preview

# 失败现场保留
.\venv\Scripts\python.exe scripts\e2e\run_e2e.py --keep
```

`make test-e2e-full` 等价于第一条命令。

默认端口：后端 **8211**、前端 **5183**、假 LLM **8111**；被占用会直接报错，不会复用开发服务。

## 2. 隔离机制

每次运行创建 `.runtime/e2e/<run-id>/`：

- `SB-USER/`：临时 `SOTABAND_HOME`；先执行 `scripts/seed_system_resources.py`，把出厂资源播种到 `SB-USER/100/`（58 工具 / 3 Agent / 4 数据集）。
- `SB-USER/<uid>/uploads/e2e-fixture/`：确定性数据集（PNG / CSV / Markdown + spec_md），由 `prepare_fixtures.py` 注册为 `e2e-dataset`。
- `SB-USER/_platform/auth/users.json`：临时用户表。
- `logs/`：fake LLM、后端、前端、pytest、播种日志。

环境变量（覆盖 `.env`）：

```text
SOTABAND_HOME=<run>/SB-USER
SOTABAND_ROOT_USERNAME=root
SOTABAND_ROOT_PASSWORD=<run 随机>
SOTABAND_AUTH_SECRET=<run 随机>
SOTABAND_API_PORT=8211
SOTABAND_WEB_PORT=5183
LLM_PROVIDER=openai
LLM_API_KEY=e2e
LLM_BASE_URL=http://127.0.0.1:8111/v1
LLM_MODEL=e2e-model
```

认证流程：

1. root 登录；
2. `POST /api/auth/users` 创建普通用户 `e2e_<run-id>`；
3. 普通用户登录，大部分用例使用其 Bearer Token；
4. 浏览器把 token 写入 `localStorage["sotaband-token"]`；
5. 结束后 root 删除该用户，整个临时 `SB-USER` 随 run-dir 清理。

普通用户只写自己的 home，系统资源（uid=100）保持只读；管理页使用 root 身份。

## 3. 架构与复用

```text
run_e2e.py
├─ 临时 SB-USER + seed_system_resources.py
├─ fake_llm_server.py (8111, OpenAI 兼容, SSE/非流式)
├─ uvicorn app.main:app (8211)
├─ vite dev (5183)
├─ prepare_fixtures.py (root 建普通用户 + e2e-dataset)
├─ pytest tests/e2e -m "e2e and not e2e_live" --run-e2e
├─ route_inventory / classify_manifest / coverage_report
├─ tool_regression (58 静态 + 按需执行)
└─ summary.md / junit.xml / coverage.* / tools.* / screenshots
```

与旧 main 分支 E2E 的关系：

| 旧资产 | 处理 |
|---|---|
| `fake_llm_server.py` | 直接复用；规则改到 `tests/e2e/fixtures/llm-script.json` |
| 路由清单/覆盖门禁/分类脚本 | 复用算法，默认路径改到 `tests/e2e/`，环境改为 `SOTABAND_HOME` |
| 工具静态冒烟/执行骨架 | 复用；改为 Bearer Token + `/api/tool/list` |
| 编排/进程管理/报告骨架 | 复用结构，重写启动、播种、用户与 pytest 调用 |
| `consumption` / `guards` / `coverage` | 从 TypeScript 移植为 Python 辅助模块 |
| 旧多租户/协作网络/集市 specs | **不迁移**（能力已放弃） |
| 旧 seed/auth/global-setup | **不适用**（cookie/SQLAlchemy/邮箱注册 → users.json + Bearer + localStorage） |

## 4. 核心机制

### 4.1 接口 → DOM 对账

`tests/e2e/helpers/consumption.py`：

```python
expect_api_consumed(
    page,
    ConsumptionRule(
        api="/api/data/e2e-dataset/preview",
        fields=["files[].name"],
        scope='[data-testid="data-preview-files"]',
    ),
    action=row.click,
)
```

- 动作前挂 `page.expect_response`；
- 读取真实 JSON，按 `files[].name` 提取值；
- 在指定 scope 内查文本、`alt`、`title`、`src`；
- 未命中直接失败，并打印接口、字段、缺失值、页面文本摘要；
- 图片额外断言 `complete && naturalWidth > 0`。

### 4.2 静默失败守卫

`tests/e2e/helpers/guards.py` 自动挂载：

- `pageerror`；
- `console.error`（React DevTools/favicon/401 等显式 allow）；
- `/api/**` 4xx/5xx（未登录首屏的 401 显式 allow）；
- 图片 `requestfailed`（导航导致的 `ERR_ABORTED` 忽略）。

### 4.3 路由台账

- 工作台 `app.openapi()` 生成 `tests/e2e/route-inventory.json`。当前登记 184 个操作，含 8 个方案接口和 5 个 Run 接口。独立宿主的运维接口由 `tests/platform_base/` 验证。
- 台账：`tests/e2e/coverage-manifest.json`；模式 `ui-consume` / `ui-action` / `api` / `excluded`。
- 运行期记录：浏览器 `page.on("request")` + API 客户端 + 播种/夹具脚本。
- 门禁：存在 `uncovered` 或未匹配 `/api/**` 请求即失败。
- 运行 `route_inventory.py --check` 同时检查新增、删除和清单内容漂移。再运行 `classify_manifest.py --check` 检查分类。路由变动时先重新生成两份台账，再补用例或在 `EXCLUDED_REASONS` 中说明排除理由。

## 5. 用例清单

| 文件 | 覆盖 |
|---|---|
| `01_auth.py` | 登录框、错误密码、普通用户登录/退出、token 持久化、管理员入口不可见 |
| `02_resource_browser.py` | 数据/工具/模型/Agent 计数与条目来自真实接口；点击数据集打开预览 |
| `03_data_preview.py` | **核心回归**：文件清单/图片/CSV 表格/Markdown/spec 逐项对账 |
| `04_chat.py` | 假 LLM 流式标记渲染、新会话、停止按钮 |
| `05_tool_agent_detail.py` | 工具/Agent 名称、规范、代码、状态渲染 |
| `06_repository.py` | 工具仓库计数与搜索 |
| `07_settings_users_cron.py` | 管理员设置/用户列表、定时任务视图；设置页「最大输出 tokens 上限 / 生成模型最大输出 tokens」回显自 `GET /api/config/llm`（`max_tokens` / `gen.max_tokens_override`） |
| `08_files_tasks.py` | 上传 Markdown → 文件树 → 双击预览内容 |
| `09_routes_api_read.py` | 只读/分支路由：health、apis、migrate、llm config、task/task-jobs、agent 读/导出、data 读、file、tool 读、chat 平台分支、auth prefs/superuser/act-as-system |
| `10_routes_api_write.py` | 私有工具注册/保存/标签/表格/workspace/fork/删除；临时数据集注册/删除；文件上传/删除；临时用户管理；临时 cron |
| `11_agent_service.py` | web-service Agent 三态服务徽章 + `/service` 的 `running/starting/process_running` 契约 |
| `12_chat_attachment.py` | 聊天拖拽上传附件 → 附件引用 → 发送 → 假 LLM 回复 |
| `13_version_history.py` | V4 工具/Agent 版本列表、单版本预览、pin、rollback、详情页历史面板；首次加载态（加载中 ≠ 暂无版本）、保留/取消保留 UI 与 API 持久化 |
| `14_security.py` | 注册期静态安全审查拦截 + 运行时越界写 `FILE_WRITE_DENY` |
| `15_dataset_lookup.py` | 平台 `get_dataset_info` 按 id 命中、未知 id 明确失败 |
| `16_business_flow.py` | V6 业务流程图接口（步骤/输入输出/异常/调用）与代码流程图（AST 结构、无调用降级、404）；工具/Agent 详情页流程图页签打开、再次点击收起、与代码页签互斥 |
| `17_fork_sync.py` | V5 fork 三方差异（base/upstream/local）、空/不存在文件校验、本地+上游同时改的冲突与 force 覆盖、Agent 派生线（fork-sync 400/skipped、公共层不落血缘）、强制覆盖二次确认、unknown 归因与重建基准、discard 还原、详情页「上游差异」面板 |
| `18_spec_refine_sse.py` | 85f3978：编辑器 Step2 文档节点精化 SSE，必须收到 `done` 并渲染「改前/改后」，不得出现「流意外结束」；请求必须携带当前文档全文（`spec_md`） |
| `19_spec_clarify_chat.py` | 生成前多轮澄清（`clarify-config` 契约、第 1 轮问题渲染、第 2 轮请求带回答案与轮次）；生成后对话式纠偏（`refine-spec-chat` done 后整篇写回、改动说明不入文档）；文档编辑后要点概览按防抖刷新；Step1 拖入引用文件（OS 文件上传→插入 `[文件: 名称 (f_xxx)]` 标记→`clarify-spec-stream` 请求携带标记且后端把文件内容注入模型；树内拖拽插入可读标记） |
| `20_workbench_management.py` | 方案增删改查、校验、启停和启用时禁删。验证 Run 总览、按阶段查询、缺失详情、空审计和离线或非活跃任务的取消响应。 |
| `21_workbench_ui.py` | 真实浏览器校验方案回填、新建、校验失败与通过、保存、刷新、更新、启停及确认删除。将 Run 总览、列表、详情与审计响应逐项对照 DOM，核对来源、结果未知、产物摘要和元数据，验证阶段和事件筛选。 |
| `22_dataset_edit.py` | 数据集对象增删（编辑）：`POST/DELETE /api/data/{dataset_id}/files` 接口契约（托管目录添加文件/子目录、同名 409、路径穿越 400、删除文件/目录树、最后对象 400、只读数据集 409、元数据与 MD「数据集目录」刷新）；浏览器真实用户操作（「添加对象」→ `expect_file_chooser` 绑定文件 input → 新文件行与计数刷新；重复上传 409 错误条；删除二次确认取消/确认；「添加文件夹」→ 文件选择器绑定带 `webkitdirectory` 的目录 input → 真实目录上传保留嵌套结构并渲染目录/文件行 → UI 删除目录；删除最后一个对象 400 弹出「删除失败」且文件保留；只读数据集徽章与操作入口隐藏） |
| `23_agent_attachment_flow.py` | 交互 Agent 跨轮附件与路径参数（PR #34，am1–am20，含忙时队列、停止、自动确认去重、切换会话和取消联动）：候选工具卡/模式卡真实点击后前端只发选择文本（请求 `attachments=[]`），后端恢复首轮 `original_query`+附件填 `csv_file` 与原话 `model_type`；确认门非显式回复不执行、显式确认经网关真实执行并按磁盘文件内容核对 `fileId` 解析路径；未识别选择/模式回复保持 pending；`Cancel`/`不用了` 清除选模式/选工具 pending，纯编号探针落入自由对话默认回复不复活；双路径参数按声明顺序映射、补参附件不覆盖已填 `file_a`、仅剩非路径参数时纯附件不写路径/空串并给出专门提示；`sample_ids` 描述含「图像」仍按普通字符串接收 `c201`；同会话跨工具执行参数零继承 |
| `test_chat_new_session_agent_start.py` | **live** 用例（真实 LLM/天气 Agent），默认排除 |

## 6. 工具回归

- 静态冒烟：全部 58 个工具，`/api/tool/list` + `/api/tool/{id}` 检查字段、code、spec_md。
- 执行回归：默认不跑；`--tools` / `--tool-profile fast` 触发，失败只进 `tools.md`，不改变主套件退出码。
- 当前 fast：`calculate-circle-area`、`calc-square`、`test-greeting`、`helloword`（4/4 通过）。
- 重工具（训练/下载/GPU/外网/模型权重）在清单中标 `excluded` 并写原因。

## 7. 生产代码锚点改动

结构化清单：`tests/e2e/production-changes.json`（28 处）。

| 文件 | 锚点/改动 |
|---|---|
| `layouts/MainLayout.tsx` | `main-layout` |
| `topbar/LoginDialog.tsx` | `login-dialog/username/password/submit/error` |
| `topbar/TopBar.tsx` | `topbar-login`、`user-menu`、`logout-button`、`open-settings`、`open-users`、`open-orchestration`、`open-task-monitor` |
| `left-panel/LeftPanel.tsx` | `left-tab-files/resources` |
| `left-panel/ResourceBrowser.tsx` | `resource-browser`、分区/计数/资源行、`cron-jobs-entry` |
| `left-panel/WorkspaceFileTree.tsx` | `file-tree`、`file-node-{name}` |
| `center-panel/ChatView.tsx` | `chat-view`、`chat-new-session` |
| `center-panel/MessageList.tsx` | `chat-message-list` |
| `center-panel/MessageBubble.tsx` | `chat-message`（保留 data-role/data-msg） |
| `center-panel/ChatInput.tsx` | `chat-input/send/stop/confirm-policy` |
| `center-panel/DataPreviewView.tsx` | `data-preview/title/image/spec`；数据集编辑 `data-preview-add-files/add-folder/add-files-input/add-folder-input/readonly/edit-error` |
| `right-panel/DatasetFilesPanel.tsx` | `data-preview-files/file-row`；数据集编辑 `data-preview-delete-file-{path}`、`data-preview-delete-dir-{path}` |
| `center-panel/TableView.tsx` | `data-table-preview` |
| `center-panel/ToolDetailView.tsx` | `tool-detail`、name、md/code toggle、`tool-versions-toggle/panel/preview`、`tool-flowchart-toggle/panel`、`tool-fork-diff` |
| `center-panel/AgentDetailView.tsx` | `agent-detail`、name、md/code toggle、`agent-versions-toggle/panel/preview`、`agent-flowchart-toggle/panel`、`agent-fork-diff`、`agent-service-badge`（远端已有） |
| `center-panel/VersionHistoryView.tsx` | `{prefix}-version-pin-{seq}`；加载/错误态由 `loading`/`error` props 驱动 |
| `center-panel/ForkDiffPanel.tsx` | `{testId}-rebuild-base`（工具/Agent 共用差异面板） |
| `center-panel/SpecOutlineView.tsx` | `spec-refine-input/submit/result` |
| `center-panel/ToolEditorView.tsx` | Step2 文档编辑框 `tool-editor-md`（断言纠偏结果写回、文档编辑后概览刷新） |
| `center-panel/RepositoryView.tsx` | `tool-repository`、count、search、card |
| `center-panel/DatasetRepositoryView.tsx` | `dataset-repository` |
| `center-panel/SettingsView.tsx` | `settings-view`（两种权限分支） |
| `center-panel/UsersView.tsx` | `users-view`（两种权限分支） |
| `center-panel/CronJobsView.tsx` | `cron-jobs-view` |
| `center-panel/TaskMonitorView.tsx` | `task-monitor-view`（PR #29 起为真实任务监控页根容器） |
| `center-panel/OrchestrationView.tsx` | `orchestration-view`（方案装配页根容器） |
| `center-panel/FilePreviewView.tsx` | `file-preview` |

约束：只新增 `data-testid`；当前锚点均在根容器/元素属性上，不影响布局。未修改任何事件、请求、接口结构。

## 8. 故障注入自证

2026-11-13：

1. 临时把 `DataPreviewView` 的 `setPreviewFiles(dataset.id, d.files)` 改为空数组；
2. 运行 `run_e2e.py --grep preview_files`；
3. 用例按预期失败，输出：

```text
接口有数据但页面没有消费：GET http://127.0.0.1:5183/api/data/e2e-dataset/preview
字段：files[].name
未出现在页面上的值（3/3）：README.md、sample.csv、sample.png
页面可见文本摘要：E2E 数据集 正在读取文件列表…
```

4. 恢复代码后全量通过（当时基线 31/31；当前基线 59/59）。

## 9. 已知限制

- `tsc -b --force` 为 0 个类型错误（原 17 个既有错误已随基线收敛）；E2E 仍默认使用 Vite dev。
- `pytest -q -m unit` 在 HEAD `a58c589`（2026-12-24）实测为 609 通过 / 3 失败 / 8 跳过（更早历史基线曾为 608/3/8、546/3/5）；3 个失败均非本轮改动回归：
  - `test_symlink_escape_rejected` 需要 Windows 符号链接特权（`WinError 1314`），属环境限制。
  - `test_llm_gen_config.py::test_gen_key_falls_back_to_provider_env` 受宿主 `.env` 的真实 `LLM_API_KEY`（默认 provider=deepseek 时经 `_load_dotenv` 注入 `os.environ`）串扰；用 `LLM_API_KEY=` 或 `LLM_PROVIDER=openai` 运行即通过，属既有的测试环境隔离问题。
  - `test_review_enforce_per_tool.py::test_builtin_tools_have_zero_block_hits`：`batch-ai-bbox-labeling / dataset-prepare / image-quality-cleaner` 命中 `os.replace`、`milkshake-data-analysis` 命中 `os.makedirs` 的既有 block 规则；基线 `ae5d06f` 的规则与工具代码与当前一致，属既有失败。
- 当前平台集成测试在 Linux 下运行。Windows 导入兼容测试使用模拟环境，未覆盖原生 Windows 全链路。
- `test_chat_new_session_agent_start.py` 依赖真实 LLM/外网，默认排除；需真实环境时单独运行：
  `.\venv\Scripts\python.exe -m pytest tests/e2e/test_chat_new_session_agent_start.py -q --run-e2e -m e2e_live`。
- `TaskMonitorView` 用例在临时用户目录写入 `run.db` 与 `run_audit.db`，通过真实工作台接口读取，检查已结束任务不显示取消按钮。在线宿主的令牌校验与取消另由集成测试覆盖，浏览器用例不执行真实在线取消。
- **数据预览请求失败时当前实现会静默显示空态**（`fetch(...).catch(() => setLoading(false))`），没有错误提示；这是产品侧可改进点，E2E 验证成功路径，API 层已覆盖 preview 404，UI 错误态仍待补。
- **聊天历史附件缺少前端 key 兜底**：`MessageBubble` 使用 `att.id` 作为 key，但后端历史里只持久化 `fileId`，加载带附件的历史时会触发 React “Each child in a list should have a unique key” 警告。当前附件用例会在结束时清掉本次会话避免污染后续用例；产品侧建议改为 `att.id || att.fileId || ...`。
- 工具执行回归只覆盖 4 个低依赖 fast 工具；重工具需要独立 venv/数据/外网，登记为 excluded。
- **V5 Agent 派生线（2026-11-30 已修复并回归）**：旧实现把 `forked_from` 写进公共层 registry，私有层没有条目，导致 `fork-sync` 被公共层闸门判 403、徽章也不显示「我的副本」。修复后 `AgentRegistry.update` 只写私有层（系统身份的私有根即系统根），并对旧副本提供 `_heal_legacy_fork` 收敛；`test_17_fork_sync.py` 断言 `forked=true`、公共条目无 `forked_from`、空 files=400、不存在文件=skipped，并有新增单测覆盖。
- **`/api/{tool|agent}/{id}/flowchart` 目前仅 API 覆盖**：前端 `FlowchartPanel.tsx` 与 `toolApi.flowchart` / `agentApi.flowchart` 无调用点（详情页展示的是 `BusinessFlowPanel`），因此按 `api` 模式登记，不做 DOM 对账。
- 文档节点精化用例依赖编辑器链路（详情 → 编辑 → Step2 → 文档要点概览）；若后续编辑器信息架构调整，需同步更新 `test_18_spec_refine_sse.py` 的导航步骤（断言核心不变：必须渲染「改后」）。
- 48 条路由显式排除，主要类别：Agent 生成/运行时控制、工具 LLM 生成/自动调试/装依赖、迁移包导入、模型注册、数据目录扫描/归属改写、全局 LLM 配置写、cron 真实触发、工具沙箱执行。每条原因见 `coverage-manifest.json`。
- 未验证 UI 视觉回归、跨浏览器、移动端。
- 数据集编辑 UI 用例通过 Playwright `expect_file_chooser` + 目录 `set_files` 驱动文件/目录上传，断言绑定 input 的 `webkitdirectory`/`multiple` 能力、目录上传后请求与目录树 DOM、以及删除最后对象时的页面错误提示；操作系统原生选择器窗口的外观本身不在自动化范围。只读数据集的后端写入拒绝（409）由 API 用例覆盖。
- **IDE 沙箱的 safe-delete 拦截器会让删除类接口偶发 500**：在带 `sitecustomize` safe-delete shim 的环境里跑全量，`DELETE /api/{tool|agent}/{id}/fork` 走 `shutil.rmtree` 时可能被转到回收站并失败
  （后端日志 `[safe-delete][SAFE_DELETE_FAIL_CLOSED] ... reason: trash-failed`），表现为 `test_17` 的 `finally` 断言 200 失败；单条重跑与再次全量均通过，属环境偶发，不是产品缺陷。
  判别方式：后端日志命中该标记即归环境，不要放宽 `finally` 的 200 断言（它守的是「取消派生必须真的删掉私有副本」这个契约）。

## 10. 报告与产物

| 产物 | 位置 |
|---|---|
| 中文摘要 | `dist/e2e-report/summary.md` |
| pytest JUnit | `dist/e2e-report/junit.xml` |
| 路由覆盖 | `dist/e2e-report/coverage.md/json` |
| 工具报告 | `dist/e2e-report/tools.md/json` |
| 失败截图 | `dist/e2e-report/screenshots/` |
| 运行日志/假 LLM 流水 | `.runtime/e2e/<run-id>/logs/` |

成功运行自动删除 run-dir；失败或 `--keep` 保留现场。报告不写入密码、Token 或完整凭据。

## 11. 2026-11-30 修复回归

| 修复项 | 验证方式 | 结果 |
|---|---|---|
| V5 Agent 派生线（fork 血缘写进公共 registry → fork-sync 403） | `test_17_fork_diff_and_sync`：`fork-status.forked=true`、公共条目无 `forked_from`、fork-sync 空 files=400、不存在文件=skipped、`fork-base` 重建成功；新增 `AgentRegistry.update` 单测 | 通过 |
| UX P1-2 版本列表加载态误报「暂无历史版本」 | `test_13` 用 CDP 注入 1.5s 网络延迟，断言首次加载显示「正在加载历史版本… / 加载中…」且不出现空态 | 通过 |
| UX P1-3 版本面板无保留入口 | `test_13` 点击「保留」→「取消保留」并回读 `/versions` 断言 `pinned` 由 true 变 false | 通过 |
| UX P1-4 强制覆盖无确认 / unknown 死路 | `test_17` 断言强制覆盖弹确认框、取消后本地内容不变、确认后同步；删除 fork-base 模拟旧副本，断言 unknown 展示「无法判断」、提供强制覆盖与「重建对比基准」，重建后 `base_available=true` | 通过 |

补充：

- 新增路由 `POST /api/{tool|agent}/{id}/fork-base` 已纳入台账（162 操作 / 113 应覆盖）。
- 删除工具是「取消注册、不删盘」，同 id 复用会继承版本库；`test_13` 的 UI 用例改用独立工具 id，避免跨用例污染。
- unknown 场景由测试临时删除 `SB-USER/<uid>/fork-base/tools/<id>` 模拟 V5 之前的旧副本，只影响临时 `SOTABAND_HOME`。

## 12. 2026-12-14 全量回归（规格精化 + 澄清流式思考）

| 项 | 验证方式 | 结果 |
|---|---|---|
| 工具规格前置澄清 `clarify-spec-stream` / `clarify-config` | `test_19`：Step1 首轮问题渲染 + 思考面板（折叠显示字数、展开可见 reasoning）→ 选答案 → 第 2 轮请求体断言 `round=2`、`clarifications[0].answer` 与轮次 1 问题文本；`clarify-config` 断言 `timeout_seconds>=10`，并确认 Step1 挂载时 UI 真的发起该请求。非流式 `clarify-spec` 由同文件的 API 用例保住命中与载荷契约 | 通过 |
| 生成后对话式纠偏 `refine-spec-chat` | `test_19`：请求体携带当前文档全文（不含指令 token）→ 断言「已修改：功能概述」→ 文档编辑框写回 `返回固定值 42。`，且 `改动说明` 注释不入文档 | 通过 |
| 本地改动：节点精化必须带 `spec_md`（新建工具无落盘副本） | `test_18`：详情 → 编辑 → 要点概览 → 这段有问题 → SSE 必须收到 `done` 并渲染「改前/改后」 | 通过 |
| 本地改动：文档编辑后要点概览 500ms 防抖刷新 | `test_19`：展开概览记录「N 个段落」→ 编辑文档追加新章节 → 断言段落在防抖后增加（面板不再被清空/收起） | 通过 |
| 本地改动：生成中不挂载概览（避免逐 token 重解析/调模型） | 由 `test_18` 的编辑态挂载路径与 `test_19` 的概览刷新路径共同覆盖；生成期挂载未单独断言 | 覆盖（生成期挂载无直接断言） |

补充：

- 台账修正：`POST /api/tool/{tool_id}/refine-spec-node-stream` 一直被 `test_18` 端到端驱动，却因历史排除清单停留在 `excluded`；本轮移出排除并标为 `ui-action`。`classify_manifest.py` 现在允许 `excluded` 条目在移出清单后重新归类，避免「理由过期」永久静默。
- `spec-outline` / `spec-table` 从默认 `api` 改为 `ui-consume`（由 `test_18` 的要点概览消费）。
- 假 LLM 新增确定性规则：`E2E_CLARIFY_PROBE`（第 1 轮问题）、`后者覆盖前者`（仅第 2 轮用户内容包含该短语）、`E2E_SPEC_CHAT_PROBE`（整篇纠偏后的完整文档）。
- 本机 `tsc -b` 为 17 个既有错误（基线由 19 降至 17），本轮改动文件 0 新增。
- `ae5d06f` 独立复核：`route_inventory.py --check` exit 0（169 操作）；小范围 `--grep clarify` 5 条全绿；工具 fast 4/4；全量 52 通过 / 0 失败 / 121 覆盖。首轮全量出现过一次 `test_17` 的 DELETE fork 500，按后端日志归因为沙箱 safe-delete 偶发（见第 9 节），单条重跑与二次全量均绿。

## 13. 2026-12-17 全量回归（PR #29 onboard 工作台 + PR #30 引用文件注入/max_tokens 改动）

| 项 | 验证方式 | 结果 |
|---|---|---|
| 方案装配 UI（`OrchestrationView`） | `test_21`：预置方案 → 打开「方案装配」断言 `GET /api/schemes` 与 `GET /api/schemes/{id}` 回填列表与表单 → 新建 → 静态校验失败原因渲染 → 添加角色绑定 Agent → 校验通过 → 保存（断言 POST 载荷 scheme_id/name/trigger_types/agent_id/enabled）→ 刷新 → 改名保存（PUT，再 API 回读持久化）→ 启用/停用（开关 aria-checked 与 API 状态一致）→ 确认框删除 | 通过 |
| 任务监控 UI（`TaskMonitorView`） | 以当时版本的临时用户库验证总览、列表、详情、产物、审计与筛选。当前 Run 契约见第 5 节。 | 通过 |
| 设置页 max_tokens 字段（PR #30） | `test_07`：`GET /api/config/llm` 返回 `max_tokens` 与 `gen.max_tokens_override`，断言两个输入框数值回显与 `LLM_MAX_TOKENS` / `LLM_GEN_MAX_TOKENS` 提示渲染；`POST /api/config/llm` 仍排除（会改写仓库 `.env`） | 通过 |
| Step1 引用文件（PR #30） | `test_19`：OS 拖入 CSV → `POST /api/file/upload` → 插入 `[文件: e2e-ref.csv (f_xxx)]` → `clarify-spec-stream` 请求体含标记 → 后端提取文件内容注入模型 → 假 LLM 规则只在文件内容命中 `E2E_REF_SHEET_MARKER` 时返回 `E2E_CLARIFY_REF_Q1`（渲染问题卡片+思考面板 E2E_CLARIFY_REF_THINK）；树内拖拽文件节点插入可读标记；`finally` 删除工具与上传文件 | 通过 |
| 引用文件提取 / prompt 注入 / 视觉兜底 / max_tokens 钳制 | PR #30 新增/改动单测与 API 测试：`tests/test_file_content_extract.py`、`tests/test_tool_file_refs.py`、`tests/test_llm_max_tokens.py`、`tests/api/test_tool_stream_api.py` 两个引用注入用例、`tests/unit/test_offline_dependency_policy.py` 文件解析依赖探测 | 74 条相关用例通过 |
| 台账修正 | 当时将 8 个方案接口和 4 个监控读取接口登记为页面真实驱动。 | 通过 |

补充：

- 路由台账 `route_inventory.py --check` exit 0（183 操作）；全量 `run_e2e.py`：59 通过 / 0 失败 / 0 跳过，路由覆盖 135/135（100%），未匹配请求 0，工具静态 58/58，工具 fast 4/4。
- 假 LLM 新增规则 `E2E_REF_SHEET_MARKER`（`reasoning=E2E_CLARIFY_REF_THINK`，问题 `E2E_CLARIFY_REF_Q1`）；规则只匹配文件提取内容，提取断链时问题卡片不会出现。
- 生产锚点清单补充登记 PR #29 的 `open-orchestration` / `open-task-monitor` / `orchestration-view`，并把 `task-monitor-view` 描述更新为真实页面根容器（26 → 28 处）。
- 首轮小范围运行 任务监控 UI 用例 失败为测试自身时序问题：同步 Playwright 的 `page.on("response")` 回调只在调用 Playwright API 时派发，纯 `time.sleep` 轮询收集列表看不到后续响应；改为在轮询谓词里 `page.wait_for_timeout(100)` 泵事件后通过，属于测试自身而非产品缺陷。
- 本轮 `test_17` 未触发沙箱 safe-delete 偶发 500。
- `tests/e2e/full/test_21_workbench_ui.py` 为新增文件；`python -m ruff check` 对新增/改动用例无告警。

## 14. 2026-12-18 全量回归（数据集对象增删/编辑）

| 项 | 验证方式 | 结果 |
|---|---|---|
| 新增路由 `POST /api/data/{dataset_id}/files` / `DELETE /api/data/{dataset_id}/files` | `route_inventory.py`（185 操作）登记并在 `classify_manifest.py` 的 `UI_ROUTES` 标为 `ui-action`（`test_22_dataset_edit.py`）；`test_22` API 用例覆盖添加文件/子目录（`rel_paths`）→ 文件清单/`file_count`/`formats`/MD「数据集目录」同步、同名 409、路径穿越 400、删除文件与目录树、删除最后对象 400、非托管 `e2e-dataset` 只读 409 | 通过 |
| 浏览器消费（`DataPreviewView` / `DatasetFilesPanel`） | `test_22`：打开临时托管数据集 → 点击「添加对象」→ `FileChooser` 绑定文件 input（不带 `webkitdirectory`）→ 选择 `e2e-added.csv`（POST 200，响应 files/file_count 与页面新文件行、计数「2 个文件」对账）→ 重复上传（POST 409，顶部错误条展示「已存在同名对象」）→ 删除按钮弹确认框，取消后行仍在，确认后 DELETE 200、预览刷新行消失且计数回到 1；`e2e-dataset` 显示「只读」徽章且无添加入口 | 通过 |
| 文件夹追加与对抗性回归（原作者修复后加严） | `test_22`：断言 `data-preview-add-folder-input` 带 `webkitdirectory`+`multiple`；点击「添加文件夹」→ `FileChooser` 绑定目录 input 且 `webkitdirectory=true` → `set_files(真实目录)` 上传含嵌套子目录的目录 → POST 返回路径保留 `<folder>/root.txt`、`<folder>/sub/nested.md`，页面目录名/嵌套文件行与计数「3 个文件」对账 → UI 删除目录（确认框 + DELETE 200）后目录内文件行消失、计数回到 1 → 删除最后一个 `seed.txt` 返回 400，页面弹出「删除失败」提示（含「最后一个对象」），关闭后文件行仍在、计数仍为 1 | 通过 |
| 生产锚点 | `DataPreviewView.tsx` / `DatasetFilesPanel.tsx` 仅新增 `data-testid`，同步登记 `production-changes.json` 与 `selectors.py`；锚点条目仍为 28 处（更新既有两处描述） | 通过 |
| 新增单测 | `tests/test_dataset_edit.py` 26 条（23 passed / 3 skipped）；相关 5 个单测文件（dataset_edit、upload_delete、rel_path 校验、data_registry_claim、user_files）合计 154 条（151 passed / 3 skipped）。skipped 为 Windows 无权限创建符号链接的 3 个用例，Linux/macOS 可执行 | 通过 |

补充：

- 本轮全量 `run_e2e.py`：**63 通过 / 0 失败 / 0 跳过**，路由覆盖 137/137（100%），未覆盖 0，未匹配请求 0；工具静态 58/58；`--only tools --tool-profile fast` 4/4；`tsc -b --force` 0 错误；`route_inventory.py --check` exit 0。
- 首轮小范围运行 `test_dataset_files_edit_api_contract` 失败为测试自身断言问题：后端文件清单的 `path` 用 `str(Path.relative_to())` 生成，Windows 上分隔符为反斜杠（前端由 `filePathOf` 归一化）；改为断言前 `replace("\\", "/")` 后通过，非产品缺陷。
- 首轮 UI 用例只断言「添加文件夹」按钮可见、未真实点击，漏掉了「目录 input 在条件渲染后挂载、空依赖 effect 执行时 ref 为 null → `webkitdirectory` 缺失，弹窗退化成选文件」的产品缺陷；原作者改为回调 ref 设置 `webkitdirectory` 后修复。本轮加严 `test_22`：真实点击入口、`expect_file_chooser` 断言绑定 input 与能力属性、真实目录上传验证嵌套路径/DOM、以及删除最后对象的 UI 错误冒泡，复跑全量通过；相关判断规则写回技能 `heuristics.md` H15-H17，流程红线写回 `SKILL.md`。

### 14.1 2026-12-19 通用 Run 与工作台回归

- 全量 `scripts/e2e/run_e2e.py` 运行 `20261219-184346-795` 通过 63 项。工作台的 `test_20_workbench_management.py` 和 `test_21_workbench_ui.py` 各通过 2 项。
- 工作台保留 8 个方案接口。Run 监控包含 `GET /api/runs/runtime-overview`、`GET /api/runs`、`GET /api/runs/{run_id}`、`GET /api/runs/{run_id}/audit` 和 `POST /api/runs/{run_id}/cancel`。四项读取由真实页面驱动，受保护取消由 API 测试覆盖。
- OpenAPI、清单和分类台账均为 184 项。136 个必测操作包括 42 项页面读取、37 项页面操作、57 项 API。分类脚本命中的 141 项包含 5 个已排除操作，实际应覆盖项命中 136/136。
- 首次全量运行时，数据预览用例在登录后等待主界面超时。未更改用例或放宽超时，完整重跑通过。两次运行的工作台 4 项均通过。

## 15. 2026-12-24 全量回归（本地两个交互 Agent 跨轮附件 / 路径参数提交）

范围：`main` 领先 `origin/main`（`46f9903`）的两个本地提交 `df531e9`（收紧路径参数识别）与 `8e7a217`（首轮拖入文件跨选工具/选模式恢复、参数收集防误塞与取消词统一）。改动文件为 `resources/agents/implementations/interactive_agent/agent.py` 与两个单测文件；**未新增路由/页面**，未改前端卡片组件。

| 验证项 | 验证方式 | 结果 |
|---|---|---|
| 变更相关单测 | `tests/test_dataset_lookup_exact.py` + `tests/test_workspace_confirm_gate.py` | 60 通过 / 0 失败 |
| `am1` 多候选卡点选 → 模式卡点选 → 执行确认 → 真实执行 | `test_23_agent_attachment_flow.py::test_am1_cross_selection_restore_and_exec_confirm`：请求载荷断言卡片点击 `attachments=[]` 且 `workspaceToolIds` 含临时工具；`random_forest` 只存在于首轮 `original_query`，假 LLM 规则额外要求 `已注入: {"csv_file":`（附件未注入则不命中），证明原话与附件同时恢复；「再想想」不触发执行，「确认」后经网关真实执行，结果卡回显参数与磁盘 CSV 原文一致；同会话换城市工具 `city` 参数精确等于 `{"city": "杭州"}`（跨工具零继承） | 通过 |
| `am2` 未识别选择保持 pending 与取消词清状态 | `test_am2_selection_retry_merge_and_cancel`：选工具阶段发 `@@@###` → 页面提示重选、后端保持 pending；文本 `1` 继续选到工具 C；选模式阶段发 `!!!` → 提示重选模式；`Cancel`（大小写）取消模式选择后发纯编号 `1` 落入 `E2E_REPLY_<run>`（未复活旧模式）；重新出候选后 `不用了` 取消选工具，发纯编号 `2` 同样落入自由对话；全程 0 次工具执行 | 通过 |
| `am3` 附件只填未填路径参数与位置映射 | `test_am3_pending_attachment_scope_and_positional_mapping`：首轮 1 个附件只填 `file_a` 追问 `file_b` → 空文本+第 2 附件填 `file_b` 追问 `model_type` → 仅剩 `model_type` 时再发纯附件弹出「已收到附件，但当前还需要输入 model_type…」且无执行卡 → 输入 `ridge` 后确认执行，`file_a` 仍为第 1 文件内容、`file_b` 为第 2 文件内容、无空串值 | 通过 |
| `am4` `sample_ids` 不被误判为路径 | `test_am4_sample_ids_accepted_as_plain_string`：`sample_ids` 描述含「图像」；追问时回答 `c201` 直接接收并转为追问 `source_csv`（页面不出现「需要一个文件路径 / 没有找到」）→ 纯附件填入 `source_csv` → 确认执行回执 `sample_ids=="c201"` 且 `source_csv` 指向临时用户目录内真实 CSV 原文（单模式不附加 `mode`） | 通过 |
| 路由台账与门禁 | `route_inventory.py --check` exit 0（185 操作，两个提交未改路由）；刷新后 `coverage-manifest.json` 分类计数不变（`ui-consume` 42 / `ui-action` 37 / `api` 58 / `excluded` 48），`excluded` 重归类逻辑仍在；全量覆盖 137/137（100%），未覆盖 0，未匹配请求 0 | 通过 |
| 工具与类型门禁 | 全量前 `--only tools --tool-profile fast` 4/4、静态 58/58；全量静态 58/58；`tsc -b --force` 0 错误 | 通过 |
| 全量回归 | `run_e2e.py`：**67 通过 / 0 失败 / 0 跳过**（另有 `test_chat_new_session_agent_start.py` 的 `[auto]`/`[manual]` 2 条 `e2e_live` 参数化用例按 `-m` 排除，非运行时 skip），`pytest=0 coverage=0 tools=0` | 通过 |
| 全量 unit 基线对比 | `pytest -q -m unit`：608 通过 / 3 失败 / 8 跳过，3 个失败与文档第 9 节既有失败完全一致（`test_gen_key_falls_back_to_provider_env` 以 `LLM_API_KEY= LLM_PROVIDER=openai` 单独复跑通过，确认是宿主 `.env` 串扰） | 无新增失败 |

测试夹具改动（均为测试侧，生产代码 0 改动，锚点仍 28 处）：

- `scripts/e2e/fake_llm_server.py` 新增可选 `all_match` 字段（多个子串须同时出现在消息文本中，与 `match` 互斥回退，支持 `{{nonce}}` 替换并写入 `matched` 日志），完全向后兼容旧单 `match` 规则。
- `tests/e2e/fixtures/llm-script.json` 新增 9 条 `E2EAM_*` 规则，把「阶段固定提示词 + 当次 run_id 场景标记 + 已注入参数片段」绑定为一条规则，避免多阶段 prompt 互相误命中或默认回复掩盖断链。
- 新增 `tests/e2e/full/test_23_agent_attachment_flow.py`（4 条浏览器用例），每个用例独立新会话并在 `finally` 清理会话、工作空间条目与临时工具；测试文件 `ruff check` 0 告警。

本轮测试侧问题（非产品缺陷）：

- 首轮小范围 `am1` 断言 `workspaceToolIds` 包含临时工具失败（实收 `[]`），同轮 `am2/am3/am4` 已通过。根因：测试用 `api` 调 `/api/tool/workspace` 写后端时，`MainLayout` 首载的 `fetchFromApi()` 已执行完，前端 `useWorkspaceToolStore` 内存清单未更新。修复测试：写夹具后刷新一次页面重拉清单并等 `networkidle`，小范围 4/4 与最终全量 67/67 通过。经验已回写技能 `pitfalls.md`。
- `--grep` 子集运行时 `run_e2e.py` 仍执行全量路由覆盖门禁，故会出现 `pytest=0` 而 `coverage=1`（列出未被子集触碰的路由）；判定子集结果看 pytest/JUnit，最终以不带过滤的全量运行为准。
- 全量测试的 `--only tools` 单跑发生在最终全量之前，其 `tools.md` 会被随后的最终全量静态冒烟报告覆盖；fast 4/4 结果以该次命令输出与摘要记录为准。

UX 观察（只建议，不改代码）：

- **P2｜后端仍等重选、前端候选卡已禁用**：未识别的选工具回复后，后端保留 `_pending_confirm` 并回复「请回复编号或工具名称来选择要使用的工具。」（`resources/agents/implementations/interactive_agent/agent.py:335-341`），但前端 `ToolConfirmCard` 因后续出现新消息触发 `hasLaterMessage` 把所有按钮禁用并显示「已失效」（`frontend/src/components/center-panel/InlineCard.tsx:812-817`；`ModeSelectionCard` 同理见 `873-878`）。本轮已在浏览器链路实证重选提示后按钮 `disabled=True`。建议：候选/模式选择卡的禁用条件主要看 `data.selected`（已作答）或执行终态；对「未识别选择」的引导轮不判失效（或由后端重发可点选卡），避免后端 pending 与前端可点状态不一致。
- **P2｜卡片快捷动作会夹带输入框待发附件**：`ToolConfirmCard` / `ModeSelectionCard` 的点击调用 `sendDirectMessage`（`frontend/src/stores/chat-store.ts:557-562`），后者设置 `inputText` 后直接调 `sendMessage()`，而 `sendMessage` 会把当前 `attachedFiles` / `pathRefs` 一并打包发送。若用户已拖入第 2 个文件 chip、转而点击模式卡或候选卡，这个待发文件会附在选择消息上（补参阶段还可能被当作参数答案填入）。建议：卡片快捷动作使用不消费输入草稿附件的发送通道（仅发送选择文本），或在输入框有未发附件时给出明确提示。

## 16. 2026-12-24 复检（作者修复上述两条 UX 建议）

作者修改以未提交工作区形式落在 HEAD `8e7a217` 上（HEAD 未变），涉及 `InlineCard.tsx`、`chat-store.ts`、`interactive_agent/agent.py`、`tests/test_workspace_confirm_gate.py`，并同步更新了 `test_23` 的 `am2`。复检**只改测试侧**，未改作者任何产品文件或单测（收尾核对 `git diff --numstat` 与作者原始改动逐项一致）。

### 16.1 两条 UX 修复本身的结论

| 修复项 | 作者改法 | 复检结果 |
|---|---|---|
| UX #1：未识别重选后旧候选/模式卡失效 | 后端在工具选择、模式选择、Agent 候选选择三处未识别分支补发新卡（抽取 `_candidate_select_card` / `_mode_select_card` 共用构建器），旧卡继续按 `hasLaterMessage` 失效；`workspace-exec` 确认门模糊回复不重发卡（避免 auto 策略自动执行缓存参数） | **生效**：`am2` 实证旧卡禁用、新补发卡可点，`Cancel`/`不用了` 取消后探针不复活旧 pending；作者新增的单测断言 `workspace-exec` 重试零卡片、补发卡无 `kind`（不触发 auto），相关单测 61/61 通过 |
| UX #2：`sendDirectMessage` 夹带并清空输入草稿 | `sendMessage` 新增可选 `{content, attachments}` 参数，`sendDirectMessage` 调 `sendMessage({content: content.trim(), attachments: []})`，不读取也不清空 `inputText`/`attachedFiles`/`pathRefs` | **生效**：除作者 `am2` 的普通草稿断言外，复检新增对抗用例 `test_am6_adversarial_draft_not_leaked_to_candidate_or_mode_card`——草稿文字故意含另一候选工具名 `name_i` 和数字 `2` 且带草稿附件 chip，连点候选卡和模式卡两次，两次请求均严格 `content==选择文本` 且 `attachments==[]`，草稿文字与 chip 全程保留；用户随后编辑文字主动点发送时 chip 的 `fileId` 原样送达后端（用「取消」结束执行门且确认工具未执行） |
| 顺带排查：其他 `sendDirectMessage` / `sendMessage` 调用点 | 核对全部引用：`start_agent` 自动续跑原话（`chat-store.ts:511-514`）、`AddWorkspaceToolCard` 加入后重发原需求（`InlineCard.tsx`）、`workspace-exec` auto 确认队列（`chat-store.ts:693-694`，`finally` 中 `isSending` 先归位再执行，语义兼容）；`AgentDetailView.tsx` 的 `sendMessage` 是组件内同名局部函数，不存在把 `MouseEvent` 当 `opts` 传入的问题；`tsc -b --force` 0 错误 | 未发现新问题 |

### 16.2 新引入的回归（产品问题，未修复，保留复现用例）

| # | 级别 | 现象 | 复现结果 |
|---|---|---|---|
| R1 | P1（本轮 UX 修复直接引入，每次首轮出选择卡必现） | **新下发的未作答选择卡/模式卡在 `isSending` 忙窗内被误标「已失效」且不可点，流结束后才恢复**。实测（假 LLM 给标题总结加 2s 延迟）：忙窗内（`chat-input` 仍 disabled，即 `isSending=True`）卡片头部文本为 `'请确认要使用的工具\n已失效'`、`button_enabled=False`；SSE 结束后同一卡片恢复 `'请确认要使用的工具\n2 个候选'`、`button_enabled=True`。该用例在小范围与两轮全量中 **3/3 稳定复现** | 未通过（`test_am5_new_card_busy_window_not_marked_expired` 保留为失败断言，未 skip/放宽） |

完整根因链（每一环均有代码/运行证据）：

1. `frontend/src/components/center-panel/InlineCard.tsx:819`（`ToolConfirmCard`）与 `:881`（`ModeSelectionCard`）把 `isSending` 加进 `disabled`，而卡片头部徽标在 `:831-833`、`:895-897` 直接用同一个 `disabled` 渲染 `'已失效'`——把「暂时忙（busy）」混同成「已失效（expired）」。
2. `isSending` 复位比预期晚得多：`frontend/src/services/api/chat.ts:157-170` 的 `case 'done'` 只做 `yield` + `break`（仅跳出 `switch`），继续 `while` 循环读 SSE 直到 EOF；`chat-store.ts:750-753` 也只在 `for await` 结束后的 `finally` 里 `set({ isSending: false })`。
3. 后端 `app/api/routes/chat_routes.py:242` 注释写「done 先透传，前端立即结束回复（isSending 复位）」，但代码在 yield `done` 后执行 `await asyncio.wait_for(asyncio.shield(title_task), timeout=30)` 等 `_summarize_title`（首轮一次 LLM 调用，最长 30s，真实 LLM 常见 1–5s）完成并 yield `title` 后才 `return` 关闭 SSE。因此首轮新卡片（位于最后一条消息、`hasLaterMessage=False`）在标题总结的几秒内会一直显示「已失效」且点不动，随后自动变回「N 个候选」。

给作者的修复建议（未代改）：

- **直接修复（`InlineCard.tsx`）**：区分 `expired = answered || !!execStatus || hasLaterMessage`（`ModeSelectionCard` 去掉 `execStatus`）与按钮禁用 `disabled = expired || isSending`；徽标三元只按 `expired` 判「已失效」，非 `expired` 显示「N 个候选 / N 个模式」。也可在 `handleSelect` 开头先查 `useChatStore.getState().isSending` 直接 return 再调 `markCardSelected`，双重防止忙态误标。
- **对齐既有契约（可选但建议）**：`chat_routes.py:242` 本希望 `done` 到达即复位 `isSending`，而 `chat.ts` 未在 `done`/`stopped` 后结束读取。若让 `done`/`stopped` yield 后直接 `return`（关闭 reader），`title` 帧虽然不再走 `onTitle` 回调，但 `chat-store.ts:755` 本来就有 3s 后 `sessionsVersion + 1` 的兜底刷新（`finally` 也会立即 bump 一次），历史标题仍会刷新，同时避免标题总结阻塞下一轮输入与卡片点击。

### 16.3 本轮门禁与失败分类汇总

最终全量命令：`.\venv\Scripts\python.exe scripts\e2e\run_e2e.py`（运行 ID `20261224-132729-231`，无 `--grep`/`--only`，失败现场自动保留）。

| 项 | 结果 |
|---|---|
| 最终全量 E2E | **68 通过 / 1 失败 / 0 跳过**（共 69 条非 live；2 条 `e2e_live` deselected）。唯一失败为第 16.2 节 `am5` 产品回归复现；`exit_code=1`（`pytest=1 coverage=0 tools=0`） |
| 路由覆盖 | 137/137（100%），uncovered 0，未匹配请求 0，显式排除 48；185 操作不变，`route_inventory.py --check` exit 0 |
| 工具回归 | 全量前 `--only tools --tool-profile fast` 4/4；静态冒烟 58/58（全量内同样 58/58） |
| 前端类型检查 | `tsc -b --force` 0 错误（与基线一致） |
| 全量 unit | `pytest -q -m unit`：609 通过 / 3 失败 / 8 跳过（比上轮 608 多 1 条通过即作者新增单测；3 个失败仍为文档第 9 节既有基线失败，无新增） |

其他失败/测试侧问题及处理（均不掩盖产品结论）：

1. **首轮小范围 `am1` 失败（测试自身时序，已修测试）**：作者给卡片加了 `isSending` 禁用后，`_click_chat_action` 在 `wait_for(visible)` 后立即做布尔快照 `assert locator.is_enabled()`，撞在标题总结未完成的忙窗上直接失败（同轮 `am2` 靠毫秒时序通过，属典型抖动）。修复测试：改为 `wait_until(lambda: locator.is_enabled())` 条件等待恢复后再真实点击（不放宽最终可点断言）；作者 `am2` 内其余 4 处即时 `is_enabled()` 快照同样改为条件等待。这只消除测试竞态，产品误标「已失效」问题由独立的 `am5` 专门判定并稳定暴露。
2. **全量首轮及一次单跑中 `test_mission_monitor_ui` 在 `finally` 报 `mission.db` `WinError 32`（测试清理隔离缺陷，已修测试根因）**：
   - 用例全部业务断言（至 `test_21_workbench_ui.py:541-544` 关闭自动刷新）均已通过，挂在 `finally` 547 行 `unlink(mission.db)`，栈底在沙箱 `sitecustomize.py` 的 `_safe_path_unlink` → `_try_trash` → `_orig_unlink` 报 `[WinError 32] 另一个程序正在使用此文件`。
   - 逐环查到的原因：`TaskMonitorView.tsx:142-150` 的 `useEffect` 依赖为 `[auto, refresh]` 且函数体先无条件 `void refresh()` 再 `if (!auto) return`；因此 `auto.uncheck()` 这一动作本身立即新发一轮 `/api/missions` 请求，而 `finally` 紧接着就去 `unlink`，撞上后端 `mission_routes.py:45-54` `snapshot()` 尚未返回响应（`closing(sqlite3.connect)` 未退出）的请求句柄。Windows 下 SQLite 句柄未释放不可删文件，表现成时序竞态。
   - 测试侧根因修复（未改产品代码、未加 `sleep`、未放宽断言）：在 `finally` 中先真实点击切回对话页卸载 `TaskMonitorView`（等 `task-monitor-view` `detached`，触发卸载 `clearInterval` 而非 `auto` 变更 `refresh`），再 `page.wait_for_load_state("networkidle")` 排空在途请求，最后删除临时库并恢复备份。单跑通过，最终全量 `test_21` 亦通过。
3. 本轮测试夹具新增：`fake_llm_server.py` 规则支持可选 `delay_ms`（在返回该规则响应前延迟对应毫秒，模拟慢模型）；`llm-script.json` 新增 `E2EAM_M6_*`（`am6` 两工具匹配/空参数规则）与 `E2EAM_UX_SLOW_*`（`am5` 两工具匹配规则 + 带 2000ms `delay_ms` 的标题总结慢响应规则，marker 绑定 `run_id`，不影响其他用例）。

现场保留：

- 最终全量（68 通过 / 1 失败）：`.runtime/e2e/20261224-132729-231/`（`logs/pytest.log`、`fake-llm.jsonl`、`backend.log` 及 `dist/e2e-report/` 报告）；`summary.md` 对应该次全量。
- 小范围 `am5` 首次复现现场：`.runtime/e2e/20261224-131907-973/`；`mission.db` 清理竞态复现现场：`.runtime/e2e/20261224-132524-238/`（修复前）。未做任何删除现场操作。

## 17. 2026-12-24 第三轮复检（作者改忙时队列补发方案后）

作者本轮仍未 commit（HEAD 保持 `8e7a217`），调整了两处：
- `frontend/src/components/center-panel/InlineCard.tsx`：把 `isSending` 从 `ToolConfirmCard` / `ModeSelectionCard` 的 `disabled` 中撤掉，恢复只看终态（徽标不再误标「已失效」，忙窗内按钮允许点击）。
- `frontend/src/stores/chat-store.ts`：新增模块级 `deferredDirectSends: Array<{sessionId, content}>` 与 `flushDeferredDirectSends(get)`（`:254-268`）。`sendDirectMessage` 在 `isSending` 时把选择文本压入队列返回，不再直接丢弃；在 `sendMessage` `finally`（`:787`）与 `explainPlatformReceipt` `finally`（`:571`）冲刷，仅补发 `sessionId` 与当前会话一致的条目（不一致直接丢弃），`resetForUserSwitch`（`:352`）清空队列。`sendMessage` 的 `done` 帧卡片合并（`:747-766`）在合并 `taskTerminal` 之外也保留本地已写入的 `selected`。
- 作者同步在我们上一轮 `test_23` 中保留了 `am5`（原断言未动），并新增 `test_am7_busy_window_click_deferred_and_not_lost`（忙窗点候选 #2 → 立即「已选择」→ 补发一次 `我选择第2个工具…` → 后端追问 `csv_file`，卡片不被 `done` 快照冲掉）。本轮我们没有改动作者的 `am5`/`am7`，只在 `am8`–`am10` 增加队列边界覆盖。

### 17.1 复检结论

1. **上一轮 P1 回归（新卡在忙窗误标「已失效」）已修复**：`am5` 原断言原样通过；`am1`–`am7` 7 条小范围一次全过（`pytest=0`）；相关单测 61/61 通过；`tsc -b --force` 0 错误。
2. **队列主链路及切会话隔离验证通过（新增用例）**：
   - `test_am8_busy_window_mode_card_deferred_and_restored`（**通过**）：针对 `am7` 未测的模式卡，首轮带 CSV 与原话 `random_forest` 触发多模式选择卡 → 在 2s 标题总结忙窗点击 `predict` → 请求在忙窗结束后才补发（本地先显示 `已选择 predict`），请求体严格 `content=="predict"`、`attachments==[]`；后端恢复首轮 `csv_file` 与原话 `model_type` 直接进执行确认卡 → 确认执行后工具回执参数与 CSV 原文完全一致（假 LLM 参数规则带 `已注入: {"csv_file":` 防假绿）。
   - `test_am9_deferred_queue_dropped_on_new_session`（**通过**）：忙窗点卡排队（确认请求尚未补发、输入框仍 disabled）后立即点击「新建对话」（`chat-new-session` 在忙时也可点）→ 等旧流结束、队列冲刷完成且 `chat-input` 恢复后，再在新会话主动发一条普通探针消息。通过请求监听断言补发后所有 `/api/chat/send` 中**零**条 `content` 以「我选择」开头的请求，DOM 中也只有 1 条用户消息且无旧工具名（既没发到新会话，也没残留稍后偷发）。
3. **发现 1 处新引入的队列交叉缺陷（未修复，保留复现用例 `am10`）**：

| # | 级别 | 现象 | 复现与证据 |
|---|---|---|---|
| Q1 | P2（新引入队列与停止语义冲突，触发窗口窄但后果是用户「停止」被静默反转） | **忙窗内点卡入队后、尚未补发时点击「停止」，停止后队列仍立即补发，自动向同一会话发起新对话并重新执行**。用例先断言点停止前输入框仍 disabled（证明请求还压在队列里没发），再点 `chat-stop`（`/api/chat/stop` 返回 200），随后捕获到补发请求 `content='我选择第1个工具：慢窗口工具甲'`、同一 `sessionId`，页面多出未在用户停止意愿内执行的选择轮次 | `test_am10_stop_after_busy_enqueue_does_not_replay_send` 小范围与最终全量 **2/2 失败复现**。后端 `backend.log` 顺序硬证据：会话 `228d7a68…`（首轮运行 `135006-050` 中为 `39a82524…`）依次出现 `POST /api/chat/send 200` → `POST /api/chat/stop 200` → **`POST /api/chat/send 200`** |

Q1 完整根因链：

1. `chat-store.ts:575-585` `sendDirectMessage` 在 `isSending` 时仅把条目 push 到 `deferredDirectSends` 就返回，HTTP 请求尚未发出（测试用 `chat-input.is_disabled()` 在停止前实证请求仍在队列）。
2. 用户点 `chat-stop` → `ChatInput.handleSend` 走 `stopMessage()`（`chat-store.ts:436-439`）：调用 `chatService.stopChat()`（`frontend/src/services/api/chat.ts:213-216` 立即 `currentAbortController.abort()`）并 `set({ isSending: false })`，**但没有清空 `deferredDirectSends`**（全仓只有登出换人的 `resetForUserSwitch` 在 `:352` 清它）。
3. 活跃流被 abort → `sendMessage` 的 `for await` 抛 `AbortError` → `catch`（`chat-store.ts:770-772`）把「用户主动停止」静默忽略 → 进入 `finally`（`:783-787`）**不区分「自然结束」与「用户停止」，无条件调用 `flushDeferredDirectSends(get)`**（`explainPlatformReceipt` 的 `finally` `:571` 同样无条件冲刷）。
4. 队列项 `sessionId` 与当前会话一致（点停止没有切会话），`flushDeferredDirectSends`（`:264-265`）立即调 `sendDirectMessage` → `sendMessage` 重新置 `isSending: true` 并发 POST `/api/chat/send`；后端 `app/api/routes/chat_routes.py:169` `_set_chat_running(session_id)` 把运行标志重新置回 True，新一轮 Agent 执行照常推进。

给作者的修复建议（未代改产品代码）：

- **最小修复**：`stopMessage` 中同步取消排队（例如清空当前会话或全部 `deferredDirectSends`），并让 `sendMessage` 的 `finally` 在用户主动停止时不冲刷队列（例如在 store 里记录 `stopRequested` / 在 `stopMessage` 置一个取消标记，或在 `catch` 捕获 `AbortError` 时标记本次流为中止并在 `finally` 中据此跳过 `flushDeferredDirectSends`；`explainPlatformReceipt` 被中止时同理）。
- **注意卡片本地已标「已选择」的连带状态**：`ToolConfirmCard` / `ModeSelectionCard` 的 `handleSelect` 在点击瞬间就调了 `markCardSelected`，所以排队项如果被 Stop 丢弃，卡片仍会停在「已选择」但消息其实没发出去。建议要么在取消排队时把未发送卡片的 `selected` 一并回滚（恢复可点），要么明确产品语义「Stop 只停当前流、不取消用户刚点的选择」——若是后者，也应让补发排队显式展示「已排队待发送」并在停止完成后可见，而不是在 `finally` 里无提示地立刻执行（后端 `stop` 随即被新 `/send` 覆盖）。
- 相关交叉测试规则已写入技能 `heuristics.md` H20。

### 17.2 最终门禁与产物

最终全量命令：`.\venv\Scripts\python.exe scripts\e2e\run_e2e.py`（运行 ID `20261224-135006-050`，无 `--grep`/`--only`）。

| 项 | 结果 |
|---|---|
| 最终全量 E2E | **72 通过 / 1 失败 / 0 跳过**（共 73 条非 live；`test_am5` 与 `test_21` 均通过；唯一失败 `am10`；2 条 `e2e_live` deselected）。`exit_code=1`（`pytest=1 coverage=0 tools=0`） |
| 路由覆盖 | 137/137（100%），uncovered 0，未匹配请求 0，显式排除 48；`route_inventory.py --check` exit 0（185 操作） |
| 工具回归 | 全量前 `--only tools --tool-profile fast` 4/4；静态冒烟 58/58（全量内也 58/58） |
| 前端类型检查 | `tsc -b --force` 0 错误 |
| 全量 unit | `pytest -q -m unit`：609 通过 / 3 失败 / 8 跳过（3 个失败仍为文档第 9 节既有基线项，与上轮完全一致） |

收尾边界与现场：

- 本轮我们**未改任何产品代码或作者测试断言**：`InlineCard.tsx`、`chat-store.ts`、`agent.py`、`tests/test_workspace_confirm_gate.py` 的 `git diff --numstat` 与本轮开始时逐项一致（`2/0`、`76/33`、`59/34`、`50/2`），`frontend/src/services/api/chat.ts` 未被改动。
- 本轮我们改动的文件均为测试/文档：`tests/e2e/fixtures/llm-script.json`（新增 3 条 `E2EAM_MQ_*` 规则，用于 `am8` 的唯一工具匹配、`csv_file` 防假绿参数抽取与 2s 慢标题）、`tests/e2e/full/test_23_agent_attachment_flow.py`（末尾追加 `am8`、`am9`、`am10` 与 `_slow_pair_tools`/`_track_send_bodies` 两个辅助函数；`ruff check` 通过）、`docs/e2e-testing.md`。上一轮已改的 `test_21_workbench_ui.py` 清理隔离保持原样且本轮全量通过。台账两个 JSON 的时间戳噪音已还原。
- `summary.md` 对应该次最终全量（运行 ID `20261224-135006-050`）。现场保留：
  - 最终全量失败现场：`.runtime/e2e/20261224-135006-050/`
  - `am10` 首次复现现场（小范围 2 过 1 败）：`.runtime/e2e/20261224-134544-107/`
  - 未删除任何 `.runtime/e2e` 或截图目录。

## 18. 2026-12-24 第四轮复检（作者用 `stopEpoch` 修复停止重发后）

作者本轮**只改了 `frontend/src/stores/chat-store.ts`**（`git diff --numstat` 由 `76/33` 变为 `92/34`），未改 `InlineCard.tsx`、`agent.py`、`chat.ts`、`tests/test_workspace_confirm_gate.py`，也未再改 `test_23` 或假 LLM 脚本：

- 新增模块级 `stopEpoch` 计数器与 `clearDeferredDirectSends()`；`deferredDirectSends` 条目增加 `epoch` 字段，入队时记录当前 `stopEpoch`。
- `stopMessage` 先 `stopEpoch += 1` + `clearDeferredDirectSends()` 再 `stopChat()` abort（先作废旧队列再中止，根治「停止后自动重发」）。
- `sendMessage` 与 `explainPlatformReceipt` 在入口捕获 `streamEpoch = stopEpoch`，仅在 `finally` 判断 `stopEpoch === streamEpoch` 时才执行 `autoConfirmQueue` 与 `flushDeferredDirectSends`——同时把「停止后自动确认卡偷跑工具」和「旧流迟到 `finally` 误冲刷新一轮队列」两个问题一起防住了（纪元单调递增不会像布尔取消标记那样卡住后续新轮次）。

### 18.1 复检结论

1. **上轮 `am10`（停止后自动重发）已修复**：`am10` 在小范围与全量均通过（停止后 `sent_after` 中零条「我选择」请求、用户气泡数保持 1）。先跑 `am1`–`am10` 十条小范围一次全绿（`pytest=0`，运行 ID `20261224-140351-234`）。
2. **`stopEpoch` 代码审查无新问题**：后续正常轮次入口重新捕获新的 `stopEpoch` 作为 `streamEpoch`，停止标记不会粘滞影响下一次发送；切会话 `sessionId` 过滤与 `resetForUserSwitch` 清空逻辑保持不变（`am9` 在 `am1`–`am10` 复跑中继续通过）。
3. **第 17 节已预告但未随本轮处理的连带项仍在（P2 状态一致性残留，`am11` 复现）**：作者保留「忙窗点击瞬间立即 `markCardSelected`」（作者的 `am7` 明确要求入队即显示「已选择」），当该排队选择被 `stopMessage` 取消、从未发给后端时，卡片上的 `selected` 未回滚。

| # | 级别 | 现象与实测 | 影响边界与恢复方式 | 复现结果 |
|---|---|---|---|---|
| S1 | P2（状态一致性/体验残留，非死锁、无持久数据损坏） | 忙窗点卡入队（确认请求尚未发出）→ 点停止 → 队列清空、停止后零重发请求、页面无新增选择气泡（`replayed==[]`、用户消息数仍为 1）→ 但卡片 header 为 `'请确认要使用的工具\n已选择 慢窗口工具甲'`，`button_enabled=False`。与此同时后端 `_pending_confirm` 从未收到任何选择消息，仍处于等待选择状态：形成「卡片自称已选且禁用，后端仍在等选择」的不一致 | `selected` 仅存在前端 Zustand 内存（`markCardSelected` 不调用后端），不会写入 `chat_store` 持久化卡片快照；用户可：① 直接在输入框打字回复选择（后端 `_pending_confirm` 正常消费）；② 切换会话再切回或刷新页面（`switchSession`/首载从 DB 快照恢复 `cards`，无 `selected`，恢复显示「2 个候选」且可点）。仅「停留在原页面点卡片重选」这一路径被禁用误导 | `test_am11_stop_cancelled_card_not_stuck_selected` 小范围（`20261224-140523-352`）与最终全量（`20261224-140824-158`）**2/2 失败复现**（未 skip/放宽） |

给作者的最小兼容修法建议（不破坏 `am7` 的「入队即显示已选择」要求）：

- 在 `deferredDirectSends` 队列条目中附带定位信息（可选 `{messageId, cardId}` 或 `prevSelected` 快照；`ToolConfirmCard.handleSelect` / `ModeSelectionCard.handleSelect` 目前调 `sendDirectMessage(label)` 只传文本，可在忙窗入队时传入来源卡片定位或给 `sendDirectMessage` 加可选 `origin` 参数）。
- `clearDeferredDirectSends`（被 `stopMessage` 调用时）清理队列前，对这些**尚未发出的条目**把对应卡片 `data.selected` 回滚掉（恢复之前值或删除 `selected` 键）。注意不要回滚已经补发出去、或本就有持久 `selected` 的旧卡片——只回滚本次被取消且从未发出的条目。
- 修完后 `am11` 后半段会继续真实点击卡片重新发送 `我选择第1个工具：…`，验证后端仍待选的 `_pending_confirm` 能消费并进入 `csv_file` 追问，直接闭环验收。

### 18.2 最终门禁与产物

最终全量命令：`.\venv\Scripts\python.exe scripts\e2e\run_e2e.py`（运行 ID `20261224-140824-158`，无 `--grep`/`--only`）。

| 项 | 结果 |
|---|---|
| 最终全量 E2E | **73 通过 / 1 失败 / 0 跳过**（共 74 条非 live；`am1`–`am10` 及 `test_21` 等其余 73 条全部通过，唯一失败 `am11`；2 条 `e2e_live` deselected）。`exit_code=1`（`pytest=1 coverage=0 tools=0`） |
| 路由覆盖 | 137/137（100%），uncovered 0，未匹配请求 0，显式排除 48；`route_inventory.py --check` exit 0（185 操作） |
| 工具回归 | 全量前 `--only tools --tool-profile fast` 4/4；工具静态冒烟 58/58（全量内也 58/58） |
| 前端类型检查 | `tsc -b --force` 0 错误 |
| 全量 unit | `pytest -q -m unit`：609 通过 / 3 失败 / 8 跳过（3 个失败仍为第 9 节既有基线项，无新增） |

收尾边界与现场：

- 本轮我们**未改任何产品代码、夹具脚本、假 LLM 规则或已有用例断言**：仅在 `tests/e2e/full/test_23_agent_attachment_flow.py` 末尾新增 `test_am11_stop_cancelled_card_not_stuck_selected`（`ruff check` 通过），并更新 `docs/e2e-testing.md`；作者 `chat-store.ts` 的 numstat `92/34`、`InlineCard.tsx` `2/0`、`agent.py` `59/34`、单测 `50/2` 与本轮开始时一致。台账 JSON 时间戳噪音已还原。
- `dist/e2e-report/summary.md` 对应最后一次全量（运行 ID `20261224-140824-158`）。现场全部保留：
  - 最终全量现场（73 过 1 败）：`.runtime/e2e/20261224-140824-158/`
  - `am11` 首次复现现场（小范围 `am10` 过、`am11` 败）：`.runtime/e2e/20261224-140523-352/`
  - `am1`–`am10` 小范围全绿现场：`.runtime/e2e/20261224-140351-234/`
- 技能经验回写：在既有 `H20` 下补充「取消队列时须检查乐观标记回滚及取消后再操作闭环，且不破坏作者要求的入队即时反馈」，未新增冗余条目或修改 `SKILL.md`。

## 19. 2026-12-24 第五轮复检（作者提交 `a58c589` 后全量全绿）

### 19.1 提交与 `am11` 回滚实现审查

作者本轮将之前未提交的 UX 修复连同 `am11` 修复一起 **commit 入库**，新 HEAD 为：

- `a58c589` `fix(agent): 选择卡重试补发可点卡并修复快捷动作草稿夹带与停止竞态`（父提交 `8e7a217`），含 4 个文件改动：`InlineCard.tsx`、`chat-store.ts`、`interactive_agent/agent.py`、`tests/test_workspace_confirm_gate.py`。提交由作者完成，本轮测试未做任何 commit/push。

`am11`（停止取消未发出排队选择时回滚卡片 `selected`）实现核对：

- `sendDirectMessage(content, origin?)` 增加可选来源参数 `{messageId, cardId}`；`ToolConfirmCard.handleSelect` 与 `ModeSelectionCard.handleSelect` 均传入 `{messageId, cardId}`（与它们调用 `markCardSelected` 使用的键完全一致）。
- 忙窗入队时 `origin` 随队列条目保存；`flushDeferredDirectSends` 串行重入队后续条目时继续携带 `origin`，多条目场景也不丢来源定位。
- `clearDeferredDirectSends(set?)` 先从当前数组收集有效来源键再清空数组，仅删除这些匹配卡片上的 `data.selected`；只有 `stopMessage` 传入 `set` 触发回滚，`resetForUserSwitch` 不传 `set`（整体状态都重置）。**已经出队发出的条目已从队列数组移除，不在回滚范围内**，不会误回滚已发送选择；可点卡片入队前均非 `answered`，删除乐观 `selected` 恰好恢复原状态。
- 本轮我们**未修改 `am11` 或任何既有断言**，`am11` 原样通过（含停止后卡片恢复无「已选择」可点、再真实点卡发送选择并被后端 `_pending_confirm` 正常消费追问 `csv_file` 的完整闭环）。

### 19.2 首次全量出现 3 条 `chat-input` 超时的根因（测试侧隔离/时序，非产品缺陷）

在 `a58c589` 上先跑 `am1`–`am11` 小范围为 **11/11 通过**（`pytest=0`），紧接着首次不带过滤全量（`20261224-142509-765`）出现 `am1`/`am2`/`am3` 三条在 `_open_fresh_chat` 等 `chat-input` 20s 超时，而 `am4`–`am11` 及其余用例全部通过。逐环证据如下：

1. **失败截图与后端日志**：失败截图显示页面正常渲染（无白屏/报错），但停在了「工具编辑器」视图，顶部开着 `对话 / 工具仓库 / 工具 / 工具` 四个标签；Vite 日志无错误，后端全是 200，并出现 `ToolEditorView` 的 `clarify-config` 请求和 `GET /api/auth/prefs`。说明不是产品崩溃，而是激活视图落到了非对话页。
2. **全新 browser context 也会拿到前序用例的视图偏好**：`frontend/src/services/prefs-sync.ts:18-24` 的 `ITEMS` 把 `ui.views`（存 `activeView`/`openViews`）与 `chat.confirmPolicy` 同步到后端当前用户 `platform.db`；`load()`（`prefs-sync.ts:146-169`）用远端值写 `localStorage` 并在 `applyToStores`（`:73-87`）里直接 `useUIStore.setState` / `useChatStore.setState` 覆盖内存状态。前序用例（编辑器/预览/仓库等）把 `activeView` 留在非 `chat` 视图并推送到了后端，因此 `test_23` 新建的干净浏览器 context 在拉取远端偏好后也会被切到 `tool-editor` 等视图。
3. **测试辅助函数 `_open_fresh_chat` 自身的时序错误**：原实现先 `page.reload(wait_until="domcontentloaded")` 后立即用非等待守卫 `if tab.count() > 0 and tab.first.is_visible()` 决定是否点对话标签（domcontentloaded 时 React 未挂载，`count()` 可为 0 而直接跳过点击），随后立刻 `wait_for(chat-input, 20s)`，把 `networkidle` 放在它之后。结果远端 `prefs` 的 `load()` 在旁路返回远端 `activeView` 把视图覆盖回 `tool-editor`，`chat-input` 一直不出现，先超时导致永远走不到 `networkidle`。连续失败/清理后，前序资源删除触发 `CenterPanel.tsx` 的 `closeView` 回退把激活标签弹回 `'chat'`，导致后续 `am4` 起恢复正常——形成「前几个连挂、后面全好」的跨用例状态污染表象。

测试侧修复（仅改 `test_23` 的 `_open_fresh_chat`，不改产品、不加 sleep、不放宽断言）：

- `page.reload` 后**先** `wait_for_load_state("networkidle")`，确保 React 挂载完成且 `prefs-sync` 的 `GET /api/auth/prefs` 已完成并把远端值同步应用到 store。
- 再用 `wait_until` 条件收敛做真实点击 `[data-view="chat"]`，直到 `chat-input` 稳定可见（不在 `count()==0` 时静默跳过点击）。
- 「新建对话」点完后，`chat-confirm-policy` 的 `manual` 选择改成幂等检查（值非 `manual` 才 `select_option`），轮询确认状态稳定且不被远端偏好覆盖，最后断言仍停留在对话视图。

验证：单独小范围 `am1`–`am11` **11/11 通过**（运行 `20261224-142218-311`）；混合前序视图污染用例一起跑 **15/15 通过**（运行 `20261224-142931-694`，`pytest=0`）；最终不带过滤全量 **74/74 全绿**。该坑已写入技能 `pitfalls.md`（服务端 prefs 跨 context 污染视图 + `networkidle` 顺序）。

### 19.3 最终全量与全部门禁结果

最终全量命令：`.\venv\Scripts\python.exe scripts\e2e\run_e2e.py`（运行 ID `20261224-143352-274`，无 `--grep`/`--only`）。

| 项 | 结果 |
|---|---|
| 最终全量 E2E | **74 通过 / 0 失败 / 0 跳过**（共 74 条非 live 全过；`am1`–`am11` 11 条全部通过；另有 `test_chat_new_session_agent_start.py` 的 `[auto]`/`[manual]` 2 条 `e2e_live` 按 `-m` 排除，非运行时 skip） |
| 退出判定 | **`pytest=0 coverage=0 tools=0`，进程退出码 `0`** |
| 路由覆盖 | 137/137（100%），未覆盖 0，未匹配请求 0，显式排除 48；`route_inventory.py --check` exit 0（185 操作） |
| 工具回归 | 工具静态冒烟 **58/58**；全量前 `--only tools --tool-profile fast` **4/4**（运行 `20261224-142323-391`） |
| 前端类型检查 | `tsc -b --force` **0 错误** |
| 单元测试 | 相关两个文件 **61/61 通过**；全量 `pytest -q -m unit` **609 通过 / 3 失败 / 8 跳过**（3 个失败仍为文档第 9 节既有基线：Windows 符号链接特权、宿主 `.env` `LLM_API_KEY` 串扰、内置工具 `os.replace` block 规则，零新增失败） |

收尾核对与现场：

- 本轮测试未改任何产品代码，也未改作者提交的 `tests/test_workspace_confirm_gate.py`：`git diff --name-only HEAD -- frontend/src resources app core tests/test_workspace_confirm_gate.py` 为空，HEAD 保持 `a58c589` 不变。
- 收尾 `git status --porcelain` 与本轮开始时**逐字一致**（仅 5 个我们既有的测试/文档文件：`docs/e2e-testing.md`、`scripts/e2e/fake_llm_server.py`、`tests/e2e/fixtures/llm-script.json`、`tests/e2e/full/test_21_workbench_ui.py`、未跟踪的 `tests/e2e/full/test_23_agent_attachment_flow.py`）。台账 JSON 的 `generated_at` 时间戳噪音已还原且 `--check` 通过。测试侧改动仍未 commit，是否纳入版本库由用户决定。
  - *（后注，2026-12-24 压平后更新：以上两条仅为第 19 节复检时点状态；随后这 5 个文件与当时全部产品/单测改动已被压平合入单一提交 `29a32f9`，`test_23` 与上述脚本/文档现均已受版本管理，`df531e9`/`8e7a217`/`a58c589` 不在当前 `main` 祖先链中。当前未提交改动仅为第 20 节的 PR 审查修复。）*
- `dist/e2e-report/summary.md` 对应最后一次全量（运行 ID `20261224-143352-274`，74/74 全绿，`pytest=0 coverage=0 tools=0`）。该次成功运行按 `run_e2e.py` 既有默认行为自动清理了自己的运行目录（脚本退出码 0 的既定逻辑，非手动删除现场）。
- 小范围通过现场已用 `--keep` 保留：`.runtime/e2e/20261224-142218-311`（11/11 全绿）、`.runtime/e2e/20261224-142931-694`（15/15 全绿）；历次失败/调试现场均未删除。

## 20. 2026-12-24 PR 审查问题核实与修复（`29a32f9` 之上的工作区改动）

审查文档（`PR审查.md`，针对压平后的 `29a32f9`）提出 1 个阻塞、1 个功能回归、5 个非阻塞问题。经逐行只读核查，全部在事实层面成立，其中若干项有背景或连带补充：

| 审查项 | 核实结论与补充 | 本轮处理 |
|---|---|---|
| 阻塞 #1：`auto` 下 `workspace-exec` 重复自动确认 → 循环执行 / 幽灵补参 | **属实**。`chat.ts` 在 `card` 与 `done` 帧重复携带累积 `pendingCards`，`chat-store` 无 `card.id` 去重导致推入 2 个回调；第 2 个回调由旧版忙线丢弃变为压入 `deferredDirectSends` 而延迟补发，第 2 次 `"我选择第1个工具：…"` 在后端确认门已消费后被当新工具需求重匹配 | 前端按 `platform-confirm` 同构模式新增幂等 `resolveWorkspaceExecOp`（同步 `selected` 占位 + `handledWorkspaceOps` 按 `op_id` 去重），发送明确确认词 `确认`/`取消` 而非 `我选择第1个工具…`；流内 auto 按 `autoQueuedCardIds` 去重 |
| 功能回归 #1：忙时无去重暂存导致原需求重复重发 / auto+手点叠加 | **属实**（另有 `start_agent` 续跑 `original` 同由丢弃变延迟补发的连带变化） | `workspace-exec` 走独立 `pendingWorkspaceOps` 幂等队列不再进文本队列；`deferredDirectSends` 入队按 `(sessionId, content)` 去重，`AddWorkspaceToolCard` 连点多个候选相同 `request` 最多补发 1 次 |
| 非阻塞 #1：切/新建/删会话未作废队列，A→B→A 复活；`db-*` id 不匹配回滚 | **属实**（连带核出 `autoConfirmQueue` 闭包未绑定会话、`switchSession` 强置 `isSending=false`、旧流迟到 `finally` 会误清新轮 `isSending`） | 新增 `stopEpoch` 纪元统一作废：`switchSession`（在 `await fetch` 前）/`clearMessages`（补 `isSending:false`）/`deleteSession`（删当前会话时）/`resetForUserSwitch` 统一递增 `stopEpoch` 并清队列回滚乐观 `selected`；auto 回调校验 `sessionId === streamSessionId`；`finally` 仅在 `stopEpoch === streamEpoch` 时复位 `isSending` 和冲刷队列 |
| 非阻塞 #2：`_is_path_param` `format` 无生产者 + `_list$` 误杀 `file_list`/`dir_list` | 事实属实；`format` 分支源自早期 `df531e9` 的「`format`=路径类别枚举」契约并被单测显式锁定，生产 0 个 `format` 键、当前零触发 | 保留 `format` 行为并注释澄清非文件扩展名；从 `_NON_PATH_PARAM_NAME_RE` 去掉 `_list$` 后缀误杀（保留 `_name$`/`_ids` 等逻辑标识排除），补 `file_list`/`dir_list` 单测 |
| 非阻塞 #3：⓪ `_pending_agents` 不支持取消词 | **属实**（连带核出待启动分支把「取消」拼成 `原请求，取消` 重投且不清理 `_pending_agent_request`，以及 `>60` 字回复先 pop 后跳过导致待办静默丢失） | ⓪ 入口优先识别 `_EXEC_CANCEL_WORDS`，清 `_pending_agents` 并联动清 `_pending_agent_request`，按有无 `candidates` 给取消文案；pop 移到真正消费分支，`>60` 字长输入保留 pending 不静默丢弃；补 3 组单测 |
| 非阻塞 #4：`workspace-exec` 重试后旧卡失效禁用且无确认/取消按钮 | 事实属实（原为重发卡防 auto 循环的保守取舍，现已有 `op_id` 幂等根治） | 后端 `workspace-exec` 未识别回复重发**同 `op_id`** 的原确认卡（`auto` 因 `handledWorkspaceOps` 已有该 `op_id` 不重复确认）；前端 `ToolConfirmCard` 对 `workspace-exec` 渲染明确「确认执行」「取消」按钮；同步更新先前「模糊回复不发卡」旧单测断言 |
| 非阻塞 #5：`match` nonce 注释与文档过时 | 属实（`fake_llm_server.py` 已提交在 `29a32f9`） | `match` 补上 `.replace("{{nonce}}", _NONCE)` 与 docstring 一致；更新本节与顶部基线说明 |

### 本轮实测门禁（隔离临时环境实测，非全量 `run_e2e.py` 重跑）

- **先红后绿复现**（隔离临时 `SOTABAND_HOME` + fake LLM + 后端 8211 + Vite 5183，运行后不跑 `classify_manifest.py`、不污染 `coverage-manifest.json`）：
  - 修改前跑 `am12` + `am15`：`am12` 在首次执行后的 4s 窗口内额外发出 **19 条** `我选择第1个工具：AutoNoArgBench`（预期仅 1 条确认）；`am15` 同一原需求发出 **3 次** `/api/chat/send`（预期首轮 1 次 + 最多补发 1 次 = 2 次）。两项均红灯复现。
  - 修改后复跑全量 `test_23_agent_attachment_flow.py`（am1–am17 共 17 条，含新增 auto 无参只执行 1 次 `am12`、auto 文件参数无幽灵补参 `am13`、manual 重试双按钮取消闭环 `am14`、加入工具空间忙窗去重 `am15`、切会话 A→B→A 不复活 `am16`、auto+手点重复调用幂等 `am17`）：**17 passed（90.12s）**。另跑全文件 `test_04_chat.py`：**2 passed**。
- **后端单测**：相关 4 个单测文件（`test_workspace_confirm_gate.py`、`test_dataset_lookup_exact.py`、`test_user_files.py`、`test_agent_dispatch_after_start.py`）全过；全量 `pytest -q -m unit` 实测 **614 通过 / 3 失败 / 8 跳过**，3 个失败与第 9 节既有基线完全一致（Windows 符号链接特权 WinError 1314、宿主 `.env` API key 串扰、内置工具 `os.replace` block），零新增失败。
- **前端门禁**：`npm run build`（`tsc -b` + `vite build`）通过，`npm run lint`（`oxlint`）**0 errors**（17 个 warnings 均为存量文件既有告警，未新增）。
- **环境清理**：本轮隔离测试结束后已 `taskkill /F /T` 清理全部子进程并确认 8211/5183/8111 端口关闭、删除临时运行目录；未改动路由与 `coverage-manifest.json`。上述改动随后已提交为 `5e676e1` 并推送至 PR #34（第 2 轮审查见下节）。

## 21. 2026-12-24 第 2 轮 PR 审查回归核实与修复（`5e676e1` 之上的工作区改动）

第 2 轮复审（`PR审查-第2轮.md`）指出 3 个功能回归与 1 项文档/PR 描述过时。逐条核实结果：**3 个回归全部属实，均已修复并通过回归测试**。

| 审查项 | 核实结论与根因 | 本轮修复 |
|---|---|---|
| 回归 1：⓪ `>60` 字输入保留 `_pending_agents` 导致下一轮短回复/工具参数答案被旧 Agent 截走 | **属实（由第 1 轮 5e676e1 把上游 `>60` pop 改为保留引入）**。上游原语义「`>60` 新长输入 = 放弃旧重投并进入主流程」是对的；保留后 `_pending_agents` 与后续工具 `_pending_calls` 并存，而 ⓪ 优先级高于 ③，`"random_forest"` 被拼成 `原请求，random_forest` 发给旧 `weather-agent` | 恢复 `>60` 落入主流程前 `pop _pending_agents`；新增单测覆盖下一轮「谢谢」不派发给旧 Agent，以及长输入带附件进 `_pending_calls` 后下一轮 `random_forest` 正确写入 `model_type` 并进入执行确认卡（替换掉第 1 轮写错预期的单测） |
| 回归 2：文字「取消」只清内存 pending，网关 `start_agent` op 与前端确认卡仍 pending，点旧卡确认后 `resolvePlatformOp` 重发 `original` | **属实**。子进程总线原本没有取消网关 op 的能力，`_pending_agents` 也未存 `op_id`；网关对已取消 op 再 confirm 本就会拒绝（`mark_confirmed` 校验 `status != "pending"`），但前端实时卡未同步且取消时根本没调 `gateway.cancel_op` | ① `_dispatch_to_agent` 在 `_pending_agents` 中记录网关 `op_id`；② `AgentBusClient` 新增 `cancel_platform_op`（复用 `platform_call` 帧 + `action="cancel_op"`，不新增帧类型），主进程 `_handle_platform_call` 经同一身份交叉校验后以登记 `bound` uid 调 `gateway.cancel_op`（网关再核 `op.owner`，防跨用户）；③ ⓪ 文字取消先调 `gateway.cancel_op` 成功后再下发 `platform_op_update` 事件与取消文案（自定义事件经 `_read_round` 与 `chat_routes.py` 原样透传），前端仿照 `onTitle` 新增 `onPlatformOpUpdate` 回调原地将旧卡 `status` 置为 `cancelled`（隐藏按钮、徽标显示「已取消」）；④ `resolvePlatformOp` 对含 `cancelled` 的确认拒绝错误映射为 `cancelled`（即便事件前用户已点，网关拒绝 → `ok=false` → 绝不触发 `sendDirectMessage(original)`） |
| 回归 3：`switchSession` 在 `await fetch` 前递增 `stopEpoch` 却未同步复位 `isSending`，fetch 500/异常时永久卡 true | **属实**（违反了我自己在 `clearMessages` 注释写下的不变量） | `switchSession` 在递增 `stopEpoch` 清队列时**同步 `set({ isSending: false })`**；移除 `await fetch` 成功后才写 `isSending` 的做法（post-await `set` 不再带 `isSending`，避免覆盖拉取期间新起一轮的忙态） |
| 镜像补充：用户不输入文字而是点卡片「取消」按钮（网关 op 已 cancelled、卡已标 cancelled），子进程 `_pending_agents` 仍留旧重投 | **属实（修复回归 2 时顺带核出）**。点卡取消不经过 ⓪ 分支，下一句短回复仍会触发 `原请求，…` 重投 | 非 candidates 重投分支在合并前若带 `op_id`，经总线只读 `action="op_status"`（`get_platform_op_status`，校验同 owner）核对网关状态，非 `pending` 则同步清 `_pending_agents` 与 `_pending_agent_request` 并落入正常主流程；补单测覆盖 |
| 非阻塞：PR body 与文档仍写「未提交 / 11 条 E2E / 确认门不重发卡」 | 属实：PR body 是 `29a32f9` 首次创建时的内容；文档第 20 节末写「保留在工作区未 commit」已被后续提交改变 | 文档顶部、基线表与第 20 节末注记已按 `5e676e1` 及本轮实测同步；PR body 属 GitHub 远端状态，待提交推送本轮修复后由用户确认是否 `gh pr edit 34` 更新 |

### 本轮新增测试与实测结果

- **新增/更新单测**：
  - `tests/test_workspace_confirm_gate.py`：替换旧 `>60` 单测为 2 个防劫持用例（下一轮「谢谢」不派发旧 Agent；长输入带附件进 `_pending_calls` 后 `random_forest` 进入工具确认参数）；新增真实 `confirm.create` 网关 pending op 的文字取消测试（验证 `op.status == "cancelled"`、下发 `platform_op_update` 事件、随后 `gateway.confirm_op` 返回 `status="error"` 拒绝执行）。
  - `tests/test_bus_authorization.py`：新增 `cancel_op` 总线动作身份绑定测试（用登记 `bound` uid 取消成功且后续 `confirm` 被拒）、伪造 uid 与跨用户 `op_id` 取消被拒（目标 op 保持 `pending`）。
- **新增浏览器 E2E（`test_23` 内 `am18`/`am19`）**：
  - `test_am18`：用 API 在真实网关造 `start_agent` pending op → 消费 SSE `platform_op_update` 后当前页旧卡立即显示「已取消」且 `确认执行` 按钮消失；另造一单在网关已取消而本地卡仍 `pending` 的场景调 `resolvePlatformOp('confirm')`，确认只可能走既有的失败回执解读隐藏轮（`kind="platform_receipt"`），**绝不重发被取消原话、不出用户气泡**，卡片状态标为 `cancelled`。
  - `test_am19`：在真实浏览器 store 中复刻「旧流在 `switchSession` 的 fetch 期间结束且 fetch 返回 HTTP 500」→ 全流程结束后 `isSending === false`，随后 `sendDirectMessage` 能真实发出新的 `/api/chat/send`（不被压在队列里）。
- **实测门禁结果**：
  - 隔离临时 E2E 环境全文件运行：`test_23_agent_attachment_flow.py` **19 passed（102.42s）**（am1–am19 全绿）；`test_04_chat.py` **2 passed**。
  - 全量单元测试 `pytest -q -m unit`：**619 通过 / 3 失败 / 8 跳过**，3 个失败仍为文档第 9 节既有基线（Windows 符号链接特权 WinError 1314、宿主 `.env` key 串扰、内置工具 `os.replace` block），零新增失败；核心三个单测文件（`test_workspace_confirm_gate.py`、`test_bus_authorization.py`、`test_agent_dispatch_after_start.py`）单独运行 **64/64 通过**。
  - 前端 `npm run build`（`tsc -b` + `vite build`）通过，`npm run lint`（`oxlint`）**0 errors**（17 个既有 warnings 未新增）；`ruff check` 对 `core/agent/bus.py`、`core/agent/factory.py`、`test_23_agent_attachment_flow.py` 均 **0 告警**；清理包装简化后复跑 4 个相关 E2E 用例 **4 passed**。
  - 上述改动随后已提交为 `1efaaed` 并推送至 PR #34（PR body 已同步更新），随后进入第 3 轮审查（见下节）。

## 22. 2026-12-24 第 3 轮 PR 审查回归核实与修复（`1efaaed` 之上的工作区改动）

第 3 轮复审（`PR审查-第3轮.md`）确认第 2 轮 3 个回归均已修复、网关取消鉴权与 `platform_op_update` 链路无权限或透传问题，新指出 1 个主路径功能回归。**核实属实并已根治**。

- **回归现象与根因**：用户点 `start_agent` 确认卡「确认执行」后，网关 `confirm.finish` 会把 op 从 `_ops` 移除（`confirm.get` 返回 `None`），前端 `resolvePlatformOp` 发 `sendDirectMessage(original)` 走普通文本轮续跑（此时后端 `platform_receipt` 回执续跑因前端 `isSending` 互斥不触发）。上一轮为「点卡取消镜像闭环」加的 `_is_start_op_pending` 守卫只把 `("", "pending")` 视为有效，查到 `not_found`/`executed` 就把 `_pending_agents` 和兜底的 `_pending_agent_request` 一起 pop，迫使原话落入 ④ 重新 `_match_agent`——漏匹配时原话不派发，漂移时派给未经确认的别的 Agent。
  - **更深一层的机制缺陷**：`confirm.py` 的 `_purge_locked` 会在新建 pending 时把含 `cancelled` 在内的 `TERMINAL` 状态从 `_ops` 清除，而 `finish` 同样移除——**「已取消后被清理」与「已确认执行完」在 `not_found` 上不可区分**。因此「查询网关状态推断是否取消」这条路本身就不成立。
  - **审查指出的测试盲区属实**：`test_agent_dispatch_after_start.py` 原续跑用例直接调 `_dispatch_to_agent`（绕过 `execute`/`_execute_impl` ⓪ 状态机），且 `FakeBus` 返回的 `confirm` 缺生产必带的 `op_id`。
- **修复方案（改为取消发生时显式通知，去掉状态推断）**：
  - **移除** `_is_start_op_pending`、`AgentBusClient.get_platform_op_status` 与 `factory` 的 `action="op_status"` 分支，⓪ 短回复重投恢复不查网关状态的直接锁定派发；且在 ⓪ 消费重投时一并 `pop _pending_agent_request`（消除「前端原话轮已续跑、残留 `_pending_agent_request` 在下次回执轮被弹出二次续跑」的隐患）。
  - **文字取消**保持第 2 轮已验证链路（⓪ 直接调总线 `cancel_op` 取消网关单并发 `platform_op_update` 同步前端卡）。
  - **卡片按钮「取消」闭环**：前端 `resolvePlatformOp` 在 `start_agent` 取消网关成功（`receipt.status === 'ok'` 且 `tool === 'start_agent'`）后调用新增的 `notifyAgentPendingCancelled`（`api/chat.ts`），向 `/api/chat/send` 发 `{ kind: 'platform_receipt', content: '', receipt: { tool: 'cancel_agent_pending', op_id } }` 并静默读尽响应流（不进 store、无气泡）；后端 `agent.execute` 在 `platform_receipt` 分支最前面拦截该 `tool`：按 `op_id` 匹配清理（防迟到旧通知误清新待办）对应 session 的 `_pending_agents` 与 `_pending_agent_request`，只 yield `done`（零 LLM 调用、无正文/卡片事件，路由层 `is_receipt` 不落用户消息且 `_persist_reply` 空内容不落助手消息）。

### 补齐测试与实测结果

- **单测**：
  - `tests/integration/test_agent_dispatch_after_start.py`：`FakeBus` 改用真实内存 `confirm.create` / `op.public()` 生成带 `op_id`/`token`/`fingerprint` 的真实网关 pending 数据；`_make_agent` 补齐 `config` 等；原「确认后重投」用例改为**两轮都走真实 `agent.execute` 入口**，并参数化模拟网关 `mark_confirmed`+`finish` 把 op 移出 `_ops`、二次 `_match_agent` 若被调会返回 `None` 或 `other-agent`——断言**续跑轮 `_match_agent` 调用次数为 0**、原话只派给锁定的 `weather-agent` 拿到 `result-summary`、两个 pending 字典都清空。另新增 `_collect_turn` 生产入口测试。
  - `tests/test_workspace_confirm_gate.py`：新增 `cancel_agent_pending` 隐藏轮测试（旧 `op_id` 迟到通知不误清当前待办；匹配通知只清内存、不调用 LLM、零正文/卡片事件、只回 `done`）。
  - `tests/test_bus_authorization.py`：移除已下线的 `op_status` 断言，新增 `AgentBusClient.cancel_platform_op` → `factory._handle_platform_call` → `platform_call_response` → `resolve_platform` 的完整帧往返测试。
- **浏览器 E2E**：新增 `test_am20`（点 `start_agent` 平台确认卡真实「取消」按钮 → 真实网关取消 200 ok → 前端发出唯一一条 `kind=platform_receipt` 且 `receipt.tool="cancel_agent_pending"`、`op_id` 匹配的隐藏请求，卡片显示「已取消」且确认按钮消失，用户气泡 0 个、助手气泡不增加）。
- **实测门禁**：
  - 隔离临时环境全文件 E2E：`test_23_agent_attachment_flow.py`（am1–am20）**20 passed（83.52s）**，`test_04_chat.py` **2 passed**。
  - 全量 `pytest -q -m unit`：**621 通过 / 3 失败 / 8 跳过**（3 个失败仍仅为既有基线：符号链接权限、宿主 `.env` key 串扰、内置工具 `os.replace` block）；定向相关 4 个测试文件单独运行 **88/88 通过**。
  - 前端 `npm run build`（`tsc -b` + `vite build`）与 `oxlint` **0 errors**；`core/agent/bus.py`、`core/agent/factory.py` 与 `test_23` 的 `ruff check` **0 告警**（测试文件仅存的 `I001` 等为 HEAD 既有风格提示）。
  - 上述改动随后已提交为 `8de3af7` 并推送至 PR #34（PR body 已同步），随后进入第 4 轮审查（见下节）。

## 23. 2026-12-25 第 4 轮 PR 审查定点修复（按用户指定仅处理 am6 与 `>60` 漏清两项）

用户指定本轮只处理第 4 轮审查（`PR审查-第4轮.md`）中的前两项非阻塞问题；第 3 项（卡片取消遇网关已 `cancelled` 拒绝时不发静默清理）**按用户要求未改动**。核实结论与处理：

| 项 | 核实结论 | 修改与测试 |
|---|---|---|
| 1. `am6` 忙窗时序竞态 | **属实（测试辅助函数假设缺陷，非产品 bug）**。候选卡按钮在 `isSending=True` 忙窗内也可点击，`am6` 只等 `btn_h.is_enabled()` 就调 `_drop_files`，而 `ChatView.handleDrop` 在 `isSending` 时直接 return 不发 `/api/file/upload` | 在 `_drop_files` 派发 `drop` 的 `page.evaluate` 之前加统一前置等待 `wait_until(chat-input.is_enabled())`（`chat-input` 的 `disabled={isSending}` 与忙态严格等价），既修 `am6` 也保护同样「先等文本/按钮再等 `_drop_files`」的其它调用点。产品代码 `ChatView` 未改 |
| 2. ⓪ `>60` 放弃旧重投只清 `_pending_agents` 漏清 `_pending_agent_request` | **属实**。残留 `_pending_agent_request` 会在后续 `start_agent` 成功的 `platform_receipt` 被 `_explain_platform_receipt` 弹出并重派已放弃的旧原话 | `agent.py` `>60` 分支补 `self._pending_agent_request.pop(session_key, None)`；先写单测跑出红灯（断言 `"s1" not in _pending_agent_request` 失败），修复后转绿，并继续模拟一轮 `tool="start_agent"` 成功回执验证 `_dispatch_to_agent` 0 次派发 |

### 实测结果与一处压力测试方法记录

- **初版压力循环的假失败根因（测试方法问题）**：最初把 5 个 pytest 子进程指向同一个后端 `SOTABAND_HOME` 并复用同一个 `E2E_RUN_ID` 文件名（`am6-src-<同run>.csv`）连跑，导致同名覆盖上传触发 `user_files.register` 复用同一 `file_id` + `file-tree-store.uploadFiles` 不去重追加同 `id` 节点（持久化到后端用户树），进而触发 React duplicate key 与 `file-dnd.ts` `beforeIds` 差集为空，使后续用例连坐失败。这与 `run_e2e.py`「每轮独立全新 `SOTABAND_HOME`」的方式不同。
  - *附带观察（本轮按用户指定范围未改产品代码）*：存量 `file-tree-store.ts` 的 `uploadFiles` 在上传同名文件（后端复用 `file_id`）时会向树里追加重复 `id` 节点，且 `file-dnd.ts` 以 `beforeIds` 差集找新节点会漏掉该文件——生产用户多次拖入同名文件时也可能遇到，建议后续单独评估修复。
- **改用与 `run_e2e.py` 一致的每轮全新 `SOTABAND_HOME`（含独立 run_id/fake LLM nonce 与独立后端/前端）实测**：
  - 4 个独立全新环境分别单跑 `am6`：**4/4 全部通过**（8.30s / 9.41s / 9.47s / 11.40s）。
  - 第 5 个独立全新环境跑全量 `test_23_agent_attachment_flow.py`（am1–am20）与 `test_04_chat.py`：**20 passed（118.16s）**、**2 passed（2.90s）**。
- **后端单元测试**：定向 4 个文件 **89 passed**；全量 `pytest -q -m unit` **622 通过 / 3 失败 / 8 跳过**（3 个失败仍为既有基线：WinError 1314 符号链接权限、宿主 `.env` key 串扰、内置工具 `os.replace` block），零新增失败。
- 所有临时测试进程与目录已清理，8211 / 5183 / 8111 端口关闭，`coverage-manifest.json` 未动；本轮改动保留在工作区未 commit、未 push。
