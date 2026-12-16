# api-agent-start

## 功能概述
工作台通过共享的 `agent_factory` 启动 Agent，等待 `agent_ready`。板端不开放此管理 API。

## 输入规范
| 参数名 | 类型 | 必填 | 默认值 | 说明 |
|--------|------|------|--------|------|
| agent_id | string | 是 | — | Agent 唯一标识 |
| impl_path | string | 否 | 按 agent_id 查找 | 实现代码路径 |

## 输出规范
| 字段 | 类型 | 说明 |
|------|------|------|
| agent_id | string | Agent ID |
| status | string | `started`、`already_running` 或 `failed` |
| instance_id | string | 工厂实例标识 |
| running | bool | 启动成功或已在运行时为 true |
| generation | int | 已分配的进程代次，进程创建前失败可缺省 |
| service | dict | 服务已就绪时返回的地址信息，可缺省 |
| error | string | 失败原因，仅失败时返回 |

在宿主事件循环内使用 `await get_api("api-agent-start").acall(agent_id=...)`。调用方应检查 `status` 和 `running`。

## 依赖环境
无外部依赖

## 实现
调用 `core.api.implementations.api_agent.ApiAgentStart.call`。
