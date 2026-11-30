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
import random
import shutil

IMG_EXTS = {".jpg", ".jpeg", ".png", ".bmp", ".tiff", ".tif", ".webp"}
WORK_SUFFIX = "--work"
REPORTS_DIR = "_reports"
SPLIT_NAMES = ("train", "valid", "test")


class _CfgError(Exception):
    """参数/数据集层面的可预期错误，直接转成 failed 返回。"""


# ── 小工具 ──
def _now_iso() -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())


def _norm(p) -> str:
    return os.path.normcase(os.path.normpath(str(p)))


def _write_json(path: Path, data) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    os.replace(tmp, path)


def _unique_dst(dst: Path) -> Path:
    if not dst.exists():
        return dst
    n = 1
    while True:
        cand = dst.with_name(f"{dst.stem}__{n}{dst.suffix}")
        if not cand.exists():
            return cand
        n += 1


# ── 数据集解析（名 / id / 绝对路径，带归属过滤）──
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


# ── 类别名读写 ──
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


def _dump_yaml(cfg: dict) -> str:
    lines = []
    for key, value in cfg.items():
        if isinstance(value, dict):
            lines.append(f"{key}:")
            for k, v in value.items():
                lines.append(f"  {k}: {json.dumps(str(v), ensure_ascii=False)}")
        elif isinstance(value, int):
            lines.append(f"{key}: {value}")
        else:
            lines.append(f"{key}: {json.dumps(str(value), ensure_ascii=False)}")
    return "\n".join(lines) + "\n"


def _write_data_yaml(root: Path, names: dict, splits: list) -> Path:
    # 目录名保持 valid，但 yaml 的键必须是 Ultralytics 认的 val
    cfg = {"path": str(root.resolve())}
    for name in splits:
        cfg[{"valid": "val"}.get(name, name)] = f"{name}/images"
    if names:
        cfg["nc"] = len(names)
        cfg["names"] = {int(k): v for k, v in sorted(names.items())}
    p = root / "data.yaml"
    tmp = root / "data.yaml.tmp"
    tmp.write_text(_dump_yaml(cfg), encoding="utf-8")
    os.replace(tmp, p)
    return p


# ── 扫描（三种目录形态）──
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
        rel_parts = p.relative_to(root).parts[:-1]
        if any(part.startswith("_") or part == "labels" for part in rel_parts):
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
    cands = [
        img.with_suffix(".txt"),
        img.parent / "labels" / f"{stem}.txt",
        img.parent.parent / "labels" / f"{stem}.txt",
        root / "labels" / f"{stem}.txt",
        root / f"{stem}.txt",
    ]
    for c in cands:
        if not _within(root, c):
            continue
        try:
            if c.is_file():
                return c
        except OSError:
            continue
    return None


def _scan_pairs(root: Path) -> list:
    return [(img, _find_label(img, root)) for img in _iter_images(root)]


# ── 工作副本（与清洗工具同一套规则，各写一份）──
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


def _entry_of(work_id: str, work_path: Path) -> dict:
    resp = _call_api("api-data-get", name=work_id) or {}
    found = resp.get("dataset")
    if isinstance(found, dict) and found:
        return found
    return {"id": work_id, "name": work_id, "data_path": str(work_path)}


def _register_work(work_id: str, work_path: Path, entry: dict, img_count: int) -> dict:
    total = sum(f.stat().st_size for f in work_path.rglob("*") if f.is_file())
    try:
        _call_api("api-data-register",
                  id=work_id,
                  name=f"{entry.get('name') or work_id}（工作副本）",
                  raw_md=(f"由 {entry.get('id')} 创建的工作副本；原始数据集只读，"
                          f"所有处理都在本副本内进行。图片 {img_count} 张。"),
                  data_path=str(work_path),
                  file_count=img_count,
                  total_size=total,
                  formats=["jpg", "txt"],
                  )
    except Exception as exc:  # noqa: BLE001
        raise _CfgError(f"工作副本已建好但注册失败: {exc}") from exc
    return _entry_of(work_id, work_path)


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
        return _register_work(work_id, work_path, entry, len(_iter_images(work_path))), work_path

    work_path.mkdir(parents=True, exist_ok=True)
    pairs = _scan_pairs(src)
    if not pairs:
        raise _CfgError("数据集里没有找到图片文件")

    used = set()
    for img, lbl in pairs:
        dst_name = img.name
        dst_img = work_path / "images" / dst_name
        n = 1
        while dst_img.exists() and dst_img.stat().st_size != img.stat().st_size and n < 10000:
            n += 1
            dst_name = f"{img.stem}__{n}{img.suffix}"
            dst_img = work_path / "images" / dst_name
        _place(img, dst_img)
        used.add(dst_name)
        if lbl is not None and lbl.is_file():
            _place(lbl, work_path / "labels" / Path(dst_name).with_suffix(".txt").name)

    _write_data_yaml(work_path, _read_names(src), [])
    _write_json(marker, {"source_id": src_id, "source_name": entry.get("name", ""),
                         "created_at": _now_iso(), "image_count": len(used)})

    if existed:
        return resp["dataset"], work_path
    return _register_work(work_id, work_path, entry, len(used)), work_path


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


def execute(**kwargs) -> dict[str, Any]:
    try:
        entry, src = _resolve_dataset(kwargs.get("dataset"))
        work_entry, work = _ensure_work_copy(entry, src)

        ratios = _parse_ratios(kwargs.get("ratios"))
        raw_seed = kwargs.get("seed")
        try:
            seed = 42 if raw_seed is None or str(raw_seed).strip() == "" else int(raw_seed)
        except (TypeError, ValueError):
            seed = 42

        from resources.tools._vision.dataset_preflight import dump_report, run_checks

        # 先只读体检：这一步之前不移动任何文件，失败即保持原样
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

        merged = _merge_back(work)
        pairs = _scan_pairs(work)
        usable, skipped, invalid = _collect_usable(pairs)
        if not usable:
            raise _CfgError("合并后没有可用的图标签对，请检查数据集结构")

        random.Random(seed).shuffle(usable)
        alloc, warnings = _alloc(len(usable), ratios)
        warnings.extend(name_warnings)
        warnings.extend(i["message"] for i in check["issues"] if i["level"] == "warn")

        offset = 0
        counts, label_counts = {}, {}
        for subset, n in alloc:
            chunk = usable[offset:offset + n]
            offset += n
            for img, lbl in chunk:
                _move_pair(img, lbl, work, subset)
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

        return {"status": "success",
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
    except _CfgError as exc:
        return {"status": "failed", "message": str(exc), "output_format": "text",
                "data": {"text": str(exc)}}
    except Exception as exc:  # noqa: BLE001
        return {"status": "failed", "message": f"执行异常: {exc}", "output_format": "text",
                "data": {"text": f"执行异常: {exc}"}}
