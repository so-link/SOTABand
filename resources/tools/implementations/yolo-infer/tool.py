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
    """从数据空间取数据集的本地目录。

    走 api-data-get（内部做归属过滤），并兼容绝对路径反查：直接问注册中心
    会绕过归属校验，等于换个 id 就能读别人的数据目录。
    """
    raw = str(dataset_id or "").strip()
    if not raw:
        return ""
    resp = _call_api("api-data-get", name=raw) or {}
    entry = resp.get("dataset")
    if isinstance(entry, dict) and entry:
        return str(entry.get("data_path") or entry.get("path") or "")

    cand = Path(raw)
    if cand.is_absolute():
        target = os.path.normcase(os.path.normpath(raw))
        listing = _call_api("api-data-list") or {}
        for e in listing.get("datasets") or []:
            p = str(e.get("data_path") or e.get("path") or "")
            if p and os.path.normcase(os.path.normpath(p)) == target:
                return p
    return ""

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

# ── 工作副本（源数据集只读，推理写在 <源id>--work）──
_WORK_SUFFIX = "--work"


def _read_names(src: Path) -> dict:
    """从数据集 yaml 读 names，兼容 list/dict。"""
    import yaml
    for yf in [src / "data.yaml", src / "dataset.yaml"] + sorted(src.glob("*.yaml")) + sorted(src.glob("*.yml")):
        if not yf.is_file():
            continue
        try:
            cfg = yaml.safe_load(yf.read_text(encoding="utf-8")) or {}
        except Exception:
            continue
        names = cfg.get("names")
        if isinstance(names, dict):
            return {int(k): str(v) for k, v in names.items()}
        if isinstance(names, list):
            return {i: str(v) for i, v in enumerate(names)}
    return {}


def _place(src: Path, dst: Path) -> None:
    """优先硬链接（省空间），失败回退复制。"""
    dst.parent.mkdir(parents=True, exist_ok=True)
    try:
        os.link(src, dst)
    except OSError:
        import shutil
        shutil.copy2(src, dst)


