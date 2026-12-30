"""Agent 注册中心

【归属】公共 Agent 全员可用，私有 Agent 仅自己可用。

- 公共 Agent（系统用户目录 ``user_home("100")/agents``，owner="100"、
  visibility=public）→ 所有人可见，仅系统身份（act-as 令牌）可写；
- 普通用户注册的 Agent（visibility=private，落私有目录）→ 仅属主可见。

Agent 是代码资产 + 编排逻辑，实现代码位于系统用户目录或用户私有目录，
代码本身完整，因此不存在"看得见但跑不了"的问题（这是它与数据集的关键
区别）。但**谁能用**由 visibility 决定，读写接口都要按它过滤。

注意：Agent 执行时若通过工具访问数据集，仍受数据集的私有归属约束——
由 ``core/api/implementations/api_data.py`` 统一按 owner 过滤。
共享的是 Agent 本身，不是它要访问的数据。

详见 ``core/user_context.py`` 顶部的归属模型说明。
"""

import json
import logging
import threading
import time
from pathlib import Path

from core.resource import paths
from core.resource.governance import AgentGovernanceMeta, normalize, synced_spec, visible_entries
from core.resource.json_store import write_json_atomic
from core.resource.legacy_governance import protect_legacy_write
from core.resource.registry.registry_base import BaseRegistry
from core.user_context import (
    VISIBILITY_PRIVATE,
    VISIBILITY_PUBLIC,
    get_current_user_id,
)

logger = logging.getLogger(__name__)


def _write_json(path: Path, data) -> None:
    write_json_atomic(path, data)


# status=deleted 占位条目：出厂种子包（resources/agents/）里的内置 Agent
# 经种子导入落进系统用户目录；若用户删掉导入条目、之后又恢复出厂，掩码
# 保证被删 id 不会随重新导入复活。掩码写在系统层（全局生效）。
DELETED = "deleted"

# registry.json 读-改-写锁：并发注册/删除时防止后写覆盖前写丢条目
_WRITE_LOCK = threading.Lock()


