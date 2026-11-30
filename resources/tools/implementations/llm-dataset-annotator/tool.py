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
import base64
import io
import re
import shutil

IMG_EXTS = {".jpg", ".jpeg", ".png", ".bmp", ".tiff", ".tif", ".webp"}
WORK_SUFFIX = "--work"
REPORTS_DIR = "_reports"
BACKUP_DIR = "_backup"
DEFAULT_PROVIDER = "doubao"
DEFAULT_MODEL = "doubao-seed-2-1-lite-260915"


class _CfgError(Exception):
    """参数/数据集层面的可预期错误，直接转成 failed 返回。"""


# ── 小工具 ──
def _now_iso() -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())


def _stamp() -> str:
    return time.strftime("%Y%m%d%H%M%S")


def _norm(p) -> str:
    return os.path.normcase(os.path.normpath(str(p)))


def _write_json(path: Path, data) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    os.replace(tmp, path)


def _write_text_atomic(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(text, encoding="utf-8")
    os.replace(tmp, path)


# ── 数据集解析 / 工作副本 ──
def _entry_path(entry: dict) -> Path:
    raw = entry.get("data_path") or entry.get("path") or ""
    return Path(raw) if raw else Path()


def _list_datasets() -> list:
    resp = _call_api("api-data-list") or {}
    items = resp.get("datasets")
    return items if isinstance(items, list) else []


def _resolve_dataset(value: str) -> tuple:
    raw = str(value or "").strip()
    if not raw:
        raise _CfgError("缺少参数 dataset（数据集名 / id / 绝对路径）")

    resp = _call_api("api-data-get", name=raw) or {}
    entry = resp.get("dataset")
    if isinstance(entry, dict) and entry:
        p = _entry_path(entry)
        if not p.is_dir():
            raise _CfgError(f"数据集目录不存在: {p}")
        return entry, p

    cand = Path(raw)
    if cand.is_absolute():
        target = _norm(cand)
        for e in _list_datasets():
            if _norm(_entry_path(e)) == target:
                p = _entry_path(e)
                if p.is_dir():
                    return e, p
        raise _CfgError(f"该路径未注册为数据集，或不属于当前用户: {raw}")

    raise _CfgError(str(resp.get("message") or f"未找到数据集: {raw}"))


def _work_base() -> Path:
    d = _DATA_DIR / "datasets"
    d.mkdir(parents=True, exist_ok=True)
    return d


def _place(src_file: Path, dst_file: Path) -> str:
    if dst_file.exists():
        return "exists"
    dst_file.parent.mkdir(parents=True, exist_ok=True)
    try:
        os.link(src_file, dst_file)
        return "link"
    except OSError:
        shutil.copy2(src_file, dst_file)
        return "copy"


def _shallow_images(d: Path) -> list:
    if not d.is_dir():
        return []
    return sorted(f for f in d.iterdir() if f.is_file() and f.suffix.lower() in IMG_EXTS)


def _iter_images(root: Path) -> list:
    imgs = _shallow_images(root)
    if imgs:
        return imgs
    imgs = _shallow_images(root / "images")
    if imgs:
        return imgs
    split_imgs = []
    for name in ("train", "valid", "val", "test"):
        split_imgs.extend(_shallow_images(root / name / "images"))
    if split_imgs:
        return sorted(split_imgs)

    found = []
    for p in sorted(root.rglob("*")):
        if not p.is_file() or p.suffix.lower() not in IMG_EXTS:
            continue
        parts = p.relative_to(root).parts[:-1]
        if any(x.startswith("_") or x in ("labels", "preview") for x in parts):
            continue
        found.append(p)
    return found


def _within(root: Path, target: Path) -> bool:
    try:
        target.resolve().relative_to(root.resolve())
        return True
    except (ValueError, OSError):
        return False


def _find_label(img: Path, root: Path):
    stem = img.stem
    for c in (img.with_suffix(".txt"),
              img.parent / "labels" / f"{stem}.txt",
              img.parent.parent / "labels" / f"{stem}.txt",
              root / "labels" / f"{stem}.txt",
              root / f"{stem}.txt"):
        if not _within(root, c):
            continue
        if c.is_file():
            return c
    return None


def _scan_pairs(root: Path) -> list:
    return [(img, _find_label(img, root)) for img in _iter_images(root)]


def _label_target(img: Path, root: Path) -> Path:
    """标签写到哪：图片所在目录的同级 labels/，没有就同目录。"""
    existing = _find_label(img, root)
    if existing is not None:
        return existing
    parent = img.parent
    if parent.name in ("images", "val"):
        cand = parent.parent / "labels"
    else:
        cand = parent / "labels"
    if cand.is_dir() or parent.name == "images":
        return cand / f"{img.stem}.txt"
    return parent / f"{img.stem}.txt"


def _has_boxes(label_path) -> bool:
    try:
        if label_path is None or not label_path.is_file():
            return False
        return bool(label_path.read_text(encoding="utf-8", errors="replace").strip())
    except OSError:
        return False


def _read_names(root: Path) -> dict:
    try:
        import yaml
    except ImportError:
        return {}
    seen = set()
    files = [root / "data.yaml", root / "dataset.yaml"] + sorted(root.glob("*.yaml")) + sorted(root.glob("*.yml"))
    for f in files:
        try:
            key = _norm(f)
            if key in seen or not f.is_file():
                continue
            seen.add(key)
            cfg = yaml.safe_load(f.read_text(encoding="utf-8")) or {}
        except Exception:
            continue
        if not isinstance(cfg, dict):
            continue
        names = cfg.get("names")
        out = {}
        if isinstance(names, dict):
            for k, v in names.items():
                try:
                    out[int(k)] = str(v)
                except (TypeError, ValueError):
                    continue
        elif isinstance(names, list):
            out = {i: str(v) for i, v in enumerate(names)}
        if out:
            return out
    return {}


def _ensure_work_copy(entry: dict, src: Path) -> tuple:
    src_id = str(entry.get("id") or src.name)
    if src_id.endswith(WORK_SUFFIX):
        return entry, src

    work_id = f"{src_id}{WORK_SUFFIX}"
    resp = _call_api("api-data-get", name=work_id) or {}
    existed = isinstance(resp.get("dataset"), dict) and resp.get("dataset")
    work_path = _entry_path(existed) if existed else (_work_base() / work_id)

    marker = work_path / "meta" / "work.json"
    if marker.is_file():
        work_path.mkdir(parents=True, exist_ok=True)
        if existed:
            return resp["dataset"], work_path
        entry2 = {"id": work_id, "name": f"{entry.get('name') or work_id}（工作副本）",
                  "data_path": str(work_path)}
        _call_api("api-data-register", id=work_id, name=entry2["name"],
                  raw_md=f"由 {src_id} 创建的工作副本。", data_path=str(work_path),
                  file_count=len(_iter_images(work_path)), total_size=0, formats=["jpg", "txt"])
        return entry2, work_path

    work_path.mkdir(parents=True, exist_ok=True)
    pairs = _scan_pairs(src)
    if not pairs:
        raise _CfgError("数据集里没有找到图片文件")

    used = set()
    for img, lbl in pairs:
        name = img.name
        dst_img = work_path / "images" / name
        n = 1
        while dst_img.exists() and dst_img.stat().st_size != img.stat().st_size and n < 10000:
            n += 1
            name = f"{img.stem}__{n}{img.suffix}"
            dst_img = work_path / "images" / name
        _place(img, dst_img)
        used.add(name)
        if lbl is not None and lbl.is_file():
            _place(lbl, work_path / "labels" / Path(name).with_suffix(".txt").name)

    names = _read_names(src)
    cfg = {"path": str(work_path.resolve())}
    if names:
        cfg["nc"] = len(names)
        cfg["names"] = {int(k): v for k, v in sorted(names.items())}
    yaml_path = work_path / "data.yaml"
    lines = []
    for k, v in cfg.items():
        if isinstance(v, dict):
            lines.append(f"{k}:")
            for kk, vv in v.items():
                lines.append(f"  {kk}: {json.dumps(str(vv), ensure_ascii=False)}")
        elif isinstance(v, int):
            lines.append(f"{k}: {v}")
        else:
            lines.append(f"{k}: {json.dumps(str(v), ensure_ascii=False)}")
    _write_text_atomic(yaml_path, "\n".join(lines) + "\n")
    _write_json(marker, {"source_id": src_id, "created_at": _now_iso(),
                         "image_count": len(used)})

    if existed:
        return resp["dataset"], work_path
    entry2 = {"id": work_id, "name": f"{entry.get('name') or work_id}（工作副本）",
              "data_path": str(work_path)}
    _call_api("api-data-register", id=work_id, name=entry2["name"],
              raw_md=f"由 {src_id} 创建的工作副本；原始数据集只读。",
              data_path=str(work_path), file_count=len(used),
              total_size=sum(f.stat().st_size for f in work_path.rglob("*") if f.is_file()),
              formats=["jpg", "txt"])
    return entry2, work_path


# ── 类别表 ──
def _parse_class_names(raw, fallback: dict) -> tuple[dict, dict]:
    """解析类别表，支持三段式 `id:name:hint`。

    - classes = {id: name}：写入 YOLO 标签与 data.yaml 的正式类别名
    - hints  = {id: hint or name}：仅用于 LLM 标注 prompt，**不进标签/yaml**
      例："0:xianggu:香菇,1:pinggu:平菇" → classes={0:xianggu,1:pinggu},
      hints={0:香菇,1:平菇}。视觉 LLM 对中文提示的语义映射远好于拼音/英文。
    """
    s = str(raw or "").strip()
    if not s:
        return dict(fallback), dict(fallback)
    out, hints = {}, {}
    if s.startswith("[") or s.startswith("{"):
        try:
            data = json.loads(s)
        except ValueError:
            data = None
        if isinstance(data, list):
            for i, item in enumerate(data):
                if isinstance(item, dict) and "id" in item:
                    cid = int(item["id"])
                    out[cid] = str(item.get("name", item.get("label", f"class_{cid}")))
                    if item.get("hint"):
                        hints[cid] = str(item["hint"])
                else:
                    out[i] = str(item)
        elif isinstance(data, dict):
            for k, v in data.items():
                try:
                    cid = int(k)
                except (TypeError, ValueError):
                    continue
                if isinstance(v, dict):
                    out[cid] = str(v.get("name", f"class_{cid}"))
                    if v.get("hint"):
                        hints[cid] = str(v["hint"])
                else:
                    out[cid] = str(v)
    if not out:
        for i, part in enumerate([p.strip() for p in s.replace("，", ",").split(",") if p.strip()]):
            bits = part.split(":")
            if len(bits) >= 3:
                try:
                    cid = int(bits[0].strip())
                    out[cid] = bits[1].strip()
                    hint = ":".join(bits[2:]).strip()  # hint 本身可能含冒号
                    if hint:
                        hints[cid] = hint
                    continue
                except ValueError:
                    pass
            if len(bits) == 2:
                try:
                    cid = int(bits[0].strip())
                    out[cid] = bits[1].strip()
                    continue
                except ValueError:
                    pass
            out[i] = part
    # 未提供 hint 的类，用 name 作为 prompt 提示（向后兼容两段式/原名）
    for cid, name in out.items():
        hints.setdefault(cid, name)
    return out, hints


# ── 视觉大模型标框 ──
def _encode_image(img_path: Path, max_edge: int = 1024) -> str:
    from PIL import Image
    with Image.open(img_path) as im:
        im = im.convert("RGB")
        w, h = im.size
        scale = max_edge / max(w, h) if max(w, h) > max_edge else 1.0
        if scale < 1.0:
            im = im.resize((int(w * scale), int(h * scale)))
        buf = io.BytesIO()
        im.save(buf, format="JPEG", quality=90)
    return base64.b64encode(buf.getvalue()).decode("utf-8")


def _vlm_kwargs(img_path: Path, classes: dict, provider: str, model: str, max_boxes: int,
                hints: dict = None) -> dict:
    # prompt 里用 hint（中文提示）帮 LLM 理解类别；输出仍只用 class_id。
    # hint 不进 YOLO 标签、不进 data.yaml——只是给模型的语义提示。
    hints = hints or classes
    class_lines = "\n".join(
        f"{cid}: {hints.get(cid, name)}" for cid, name in sorted(classes.items()))
    system_prompt = (
        "你是精确的目标检测标注助手。请只从下面给定的类别中选择，框出图中清晰可辨的独立完整目标。\n"
        f"允许的类别（id: 类别描述）：\n{class_lines}\n"
        "要求：\n"
        "- 每个框的位置必须来自图中真实目标，不要等间距铺框、不要用固定宽高。\n"
        "- 只框边界清晰、独立完整的目标；紧密堆叠无法分辨的区域不要框。\n"
        f"- 最多 {max_boxes} 个框；没有清晰目标时输出 []。\n"
        "- 只输出 JSON 数组，不要解释、不要代码块。\n"
        '元素格式：{"class_id":0,"x_center":0.5,"y_center":0.5,"width":0.1,"height":0.1}，'
        "坐标为相对整图的归一化值（0-1）。class_id 必须是上面列出的 id（不是类别名）。"
    )
    # 关闭深度思考：DS V4.1 Flash 与豆包 Seed 2.1 都支持 thinking:disabled。
    # 标注任务不需要推理链，开启思考会耗尽 max_tokens 并显著拖慢批量标注。
    extra = {"extra_body": {"thinking": {"type": "disabled"}}}
    return {
        "messages": [
            {"role": "system", "content": system_prompt},
            {"role": "user", "content": [
                {"type": "image_url", "image_url": {"url": f"data:image/jpeg;base64,{_encode_image(img_path)}"}},
                {"type": "text", "text": f"只从给定类别里选，最多 {max_boxes} 个框，输出 JSON 数组。"},
            ]},
        ],
        "provider": provider,
        "model": model,
        "max_tokens": 4096,
        "temperature": 0.0,
        **extra,
    }


def _parse_vlm_result(result, classes: dict, max_boxes: int):
    if not result or result.get("error"):
        raise RuntimeError(str((result or {}).get("error") or "模型无返回"))

    content = (result.get("content") or "").strip()
    if content.startswith("```"):
        content = content.split("\n", 1)[-1].rsplit("```", 1)[0].strip()

    parsed = None
    try:
        cand = json.loads(content)
        if isinstance(cand, list):
            parsed = cand
        elif isinstance(cand, dict):
            for key in ("boxes", "detections", "objects"):
                if isinstance(cand.get(key), list):
                    parsed = cand[key]
                    break
    except (ValueError, TypeError):
        objs = re.findall(r"\{[^{}]*\}", content)
        if objs:
            parsed = []
            for obj in objs:
                try:
                    parsed.append(json.loads(obj))
                except (ValueError, TypeError):
                    continue

    boxes, unknown = [], 0
    if parsed is None:
        return boxes, unknown
    for item in parsed:
        if not isinstance(item, dict):
            continue
        try:
            cid = int(item.get("class_id", -1))
            x = float(item["x_center"])
            y = float(item["y_center"])
            bw = float(item["width"])
            bh = float(item["height"])
        except (KeyError, TypeError, ValueError):
            continue
        if cid not in classes:
            unknown += 1
            continue
        if not (0 <= x <= 1 and 0 <= y <= 1 and 0 < bw <= 1 and 0 < bh <= 1):
            continue
        boxes.append((cid, x, y, bw, bh))
    return boxes[:max_boxes], unknown


def _vlm_boxes(img_path: Path, classes: dict, provider: str, model: str, max_boxes: int,
               hints: dict = None):
    """单张同步调用（保留给手工/调试使用）。"""
    kwargs = _vlm_kwargs(img_path, classes, provider, model, max_boxes, hints)
    return _parse_vlm_result(_call_api("api-llm-chat-with-config", **kwargs), classes, max_boxes)


async def _vlm_boxes_async(img_path: Path, classes: dict, provider: str, model: str, max_boxes: int,
                           hints: dict = None):
    """单张异步调用：必须和调用方跑在同一个事件循环里。

    不能在线程里各自 asyncio.run —— 平台 LLM 客户端持有模块级 Semaphore，
    跨事件循环复用会直接抛 "bound to a different event loop"。
    """
    from core.api import get_api

    kwargs = _vlm_kwargs(img_path, classes, provider, model, max_boxes, hints)
    api = get_api("api-llm-chat-with-config")
    fn = api._get_callable()
    result = await fn(**kwargs)
    return _parse_vlm_result(result, classes, max_boxes)


def _asyncio_run(coro):
    """在工具子进程里跑协程；若当前线程已有事件循环，另起线程避免嵌套。"""
    import asyncio
    try:
        asyncio.get_running_loop()
    except RuntimeError:
        return asyncio.run(coro)
    import threading as _th
    box = {}
    err = []

    def _runner():
        try:
            box["v"] = asyncio.run(coro)
        except BaseException as exc:  # noqa: BLE001
            err.append(exc)

    th = _th.Thread(target=_runner, daemon=True)
    th.start()
    th.join()
    if err:
        raise err[0]
    return box.get("v")


def _ensure_data_yaml(root: Path, classes: dict) -> None:
    """把类别表写进 data.yaml。

    标注时已经确定了类别名，必须落进数据集，否则下游划分/训练拿不到 names，
    会在另一个工具里报"没有类别名"。
    """
    if not classes or _read_names(root):
        return
    lines = [f'path: {json.dumps(str(root.resolve()), ensure_ascii=False)}',
             f"nc: {len(classes)}", "names:"]
    for cid, name in sorted(classes.items()):
        lines.append(f"  {cid}: {json.dumps(str(name), ensure_ascii=False)}")
    _write_text_atomic(root / "data.yaml", "\n".join(lines) + "\n")


# ── 主流程 ──
def _collect(root: Path) -> dict:
    pairs = _scan_pairs(root)
    labeled = sum(1 for _, lbl in pairs if _has_boxes(lbl))
    empty = sum(1 for _, lbl in pairs if lbl is not None and not _has_boxes(lbl))
    missing = [(img, lbl) for img, lbl in pairs if not _has_boxes(lbl)]
    return {"total": len(pairs), "labeled": labeled, "empty": empty, "missing": missing}


def _mode_check(kwargs) -> dict:
    entry, src = _resolve_dataset(kwargs.get("dataset"))
    work_entry, work = _ensure_work_copy(entry, src)
    stat = _collect(work)
    names = _read_names(work)

    if stat["labeled"] == stat["total"]:
        advice = "全部图片都已有标签，不需要标注。"
    elif stat["labeled"] == 0:
        advice = "全部图片都没有标签，可以直接开始标注。"
    else:
        advice = (f"部分有标签：有 {stat['labeled']} 张已标、{len(stat['missing'])} 张未标。"
                  f"请选择：只补齐未标的（relabel=missing），或全部重标（relabel=all，旧标签会备份到 {BACKUP_DIR}/）。")

    msg = (f"数据集 {work_entry.get('id')}：共 {stat['total']} 张，"
           f"有标签 {stat['labeled']}，空标签 {stat['empty']}，待标注 {len(stat['missing'])}。"
           f"类别 {len(names)} 个。{advice}")
    return {"status": "success", "message": msg, "output_format": "text",
            "data": {"text": msg, "dataset_id": work_entry.get("id"), "data_path": str(work),
                     "total": stat["total"], "labeled": stat["labeled"], "empty": stat["empty"],
                     "pending": len(stat["missing"]), "class_names": names}}


def _backup_labels(work: Path, imgs: list) -> str:
    """重标前把旧标签整体挪进 _backup/labels/<时间戳>/，保留原目录层次。"""
    stamp = _stamp()
    dst_root = work / BACKUP_DIR / "labels" / stamp
    moved = 0
    for img in imgs:
        lbl = _find_label(img, work)
        if lbl is None:
            continue
        try:
            rel = lbl.relative_to(work)
        except ValueError:
            rel = Path("labels") / lbl.name
        dst = dst_root / rel
        dst.parent.mkdir(parents=True, exist_ok=True)
        if dst.exists():
            dst = dst.with_name(f"{dst.stem}__{moved}{dst.suffix}")
        os.replace(lbl, dst)
        moved += 1
    return str(dst_root) if moved else ""


def _draw_preview(img_path: Path, boxes: list, classes: dict, out_dir: Path) -> str:
    from PIL import Image, ImageDraw
    with Image.open(img_path) as im:
        im = im.convert("RGB")
        W, H = im.size
        draw = ImageDraw.Draw(im)
        for cid, x, y, w, h in boxes:
            x1, y1 = (x - w / 2) * W, (y - h / 2) * H
            x2, y2 = (x + w / 2) * W, (y + h / 2) * H
            draw.rectangle([x1, y1, x2, y2], outline="red", width=max(2, int(min(W, H) / 300)))
            draw.text((max(0, x1), max(0, y1 - 12)), str(classes.get(cid, cid)), fill="red")
        out = out_dir / f"{img_path.stem}.jpg"
        im.save(out, format="JPEG", quality=90)
    return str(out)


def _write_progress(path, done: int, total: int, extra: dict = None) -> None:
    """给任务卡用的进度文件（TaskManager 从命令里的 --out 推断同目录 progress.json）。"""
    if not path:
        return
    try:
        p = Path(str(path))
        p.parent.mkdir(parents=True, exist_ok=True)
        payload = {"epoch": int(done), "total": int(total),
                   "message": f"标注中 {int(done)}/{int(total)} 张",
                   "detail": [{"label": "已标注", "value": f"{int(done)} 张"},
                              {"label": "剩余", "value": f"{max(0, int(total) - int(done))} 张"}],
                   "metrics": {"done": int(done), "total": int(total)}}
        if extra:
            payload.update(extra)
        tmp = p.with_suffix(".json.tmp")
        tmp.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
        os.replace(tmp, p)
    except Exception:
        pass


def _run_label(kwargs) -> dict:
    started = time.monotonic()
    progress_path = kwargs.get("_progress_path")
    entry, src = _resolve_dataset(kwargs.get("dataset"))
    work_entry, work = _ensure_work_copy(entry, src)
    work_id = work_entry.get("id")

    names = _read_names(work)
    classes, hints = _parse_class_names(kwargs.get("class_names"), names)
    if not classes:
        raise _CfgError("缺少类别表：data.yaml 里没有 names，且没传 class_names。请先给出类别名，否则所有框都会落成同一类。")
    _ensure_data_yaml(work, classes)  # yaml 只用 name，hint 不写入

    relabel = str(kwargs.get("relabel") or "missing").strip().lower()
    if relabel not in ("missing", "all"):
        raise _CfgError("relabel 只支持 missing（只补未标）或 all（全部重标）")

    try:
        max_boxes = max(1, min(500, int(kwargs.get("max_boxes", 20) or 20)))
    except (TypeError, ValueError):
        max_boxes = 50
    try:
        limit = int(kwargs.get("limit", 100) or 100)
    except (TypeError, ValueError):
        limit = 100
    # 并发数：视觉模型单张要几十秒，串行跑 12 张就会撞上平台 300s 的调用上限
    try:
        concurrency = max(1, min(8, int(kwargs.get("concurrency", 4) or 4)))
    except (TypeError, ValueError):
        concurrency = 4
    # 时间预算：留出余量，宁可这一轮少标几张，也不要被平台掐断拿不到结果
    try:
        raw_budget = kwargs.get("time_budget_sec")
        budget_sec = 0 if raw_budget in (None, "") else max(0, min(3600, int(raw_budget)))
    except (TypeError, ValueError):
        budget_sec = 0

    stat = _collect(work)
    if stat["total"] == 0:
        raise _CfgError("副本里没有找到图片文件")
    if relabel == "missing" and stat["labeled"] == stat["total"]:
        msg = "全部图片都已有标签，未做任何改动。若要重标请用 relabel=all。"
        return {"status": "success", "message": msg, "output_format": "text",
                "data": {"text": msg, "dataset_id": work_id, "annotated": 0,
                         "deferred": 0, "skipped": stat["total"], "failed": 0}}

    if relabel == "all":
        targets = [img for img, _ in _scan_pairs(work)]
        if limit > 0:
            targets = targets[:limit]
        # 只备份这次真正要重标的图的旧标签，未处理到的图保持原样
        backup = _backup_labels(work, targets)
    else:
        backup = ""
        targets = [img for img, _ in stat["missing"]]
        if limit > 0:
            targets = targets[:limit]

    if not targets:
        raise _CfgError("没有需要标注的图片")

    provider = str(kwargs.get("provider") or DEFAULT_PROVIDER).strip()
    model = str(kwargs.get("model") or "").strip() or DEFAULT_MODEL

    # 预览图属于这份数据集，必须留在副本内部；用 _ 前缀让所有扫描自动跳过，
    # 既不脱离数据集，也不会被当成训练样本
    preview_dir = work / "_previews" / _stamp()
    preview_dir.mkdir(parents=True, exist_ok=True)
    previews = []
    stats = {"done": 0, "unknown": 0, "boxes": 0}
    failed = []

    def _persist(img: Path, boxes, unknown: int) -> None:
        lines = [f"{cid} {x:.6f} {y:.6f} {w:.6f} {h:.6f}" for cid, x, y, w, h in boxes]
        _write_text_atomic(_label_target(img, work), "\n".join(lines))
        stats["done"] += 1
        stats["unknown"] += unknown
        stats["boxes"] += len(boxes)
        _write_progress(progress_path, stats["done"], len(targets))
        # 每张图都生成预览：本地画框不消耗 token，用户能逐张确认标注质量
        # 比省那点磁盘重要。空检测（无框）也生成一张无框图，便于发现漏检。
        try:
            previews.append(_draw_preview(img, boxes, classes, preview_dir))
        except Exception:  # 预览失败不影响标注结果
            pass

    async def _run_all() -> int:
        import asyncio

        sem = asyncio.Semaphore(concurrency)

        async def one(img: Path) -> None:
            async with sem:
                try:
                    boxes, unknown = await _vlm_boxes_async(img, classes, provider, model, max_boxes, hints)
                    _persist(img, boxes, unknown)
                except asyncio.CancelledError:
                    raise
                except Exception as exc:  # noqa: BLE001
                    failed.append({"stem": img.stem, "error": str(exc)[:160]})

        jobs = [asyncio.create_task(one(img)) for img in targets]
        _, not_done = await asyncio.wait(jobs, timeout=budget_sec if budget_sec > 0 else None)
        for task in not_done:
            task.cancel()
        return len(not_done)

    _write_progress(progress_path, 0, len(targets))
    deferred = _asyncio_run(_run_all())

    annotated = stats["done"]
    unknown_boxes = stats["unknown"]
    total_boxes = stats["boxes"]

    # 未知类名比例过高 = 类别表给错了，继续跑只是烧钱
    if annotated and total_boxes + unknown_boxes > 0:
        ratio = unknown_boxes / (total_boxes + unknown_boxes)
        if ratio > 0.5:
            raise _CfgError(
                f"模型输出的框里有 {unknown_boxes} 个类别不在给定类别表中（占 {ratio:.0%}），"
                f"疑似类别表不匹配，已中止并保留已写入的标签。请核对 class_names 后重跑。")

    first_err = next((str(f.get("error")) for f in failed if f.get("error")), "")
    report = {"dataset": work_id, "relabel": relabel,
              "provider": provider, "model": model,
              "classes": {str(k): v for k, v in classes.items()},
              "planned": len(targets), "annotated": annotated, "failed": len(failed),
              "deferred": deferred, "concurrency": concurrency,
              "budget_sec": budget_sec, "elapsed_sec": round(time.monotonic() - started, 1),
              "backup_dir": backup, "preview_dir": str(preview_dir),
              "first_error": first_err[:300],
              "failures": failed[:20],
              "at": _now_iso()}
    report_path = work / REPORTS_DIR / f"annotate_{_stamp()}.json"
    _write_json(report_path, report)

    msg = (f"标注完成：计划 {len(targets)} 张，成功 {annotated}，失败 {len(failed)}"
           + (f"，未处理 {deferred} 张（本轮时间预算 {budget_sec}s 已用尽）" if deferred else "")
           + (f"，未知类别框 {unknown_boxes} 个" if unknown_boxes else "")
           + (f"。旧标签已备份到 {backup}" if backup else ""))
    # 全部失败时把首个原因直接抛给用户，否则用户只看到"失败 12"却不知道卡在哪
    if annotated == 0 and first_err:
        msg += f"。首个失败原因：{first_err[:200]}"
    if deferred:
        msg += "。再发起一次同样的标注即可继续处理剩余图片（已标注的会跳过）。"
    return {"status": "success" if annotated else "failed",
            "message": msg, "output_format": "image",
            "data": {"image_path": previews[0] if previews else "",
                     "text": msg,
                     "dataset_id": work_id, "data_path": str(work),
                     "annotated": annotated, "failed": len(failed),
                     "deferred": deferred,
                     "unknown_class_boxes": unknown_boxes,
                     "backup_dir": backup, "preview_dir": str(preview_dir),
                     "report_path": str(report_path),
                     "failures": failed[:20]}}


def _submit_annotate_task(kwargs) -> dict:
    """把标注提交成平台任务：立即返回任务卡，后台跑，不受 Agent 300s 调用上限束缚。"""
    entry, src = _resolve_dataset(kwargs.get("dataset"))  # 先校验，别把错数据集丢到后台
    names = _read_names(src)
    classes, hints = _parse_class_names(kwargs.get("class_names"), names)
    if not classes:
        raise _CfgError("缺少类别表：data.yaml 里没有 names，且没传 class_names")

    relabel = str(kwargs.get("relabel") or "missing").strip().lower()
    if relabel not in ("missing", "all"):
        raise _CfgError("relabel 只支持 missing（只补未标）或 all（全部重标）")

    venv_py = Path(_tool_dir) / ".venv" / ("Scripts/python.exe" if os.name == "nt" else "bin/python")
    py = str(venv_py) if venv_py.exists() else sys.executable
    cli = Path(_tool_dir) / "annotate_cli.py"
    if not cli.exists():
        raise _CfgError("缺少 annotate_cli.py，无法提交标注任务")

    provider = str(kwargs.get("provider") or DEFAULT_PROVIDER).strip()
    model = str(kwargs.get("model") or "").strip()
    out_dir = _out_dir("annotate_runs", _stamp())
    command = [
        py, str(cli),
        "--dataset", str(entry.get("id") or kwargs.get("dataset")),
        # 三段式 id:name:hint，让后台 CLI 解析出 hints 供 LLM prompt 使用
        "--classes", ",".join(f"{cid}:{name}:{hints.get(cid, name)}"
                              for cid, name in sorted(classes.items())),
        "--relabel", relabel,
        "--max-boxes", str(kwargs.get("max_boxes") or 20),
        "--limit", str(kwargs.get("limit") or 100),
        "--concurrency", str(kwargs.get("concurrency") or 4),
        "--budget", str(kwargs.get("time_budget_sec") or 0),
        "--out", str(out_dir / "result.json"),
    ]
    if provider:
        command += ["--provider", provider]
    if model:
        command += ["--model", model]
    task_request = {
        "name": f"标注 {entry.get('name') or entry.get('id')}",
        "kind": "dataset-annotate",
        "command": command,
        "cwd": str(_USER_HOME),
        "metadata": {"dataset_id": entry.get("id"), "out_dir": str(out_dir),
                     "progress_label": "标注中", "progress_unit": "张",
                     "relabel": relabel, "provider": provider, "model": model},
    }
    return {"status": "success", "output_format": "task",
            "message": "标注任务已提交，进度见任务卡片",
            "data": {"task_request": task_request, "out_dir": str(out_dir),
                     "text": "标注任务已提交，进度见任务卡片"}}


def execute(**kwargs) -> dict[str, Any]:
    try:
        mode = str(kwargs.get("mode") or "label").strip().lower()
        if mode == "check":
            return _mode_check(kwargs)
        if mode == "label":
            return _submit_annotate_task(kwargs)
        return {"status": "failed", "message": f"未知模式: {mode}（可选 check / label）",
                "output_format": "text", "data": {}}
    except _CfgError as exc:
        return {"status": "failed", "message": str(exc), "output_format": "text",
                "data": {"text": str(exc)}}
    except Exception as exc:  # noqa: BLE001
        return {"status": "failed", "message": f"执行异常: {exc}", "output_format": "text",
                "data": {"text": f"执行异常: {exc}"}}