def _ensure_work_copy(dataset_id: str) -> tuple[str, Path]:
    """把源数据集做成工作副本 <源id>--work，源只读。

    幂等：已有 meta/work.json 或已注册的 work 数据集直接复用。
    """
    raw = str(dataset_id or "").strip()
    if not raw:
        raise RuntimeError("缺少 dataset_id")
    if raw.endswith(_WORK_SUFFIX):
        # 已经是工作副本，直接返回
        d = _dataset_dir(raw)
        if d and Path(d).is_dir():
            return raw, Path(d)
        raise RuntimeError(f"工作副本不存在: {raw}")

    resp = _call_api("api-data-get", name=raw) or {}
    entry = resp.get("dataset") or {}
    src_id = str(entry.get("id") or raw)
    src_dir = str(entry.get("data_path") or "") or _dataset_dir(raw)
    src = Path(src_dir)
    if not src.is_dir():
        raise RuntimeError(f"源数据集目录不存在: {src}")

    work_id = src_id + _WORK_SUFFIX
    work_resp = _call_api("api-data-get", name=work_id) or {}
    work_entry = work_resp.get("dataset") or {}
    work_path = Path(work_entry["data_path"]) if work_entry.get("data_path") else None
    if work_path and (work_path / "meta" / "work.json").is_file():
        # 幂等短路，但空副本（历史遗留/中断）要重新填充
        if any((work_path / "images").glob("*")) if (work_path / "images").is_dir() else False:
            return work_id, work_path

    work = _out_dir("datasets", work_id)
    (work / "images").mkdir(parents=True, exist_ok=True)
    (work / "labels").mkdir(parents=True, exist_ok=True)
    (work / "meta").mkdir(parents=True, exist_ok=True)

    imgs = _iter_images(src)
    if not imgs:
        raise RuntimeError(f"源数据集无图片: {src}")
    used = set()
    for img in imgs:
        name = img.name
        n = 1
        while name in used:
            n += 1
            name = f"{img.stem}__{n}{img.suffix}"
        used.add(name)
        _place(img, work / "images" / name)
        lbl = _label_for(img, src)
        if lbl:
            _place(Path(lbl), work / "labels" / f"{Path(name).stem}.txt")

    names = _read_names(src)
    if names:
        import yaml
        cfg = {"path": str(work.resolve()), "nc": len(names),
               "names": {int(k): str(v) for k, v in sorted(names.items())}}
        (work / "data.yaml").write_text(
            yaml.safe_dump(cfg, allow_unicode=True, sort_keys=False), encoding="utf-8")

    import json as _json
    (work / "meta" / "work.json").write_text(_json.dumps({
        "source_id": src_id, "created_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "image_count": len(imgs)}, ensure_ascii=False), encoding="utf-8")

    if not work_entry:
        try:
            _call_api("api-data-register", id=work_id, name=f"{work_id}（推理工作副本）",
                      raw_md=f"由 {src_id} 创建的工作副本；原始数据集只读。",
                      data_path=str(work), file_count=len(imgs),
                      total_size=sum(p.stat().st_size for p in work.rglob("*") if p.is_file()),
                      formats=["jpg", "txt"])
        except Exception:
            pass
    return work_id, work



import base64 as _b64
import io as _io
import json as _json
import random as _random
import re as _re
import shutil as _shutil

from PIL import Image as _Image, ImageDraw as _ImageDraw


def _yolo_python() -> str:
    """YOLO 专用环境的解释器路径（运行时按项目根解析，不写死机器路径）。"""
    exe = "Scripts/python.exe" if os.name == "nt" else "bin/python"
    return str(Path(_PROJECT_ROOT) / "envs" / "yolo" / exe)


IMG_EXTS = {".jpg", ".jpeg", ".png", ".bmp", ".tif", ".tiff", ".webp"}


def _iter_images(root: Path) -> list:
    """三种目录形态定位图片；跳过所有 _ 开头目录与 labels/。"""

    def shallow(d: Path) -> list:
        if not d.is_dir():
            return []
        return sorted(f for f in d.iterdir() if f.is_file() and f.suffix.lower() in IMG_EXTS)

    imgs = shallow(root)
    if imgs:
        return imgs
    imgs = shallow(root / "images")
    if imgs:
        return imgs

    found = []
    for p in sorted(root.rglob("*")):
        if not p.is_file() or p.suffix.lower() not in IMG_EXTS:
            continue
        parts = p.relative_to(root).parts[:-1]
        if any(x.startswith("_") or x in ("labels", "preview") for x in parts):
            continue
        found.append(p)
    return found


def _label_for(img: Path, root: Path):
    """四个候选位置找标签，且必须仍在数据集目录内（不认兄弟目录的同名标签）。"""
    stem = img.stem
    for c in (img.with_suffix(".txt"),
              img.parent / "labels" / f"{stem}.txt",
              img.parent.parent / "labels" / f"{stem}.txt",
              root / "labels" / f"{stem}.txt",
              root / f"{stem}.txt"):
        try:
            c.resolve().relative_to(root.resolve())
        except (ValueError, OSError):
            continue
        if c.is_file():
            return c
    return None


def _model_path(model_name: str) -> str:
    """解析模型名称/ID 到本地权重绝对路径。

    界面展示给用户的是模型 id（如 model-1795573028），而 api-model-get
    只按 name 查询——所以先用 API 按 name 查，查不到再用模板头 _model_entry
    按 id 从模型空间注册表查。
    """
    result = _call_api("api-model-get", name=model_name) or {}
    model = result.get("model") or {}
    if not model:
        # 按 id 兜底（界面上用户看到并复制的通常就是 id）
        try:
            model = _model_entry(model_name) or {}
        except Exception:
            model = {}
    if not model:
        raise RuntimeError(f"模型不存在: {model_name}")
    mp = str(model.get("model_path", "") or "")
    if not mp:
        raise RuntimeError(f"模型无权重路径: {model_name}")
    p = Path(mp)
    if p.is_absolute() and p.exists():
        return str(p)
    # 相对路径按资源根 models/ 解析
    for root in _resource_roots():
        cand = Path(root) / "models" / mp
        if cand.exists():
            return str(cand)
    if p.exists():
        return str(p.resolve())
    raise RuntimeError(f"模型权重文件不可读: {mp}")


def _submit_infer(kwargs) -> dict:
    """校验参数并组装推理任务；真正跑批在任务队列里，避免 300 秒上限。"""
    dataset_id = str(kwargs.get("dataset_id", "") or "").strip()
    model_name = str(kwargs.get("model", "") or "").strip()
    out_name = str(kwargs.get("output_dataset", "") or "").strip()
    conf = float(kwargs.get("conf", 0.25) or 0.25)
    iou = float(kwargs.get("iou", 0.45) or 0.45)
    imgsz = int(kwargs.get("imgsz", 416) or 416)
    device = str(kwargs.get("device", "auto") or "auto").strip()
    limit = int(kwargs.get("limit", 0) or 0)
    class_map = str(kwargs.get("class_map", "") or "").strip()
    relabel = str(kwargs.get("relabel", "missing") or "missing").strip().lower()

    if not dataset_id or not model_name:
        return {"status": "failed", "message": "缺少 dataset_id 或 model",
                "output_format": "text", "data": {}}
    if relabel not in ("missing", "all"):
        return {"status": "failed", "message": "relabel 只能是 missing 或 all",
                "output_format": "text", "data": {}}

    py = _yolo_python()
    if not Path(py).exists():
        return {"status": "failed", "message": f"YOLO 环境不存在: {py}",
                "output_format": "text", "data": {}}

    try:
        weights = _model_path(model_name)
        # 工作副本：源只读，所有写入都落在 <源id>--work
        work_id, work = _ensure_work_copy(dataset_id)
        imgs = _iter_images(work)
        if not imgs:
            raise RuntimeError(f"工作副本无图片: {work}")
    except Exception as e:  # noqa: BLE001
        return {"status": "failed", "message": f"模型/工作副本解析失败: {str(e)[:300]}",
                "output_format": "text", "data": {}}

    stamp = time.strftime("%Y%m%d%H%M%S")
    # 带框预览放在工作副本内部，目录以 _ 开头，不会被训练扫描
    preview_dir = work / "_previews" / ("infer_" + stamp)
    result_path = work / "_reports" / "infer_result.json"
    cli = str(Path(_tool_dir) / "detect_cli.py")

    # --source 与 --out 都指向工作副本（原地推理），CLI 按 relabel 选目标
    command = [py, cli,
               "--weights", weights, "--source", str(work), "--out", str(work),
               "--preview-dir", str(preview_dir),
               "--conf", str(conf), "--iou", str(iou), "--imgsz", str(imgsz),
               "--device", device, "--limit", str(limit),
               "--relabel", relabel,
               "--result", str(result_path)]
    if class_map:
        command += ["--class-map", class_map]

    task_request = {
        "name": f"YOLO推理 {work_id}",
        "kind": "yolo-inference",
        "command": command,
        "cwd": str(Path(_USER_HOME)),
        "metadata": {"source_dataset_id": dataset_id, "work_dataset_id": work_id,
                     "progress_label": "推理中", "progress_unit": "张",
                     "output_dataset": out_name or work_id,
                     "out_dir": str(work), "result_path": str(result_path),
                     "preview_dir": str(preview_dir), "model_name": model_name,
                     "conf": conf, "iou": iou, "imgsz": imgsz,
                     "device": device, "limit": limit, "image_count": len(imgs),
                     "class_map": class_map, "relabel": relabel},
    }
    return {"status": "success",
            "message": f"推理任务已校验：工作副本 {work_id}，共 {len(imgs)} 张，relabel={relabel}，等待任务层提交",
            "output_format": "task",
            "data": {"task_request": task_request, "output_dataset": work_id,
                     "work_dataset_id": work_id, "out_dir": str(work),
                     "image_count": len(imgs), "preview_dir": str(preview_dir)}}


def execute(**kwargs) -> dict[str, Any]:
    import traceback
    try:
        mode = str(kwargs.get("mode", "detect") or "detect").strip().lower()
        if mode in ("", "detect"):
            return _submit_infer(kwargs)
        return {"status": "failed",
                "message": f"本工具只负责推理标注，不支持模式 {mode}；训练请用 yolo-train，数据准备请用 dataset-prepare",
                "output_format": "text", "data": {}}
    except Exception as e:
        return {"status": "failed", "output_format": "text",
                "message": f"工具执行失败: {str(e)}\n\nTraceback:\n{traceback.format_exc()}",
                "data": {}}
