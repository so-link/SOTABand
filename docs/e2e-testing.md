# wxbit 全量 E2E 测试

> 目标：真实浏览器 + 真实后端 + 真实前端 + 确定性假 LLM，验证「接口返回的数据真的被页面消费」，并用 OpenAPI 覆盖台账防止新功能漏测。
>
> 当前基线为 2026-12-19 的 PR-A 2B 工作区，基于 `46f9903`。第 11 至 14 节保留各次历史回归时的路由数。

## 0. 当前基线

| 项 | 结果 |
|---|---|
| 浏览器/API 用例 | **63 通过 / 0 失败 / 0 跳过** |
| 路由覆盖 | **184 个操作，136 / 136 应覆盖（100%）**，48 条显式排除，未匹配请求 0 |
| 工具静态冒烟 | **58 / 58 通过** |
| 工具执行回归（fast） | 按需运行，上次记录见第 14 节 |
| 生产锚点改动 | 28 处（测试锚点），全部为 `data-testid` |
| 前端构建 | `npm run build` 通过（`tsc -b && vite build`） |
| 测试环境 | WSL Linux，临时 Chromium 158，假 LLM，独立用户目录 |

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
- `pytest -q -m unit` 在本机为 546 通过 / 3 失败 / 5 跳过；3 个失败均非本轮改动回归：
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

## 15. 2026-12-19 通用 Run 与工作台回归

- 全量 `scripts/e2e/run_e2e.py` 运行 `20261219-184346-795` 通过 63 项。工作台的 `test_20_workbench_management.py` 和 `test_21_workbench_ui.py` 各通过 2 项。
- 工作台保留 8 个方案接口。Run 监控包含 `GET /api/runs/runtime-overview`、`GET /api/runs`、`GET /api/runs/{run_id}`、`GET /api/runs/{run_id}/audit` 和 `POST /api/runs/{run_id}/cancel`。四项读取由真实页面驱动，受保护取消由 API 测试覆盖。
- OpenAPI、清单和分类台账均为 184 项。136 个必测操作包括 42 项页面读取、37 项页面操作、57 项 API。分类脚本命中的 141 项包含 5 个已排除操作，实际应覆盖项命中 136/136。
- 首次全量运行时，数据预览用例在登录后等待主界面超时。未更改用例或放宽超时，完整重跑通过。两次运行的工作台 4 项均通过。
