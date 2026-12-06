# === SOTABand 工具标准模板 ===
import os, sys, json, time
from pathlib import Path
from typing import Any
import requests

# ── 运行目录（由平台注入，禁止写死绝对路径或按 __file__ 层级反推）──
# SOTABAND_ROOT      系统根：代码 + 内置资源，视为只读
# SOTABAND_USER_HOME 当前用户目录：本工具的一切产物写这里
# TOOL_DIR           本工具实现目录
def _env_path(name):
    v = os.environ.get(name, "").strip()
    return Path(v) if v else None

def _find_up(path, marker):
    """兜底：向上找 marker 所在目录。只按特征文件定位，不假定固定层级。"""
    p = path
    for _ in range(12):
        if (p / marker).exists():
            return p
        if p.parent == p:
            break
        p = p.parent
    return None

_tool_dir = _env_path("TOOL_DIR") or (Path(__file__).resolve().parent if "__file__" in globals() else Path.cwd())
_PROJECT_ROOT = _env_path("SOTABAND_ROOT") or _find_up(_tool_dir, "core") or Path.cwd()
# 用户目录：env 缺失时按「SOTABAND_HOME 根 + uid」还原，绝不退回系统根
_USER_HOME = _env_path("SOTABAND_USER_HOME") or (
    (_env_path("SOTABAND_HOME") or _PROJECT_ROOT.parent / "SB-USER")
    / (os.environ.get("SOTABAND_USER_ID", "").strip() or "0")
)
if str(_PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(_PROJECT_ROOT))
# 工具目录也在 path 上：体检逻辑在 resources/tools/_vision/dataset_preflight.py，与训练工具共用
if str(_tool_dir) not in sys.path:
    sys.path.insert(0, str(_tool_dir))

# ── 数据目录（产物一律落用户目录，系统根随 git 分发不可写脏）──
_DATA_DIR = _USER_HOME / "data"
_DOWNLOADS_DIR = _DATA_DIR / "downloads"

def _out_dir(*parts) -> Path:
    """本工具产物目录：USER_HOME/data/<工具或子目录>/<...>，自动创建。"""
    d = _DATA_DIR.joinpath(*parts) if parts else _DATA_DIR
    d.mkdir(parents=True, exist_ok=True)
    return d

# ── API 调用辅助 ──
def _call_api(api_name: str, **params) -> dict:
    """调用系统 API"""
    from core.api import get_api
    api = get_api(api_name)
    return api.call(**params)

# ── LLM 调用辅助（统一走系统配置的 LLM_PROVIDER / LLM_API_KEY / LLM_MODEL） ──
def _llm_chat(messages: list, **kwargs) -> str:
    """同步调用系统统一大模型客户端，返回完整文本。

    跟随全局配置（config/settings.py 的 PROVIDER_PRESETS）自动选择服务商：
    DeepSeek / OpenAI / Kimi / 智谱 / 通义 / 硅基流动 / MiniMax / MiMo / 豆包 等。
    禁止在本工具内直连任何具体服务商端点或硬编码模型名。
    """
    import asyncio
    from core.llm.client import create_llm_client
    client = create_llm_client()
    loop = asyncio.new_event_loop()
    try:
        result = loop.run_until_complete(client.chat(messages, **kwargs))
        loop.run_until_complete(client.aclose())
        return result
    finally:
        loop.close()

# ── 资源根（私有 + 系统公共层，私有优先）──
def _resource_roots():
    """当前用户私有根 + 系统公共层根，私有在前（覆盖层语义：用户副本覆盖公共版本）。

    优先向 core.resource.paths 询问（平台权威实现）；不可用时按 env 还原。
    """
    try:
        from core.resource import paths as _p
        return list(_p.resource_roots())
    except Exception:
        _sb = _env_path("SOTABAND_HOME") or (_PROJECT_ROOT.parent / "SB-USER")
        return [_USER_HOME,
                _sb / (os.environ.get("SOTABAND_SYSTEM_UID", "100").strip() or "100")]

