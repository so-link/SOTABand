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


def _cli_path() -> str:
    return str(Path(_tool_dir) / "train_cli.py")


# ultralytics 官方权重发布地址（与 ultralytics 内部下载源一致）
_YOLO11_WEIGHTS_URL = "https://github.com/ultralytics/assets/releases/download/v8.3.0/{name}"


def _pretrained(weight_name: str = "yolo11n.pt") -> str:
    """定位预训练权重；本地缺失时就地下载，仍失败则给出可操作报错。

    查找顺序：项目根的出厂种子目录 → 用户目录下的自备副本。
    下载只写用户目录（项目根按只读处理），避免在只读部署里写源码树。

    为什么在工具里下载而不是交给训练子进程：训练前就要确定起始权重，
    缺权重时应当在这一步给出「怎么补」的提示，而不是让任务跑到子进程里
    才报一句 YOLO() 找不到文件。
    """
    candidates = [
        Path(_PROJECT_ROOT) / "resources" / "models" / "pretrained" / weight_name,
        Path(_USER_HOME) / "models" / "pretrained" / weight_name,
    ]
    for p in candidates:
        if p.is_file() and p.stat().st_size > 0:
            return str(p)

    target = candidates[-1]
    url = _YOLO11_WEIGHTS_URL.format(name=weight_name)
    try:
        print(f"WEIGHTS: 本地缺少 {weight_name}，尝试下载 {url}", flush=True)
        target.parent.mkdir(parents=True, exist_ok=True)
        tmp = target.with_name(target.name + ".part")
        with requests.get(url, timeout=180, stream=True) as resp:
            resp.raise_for_status()
            with open(tmp, "wb") as fh:
                for chunk in resp.iter_content(1 << 16):
                    if chunk:
                        fh.write(chunk)
        if tmp.stat().st_size <= 0:
            raise RuntimeError("下载内容为空")
        tmp.replace(target)
    except Exception as exc:  # noqa: BLE001 - 统一转成可操作提示
        raise RuntimeError(
            f"预训练权重缺失，自动下载也失败：{weight_name}（{str(exc)[:200]}）。\n"
            "可任选一种方式补齐后重试：\n"
            "  1) 有网络时重试本工具，会自动再拉一次；\n"
            "  2) 用 YOLO 环境手动下载：envs/yolo/bin/python scripts/fetch_yolo11_weights.py；\n"
            f"  3) 把权重放到 {target.parent}，文件名保持 {weight_name}；\n"
            "  4) 改用模型空间里已有的权重做热启动（mode=warm_start）。"
        ) from exc
    return str(target)


def _parse_classes_arg(raw) -> list:
    """classes 参数是 JSON 字符串或 list，统一解析成 [{id,name}]。"""
    import json as _json
    if not raw:
        return []
    if isinstance(raw, list):
        items = raw
    else:
        try:
            items = _json.loads(str(raw))
        except Exception:
            return []
    out = []
    for it in items if isinstance(items, list) else []:
        try:
            out.append({"id": int(it.get("id", len(out))),
                        "name": str(it.get("name", "") or f"class_{len(out)}")})
        except Exception:
            continue
    return out


def _parse_train_options(raw) -> dict:
    """解析用户在对话里确认的训练参数。

    - 「默认」/「default」/空 → {}（全部用默认值）
    - 「epochs=30,optimizer=AdamW,lr0=0.001」→ {"epochs":30, ...}
    """
    s = str(raw or "").strip()
    if not s or s.lower() in ("默认", "default", "默认值", "用默认"):
        return {}
    result = {}
    # 支持中英文逗号/分号分隔
    for part in _re.split(r"[,，;；]", s):
        part = part.strip()
        if "=" not in part:
            continue
        k, v = part.split("=", 1)
        k, v = k.strip().lower(), v.strip()
        if k in ("hflip", "vflip", "mosaic", "mixup", "cos_lr"):
            result[k] = v.lower() in ("true", "1", "yes", "是", "开", "on")
        else:
            try:
                result[k] = float(v) if "." in v else int(v)
            except ValueError:
                result[k] = v
    return result


