"""Adapter 共享库（04 动作适配的协议底座）。

边界（见 .codebuddy/logs/backup/高校方_04动作适配_开发规格_2026-12-16.md）：
- 只做：报文构造与校验、本地 HTTP 提交、回执跟踪、统一回执映射、业务幂等、审计。
- 不做：设备执行、MQTT、STS 应答、导航、业务判断。
- 临时例外（2026-12-21）：真机 1.3.0 的 /api/status 不含 HM 云台遥测，
  hmtd_ws.py 以只读、短连接的网页内部 WebSocket 补充读取位置遥测，
  仅叠加到状态快照供到位判定/证据使用；控制仍只走本地 HTTP。详见
  .codebuddy/logs/backup/04动作适配_HM云台遥测_WebSocket只读方案_2026-12-21.md。
- 契约唯一来源：企业三份文档；本地仿真网关只做回归。

本包被 SOTA 工具 import；模块级只放常量与纯函数，不做 IO。
本 __init__.py 只作包标识与边界说明，故意不 import 子模块、不做导出：
调用方统一按 `from resources.tools._robot import <module>` 直接导入子模块，
避免包初始化时被迫加载 requests/websocket 依赖或产生循环导入。
不要因为“这里面没有代码”而往里面搬实现或补导出。
"""