# ── 工具调用辅助 ──
def _call_tool(tool_name: str, **params) -> dict:
    """调用已注册的工具（通过 registry.json 查找工具 ID 对应的实现目录）"""
    import subprocess as _sp
    roots = list(_resource_roots())  # 私有根在前，优先级更高
    # 从「私有 + 内置」资源根的 registry.json 中查找工具 ID（目录名）
    tool_id = tool_name  # 默认用名称作为 ID
    for _root in roots:
        reg_path = _root / "tools" / "registry.json"
        if not reg_path.exists():
            continue
        try:
            tools = json.loads(reg_path.read_text(encoding="utf-8"))
        except Exception:
            continue
        # 先精确匹配 id，再匹配 name
        for t in tools:
            if t.get("id") == tool_name or t.get("name") == tool_name:
                tool_id = t["id"]
        if tool_id != tool_name:
            break
    # 在「私有 + 内置」资源根中定位工具实现
    tool_dir = None
    for _root in roots:
        _cand = _root / "tools" / "implementations" / tool_id
        if (_cand / "tool.py").exists():
            tool_dir = _cand
            break
    if tool_dir is None:
        return {"status": "failed", "message": f"Tool '{tool_name}' (id={tool_id}) not found"}
    tool_file = tool_dir / "tool.py"
    py_exe = sys.executable
    for _rel in (("bin", "python"), ("Scripts", "python.exe")):
        _cand = tool_dir.joinpath(".venv", *_rel)
        if _cand.exists():
            py_exe = str(_cand)
            break
    script = f"import json, sys; sys.path.insert(0, {str(_PROJECT_ROOT)!r}); exec(open({str(tool_file)!r}, encoding='utf-8').read()); print(json.dumps(execute(**{params!r}), default=str, ensure_ascii=False))"
    # encoding/errors 必须显式：工具输出是含中文的 UTF-8 JSON，
    # Windows 下 text=True 默认按 GBK 解码会直接 UnicodeDecodeError
    proc = _sp.run([py_exe, "-c", script], capture_output=True, text=True,
                   encoding="utf-8", errors="replace", timeout=30)
    try:
        return json.loads(proc.stdout.strip())
    except:
        return {"status": "failed", "message": proc.stderr[:500]}

# ── 资源空间访问辅助（模型空间 / 数据空间） ──
def _run_async(coro):
    """在同步上下文中执行异步注册中心调用。

    execute() 是同步函数（不能 async/await），而 ModelRegistry / DataRegistry /
    ToolRegistry 的 get / register / list_all 都是 async 方法。直接调用只会拿到
    coroutine 对象，运行时报 'coroutine' object has no attribute 'get'。
    所有注册中心调用必须经过本函数。
    """
    import asyncio, threading
    try:
        asyncio.get_running_loop()
    except RuntimeError:
        return asyncio.run(coro)
    box = {}
    def _worker():
        try:
            box["value"] = asyncio.run(coro)
        except Exception as exc:
            box["error"] = exc
    t = threading.Thread(target=_worker)
    t.start()
    t.join()
    if "error" in box:
        raise box["error"]
    return box.get("value")

def _model_entry(model_id: str) -> dict:
    """从模型空间读取模型登记项（同步封装，永不返回 coroutine）。"""
    from core.resource.registry.model_registry import ModelRegistry
    return _run_async(ModelRegistry().get(model_id)) or {}

def _model_data(model_id: str) -> dict:
    """读取模型空间中的模型产物内容（model.json 的 dict）。

    model_path 是相对「模型资源根」的路径（形如 models/<id>/model.json），
    必须按资源根解析；按项目根解析会命中项目根下残留的同名文件，出现读旧模型的问题。
    """
    entry = _model_entry(model_id)
    rel = (entry or {}).get("model_path") or f"models/{model_id}/model.json"
    candidates = []
    p = Path(rel)
    if p.is_absolute():
        candidates.append(p)
    else:
        roots = []
        try:
            from core.resource import paths as _paths
            roots = list(_paths.resource_roots())
        except Exception:
            roots = []
        # resource_roots() 已私有在前（新建模型只写私有根）
        candidates.extend(Path(str(r)) / "models" / rel for r in roots)
    candidates.append(Path(_resolve_path(f"models/{model_id}/model.json")))
    for cand in candidates:
        for c in (cand, cand / "model.json"):
            try:
                if c.is_file():
                    with open(c, "r", encoding="utf-8") as f:
                        return json.load(f)
            except Exception:
                continue
    return {}

