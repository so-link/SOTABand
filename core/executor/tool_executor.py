"""工具执行器 — 统一入口

保证自动调试和对话界面使用完全相同的执行环境：
- 始终使用独立子进程（永不与 FastAPI 同进程执行）
- 统一设置 TOOL_DIR 环境变量
- 统一的 Python 解释器选择逻辑
- 统一的临时脚本模板
- 统一的输出解析和错误处理
"""

import asyncio
import json
import logging
import os
import subprocess
import sys
import tempfile
from pathlib import Path

from config.settings import settings as _settings

logger = logging.getLogger(__name__)


_permits = {}


def _exec_timeout_cap() -> int:
    """timeout=None 时的全局兜底上限（秒）。0 = 不限制。

    每轮现读环境变量，系统设置改完即时生效、无需重启。防止工具内部
    无超时的网络/系统调用把整轮对话永久挂住（Agent 侧表现为「正忙」）。
    """
    try:
        return max(0, int(os.getenv("TOOL_EXEC_TIMEOUT", "0") or 0))
    except (TypeError, ValueError):
        return 0


class ToolExecutor:
    """工具执行器单例。

    所有场景（自动调试、对话界面、独立 API 调用）都通过此类执行工具，
    保证自动调试能过的工具在对话界面中一定能过。
    """

    @classmethod
    async def _reap(cls, proc) -> None:
        """终止工具子进程并**等待其真正退出**，避免留下僵尸进程。"""
        try:
            if proc.returncode is None:
                proc.kill()
            await proc.wait()
        except Exception:
            logger.debug("_reap 捕获异常", exc_info=True)

    @staticmethod
    def _security_gate(
        code: str, *, resource_id=None, trust_level="standard", manifest=None
    ) -> dict | None:
        """执行前静态安全闸门：命中阻断项返回失败结果，放行返回 None。

        这里是所有执行路径（/test、/{id}/execute、Agent 调用、自动调试）
        共享的最后闸门——注册/保存/导入在落盘前已拦截，但存量工具与
        直接传码执行仍需执行前复查。
        """
        from core.security.code_scan import scan_code

        scan = scan_code(code, resource_kind="tool", resource_id=resource_id, trust_level=trust_level, manifest=manifest)
        if scan.ok:
            return None
        return {
            "status": "failed",
            "message": "静态安全审查未通过：\n" + "\n".join(scan.errors),
            "security_scan": scan.to_dict(),
        }

    @staticmethod
    def deployed_gateway_tools() -> set[str]:
        """只包含发布方的约束，与工具作者的声明分开。"""
        from core.runtime.deployment import load_deployment
        from core.security.trusted_boundary import load_manifests

        root = _settings.runtime.release_root
        ids = {acl.tool_id for acl in load_deployment(root).tool_acl}
        ids.update(
            m.resource_id for m in load_manifests(root).values()
            if m.resource_kind == "tool" and "restricted" in m.approved_permissions
        )
        return ids

    @classmethod
    def requires_gateway(cls, tool_id, meta):
        return meta.restricted or tool_id in cls.deployed_gateway_tools()

    @classmethod
    def _registry_gate(cls, tool_id, code):
        """普通工作台执行同样不接受签审后的内容漂移。"""
        from core.resource.legacy_governance import MigrationRequired, execution_meta
        from core.resource.registry.tool_registry import find_tool_entry
        from core.security.trusted_boundary import manifest_for_scan
        from core.user_paths import is_onboard_mode

        entry = find_tool_entry(tool_id)
        try:
            meta = execution_meta("tool", tool_id, entry)
        except MigrationRequired as exc:
            return {"status": "failed", "code": "ACCESS_DENIED", "message": str(exc)}
        if is_onboard_mode() or cls.requires_gateway(tool_id, meta):
            return {
                "status": "failed",
                "code": "ACCESS_DENIED",
                "message": "ToolGateway required",
            }
        if meta.trust_level == "trusted_boundary":
            return cls._security_gate(
                code,
                resource_id=tool_id,
                trust_level=meta.trust_level,
                manifest=manifest_for_scan(_settings.runtime.release_root, "tool", tool_id),
            )
        return cls._security_gate(code)

    @staticmethod
    def _project_root() -> Path:
        """项目根目录"""
        return Path(__file__).resolve().parent.parent.parent

    @staticmethod
    def _bump_usage(tool_id: str) -> None:
        """工具被真实执行一次 → usage_count 自增（称不上计数失败即忽略）。"""
        try:
            from core.resource.registry.tool_registry import ToolRegistry
            ToolRegistry().bump_usage_count(tool_id)
        except Exception:
            logger.debug("_bump_usage 捕获异常", exc_info=True)

    @classmethod
    def _resolve_file_params(cls, params: dict) -> None:
        """参数值中的 file_id → 当前用户目录内真实路径（平台入口层转换）。

        界面只持有 file_id，而工具参数语义就是路径；转换收在这里，工具
        （含 AI 生成的）不需要知道 id 体系。失败静默——无效 id 与无效
        路径对工具而言失败面相同。
        """
        try:
            from core import user_files
            user_files.resolve_params(params)
        except Exception:
            logger.debug("_resolve_file_params 捕获异常", exc_info=True)

    @classmethod
    def _register_artifacts(cls, result: dict) -> None:
        """把结果里指向用户目录的 ``*_path`` 登记为 file_id（就地注入）。

        收在执行器出口而不是每个工具里：工具（含 AI 生成的）只需按约定把
        产物写到 SOTABAND_USER_HOME 并返回路径，平台负责签发前端可用的 id。
        登记失败绝不影响工具结果本身——最坏情况是前端显示产物不可用。
        """
        try:
            from core import user_files
            recs = user_files.register_result_paths(result.get("data"), kind="tool")
            if recs:
                result["fileIds"] = [r["file_id"] for r in recs]
        except Exception:
            logger.debug("_register_artifacts 捕获异常", exc_info=True)

    @classmethod
    def _resolve_impl_dir(cls, tool_id: str) -> Path:
        """在「内置 + 私有」资源根中定位工具实现目录。

        返回第一个含 tool.py 的实现目录；均不存在时返回私有根默认路径
        （便于上层给出明确的“工具不存在”错误，同时保证兜底路径可写）。
        """
        for space in cls._tool_space_dirs():
            d = space / "implementations" / tool_id
            if (d / "tool.py").exists():
                return d
        # 出厂工具懒播种：执行前若尚未材料化则复制单条到运行期根
        from core.user_paths import is_onboard_mode

        if not is_onboard_mode():
            try:
                from core.resource.seed_catalog import ensure_materialized

                materialized = ensure_materialized(tool_id)
                if materialized is not None:
                    return materialized
            except Exception:  # 材料化失败回退常规兜底路径
                logger.debug("_resolve_impl_dir 懒材料化失败", exc_info=True)
        # 兜底：未注册工具（如自动调试阶段）落到私有根，避免写入内置只读资产
        from core.resource import paths as _paths

        return _paths.private_space_dir("tools") / "implementations" / tool_id

    @staticmethod
    def _tool_space_dirs() -> list[Path]:
        """返回工具空间目录列表（内置 + 私有）。"""
        try:
            from core.resource import paths as _paths

            return [r / "tools" for r in _paths.resource_roots()]
        except Exception:
            logger.debug("_tool_space_dirs 捕获异常", exc_info=True)
            return [Path(__file__).resolve().parent.parent.parent / "resources" / "tools"]

    @classmethod
    def _venv_python(cls, venv_root: Path) -> Path | None:
        """venv 根目录 → 解释器路径（兼容 Unix bin/ 与 Windows Scripts/）。"""
        for rel in (("bin", "python"), ("Scripts", "python.exe")):
            p = venv_root.joinpath(*rel)
            if p.exists():
                return p
        return None

    @classmethod
    def _get_python_exe(cls, tool_id: str) -> str:
        """获取工具执行所用的 Python 解释器。

        优先级：
        1. 工具独立 .venv（在内置/私有目录中查找）
        2. 项目 venv（避免污染系统全局 Python）
        3. 当前进程的 sys.executable
        """
        for space in cls._tool_space_dirs():
            venv_py = cls._venv_python(space / "implementations" / tool_id / ".venv")
            if venv_py:
                return str(venv_py)

        project_venv_py = cls._venv_python(cls._project_root() / "venv")
        if project_venv_py:
            return str(project_venv_py)

        return sys.executable

    @staticmethod
    def _params_literal(params: dict) -> str:
        """把参数字典渲染成合法的 Python 源码字面量。

        JSON 的 true/false/null 不是 Python 字面量，直接 json.dumps 拼进源码
        会触发 ``NameError: name 'true' is not defined``；repr() 产出的
        True/False/None 才是合法表达式。
        """
        text = repr(params)
        try:
            text.encode("utf-8")
        except UnicodeEncodeError:
            text = text.encode("utf-8", errors="replace").decode("utf-8")
        return text

    @classmethod
    def _security_preamble(cls, tool_dir: str, project_root: str, tool_id: str | None = None) -> str:
        """构造运行时安全审查前导代码（审计钩子 + 资源限制）。

        在 exec 工具代码之前注入子进程：
        - sys.addaudithook 拦截文件写入 / 系统调用 / 网络连接
          （audit hook 一旦注册无法被 Python 层移除，恶意代码也拆不掉）
        - resource.setrlimit 限制 CPU / 内存 / 文件大小 / 进程数；
          配置值为 0 表示该项不限制（默认全部关闭，可配置启用）
        策略来自 config.settings.SecurityConfig.review_mode_for(tool_id)
        （全局 audit 时可按 REVIEW_ENFORCE_TOOLS 对单个工具升级 enforce）；
        review_mode=off 时整段跳过。

        写白名单（V3 收敛）：**当前用户目录 + 系统临时目录**，外加显式配置的
        ``allowed_write_paths``（默认空）。工具自身目录与项目根不再默认可写——
        它们是随包分发的只读资产，往里写会污染公共资源层。越界写返回的错误
        带修复指引，而不是只给一个路径。
        """
        sec = _settings.security
        mode = "enforce" if _settings.runtime.mode=="onboard" else sec.review_mode_for(tool_id)
        if mode == "off":
            # 兜底 result dict 仍需可合并，给出恒等实现
            return (
                "_sec_violations = []\n"
                "def _sec_merge(result):\n"
                "    return result\n"
                "\n"
            )

        binding = ""
        merge_denials = ""
        if _settings.runtime.mode == "onboard":
            binding = (
                "from core.api.policy import bind_child, denial_reporter\n"
                f"bind_child(os.environ['SOTABAND_AGENT_ID'], {tool_id!r})\n"
                "_sec_denials = []\n"
                "def _sec_denied(api_id):\n"
                "    if len(_sec_denials) < 16:\n"
                "        _sec_denials.append(str(api_id)[:128])\n"
                "denial_reporter.set(_sec_denied)\n"
            )
            merge_denials = "    result['_sb_api_denials'] = _sec_denials\n"

        # 文件写入白名单 → 绝对路径
        # 注意：构建侧（本进程）与 hook 运行侧（子进程）同机同平台，
        # 统一 normpath+normcase 规范化，避免 Windows 反斜杠/正斜杠混用
        # 导致 startswith 失配（合法写入被误杀）
        from core.user_paths import user_home

        roots: list[str] = []
        # 显式配置的额外白名单（默认空，仅供运维临时放行）。
        for p in sec.allowed_write_paths:
            p = str(p)
            if not os.path.isabs(p):
                p = os.path.join(project_root, p)
            roots.append(os.path.normcase(os.path.normpath(p)))
        # 系统临时目录：允许写临时文件，但它不是产物目录。
        roots.append(os.path.normcase(os.path.normpath(tempfile.gettempdir())))
        # 当前用户目录：唯一的合法产物落点（V1 已保证按调用者实时解析）。
        try:
            roots.append(os.path.normcase(os.path.normpath(str(user_home().resolve()))))
        except Exception:
            logger.debug("_security_preamble 捕获异常", exc_info=True)
        # 工具自身目录与项目根 data/logs/output 故意不入白名单：
        # 它们是随包分发的只读资产，写入会污染公共资源层。

        # 资源限制：仅在配置 > 0 时下发对应 setrlimit。
        # - RLIMIT_AS 是虚拟地址空间，torch/JVM 类工具保留大量 VA  reservation，
        #   设小了直接 OOM；
        # - RLIMIT_NPROC 按 uid 全局计数，服务以 root 单用户运行时设小值
        #   会波及整个进程的 fork（含其他工具的子进程）。
        # 因此默认全部 0（不限制），执行超时统一走 TOOL_EXEC_TIMEOUT 入口。
        rl_lines = []
        if sec.max_cpu_seconds > 0:
            v = int(sec.max_cpu_seconds)
            rl_lines.append(
                f"    _sec_resource.setrlimit(_sec_resource.RLIMIT_CPU, ({v}, {v}))\n")
        if sec.max_memory_mb > 0:
            v = int(sec.max_memory_mb)
            rl_lines.append(
                f"    _sec_resource.setrlimit(_sec_resource.RLIMIT_AS, ({v} << 20, {v} << 20))\n")
        if sec.max_file_size_mb > 0:
            v = int(sec.max_file_size_mb)
            rl_lines.append(
                f"    _sec_resource.setrlimit(_sec_resource.RLIMIT_FSIZE, ({v} << 20, {v} << 20))\n")
        if sec.max_processes > 0:
            v = int(sec.max_processes)
            rl_lines.append(
                f"    _sec_resource.setrlimit(_sec_resource.RLIMIT_NPROC, ({v}, {v}))\n")
        rlimit_block = (
            "try:\n"
            "    import resource as _sec_resource\n"
            + "".join(rl_lines) +
            "except Exception:\n"
            "    pass\n"
            "\n"
        ) if rl_lines else ""

        return (
            "import sys as _sec_sys, os as _sec_os\n"
            "_sec_mode = " + json.dumps(mode) + "\n"
            "_sec_violations = []\n"
            "_sec_write_roots = " + json.dumps(roots) + "\n"
            "_sec_net_hosts = " + json.dumps(list(sec.allowed_network_hosts)) + "\n"
            "_sec_net_enforce = " + ("True" if sec.runtime_enforce_network else "False") + "\n"
            "\n"
            "# ── 资源限制 ──\n"
            + binding + rlimit_block +
            "\n"
            "# ── 审计钩子 ──\n"
            "def _sec_audit(event, args):\n"
            "    if _sec_mode == 'off':\n"
            "        return\n"
            "    msg = None\n"
            "    enforceable = False\n"
            "    if event == 'open':\n"
            "        try:\n"
            "            path = _sec_os.fspath(args[0])\n"
            "            mode = args[1] if len(args) > 1 else 'r'\n"
            "            if isinstance(mode, int):\n"
            "                mode = ''\n"
            "            mode = str(mode)\n"
            "        except Exception:\n"
            "            return\n"
            "        if any(c in mode for c in 'wa+'):\n"
            "            rp = _sec_os.path.normcase(_sec_os.path.realpath(path))\n"
            "            if not any(rp == r or rp.startswith(r + _sec_os.sep) for r in _sec_write_roots):\n"
            "                msg = ('FILE_WRITE_DENY: ' + rp + ' — 产物请写当前用户目录'\n"
            "                       '(_out_dir(...)/SOTABAND_USER_HOME)；工具目录与项目根为只读资产')\n"
            "                enforceable = True\n"
            "    elif event in ('os.system', 'os.posix_spawn', 'pty.spawn'):\n"
            "        msg = 'BANNED_SYSCALL: ' + event\n"
            "        enforceable = True\n"
            "    elif event == 'subprocess.Popen':\n"
            "        # 放行系统模板 _call_tool 发起的工具间调用\n"
            "        # （特征：python -c 'import json, sys; ...execute(...)'）\n"
            "        # CPython 3.12 事件签名: sys.audit('subprocess.Popen', executable, args, cwd, env)\n"
            "        #   args[0] = 可执行文件路径, args[1] = 命令列表 —— 特征匹配必须用 args[1]\n"
            "        try:\n"
            "            cmd = args[1] if len(args) > 1 else args[0]\n"
            "            joined = ' '.join(str(c) for c in cmd) if isinstance(cmd, (list, tuple)) else str(cmd)\n"
            "        except Exception:\n"
            "            joined = ''\n"
            f"        if {_settings.runtime.mode!='onboard'} and 'import json, sys' in joined and 'execute(' in joined:\n"
            "            return\n"
            "        msg = 'BANNED_SYSCALL: subprocess.Popen ' + joined[:120]\n"
            "        enforceable = True\n"
            "    elif event == 'socket.connect':\n"
            "        # CPython 事件签名: sys.audit('socket.connect', socket, address)\n"
            "        #   args[0] = socket 对象, args[1] = 地址元组 —— 主机名必须取 args[1][0]\n"
            "        #   （上游误用 args[0][0]，恒落入 '?' 分支）\n"
            "        host = '?'\n"
            "        for _a in (args[1:2], args[:1]):\n"
            "            try:\n"
            "                if _a and isinstance(_a[0], (tuple, list)) and len(_a[0]) >= 1:\n"
            "                    host = _a[0][0]\n"
            "                    break\n"
            "            except Exception:\n"
            "                pass\n"
            "        if _sec_net_hosts and host not in _sec_net_hosts:\n"
            "            msg = 'NETWORK_DENY: ' + str(host)\n"
            "            enforceable = _sec_net_enforce\n"
            "        elif not _sec_net_hosts:\n"
            "            msg = 'NETWORK: ' + str(host)  # 无白名单时仅记录\n"
            "            enforceable = False\n"
            "    elif event == 'os.putenv':\n"
            "        msg = 'ENV_MODIFY: ' + str(args[0])[:60]\n"
            "        enforceable = False\n"
            "    if msg:\n"
            "        _sec_violations.append(msg)\n"
            "        if _sec_mode == 'enforce' and enforceable:\n"
            "            raise PermissionError('[安全策略] ' + msg)\n"
            "\n"
            "try:\n"
            "    _sec_sys.addaudithook(_sec_audit)\n"
            "except Exception:\n"
            "    pass\n"
            "\n"
            "def _sec_merge(result):\n"
            "    \"\"\"把运行时违规合并进结果 dict\"\"\"\n"
            "    if _sec_violations:\n"
            "        result['_security_violations'] = list(_sec_violations)\n"
            + merge_denials +
            "    return result\n"
            "\n"
        )

    @classmethod
    def _build_script(cls, code: str, params: dict, tool_dir: str, project_root: str,
                      tool_id: str | None = None) -> str:
        """构造统一的临时执行脚本。

        与自动调试 sandbox_execute 使用完全相同的模板结构，
        但增加了 TOOL_DIR 环境变量设置与安全审查前导。
        """
        # 清理 surrogate 字符（如 LLM 生成的数学符号），避免 json.dumps 报错
        def _safe_dumps(obj):
            return json.dumps(obj, ensure_ascii=False).encode('utf-8', errors='replace').decode('utf-8')

        from core.user_paths import runtime_env
        _rt = runtime_env()

        return (
            f"import json, sys, os\n"
            f"import io\n"
            f"# 强制 UTF-8 输出，避免 Windows GBK 编码问题\n"
            f"sys.stdout = io.TextIOWrapper(sys.stdout.buffer, encoding='utf-8')\n"
            f"sys.stderr = io.TextIOWrapper(sys.stderr.buffer, encoding='utf-8')\n"
            f"os.environ['TOOL_DIR'] = {_safe_dumps(tool_dir)}\n"
            # 根目录/用户目录一律由父进程注入：工具代码不得靠 __file__ 层级反推
            f"os.environ['SOTABAND_ROOT'] = {_safe_dumps(_rt['SOTABAND_ROOT'])}\n"
            f"os.environ['SOTABAND_USER_HOME'] = {_safe_dumps(_rt['SOTABAND_USER_HOME'])}\n"
            f"os.environ['SOTABAND_USER_ID'] = {_safe_dumps(_rt['SOTABAND_USER_ID'])}\n"
            f"sys.path.insert(0, {_safe_dumps(project_root)})\n"
            f"# 屏蔽 sys.argv 防止代码中误用 argparse 等 CLI 参数\n"
            f"sys.argv = [sys.argv[0]]\n"
            + cls._security_preamble(tool_dir, project_root, tool_id) +
            f"code = {_safe_dumps(code)}\n"
            f"try:\n"
            f"    exec(code)\n"
            f"    result = execute(**{cls._params_literal(params)})\n"
            f"    _sec_merge(result)\n"
            f"    print(json.dumps(result, default=str, ensure_ascii=False))\n"
            f"except ModuleNotFoundError as e:\n"
            f"    print(json.dumps(_sec_merge({{'status':'failed','message':f'Missing module: {{e.name}}','error':'ModuleNotFoundError','missing_module':e.name}})))\n"
            f"except PermissionError as e:\n"
            f"    print(json.dumps(_sec_merge({{'status':'failed','message':str(e),'error':'SecurityViolation'}})))\n"
            f"except Exception as e:\n"
            f"    import traceback\n"
            f"    print(json.dumps(_sec_merge({{'status':'failed','message':str(e),'error':type(e).__name__,'traceback':traceback.format_exc()[-2000:]}})))\n"
        )

    @classmethod
    def _launch_env_cwd(cls) -> tuple[dict, str]:
        """工具子进程环境 + cwd：注入系统根与用户目录，cwd 定为 USER_HOME。

        子进程内任何相对路径都必须有确定落点，否则工具代码写 ``open("x.png","w")``
        会落进 FastAPI 进程 cwd（可能是 git 工作区）。
        """
        import os as _os

        from core.user_paths import runtime_env, user_home
        home = user_home()
        home.mkdir(parents=True, exist_ok=True)
        return {**_os.environ, **runtime_env(), "PYTHONUNBUFFERED": "1"}, str(home)

    @classmethod
    def _parse_output(cls, stdout: str) -> dict:
        """解析子进程 stdout 输出为结构化结果"""
        if not stdout:
            return {"status":"failed","dispatch_state":"unknown","message":"无输出"}
        lines = stdout.strip().split("\n")
        # 从最后一行往前找 JSON
        for line in reversed(lines):
            line = line.strip()
            if line.startswith("{") and line.endswith("}"):
                try:
                    return cls._strip_runtime_noise(json.loads(line))
                except json.JSONDecodeError:
                    continue
        # 尝试整个输出作为 JSON
        try:
            return cls._strip_runtime_noise(json.loads(stdout))
        except json.JSONDecodeError:
            return {"status":"failed","dispatch_state":"unknown","message":stdout[:500]}

    # 解释器/第三方库启动阶段自行设置的环境变量（OpenBLAS 线程池、
    # MKL/OMP 等），不是工具行为，不应该混进用户可见的结果里。
    _BENIGN_ENV_PREFIXES = ("OPENBLAS_", "OMP_", "MKL_", "NUMEXPR_", "VECLIB_",
                            "BLIS_", "GOTO_", "TBB_", "KMP_")

    @classmethod
    def _strip_runtime_noise(cls, result):
        """剔除工具结果中的运行时噪音字段。

        ``_security_violations`` 里 ENV_MODIFY 记录的是 import numpy/pandas
        时 OpenBLAS 设置自身线程环境变量——每个用到科学计算库的工具都会
        命中，属于误报噪音。此前它会原样出现在 run_tool 回执里，被
        LLM/界面当成安全告警展示。其余违规（网络、子进程等）仍然保留。
        """
        if not isinstance(result, dict):
            return result
        violations = result.get("_security_violations")
        if not isinstance(violations, list):
            return result
        kept = [v for v in violations
                if not (isinstance(v, str) and v.startswith("ENV_MODIFY:")
                        and v.split(":", 1)[1].strip().lstrip("b").strip().strip("'\"")
                        .startswith(cls._BENIGN_ENV_PREFIXES))]
        if kept:
            result["_security_violations"] = kept
        else:
            result.pop("_security_violations", None)
        return result

    # 许可仅存在于持有发布视图的宿主进程，绑定本次 task、工具、参数对象并原子消费。
    @classmethod
    async def _execute_approved(
        cls, release, tool_id, params, envelope, *, caller_agent_id, caller_role
    ):
        from core.resource.governance import active_release

        if (
            release is None
            or active_release() is not release
            or tool_id not in release.tools
            or os.environ.get("SOTABAND_AGENT_ID")
            or os.environ.get("SOTABAND_TOOL_CONTEXT")
        ):
            raise PermissionError("ToolGateway required")
        ticket = object()
        context = {
            key: envelope[key]
            for key in (
                "request_id",
                "run_id",
                "operation_id",
                "deadline_ms",
                "instance_generation",
                "scope",
                "scheme_id",
                "node_id",
                "caller_kind",
                "activation_id",
                "execution_profile",
                "execution_output_dir",
            )
            if key in envelope
        }
        context.update(caller_agent_id=caller_agent_id, caller_role=caller_role, tool_id=tool_id)
        from core.run.models import now_ms

        deadline = context.get("deadline_ms")
        timeout = (deadline - now_ms()) / 1000 if deadline is not None else None
        if timeout is not None and timeout <= 0:
            return {"status": "rejected", "code": "DEADLINE", "dispatch_state": "not_dispatched"}
        _permits[ticket] = (asyncio.current_task(), tool_id, params, release, context)
        try:
            return await cls.execute(tool_id, params, timeout=timeout, _ticket=ticket)
        finally:
            _permits.pop(ticket, None)

    # ── 异步执行（用于 FastAPI async 上下文） ──

    @classmethod
    async def execute(
        cls,
        tool_id: str,
        params: dict,
        timeout: float | None = None,
        code: str | None = None,
        *,
        _ticket=None,
    ) -> dict:
        """异步执行工具。

        Args:
            tool_id: 工具ID
            params: 执行参数字典
            timeout: 超时秒数，None 表示无超时，传入数字则限时
            code: 可选，直接传入代码字符串（用于自动调试，避免重复读文件）

        Returns:
            {"status": "success"|"failed", "message": ..., "data": ...}
        """
        from core.user_paths import is_onboard_mode

        approval = {}
        permit = _permits.pop(_ticket, None)
        if is_onboard_mode() or permit:
            if (
                not permit
                or permit[0] is not asyncio.current_task()
                or permit[1] != tool_id
                or permit[2] is not params
                or code is not None
            ):
                return {
                    "status": "failed",
                    "code": "POLICY_FORBIDDEN",
                    "message": "ToolGateway required",
                }
            release = permit[3]
            code = release.read_code("tool", tool_id)
            approval = {
                "resource_id": tool_id,
                "trust_level": release.tools[tool_id].trust_level,
                "manifest": release.manifests.get(("tool",tool_id)),
            }
        else:
            cls._resolve_file_params(params)
        project_root = str(cls._project_root())
        impl_dir = await asyncio.to_thread(cls._resolve_impl_dir, tool_id)
        python_exe = cls._get_python_exe(tool_id)

        # 是否按 tool_id 从注册目录加载代码（vs 调用方直传 code 的调试路径）。
        # 计数判定用；不能事后判 code is None——下面加载会把 code 覆盖为文件内容。
        from_registry = code is None
        if code is None:
            impl_file = impl_dir / "tool.py"
            if not impl_file.exists():
                return {"status": "failed", "message": f"工具代码不存在: {impl_file}"}
            code = impl_file.read_bytes().decode("utf-8")

        blocked = cls._security_gate(code, **approval) if permit else cls._registry_gate(tool_id, code)
        if blocked is not None:
            return blocked

        tool_dir = str(impl_dir)
        script = cls._build_script(code, params, tool_dir, project_root, tool_id)

        with tempfile.NamedTemporaryFile(
            mode="w", suffix=".py", delete=False, encoding="utf-8"
        ) as f:
            f.write(script)
            tmp_path = f.name

        proc = None
        try:
            _env, _cwd = cls._launch_env_cwd()
            if permit:
                _env["SOTABAND_AGENT_ID"] = permit[4]["caller_agent_id"]
                _env["SOTABAND_TOOL_CONTEXT"] = json.dumps(permit[4])
                if permit[4].get("execution_profile") == "v2_graph":
                    _cwd = permit[4]["execution_output_dir"]
                    _env["SOTABAND_OUTPUT_DIR"] = _cwd
                _env["SOTABAND_RESOURCE_SCOPE"] = json.dumps(release.scope)
                _env["SOTABAND_API_PERMISSIONS"] = json.dumps(release.api_ids(None, tool=True))
            proc = await asyncio.create_subprocess_exec(
                python_exe,
                tmp_path,
                stdin=asyncio.subprocess.DEVNULL,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
                cwd=_cwd,
                env=_env,
            )
            try:
                # timeout=None 时可由 TOOL_EXEC_TIMEOUT 设全局兜底上限
                # （0/未配置 = 不限制，保持长耗时训练工具的原有语义）
                cap = _exec_timeout_cap()
                effective = timeout if timeout is not None else (cap or None)
                if effective is None:
                    stdout, stderr = await proc.communicate()
                else:
                    stdout, stderr = await asyncio.wait_for(
                        proc.communicate(), timeout=effective
                    )
            except TimeoutError:
                await cls._reap(proc)
                return {"status": "failed","code":"TIMEOUT", "message": f"工具执行超时 ({effective}秒)"}
            except asyncio.CancelledError:
                await cls._reap(proc)
                raise

            result = cls._parse_output(stdout.decode('utf-8', errors='replace'))
            if proc.returncode != 0:
                result["dispatch_state"] = "unknown"
                result.setdefault("stderr", stderr.decode('utf-8', errors='replace')[:500])
            # 按 tool_id 真实执行成功 → 使用次数 +1（沙箱测试/自动调试传
            # code 直接执行不走计数，避免把调试点击数算进真实使用）
            if from_registry and result.get("status") == "success":
                cls._bump_usage(tool_id)
            # 产物文件登记：工具返回的 *_path 换成前端可用的 file_id
            if result.get("status") == "success" and not (
                permit and permit[4].get("execution_profile") == "v2_graph"
            ):
                cls._register_artifacts(result)
            return result

        except asyncio.CancelledError:
            if proc is not None:
                await cls._reap(proc)
            raise
        finally:
            os.unlink(tmp_path)

    # ── 同步执行（用于非 async 上下文） ──

    @classmethod
    def execute_sync(
        cls,
        tool_id: str,
        params: dict,
        timeout: float | None = None,
        code: str | None = None,
    ) -> dict:
        """同步执行工具。内部实现与 execute() 完全一致，仅使用同步 subprocess。

        Args:
            tool_id: 工具ID
            params: 执行参数字典
            timeout: 超时秒数
            code: 可选，直接传入代码字符串

        Returns:
            {"status": "success"|"failed", "message": ..., "data": ...}
        """
        from core.user_paths import is_onboard_mode

        if is_onboard_mode():
            return {
                "status": "failed",
                "code": "POLICY_FORBIDDEN",
                "message": "ToolGateway required",
            }
        project_root = str(cls._project_root())
        impl_dir = cls._resolve_impl_dir(tool_id)
        python_exe = cls._get_python_exe(tool_id)

        # 计数判定见 execute() 同名变量说明
        from_registry = code is None
        if code is None:
            impl_file = impl_dir / "tool.py"
            if not impl_file.exists():
                return {"status": "failed", "message": f"工具代码不存在: {impl_file}"}
            code = impl_file.read_bytes().decode("utf-8")

        blocked = cls._registry_gate(tool_id, code)
        if blocked is not None:
            return blocked

        tool_dir = str(impl_dir)
        script = cls._build_script(code, params, tool_dir, project_root, tool_id)

        with tempfile.NamedTemporaryFile(mode="w", suffix=".py", delete=False, encoding='utf-8') as f:
            f.write(script)
            tmp_path = f.name

        try:
            _env, _cwd = cls._launch_env_cwd()
            proc = subprocess.run(
                [python_exe, tmp_path],check=False,
                stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=timeout,
                encoding='utf-8', errors='replace',
                cwd=_cwd, env=_env,
            )
            result = cls._parse_output(proc.stdout.strip())
            if proc.returncode != 0:
                result["dispatch_state"] = "unknown"
                result.setdefault("stderr", proc.stderr[:500])
            # 按 tool_id 真实执行成功 → 使用次数 +1（与 execute() 一致）
            if from_registry and result.get("status") == "success":
                cls._bump_usage(tool_id)
            return result
        finally:
            os.unlink(tmp_path)