IMG_EXTS = {".jpg", ".jpeg", ".png", ".bmp", ".tif", ".tiff", ".webp"}


def _sha1(text: str) -> str:
    import hashlib as _hl
    return "sha1:" + _hl.sha1(text.encode("utf-8")).hexdigest()[:16]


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
    """按官方目录习惯找标签：同目录 → 同级 labels/ → 子集 labels/ → 根 labels/。

    不再要求标签必须在数据集根之内：yaml 里的 path 指向外部目录时（上传、
    搬家后残留原机器绝对路径），图与标签都在那个目录里，限制在 root 内会
    把合法数据集误判成"全都没有标签"。
    """
    stem = img.stem
    for c in (img.with_suffix(".txt"),
              img.parent / "labels" / f"{stem}.txt",
              img.parent.parent / "labels" / f"{stem}.txt",
              root / "labels" / f"{stem}.txt",
              root / f"{stem}.txt"):
        try:
            if c.is_file():
                return c
        except OSError:
            continue
    return None


def _resolve_split_dir(root: Path, base: Path, raw) -> Path:
    """把 yaml 的 train/val/test 落到真实目录，兼容上传与搬家后的绝对路径。

    顺序：相对路径先按数据集根解析；绝对路径先把尾部映射回数据集根
    （.../train/images → <root>/train/images），映射不到才用原绝对路径。
    """
    rel = Path(str(raw).strip().replace("\\", "/"))
    cands = []
    if not rel.is_absolute():
        cands.append(root / rel)
        if base != root:
            cands.append(base / rel)
    else:
        parts = rel.parts
        for i in range(1, len(parts)):
            cands.append(root / Path(*parts[i:]))
        cands.append(rel)
    for cand in cands:
        try:
            if cand.is_dir():
                return cand.resolve()
        except OSError:
            continue
    return base / rel if not rel.is_absolute() else rel


def _prepare_dataset(dataset_id: str) -> dict:
    """训练前校验数据集：必须已划分（data.yaml 里有 train 和 val），返回统计。

    训练只读数据集：不生成 data.yaml、不复制图片、不重新划分。
    """
    dir_raw = _dataset_dir(dataset_id)
    if not dir_raw:
        raise RuntimeError(f"数据集不存在或无权访问: {dataset_id}")
    root = Path(dir_raw)
    if not root.is_dir():
        raise RuntimeError(f"数据集目录不存在: {root}")

    yaml_path = root / "data.yaml"
    if not yaml_path.is_file():
        raise RuntimeError("数据集缺少 data.yaml，请先用 dataset-prepare 完成准备再训练")

    try:
        import yaml
        cfg = yaml.safe_load(yaml_path.read_text(encoding="utf-8")) or {}
    except Exception as exc:
        raise RuntimeError(f"data.yaml 解析失败: {exc}") from exc
    if not isinstance(cfg, dict):
        raise RuntimeError("data.yaml 内容不是映射结构")

    base = Path(str(cfg.get("path") or root))
    if not base.is_absolute():
        base = (root / base).resolve()

    splits, counts, missing = {}, {}, {}
    for key in ("train", "val", "test"):
        raw = cfg.get(key)
        if not raw:
            continue
        target = _resolve_split_dir(root, base, raw)
        if not target.is_dir():
            if key in ("train", "val"):
                raise RuntimeError(f"data.yaml 里的 {key} 指向不存在的目录: {target}，请重新划分")
            continue
        imgs = _iter_images(target)
        if not imgs:
            if key in ("train", "val"):
                raise RuntimeError(f"{key} 子集里没有图片: {target}")
            continue
        splits[key] = str(target)
        counts[key] = len(imgs)
        missing[key] = sum(1 for i in imgs if _label_for(i, root) is None)

    if "train" not in splits or "val" not in splits:
        raise RuntimeError("data.yaml 里必须同时有 train 和 val，请先用 dataset-prepare 完成准备")

    for key, n in missing.items():
        if n and n == counts.get(key):
            hint = Path(splits[key]).parent / "labels"
            raise RuntimeError(
                f"{key} 子集里 {n} 张图片全都没有配套标签（应位于 {hint} 或图片同目录），"
                f"请先完成标注再训练")

    names = cfg.get("names")
    classes = []
    if isinstance(names, dict):
        for k, v in names.items():
            try:
                classes.append({"id": int(k), "name": str(v)})
            except (TypeError, ValueError):
                continue
    elif isinstance(names, list):
        classes = [{"id": i, "name": str(v)} for i, v in enumerate(names)]
    classes.sort(key=lambda x: x["id"])
    if not classes:
        raise RuntimeError("data.yaml 里没有类别名 names，无法训练；请先补齐类别表再划分")

    nc = cfg.get("nc")
    if isinstance(nc, int) and nc != len(classes):
        raise RuntimeError(f"data.yaml 的 nc={nc} 与 names 数量 {len(classes)} 不一致，请重新生成")

    return {"root": root, "yaml": yaml_path, "classes": classes,
            "counts": counts, "missing_labels": missing,
            "splits": splits, "original_yaml": str(yaml_path),
            "path_in_yaml": str(base)}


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