def _dataset_dir(dataset_id: str) -> str:
    """从数据空间取数据集的本地目录（同步封装，永不返回 coroutine）。"""
    from core.resource.registry.data_registry import DataRegistry
    entry = _run_async(DataRegistry().get(dataset_id)) or {}
    return entry.get("data_path", "") or ""

def _dataset_file(dataset_id: str, name: str = "", ext: str = "") -> str:
    """从数据空间取数据集里的**一个具体文件**的绝对路径（找不到返回 ""）。

    name 给定时先按文件名匹配（不区分大小写，可省略扩展名）；否则/找不到时
    按 ext（如 "csv"）取目录下第一个该类型文件；都未指定则取目录下第一个文件。
    数据集目录里有多少文件、叫什么名字是运行期事实，不能在代码里假设。
    """
    import os as _os
    d = _dataset_dir(dataset_id)
    if not d or not _os.path.isdir(d):
        return ""
    files = sorted(
        _os.path.join(d, f) for f in _os.listdir(d)
        if _os.path.isfile(_os.path.join(d, f))
    )
    if ext:
        files = [f for f in files if f.lower().endswith("." + ext.lower().lstrip("."))]
    if name:
        want = _os.path.basename(name).lower()
        want_noext = _os.path.splitext(want)[0]
        for f in files:
            base = _os.path.basename(f).lower()
            if base == want:
                return f
        for f in files:
            base = _os.path.basename(f).lower()
            if _os.path.splitext(base)[0] == want_noext:
                return f
        return ""
    return files[0] if files else ""

# ── 文件路径辅助 ──
def _resolve_path(path: str) -> str:
    """将相对/绝对路径转为绝对路径（基于 _PROJECT_ROOT）。

    跨平台边界统一在此处理：展开 ~ 用户目录、Windows 反斜杠分隔符
    一律归一为 /（posix 与 nt 的 pathlib 均可解析）、消除 . 与 .. 跳转、
    剥离首尾空白与包裹引号。相对路径一律相对 _PROJECT_ROOT 解析。
    """
    s = str(path).strip().strip('"').strip("'").replace("\\", "/")
    p = Path(s).expanduser()
    if not p.is_absolute():
        p = _PROJECT_ROOT / p
    return str(Path(os.path.normpath(str(p))))

# === 头部结束，以下由 LLM 生成 ===

from resources.tools._yolo.datasets import (
    CfgError as _CfgError,
    entry_path as _entry_path,
    list_datasets as _list_datasets,
    resolve_dataset as _resolve_dataset,
    work_base as _work_base,
    read_names as _read_names,
    write_data_yaml as _write_data_yaml,
    place as _place,
    entry_of as _entry_of,
    register_work as _register_work,
    ensure_work_copy as _ensure_work_copy,
    work_id_of as _work_id_of,
    shallow_images as _shallow_images,
    iter_images as _iter_images,
    within as _within,
    find_label as _find_label,
    scan_pairs as _scan_pairs,
)
import random

WORK_SUFFIX = "--work"
REPORTS_DIR = "_reports"
SPLIT_NAMES = ("train", "valid", "test")

# ── 小工具 ──
def _now_iso() -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())


def _write_json(path: Path, data) -> None:
    """原子写 JSON。

    走 core 的 ``write_json_atomic``：它同样是「同目录临时文件 + os.replace」，
    但平台把这条写路径收在一处，工具里不再各自维护一份。
    """
    from core.resource.json_store import write_json_atomic

    write_json_atomic(path, data)


def _write_progress(path, payload: dict) -> None:
    """进度帧写独立文件。

    每帧都带 ``run_id``：划分产物落在工作副本的 ``_reports/`` 里，同一数据集
    重复划分会覆盖上一轮的帧；任务卡按 run_id 判定这帧不属于本轮，
    不会把上一轮的完成度显示成本轮进度。
    """
    if not path:
        return
    _write_json(Path(path), payload)


def _unique_dst(dst: Path) -> Path:
    if not dst.exists():
        return dst
    n = 1
    while True:
        cand = dst.with_name(f"{dst.stem}__{n}{dst.suffix}")
        if not cand.exists():
            return cand
        n += 1


