class AgentRegistry(BaseRegistry):
    """Agent 注册中心。

    读：合并「私有」与「系统（公共）」两层 registry.json（私有同 id 覆盖公共）。
    写：private 落私有目录；public 落系统用户目录（仅系统身份可写，闸门在路由层）。
    """

    def __init__(self):
        paths.ensure_private_dirs("agents")

    def _private_registry_file(self) -> Path:
        d = paths.ensure_private_dirs("agents")
        f = d / "registry.json"
        if not f.exists():
            _write_json(f, [])
        return f

    def _system_registry_file(self) -> Path:
        d = paths.ensure_system_dirs("agents")
        f = d / "registry.json"
        if not f.exists():
            _write_json(f, [])
        return f

    def _registry_file(self, visibility: str) -> Path:
        """该可见性的 registry 落在哪个根：public 公共层、private 私有。"""
        return (self._system_registry_file() if visibility == VISIBILITY_PUBLIC
                else self._private_registry_file())

    def write_root(self, visibility: str) -> Path:
        """该可见性的资源写入哪个根（公共 Agent 落系统用户目录）。"""
        return (paths.system_root() if visibility == VISIBILITY_PUBLIC
                else paths.private_root())

    def _get_spec_dir(self, visibility: str = VISIBILITY_PRIVATE) -> Path:
        """MD 规范文档目录——新建的规范写入此处。"""
        d = self.write_root(visibility) / "agents" / "definitions"
        d.mkdir(parents=True, exist_ok=True)
        return d

    def _get_impl_dir(self, visibility: str = VISIBILITY_PRIVATE) -> Path:
        """实现代码根目录——新建的实现写入此处。"""
        d = self.write_root(visibility) / "agents" / "implementations"
        d.mkdir(parents=True, exist_ok=True)
        return d

    def get_spec_search_dirs(self) -> list[Path]:
        """规范文档的检索目录（内置 + 私有），用于「读」时定位已有 MD。"""
        return [root / "agents" / "definitions" for root in paths.resource_roots()]

    def get_impl_search_dirs(self) -> list[Path]:
        """实现目录的检索目录（内置 + 私有）。"""
        return [root / "agents" / "implementations" for root in paths.resource_roots()]

    def _read_scope(self, visibility: str) -> list[dict]:
        """只读某一层的 registry（不合并其它层）。

        写路径必须基于本方法而非 _read：合并视图写回等于把内置条目批量
        复制进私有目录，产生陈旧副本永久遮蔽内置更新（工具空间已发生
        过，见 tool_registry._read_private 注释）。Agent 尤其危险：
        interactive-agent 等内置 Agent 被陈旧副本遮蔽后，行为漂移难以
        排查。
        """
        try:
            data = json.loads(self._registry_file(visibility).read_text(encoding="utf-8"))
        except Exception:
            logger.debug("_read_scope 捕获异常", exc_info=True)
            return []
        return [e for e in data if isinstance(e, dict) and e.get("id")]

    def _write_scope(self, data: list[dict], visibility: str) -> None:
        _write_json(self._registry_file(visibility), data)

    def _read_private(self) -> list[dict]:
        """只读私有层（兼容旧调用）。"""
        return self._read_scope(VISIBILITY_PRIVATE)

    def _read(self) -> list[dict]:
        """合并私有与公共 registry（**私有优先**：同 id 取先命中的私有条目）。

        ``status=deleted`` 是删除掩码：若系统层条目来自出厂种子导入，
        删除时写掩码防止恢复出厂后复活，由这里统一过滤。
        """
        merged: dict[str, dict] = {}
        for root in paths.resource_roots():
            rf = root / "agents" / "registry.json"
            if not rf.exists():
                continue
            # 命中根的先后即优先级：先命中的（私有）胜出
            source = paths.source_of(root)
            try:
                for e in json.loads(rf.read_text(encoding="utf-8")):
                    if isinstance(e, dict) and e.get("id") and e["id"] not in merged:
                        # source 是派生字段（不落盘）：前端徽章「公共/我的副本/我的」
                        e["source"] = source
                        merged[e["id"]] = e
            except Exception:
                logger.debug("_read 捕获异常", exc_info=True)
                continue
        return visible_entries((e for e in merged.values() if e.get("status") != DELETED), AgentGovernanceMeta)

    def read_from(self, root: Path) -> list[dict]:
        rf = root / "agents" / "registry.json"
        if not rf.exists():
            return []
        try:
            return visible_entries(json.loads(rf.read_text(encoding="utf-8")), AgentGovernanceMeta)
        except Exception:
            logger.debug("read_from 捕获异常", exc_info=True)
            return []

    def _write(self, data: list[dict]):
        """写入私有 registry（兼容旧调用）。"""
        self._write_scope(data, VISIBILITY_PRIVATE)

    async def register(self, resource: dict) -> str:
        agent_id = resource.get("id", f"agent-{int(time.time())}")
        visibility = resource.get("visibility") or VISIBILITY_PUBLIC
        if resource.get("contract") is not None and "raw_md" not in resource:
            resource = {**resource, "raw_md": ""}
        submitted = resource
        resource = normalize(submitted, AgentGovernanceMeta)
        entry = {
            "governance": resource["governance"],
            "id": agent_id,
            "name": resource.get("name", agent_id),
            "version": resource.get("version", "0.1.0"),
            "role": resource.get("role", "task"),
            "status": "active",
            "spec_path": f"definitions/{agent_id}.md",
            "impl_path": f"implementations/{agent_id}/",
            "tools": resource.get("tools", resource.get("required_tools", [])),
            "tags": resource.get("tags", []),
            "created_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
            "health": "healthy",
            # 归属与可见性：owner 记录创建者；visibility 由调用方按角色决定
            # （超管建的 public 供全员使用，普通用户建的 private 仅自己可用），
            # 缺省 public 仅为兼容不传该字段的旧调用方。
            "owner": get_current_user_id(),
            "visibility": visibility,
        }

        # public 落共享根（全员可见），private 落当前用户的私有根
        if resource.get("contract"):
            entry["contract"] = resource["contract"]
        impl_dir = self._get_impl_dir(visibility) / agent_id
        with _WRITE_LOCK:
            data = self._read_scope(visibility)
            # 同名条目（含同层的 status=deleted 删除掩码）一律替换：重新注册
            # 意味着「我要用这个 Agent」，不能保留掩码把它继续藏起来。
            for prior in data:
                if prior.get("id") == agent_id and prior.get("status") != DELETED:
                    previous = protect_legacy_write(prior, AgentGovernanceMeta, impl_dir)
                    resource = normalize(submitted, AgentGovernanceMeta, previous=previous)
                    entry["governance"] = resource["governance"]
            data = [e for e in data if e.get("id") != agent_id]
            data.append(entry)
            with synced_spec(impl_dir, entry, resource):
                self._write_scope(data, visibility)

        return agent_id

    async def unregister(self, resource_id: str, scope: str = "all") -> None:
        """按层移除注册条目（层与层独立，删除任一层不得牵连另一层）。

        - ``"private"``：从私有层移除条目；
        - ``"system"``（兼容旧名 ``"shared"``/``"builtin"``）：从公共层移除。
          公共层运行期可写，删除就是真删——不再写 status=deleted 掩码
          （旧掩码是为「内置层只读」设计的；恢复出厂 = 重跑
          scripts/seed_system_resources.py，会原样导回）；
        - ``"all"``：两层都移除。
        """
        if scope == "private":
            writable_roots: list[Path] = [paths.private_root()]
        elif scope in ("system", "shared", "builtin"):
            writable_roots = [paths.system_root()]
        else:
            writable_roots = paths.resource_roots()

        for root in writable_roots:
            rf = root / "agents" / "registry.json"
            if not rf.exists():
                continue
            with _WRITE_LOCK:
                try:
                    data = json.loads(rf.read_text(encoding="utf-8"))
                except Exception:
                    logger.debug("unregister 捕获异常", exc_info=True)
                    continue
                next_data = [e for e in data if isinstance(e, dict) and e.get("id") != resource_id]
                if len(next_data) != len(data):
                    _write_json(rf, next_data)

    async def get(self, resource_id: str) -> dict | None:
        data = self._read()
        for e in data:
            if e["id"] == resource_id:
                return e
        return None

    def is_visible(self, entry: dict, user_id: str) -> bool:
        """Agent 对指定用户是否可见。

        - ``visibility=public``（公共层 / 明确公开）→ 所有人可见；
        - 其余（私有 Agent，含缺 visibility 的历史条目）→ 仅属主可见。

        「无 owner 即内置」的特例已废除：种子导入保证公共条目一律带
        owner="100" + visibility=public，缺 owner 的条目按私有处理最安全
        （宁可少可见，不可泄别人私有的）。
        """
        if entry.get("visibility") == VISIBILITY_PUBLIC:
            return True
        return bool(entry.get("owner")) and entry.get("owner") == user_id

    async def list_all(self, user_id: str | None = None) -> list[dict]:
        """列出 Agent。

        Args:
            user_id: 传入则只返回对该用户可见的 Agent（public + 自己的 private）。
                     不传则返回全部（系统级遍历用）。
        """
        data = self._read()
        if user_id is None:
            return data
        return [e for e in data if self.is_visible(e, user_id)]

    async def update(self, resource_id: str, updates: dict) -> None:
        """更新 Agent 条目——只写私有层（与工具/数据/模型注册表一致）。

        私有层已有该 id → 就地更新；否则从合并视图取基底（含全部字段），
        剥掉派生字段 ``source`` 后落私有层再打补丁。这是「覆盖公共条目字段」
        的显式个人副本，仅由调用方主动 update 触发，不批量写回。

        **不能**按合并视图命中的层写回：fork 时 ``forked_from`` 是个人血缘，
        写回公共层会让私有层永远没有条目，后续 save/sync 被
        ``ensure_can_touch_builtin(source="system")`` 判 403，徽章也显示成
        公共版本。工具侧一直是本方法的语义（见 tool_registry.update）。

        系统身份（uid=100）的私有根就是系统根，``_read_scope(private)``
        读的正是公共 registry，就地编辑公共 Agent 的结果不变。
        """
        submitted = updates
        updates = normalize(submitted, AgentGovernanceMeta, partial=True)
        with _WRITE_LOCK:
            data = self._read_private()
            entry = next((e for e in data if e["id"] == resource_id), None)
            if entry is None:
                entry = next((e for e in self._read() if e["id"] == resource_id), None)
                if entry is None:
                    return
                entry.pop("source", None)
                data.append(entry)
            impl_dir = self._get_impl_dir() / resource_id
            if "governance" in updates or "raw_md" in updates or "contract" in updates:
                previous = protect_legacy_write(entry, AgentGovernanceMeta, impl_dir)
                updates = normalize(submitted, AgentGovernanceMeta, partial=True, previous=previous)
            with synced_spec(impl_dir, entry, updates):
                entry.update(updates)
                self._write_scope(data, VISIBILITY_PRIVATE)