def _model_name_busy(model_name: str) -> str:
    """同名模型是否已有任务在跑，返回占用它的任务 id（无则空串）。

    两个任务同时训同一个 ``output_model_name`` 会共用
    ``models/<name>/progress.json``：两边的 run_id 互相不匹配，两张任务卡都读不到
    自己的进度（都显示「进度文件属于另一次训练」），``result.json`` / ``best.pt``
    也会互相覆盖。所以提交前必须拦。

    查不到任务表就返回空串放行——平台状态读失败不该挡住正常训练。
    历史任务没有 owner 字段，会被 ``_owned_by`` 过滤掉，不会误判成占用。
    """
    try:
        from core.task.task_manager import TaskManager
        from core.user_context import get_current_user_id

        tasks = TaskManager().list_all(limit=200, owner=get_current_user_id())
    except Exception:
        return ""
    for task in tasks:
        if task.get("status") not in ("queued", "running"):
            continue
        meta = task.get("metadata") or {}
        if str(meta.get("model_name") or "") == model_name:
            return str(task.get("id") or "")
    return ""


def _submit_train(kwargs, warm: bool) -> dict:
    import json as _json
    dataset_id = str(kwargs.get("dataset_id", "") or "").strip()
    classes = _parse_classes_arg(kwargs.get("classes"))
    out_name = str(kwargs.get("output_model_name", "") or "").strip()
    base_model = str(kwargs.get("base_model", "") or "").strip()

    if not dataset_id:
        return {"status": "failed", "message": "缺少 dataset_id", "output_format": "text", "data": {}}
    if not out_name:
        return {"status": "failed", "message": "缺少 output_model_name", "output_format": "text", "data": {}}
    if base_model:
        warm = True
    if warm and not base_model:
        return {"status": "failed", "message": "warm_start 模式缺少 base_model", "output_format": "text", "data": {}}
    train_options_raw = str(kwargs.get("train_options", "") or "").strip()
    if not train_options_raw:
        return {"status": "failed",
                "message": ("缺少 train_options：请先问用户用「默认」还是自定义训练参数"
                            "（如 epochs=30,device=cpu）"),
                "output_format": "text", "data": {}}

    # 训练前校验：必须已划分（data.yaml 里有 train 与 val），类别只认 data.yaml 的 names
    try:
        prep = _prepare_dataset(dataset_id)
    except Exception as e:
        return {"status": "failed", "message": f"训练前校验失败: {str(e)[:400]}",
                "output_format": "text", "data": {}}

    force = str(kwargs.get("force", "") or "").strip().lower() in ("1", "true", "yes", "y", "是")

    # 只读体检：只判断、不写数据集；会阻断的问题在这里拦住，不浪费 GPU
    try:
        from resources.tools._vision.dataset_preflight import run_checks
        check = run_checks(prep["root"], strict=True)
    except Exception as exc:  # noqa: BLE001
        return {"status": "failed", "message": f"数据集只读体检失败: {str(exc)[:300]}",
                "output_format": "text", "data": {}}
    if check["verdict"] == "blocked" and not force:
        blocks = [i for i in check["issues"] if i["level"] == "block"]
        detail = "；".join(i["message"] for i in blocks)[:400]
        return {"status": "failed",
                "message": f"训练前体检不通过，未提交任务：{detail}。确需强行训练可加 force=true",
                "output_format": "text",
                "data": {"issues": [{"code": i["code"], "message": i["message"],
                                     "count": i["count"], "samples": i["samples"]}
                                    for i in blocks],
                         "stats": check["stats"]}}

    if not classes:
        classes = prep["classes"]
    elif len(classes) != len(prep["classes"]):
        return {"status": "failed",
                "message": (f"传入的 classes 有 {len(classes)} 个，但数据集 data.yaml 里有 "
                            f"{len(prep['classes'])} 个类别；数量不一致会导致标签错位，请先对齐类别表"),
                "output_format": "text", "data": {}}

    # 解析 train_options：用户回复「默认」用全部默认值，或写 key=value 覆盖项
    cfg = _parse_train_options(kwargs.get("train_options"))
    epochs = int(cfg.get("epochs", 20) or 20)
    imgsz = int(str(cfg.get("imgsz", 640) or 640))
    batch = int(cfg.get("batch", 8) or 8)
    device = str(cfg.get("device", "auto") or "auto").strip()

    try:
        weights = _model_path(base_model) if warm else _pretrained()
        out_model = str(Path(_USER_HOME) / "models" / out_name / "best.pt")
        model_dir = Path(out_model).parent
        model_dir.mkdir(parents=True, exist_ok=True)

        # 同名并发训练必须拦：见 _model_name_busy 的说明。
        busy = _model_name_busy(out_name)
        if busy:
            msg = (f"模型名 {out_name} 已有训练任务在跑（{busy}）。同名并发训练会共用 "
                   f"models/{out_name}/progress.json 与 best.pt，两张任务卡的 run_id 互相"
                   "不匹配、都读不到自己的进度，产物也会互相覆盖。请换一个 output_model_name，"
                   "或等该任务结束后重试。")
            return {"status": "failed", "message": msg, "output_format": "text",
                    "data": {"text": msg, "busy_task_id": busy}}

        # 同名模型二次训练：上一轮遗留的 progress.json 会在 ultralytics 导入和
        # 模型加载的几十秒里被任务卡读走，显示上一轮的完成度（可能是 99%）。
        # 改为给本轮进度打 run_id，由 TaskManager 校验后忽略旧文件；直接删会
        # 删掉同名并发任务正在写的进度（并发已由上面的 _model_name_busy 拦住）。
        run_id = f"train-{time.time_ns()}"

        # Ultralytics 只认 data.yaml 里的 path。上传数据集的 path 常残留原机器
        # 绝对路径，直接训练会读到旧目录；这里在模型目录生成一份路径已修正的
        # yaml（数据集本身不动），让训练真正落在 uploads 下的副本上。
        yaml_path = str(prep["yaml"].resolve())
        try:
            import yaml as _yaml
            raw_cfg = _yaml.safe_load(
                Path(prep["original_yaml"]).read_text(encoding="utf-8")) or {}
            if isinstance(raw_cfg, dict):
                root_resolved = Path(prep["root"]).resolve()
                raw_cfg["path"] = str(root_resolved)
                for key, target in (prep.get("splits") or {}).items():
                    try:
                        raw_cfg[key] = Path(target).resolve().relative_to(root_resolved).as_posix()
                    except ValueError:
                        raw_cfg[key] = str(Path(target).resolve())
                resolved_yaml = model_dir / "data.resolved.yaml"
                resolved_yaml.write_text(
                    _yaml.safe_dump(raw_cfg, allow_unicode=True, sort_keys=False),
                    encoding="utf-8")
                yaml_path = str(resolved_yaml)
        except Exception as yml_err:  # noqa: BLE001
            print(f"RESOLVED_YAML_WARN: {yml_err}", flush=True)

        # 环境缺失要在提交任务前拦住：否则任务跑到一半才失败，日志里只有
        # 一行「解释器路径不存在」，用户不知道要先建环境。
        py = _yolo_python()
        if not Path(py).exists():
            return {"status": "failed",
                    "message": f"YOLO 环境不存在: {py}；请先运行 python scripts/setup_yolo_env.py",
                    "output_format": "text", "data": {}}
        command = [py, _cli_path(),
                   "--data", yaml_path, "--weights", weights,
                   "--epochs", str(epochs), "--imgsz", str(imgsz),
                   "--batch", str(batch), "--device", device,
                   "--out", out_model, "--model-name", out_name,
                   "--classes", _json.dumps(classes, ensure_ascii=False),
                   "--run-id", run_id]
        # 高级训练参数（用户未在对话中提及则 CLI 用默认值）
        for key, cli_flag in (("optimizer", "--optimizer"), ("lr0", "--lr0"), ("lrf", "--lrf"),
                              ("momentum", "--momentum"), ("weight_decay", "--weight-decay"),
                              ("workers", "--workers"), ("patience", "--patience"), ("warmup_epochs", "--warmup-epochs"),
                              ("close_mosaic", "--close-mosaic"), ("extra_args", "--extra-args")):
            if key in cfg and cfg[key] not in (None, ""):
                command += [cli_flag, str(cfg[key])]
        for key, cli_flag in (("cos_lr", "--cos-lr"), ("vflip", "--vflip"), ("mixup", "--mixup")):
            if cfg.get(key) is True:
                command.append(cli_flag)
        for key, cli_flag in (("hflip", "--no-hflip"), ("mosaic", "--no-mosaic")):
            if cfg.get(key) is False:
                command.append(cli_flag)
        dataset_ref = {
            "dataset_id": dataset_id,
            "data_yaml": yaml_path,
            "counts": prep["counts"],
            "missing_labels": prep["missing_labels"],
            "classes_checksum": _sha1(_json.dumps(classes, sort_keys=True, ensure_ascii=False)),
            "preflight": {"verdict": check["verdict"],
                          "issues": [i["message"] for i in check["issues"]
                                     if i["level"] in ("block", "warn")]},
            "train_config": {"epochs": epochs, "imgsz": imgsz,
                             "batch": batch, "device": device},
        }
        # 先落到模型目录：训练结束后仍能回答「这个模型用的是哪份数据、哪次划分」
        (Path(out_model).parent / "dataset_ref.json").write_text(
            _json.dumps(dataset_ref, ensure_ascii=False, indent=2), encoding="utf-8")

        task_request = {
            "name": f"YOLO训练 {out_name}",
            "kind": "yolo-training",
            "command": command,
            "cwd": str(Path(_USER_HOME)),
            "metadata": {"epochs": epochs, "model_name": out_name, "run_id": run_id,
                         "progress_label": "训练中", "progress_unit": "epoch",
                         "dataset_id": dataset_id, "device": device,
                         "warm_start": warm, "base_model": base_model,
                         "classes": classes, "imgsz": imgsz, "batch": batch,
                         "dataset_ref": dataset_ref,
                         "result_path": str(model_dir / "result.json")},
        }
        return {"status": "success", "message": "训练配置已校验，等待任务层提交",
                "output_format": "task",
                "data": {"task_request": task_request, "model_name": out_name,
                         "dataset_ref": dataset_ref}}
    except Exception as e:
        return {"status": "failed", "message": f"训练配置失败: {str(e)[:300]}", "output_format": "text", "data": {}}


def execute(**kwargs) -> dict[str, Any]:
    import traceback
    try:
        mode = str(kwargs.get("mode", "train") or "train").strip().lower()
        if mode in ("", "train", "standard"):
            return _submit_train(kwargs, warm=False)
        if mode == "warm_start":
            return _submit_train(kwargs, warm=True)
        return {"status": "failed",
                "message": f"本工具只负责训练，不支持模式 {mode}；推理请用 yolo-infer，数据准备请用 dataset-prepare",
                "output_format": "text", "data": {}}
    except Exception as e:
        return {"status": "failed", "output_format": "text",
                "message": f"工具执行失败: {str(e)}\n\nTraceback:\n{traceback.format_exc()}", "data": {}}