# ── 划分 ──
def _parse_names(raw) -> dict:
    """解析用户给的类别表：支持 `0:枸杞,1:白果` 或顺序写 `枸杞,白果`。"""
    s = str(raw or "").strip()
    if not s:
        return {}
    norm = s.replace("；", ";").replace("，", ",").replace(";", ",")
    parts = [p.strip() for p in norm.split(",") if p.strip()]
    names = {}
    if all((":" in p or "：" in p) for p in parts):
        for p in parts:
            key, _, val = p.replace("：", ":").partition(":")
            key, val = key.strip(), val.strip()
            if not key.isdigit() or not val:
                raise _CfgError(f"names 条目格式不对: {p}（应为 id:类别名）")
            names[int(key)] = val
    else:
        for i, val in enumerate(parts):
            names[i] = val
    ids = sorted(names)
    if ids != list(range(len(ids))):
        raise _CfgError(f"names 的类别 id 必须是 0..N-1 连续，当前为 {ids}")
    return names


def _label_problems(lbl: Path) -> str:
    """校验 YOLO 标签行：5 列、类别为非负整数、坐标在 [0,1]、宽高大于 0。"""
    try:
        text = lbl.read_text(encoding="utf-8", errors="replace")
    except OSError as exc:
        return f"标签读取失败: {exc}"
    bad = 0
    for line in text.splitlines():
        parts = line.split()
        if not parts:
            continue
        if len(parts) != 5:
            bad += 1
            continue
        try:
            cid = int(float(parts[0]))
            vals = [float(x) for x in parts[1:]]
        except ValueError:
            bad += 1
            continue
        if cid < 0 or any(v < 0 or v > 1 for v in vals) or vals[2] <= 0 or vals[3] <= 0:
            bad += 1
    return f"{bad} 行格式不合法" if bad else ""


def _image_problem(img: Path) -> str:
    """只读检查：0 字节或无法解码的图片不能进入训练。"""
    try:
        if img.stat().st_size == 0:
            return "0 字节"
    except OSError as exc:
        return f"无法访问: {exc}"
    try:
        from PIL import Image
    except ImportError:
        return ""
    try:
        with Image.open(img) as im:
            im.size
    except Exception as exc:  # noqa: BLE001
        return f"无法解码: {str(exc)[:60]}"
    return ""


def _collect_usable(pairs: list) -> tuple:
    usable, skipped, invalid = [], [], []
    for img, lbl in pairs:
        if lbl is None or not lbl.is_file():
            skipped.append({"stem": img.stem, "reason": "没有配套标签"})
            continue
        problem = _label_problems(lbl)
        if problem:
            invalid.append({"stem": img.stem, "reason": problem})
            continue
        problem = _image_problem(img)
        if problem:
            invalid.append({"stem": img.stem, "reason": problem})
            continue
        usable.append((img, lbl))
    return usable, skipped, invalid


def _retire_cache(root: Path) -> int:
    """把旧的 Ultralytics 缓存改名作废，不删除文件。"""
    seen, n = set(), 0
    for pat in ("*.cache", "labels/*.cache",
                "train/*.cache", "val/*.cache", "valid/*.cache", "test/*.cache",
                "train/labels/*.cache", "val/labels/*.cache",
                "valid/labels/*.cache", "test/labels/*.cache"):
        for f in root.glob(pat):
            key = str(f).lower()
            if key in seen or not f.is_file() or f.name.endswith(".stale"):
                continue
            seen.add(key)
            os.replace(f, f.with_name(f.name + ".stale"))
            n += 1
    return n


def _used_class_ids(pairs: list) -> set:
    used = set()
    for _img, lbl in pairs:
        try:
            text = lbl.read_text(encoding="utf-8", errors="replace")
        except (OSError, AttributeError):
            continue
        for line in text.splitlines():
            parts = line.split()
            if not parts:
                continue
            try:
                used.add(int(float(parts[0])))
            except ValueError:
                continue
    return used


