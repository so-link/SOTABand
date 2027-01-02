 <p align="center">
  <img src="frontend/public/image.png" alt="SOTABand Logo" width="120" />
</p>

# SOTABand （优智联邦）

> 多智能体驱动的多模态智能处理引擎
>
> 探索即扩展，描述即执行，协同即智能。

升级旧方案、设备能力与签审配置前，请阅读 [V1 升级指南](docs/onboard-v1-upgrade.md)。


## 核心理念--

构建一个多智能体驱动的多模态智能处理引擎，实现对开放世界多源异构数据的智能处理流程的自动化构建与动态扩展，支持在分布式异构算力集群上完成多智能体的协同工作。

## 系统分层

```
应用层 (app/)         ← 探索式交互界面、工作区间、AI助手、任务编排、可视化
  ↕
核心层 (core/)        ← 唯一具有执行能力的层次：工作流引擎、资源管理、调度、协作、安全、可观测
  ↕
资源层 (resources/)   ← 六空间：数据/工具/模型/智能体/用户/任务
  ↕
存储层 (storage/)     ← 平台级实体与文件存储；每用户数据在 SB-USER/<uid>/
```

## 项目结构

```
sotaband-engine/
├── app/                    应用层 — REST API 接口（FastAPI）
│   └── api/                路由（routes/）、鉴权依赖（deps.py）、请求模型（schemas/）
│
├── frontend/               应用层 — Web 前端（React 19 + Vite + Zustand，无路由库）
│   └── src/                三栏界面（components/）、领域状态（stores/）、API 客户端（services/）
│
├── core/                   核心层 — 系统大脑与执行引擎
│   ├── resource/           资源生命周期管理子系统（registry / builder / discoverer）
│   ├── executor/           工具执行子系统（子进程执行 + 工具独立 .venv）
│   ├── api/                系统 API 子系统（工具经 _call_api 调用的受控通道）
│   ├── agent/              多智能体协作子系统（子进程 + JSON-line 协议 + 总线）
│   ├── chat_control/       对话内平台控制网关（function calling → 校验 → 审计）
│   ├── cron/               定时任务调度子系统
│   ├── auth/               本地身份层（超管 + 普通用户、PBKDF2 + HMAC 令牌）
│   ├── llm/                LLM 接入子系统（OpenAI 兼容）
│   ├── security/           安全与治理子系统（密钥脱敏 + AST 静态审查）
│   ├── observability/      可观测性子系统（对话持久化、任务历史）
│   ├── engine/             工作流引擎子系统（规划中，占位）
│   └── scheduler/          调度与算力管理子系统（规划中，占位）
│
├── resources/              资源层 — 六空间统一建模（内置根，随 git 分发）
│   ├── data/               数据空间（注册记录；数据目录指向本机）
│   ├── tools/              工具空间
│   ├── models/             模型空间
│   ├── agents/             智能体空间
│   └── tasks/              任务空间（运行时历史在 observability）
│
├── storage/                存储层 — 平台级实体（storage/auth/ 用户表与令牌密钥）
│                           每用户数据落 <SOTABAND_HOME>/<uid>/（默认与项目根平级的 SB-USER/，
│                           每用户一库 platform.db + 私有工具/数据/Agent + uploads/ 等）
├── config/                 全局配置
├── docs/                   设计文档
└── tests/                  测试
```

## 核心设计决策

1. **探索式交互** — 用户在工作区间选数据、发需求，交互Agent引导全流程
2. **工具自动生成** — 无工具时自动编写代码，用户核验后注册入库
3. **简化/复杂双模式** — 简单需求直接调用工具；复杂需求自动编排多Agent协同
4. **AI模型作为特殊工具** — 模型空间 + 工具空间双重建模，双向关联
5. **资源全生命周期管理** — 所有资源标准化描述、注册登记、版本管理

## 快速开始

### 环境要求

- **Python >= 3.11**（推荐 3.12）
- **Node.js >= 18**
- **macOS / Linux / Windows** 全平台支持（Windows 用 `python` 命令代替 `python3`）

### 一键启动

```bash
# 零配置也能先跑起来：.env 缺失时自动从 .env.example 生成（之后按需填 LLM_PROVIDER / API Key）
python scripts/serve.py dev        # 开发模式：前端热更新（前台，Vite + 后端）
python scripts/serve.py start      # 部署模式：后台常驻（断开 SSH 仍运行），后端托管构建产物
python scripts/serve.py status     # 查看运行状态
python scripts/serve.py stop       # 停止服务
```

`serve.py` 是幂等的：已装好的部分自动跳过，重复执行无副作用。`start` 默认后台运行并打印访问地址（说明见下）；`dev` / `foreground` 为前台运行，Ctrl+C 停止。Windows / macOS / Linux 命令相同。

`setup` / `dev` / `start` 默认走**最小运行态**：安装 Python 依赖（缺什么装什么）→ 构建前端 → 启动服务。**不会**全量播种出厂资源、不会全量预装工具依赖、不会自动创建 YOLO 环境；工具仓库与各发现入口（含对话中的仓库候选）直接可见出厂工具目录，添加到工具空间/查看或执行时才材料化该工具；仓库页添加时会检查并按需安装依赖（离线从本地 wheelhouse 装）。`serve.py start` 现为后台常驻，旧版前台阻塞语义请用 `serve.py foreground`。

| 场景 | 加参数 |
|---|---|
| 需要旧版「全量播种 + 全量预装工具依赖」 | `--seed-all --install-all-tools` |
| 需要 YOLO 训练环境（默认跳过，需系统 Python 3.11） | `--with-yolo`（GPU 版再加 `--yolo-gpu`） |
| 本次强制只用本地 wheelhouse（离线） | `--offline` |
| 国内网络 | `--mirror https://pypi.tuna.tsinghua.edu.cn/simple` |

