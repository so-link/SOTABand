# api-agent-stop

## 功能概述
工作台通过共享的 `agent_factory` 停止 Agent 并等待进程退出。板端不开放此管理 API。

## 输入规范
| 参数名 | 类型 | 必填 | 默认值 | 说明 |
|--------|------|------|--------|------|
| agent_id | string | 是 | — | Agent 唯一标识 |

## 输出规范
| 字段 | 类型 | 说明 |
|------|------|------|
| agent_id | string | Agent ID |
| status | string | `stopped` 表示已停止，`not_running` 表示未找到运行实例 |
| instance_id | string | 仅 `stopped` 返回 |
| generation | int | 已停止的进程代次，仅 `stopped` 返回 |

在宿主事件循环内使用 `await get_api("api-agent-stop").acall(agent_id=...)`。重复停止可返回 `not_running`。

## 依赖环境
无外部依赖

## 实现
调用 `core.api.implementations.api_agent.ApiAgentStop.call`。