def _resolve_names(work: Path, raw, used_ids: set) -> tuple:
    """定类别表：参数优先，其次 data.yaml；缺名字时返回可直接追问的失败消息。"""
    used = sorted(int(i) for i in used_ids)
    if used and used != list(range(len(used))):
        raise _CfgError(f"标签里的类别 id 不是 0..N-1 连续：{used}。请先修正标签后再划分。")

    given = _parse_names(raw)
    if given:
        missing = [i for i in used if i not in given]
        if missing:
            raise _CfgError(f"names 缺少标签实际用到的类别 id：{missing}")
        extra = [i for i in sorted(given) if i not in used]
        return given, "参数", ([f"names 里的类别 {extra} 没有任何标签实例"] if extra else [])

    yaml_names = _read_names(work)
    if yaml_names:
        missing = [i for i in used if i not in yaml_names]
        if not missing:
            extra = [i for i in sorted(yaml_names) if i not in used]
            return yaml_names, "data.yaml", (
                [f"data.yaml 里的类别 {extra} 没有任何标签实例"] if extra else [])
        have = "、".join(f"{k}={v}" for k, v in sorted(yaml_names.items()))
        raise _CfgError(
            f"标签用了类别 id {'、'.join(str(i) for i in missing)}，但 data.yaml 的 names 里没有"
            f"（现有 {have}）。请向用户确认这些类别的名字，然后带上 names 参数重试，例如 "
            + "names=" + ",".join(f"{i}:<类别名>" for i in missing))

    if not used:
        raise _CfgError("标签里没有解析出任何类别 id，无法生成 data.yaml。")
    raise _CfgError(
        f"标签里共 {len(used)} 个类别（id {'、'.join(str(i) for i in used)}），"
        "data.yaml 里没有 names。请向用户确认每个类别的名字，然后带上 names 参数重试，例如 "
        + "names=" + ",".join(f"{i}:<类别名>" for i in used))


def _parse_ratios(raw) -> list:
    s = str(raw or "").strip()
    if not s:
        raise _CfgError("缺少参数 ratios（划分比例）。请先与用户确认比例后重试，例如 0.7/0.2/0.1。")
    parts = [p.strip() for p in s.replace(":", "/").replace(",", "/").split("/") if p.strip()]
    try:
        vals = [float(p) for p in parts]
    except ValueError:
        raise _CfgError(f"ratios 无法解析: {raw}（示例 0.7/0.2/0.1 或 0.8/0.2）") from None
    if len(vals) == 2:
        names = ["train", "valid"]
    elif len(vals) == 3:
        names = ["train", "valid", "test"]
    else:
        raise _CfgError("ratios 只支持两段（train/valid）或三段（train/valid/test）")
    if any(v <= 0 for v in vals):
        raise _CfgError(f"ratios 每段都必须大于 0: {raw}")
    total = sum(vals)
    return [(n, v / total) for n, v in zip(names, vals)]


def _alloc(n: int, ratios: list) -> tuple:
    """按比例分配数量，保证 train / valid 各至少 1，且总数等于 n。"""
    if n < 2:
        raise _CfgError(f"可用样本只有 {n} 对，无法划分（至少需要 2 对）")
    if n < len(ratios):
        return [("train", 1), ("valid", n - 1)], ["样本少于 3 对，已退化为 train/valid 两分"]

    counts = [max(1, int(round(n * r))) for _, r in ratios]
    warnings = []
    guard = 0
    while sum(counts) > n and guard < 10000:
        i = counts.index(max(counts))
        if counts[i] <= 1:
            break
        counts[i] -= 1
        guard += 1
    while sum(counts) < n and guard < 10000:
        i = counts.index(max(counts))
        counts[i] += 1
        guard += 1
    return [(ratios[i][0], counts[i]) for i in range(len(ratios))], warnings


def _merge_back(work: Path) -> int:
    """把已有的 train/valid/test 收回 images/ labels/，保证重复划分安全。"""
    moved = 0
    for subset in SPLIT_NAMES:
        for kind in ("images", "labels"):
            d = work / subset / kind
            if not d.is_dir():
                continue
            for f in sorted(d.iterdir()):
                if not f.is_file():
                    continue
                dst = _unique_dst(work / kind / f.name)
                dst.parent.mkdir(parents=True, exist_ok=True)
                os.replace(f, dst)
                moved += 1
    return moved