使用最小依赖运行的工具无需额外操作；装完自检：`python scripts/check_deploy.py`；YOLO 版本 pin 与 50 系显卡注意事项见 [docs/deploy.md](docs/deploy.md)。

**新环境「打开即用」发布包**（自带独立 CPython / uv / 预构建前端 / 本地 wheelhouse，目标机无需 Python/Node）：`python scripts/pack_release.py --target linux-x86_64`，详见 [docs/release.md](docs/release.md)。

常用变体：

```bash
python scripts/serve.py setup                  # 只装环境，不启动
python scripts/serve.py foreground             # 部署模式前台运行（Docker / systemd 用）
python scripts/serve.py start --rebuild-frontend  # 改了前端代码后强制重建
python scripts/serve.py restart                # 重启后台服务
```

<details>
<summary>国内网络访问 PyPI 慢或超时？</summary>

一条 `--mirror` 参数覆盖全部安装链路：写入本项目 venv 的 pip 配置、uv 引导安装，以及 uv 为后端和工具装包时的默认索引（uv 侧经 `UV_DEFAULT_INDEX` 环境变量传导，不写全局配置；未显式指定 `--mirror` 时 uv 默认走清华镜像）。直连 PyPI 不通的机器建议始终带上：

```bash
python scripts/serve.py dev --mirror https://pypi.tuna.tsinghua.edu.cn/simple
```

</details>

### 端口与监听地址配置

全部在 `.env` 中配置，前后端共同读取（无需改任何代码/配置文件）：

| 变量 | 默认值 | 说明 |
|---|---|---|
| `SOTABAND_API_HOST` | `127.0.0.1` | 后端监听地址。仅反向代理/隧道访问时保持默认；对外直连需显式改为 `0.0.0.0` 并配置鉴权 |
| `SOTABAND_API_PORT` | `8201` | 后端端口（`start` / 发布包模式的唯一入口：同时托管前端静态资源） |
| `SOTABAND_WEB_PORT` | `8200` | 前端开发服务器端口（仅 `dev` 模式使用） |

优先级：进程环境变量 > 项目根 `.env` > 默认值。`dev` 模式下 Vite 将 `/api` 代理到 `127.0.0.1:<SOTABAND_API_PORT>`；`start` 模式前后端同源（后端直接托管 `frontend/dist`），只需访问 API 端口。改端口后重启生效，端口被占用时 `serve.py` 启动前预检并给出明确提示。

### 在线工具库

在仓库根目录的 `.env` 中设置 `SOTABAND_HUB_URL` 为要访问的 SOTABand Hub 地址，重启后端后生效。本机联调可填 `http://localhost:3000`，团队部署可填公开站点或组织内网站点的地址。后端和使用工作台的浏览器都需要能访问该站点。

在「资源空间 → 工具空间 → 工具仓库 → 在线工具库」搜索工具，打开详情后可按版本下载原始 ZIP 包。要在本机使用，回到工具仓库选择「导入工具包」。要分享工具，选择「到共享站上传」，在当前配置的站点完成登录和提交审核。

### 通过反向代理对外提供服务

后端只监听 `127.0.0.1` 时，用 nginx 等反代 + 域名访问前端。若前端使用 `serve.py dev`（Vite dev server），需确保 Vite 允许该域名：当前 `vite.config.ts` 已设 `allowedHosts: true`；生产建议改为白名单数组（如 `['sotaband.example.com']`）或改用 `serve.py start`。nginx 需为 `/api` 和 WebSocket 透传 `Upgrade`/`Connection` 头。

### 进阶（可选）

- **工具依赖单独检查**：`serve.py` 启动时已自动检查并安装工具依赖（扫描 `resources/tools/implementations/` 下各工具的外部依赖）。如需单独排查，运行 `python scripts/check_tool_env.py --dry-run`。
- **工具独立环境（uv）**：工具依赖装在各工具实现目录独立的 `.venv` 中，由 [uv](https://docs.astral.sh/uv/) 管理（`serve.py` 启动时自动安装 uv）。依赖清单固化在工具目录的 `requirements.txt`（精确版本 pin）；uv 的全局缓存以硬链接在多 venv 间共享同一份包文件，多工具环境几乎不占额外磁盘，且版本互不冲突。换机器或误删 `.venv` 后，启动检查会按 `requirements.txt` 秒级重建。
- **绕过 serve.py 手动启动**：`venv/bin/python -m uvicorn app.main:app --host <API_HOST> --port <API_PORT>` + `cd frontend && npm run dev|preview`（需自行保证端口与 `.env` 一致）。

### 常见问题

| 症状 | 原因与处理 |
|---|---|
| 安装阶段报 `Network is unreachable` / 超时 | 直连 PyPI 不通，加 `--mirror https://pypi.tuna.tsinghua.edu.cn/simple` 重跑 |
| `Blocked request. This host (...) is not allowed` | dev 模式下 Vite Host 校验拦截，见上文「反向代理」一节 |
| 改了 `.env` 端口不生效 | 确认改的是仓库根目录 `.env`，并重启 `serve.py`（手动启动则不受 `.env` 控制） |
| 改了前端代码页面不变（`start` 模式） | 后端托管的是构建产物，重跑 `serve.py start --rebuild-frontend`（日常开发用 `dev` 模式自带热更新） |
| macOS 提示 Python 版本过低 | `brew install python@3.12` 后用 `python3.12 scripts/serve.py dev` |



## 开发状态

🚧 初具规模