def _move_pair(img: Path, lbl: Path, work: Path, subset: str) -> None:
    dst_img = work / subset / "images" / img.name
    dst_img.parent.mkdir(parents=True, exist_ok=True)
    os.replace(img, dst_img)
    dst_lbl = work / subset / "labels" / f"{img.stem}.txt"
    dst_lbl.parent.mkdir(parents=True, exist_ok=True)
    os.replace(lbl, dst_lbl)


def _class_instances(subset_dirs: dict) -> dict:
    out = {}
    for subset, d in subset_dirs.items():
        counts = {}
        if d.is_dir():
            for f in sorted(d.glob("*.txt")):
                try:
                    text = f.read_text(encoding="utf-8", errors="replace")
                except OSError:
                    continue
                for line in text.splitlines():
                    parts = line.split()
                    if not parts:
                        continue
                    try:
                        cid = str(int(float(parts[0])))
                    except ValueError:
                        continue
                    counts[cid] = counts.get(cid, 0) + 1
        out[subset] = counts
    return out


def _tool_python() -> str:
    """跑 CLI 的解释器：工具自己的 .venv 优先，否则当前解释器。"""
    venv_py = Path(_tool_dir) / ".venv" / ("Scripts/python.exe" if os.name == "nt" else "bin/python")
    return str(venv_py) if venv_py.exists() else sys.executable


def _work_marker_exists(entry: dict, src: Path) -> Path | None:
    """副本已建好（有 ``meta/work.json``）时返回副本目录，否则 None。

    同步阶段只读、不能建副本；但副本可能已被清洗剔除过图，按源统计会高估
    数量与类别。marker 在就按副本扫，不在就按源扫（此时副本将等于源）。
    """
    src_id = str(entry.get("id") or src.name)
    if src_id.endswith(WORK_SUFFIX):
        return src
    resp = _call_api("api-data-get", name=_work_id_of(src_id)) or {}
    existed = resp.get("dataset") if isinstance(resp.get("dataset"), dict) else None
    if not existed:
        return None
    work_path = _entry_path(existed)
    return work_path if (work_path / "meta" / "work.json").is_file() else None


def _submit_prepare(kwargs) -> dict:
    """同步阶段：只读校验 + 组装任务信封。

    这里不做任何写盘（不建副本、不体检、不移动文件），因此不会撞 Agent 的
    300s 工具上限。留在这一步的只有「必须先问用户才能继续」的判断：ratios
    合法性、names 是否够用。真正的划分在任务子进程里由 ``_run_prepare`` 做。
    """
    entry, src = _resolve_dataset(kwargs.get("dataset"))
    ratios_raw = str(kwargs.get("ratios") or "")
    _parse_ratios(ratios_raw)

    raw_seed = kwargs.get("seed")
    try:
        seed = 42 if raw_seed is None or str(raw_seed).strip() == "" else int(raw_seed)
    except (TypeError, ValueError):
        seed = 42

    scan_root = _work_marker_exists(entry, src) or src
    pairs = _scan_pairs(scan_root)
    if not pairs:
        raise _CfgError("数据集里没有找到图片文件")
    usable, skipped, invalid = _collect_usable(pairs)
    if not usable:
        raise _CfgError(
            f"{len(pairs)} 张图片里没有可用的图标签对（无标签 {len(skipped)} 张，"
            f"格式不合法 {len(invalid)} 张），请先完成标注或修正后再划分")
    # 只为触发追问：names 缺类别时在这里 failed，Agent 能立刻向用户确认
    _resolve_names(scan_root, kwargs.get("names"), _used_class_ids(usable))

    cli = Path(_tool_dir) / "prepare_cli.py"
    if not cli.exists():
        raise _CfgError("缺少 prepare_cli.py，无法提交划分任务")

    run_id = f"prepare-{time.time_ns()}"
    # 秒级目录会被同秒两次提交共用，导致 progress.json / result.json 互相覆盖；
    # 目录名本身没有下游按名反查，用 run_id 做唯一后缀。
    out_dir = _out_dir("prepare_runs", f"{time.strftime('%Y%m%d%H%M%S')}-{run_id}")
    result_path = out_dir / "result.json"
    progress_path = out_dir / "progress.json"
    command = [_tool_python(), str(cli),
               "--dataset", str(entry.get("id") or kwargs.get("dataset")),
               "--ratios", ratios_raw, "--seed", str(seed),
               "--run-id", run_id,
               "--progress", str(progress_path), "--result", str(result_path)]
    names_raw = str(kwargs.get("names") or "").strip()
    if names_raw:
        command += ["--names", names_raw]

    task_request = {
        "name": f"划分 {entry.get('name') or entry.get('id')}",
        "kind": "dataset-prepare",
        "command": command,
        "cwd": str(_USER_HOME),
        "metadata": {"dataset_id": entry.get("id"), "out_dir": str(out_dir),
                     "progress_path": str(progress_path),
                     "result_path": str(result_path), "run_id": run_id,
                     "progress_label": "划分中", "progress_unit": "对",
                     "ratios": ratios_raw, "seed": seed},
    }
    return {"status": "success", "output_format": "task",
            "message": "划分参数已校验，任务已提交，进度见任务卡片",
            "data": {"task_request": task_request, "out_dir": str(out_dir),
                     "text": "划分参数已校验，任务已提交，进度见任务卡片"}}


def _run_prepare(kwargs) -> dict:
    """异步阶段：建副本 → 只读体检 → 收回旧子集 → 划分 → 写 yaml 与报告。

    由 ``prepare_cli.py`` 在任务子进程里调用，所有写盘都在这里。体检
    ``blocked`` 时在移动任何文件之前失败，副本保持原样。
    """
    entry, src = _resolve_dataset(kwargs.get("dataset"))
    ratios = _parse_ratios(kwargs.get("ratios"))
    raw_seed = kwargs.get("seed")
    try:
        seed = 42 if raw_seed is None or str(raw_seed).strip() == "" else int(raw_seed)
    except (TypeError, ValueError):
        seed = 42
    run_id = str(kwargs.get("run_id") or "")
    progress_path = kwargs.get("_progress_path")
    result_path = kwargs.get("_result_path")

    def progress(**payload) -> None:
        _write_progress(progress_path, {"run_id": run_id, **payload})

    progress(epoch=0, total=1, progress_pct=0, message="准备中",
             detail=[{"label": "阶段", "value": "准备工作副本"}])
    work_entry, work = _ensure_work_copy(entry, src)

    from resources.tools._vision.dataset_preflight import dump_report, run_checks

    # 先只读体检：这一步之前不移动任何文件，失败即保持原样
    progress(epoch=0, total=1, progress_pct=2, message="体检中",
             detail=[{"label": "阶段", "value": "只读体检"}])
    pairs = _scan_pairs(work)
    if not pairs:
        raise _CfgError("副本里没有找到图片文件")

    usable, skipped, invalid = _collect_usable(pairs)
    if not usable:
        raise _CfgError(
            f"{len(pairs)} 张图片里没有可用的图标签对（无标签 {len(skipped)} 张，"
            f"格式不合法 {len(invalid)} 张），请先完成标注或修正后再划分")

    names, names_source, name_warnings = _resolve_names(
        work, kwargs.get("names"), _used_class_ids(usable))

    check = run_checks(work, strict=False, names=names)
    dump_report(check, work / REPORTS_DIR / "dataset_check.json")
    if check["verdict"] == "blocked":
        detail = "；".join(i["message"] for i in check["issues"]
                          if i["level"] == "block")[:400]
        raise _CfgError(f"体检不通过，未改动任何文件：{detail}")

    progress(epoch=0, total=1, progress_pct=5, message="收回已有子集",
             detail=[{"label": "阶段", "value": "收回 train/valid/test"}])
    merged = _merge_back(work)
    pairs = _scan_pairs(work)
    usable, skipped, invalid = _collect_usable(pairs)
    if not usable:
        raise _CfgError("合并后没有可用的图标签对，请检查数据集结构")

    random.Random(seed).shuffle(usable)
    alloc, warnings = _alloc(len(usable), ratios)
    warnings.extend(name_warnings)
    warnings.extend(i["message"] for i in check["issues"] if i["level"] == "warn")

    total_pairs = len(usable)
    offset = 0
    counts, label_counts = {}, {}
    done = 0
    for subset, n in alloc:
        chunk = usable[offset:offset + n]
        offset += n
        for img, lbl in chunk:
            _move_pair(img, lbl, work, subset)
            done += 1
            if done % 25 == 0 or done == total_pairs:
                progress(epoch=done, total=total_pairs,
                         progress_pct=round(5 + done * 92 / max(1, total_pairs), 1),
                         message=f"划分中 {done}/{total_pairs} 对",
                         detail=[{"label": "已移动", "value": f"{done}/{total_pairs}"},
                                 {"label": "当前子集", "value": subset}])
        counts[subset] = len(chunk)
        label_counts[subset] = len(chunk)

    subsets = [s for s, _ in alloc]
    yaml_path = _write_data_yaml(work, names, subsets)
    retired = _retire_cache(work)
    instances = _class_instances({s: work / s / "labels" for s in subsets})

    for cid in sorted(names, key=lambda x: int(x)):
        train_n = instances.get("train", {}).get(str(cid), 0)
        if train_n == 0:
            warnings.append(f"类别 {cid}（{names[cid]}）在 train 中 0 个实例")
    # 小数据集本来每份都少，只在总量够大时提示某个子集过小，避免刷屏
    if len(usable) >= 50:
        for subset in subsets:
            if counts.get(subset, 0) < 10:
                warnings.append(f"{subset} 只有 {counts.get(subset, 0)} 张，指标参考价值有限")

    report = {"dataset": work_entry.get("id"), "data_path": str(work),
              "ratios": {s: r for s, r in ratios}, "seed": seed,
              "merged_before_split": merged, "counts": counts,
              "skipped": skipped, "invalid": invalid, "class_instances": instances,
              "names": {str(k): v for k, v in sorted(names.items())},
              "names_source": names_source, "verdict": check["verdict"],
              "check": check, "retired_cache": retired,
              "nc": len(names), "warnings": warnings,
              "generated_at": _now_iso()}
    report_path = work / REPORTS_DIR / "split_report.json"
    _write_json(report_path, report)

    rows = [[s, counts.get(s, 0), label_counts.get(s, 0)] for s in subsets]
    msg = (f"划分完成：共 {len(usable)} 对，"
           + "、".join(f"{s} {counts[s]}" for s in subsets)
           + (f"，跳过 {len(skipped)} 张无标签图" if skipped else "")
           + (f"，排除 {len(invalid)} 张标签格式不合法" if invalid else "")
           + (f"；{len(warnings)} 条告警，详见报告。" if warnings else "。"))

    progress(epoch=total_pairs, total=total_pairs, progress_pct=99,
             message="划分完成",
             detail=[{"label": "子集", "value": "、".join(f"{s} {counts[s]}" for s in subsets)}])

    result = {"status": "success",
              "message": msg,
              "output_format": "table",
              "data": {"columns": ["子集", "图片", "标签"], "rows": rows,
                       "text": msg,
                       "dataset_id": work_entry.get("id"),
                       "data_path": str(work),
                       "yaml_path": str(yaml_path),
                       "report_path": str(report_path),
                       "names": {str(k): v for k, v in sorted(names.items())},
                       "names_source": names_source,
                       "counts": counts, "skipped": len(skipped),
                       "invalid": len(invalid),
                       "verdict": check["verdict"],
                       "issues": [{"level": i["level"], "code": i["code"],
                                   "message": i["message"]} for i in check["issues"]],
                       "check_path": str(work / REPORTS_DIR / "dataset_check.json"),
                       "retired_cache": retired,
                       "warnings": warnings[:50]}}
    if result_path:
        _write_json(Path(result_path), result)
    return result


def execute(**kwargs) -> dict[str, Any]:
    try:
        return _submit_prepare(kwargs)
    except _CfgError as exc:
        return {"status": "failed", "message": str(exc), "output_format": "text",
                "data": {"text": str(exc)}}
    except Exception as exc:  # noqa: BLE001
        return {"status": "failed", "message": f"执行异常: {exc}", "output_format": "text",
                "data": {"text": f"执行异常: {exc}"}}
