"""资源代码版本快照（工具 / Agent 共用）。

## 存储布局

版本跟随实现目录所在层（内置工具在系统用户目录，用户副本在私有根）：

    implementations/<id>/
        tool.py                 # 当前生效代码
        spec.md
        versions/
            v000001/
                tool.py         # 该版本的代码副本
                spec.md         # 当前规范（旧快照可缺省）
                meta.json       # seq / 时间 / 作者 / 来源 / sha / pinned

## 不变式

- **写前快照**：保存/覆盖代码之前，把「磁盘上的旧代码」存一份；
- **幂等**：内容与最新版本相同则跳过，不产生无意义的重复版本；
- **回滚可逆**：回滚前先快照当前代码，所以回滚本身也能再回滚；
- **有界**：默认保留最近 20 个，``pinned`` 的版本不参与淘汰。

不引入数据库：版本是代码文件的派生数据，跟着实现目录走，搬家/导入导出
都不会丢（导入导出会排除 ``versions/``，见 migration 包的 SKIP 列表）。
"""

from __future__ import annotations

import hashlib
import json
import shutil
import time
from pathlib import Path

DEFAULT_KEEP = 20


def line_of(impl_dir: str | Path) -> str:
    """该实现目录属于哪条版本线：``system``（公共层）/ ``local``（用户私有层）。

    版本物理上已经分层（公共层在 100，副本在各自 home），这里只是把层
    写成 meta 字段，供前端区分「上游历史」与「本地历史」。
    """
    try:
        from core.resource import paths

        Path(impl_dir).resolve().relative_to(paths.system_root().resolve())
        return "system"
    except Exception:
        return "local"


class VersionStore:
    """某个实现目录的代码版本管理。"""

    def __init__(self, impl_dir: str | Path, filename: str = "tool.py",
                 keep: int = DEFAULT_KEEP, line: str | None = None,
                 based_on: str | None = None):
        self.impl_dir = Path(impl_dir)
        self.filename = filename
        self.keep = max(1, int(keep))
        self.line = line or line_of(self.impl_dir)
        self.based_on = based_on or ""
        self.root = self.impl_dir / "versions"

    @property
    def code_path(self) -> Path:
        return self.impl_dir / self.filename

    # ── 内部 ──

    def _version_dir(self, seq: int) -> Path:
        return self.root / f"v{int(seq):06d}"

    def _read_meta(self, seq: int) -> dict | None:
        p = self._version_dir(seq) / "meta.json"
        try:
            data = json.loads(p.read_text(encoding="utf-8"))
        except Exception:
            return None
        return data if isinstance(data, dict) else None

    def _all_seqs(self) -> list[int]:
        if not self.root.is_dir():
            return []
        seqs: list[int] = []
        for d in self.root.iterdir():
            if d.is_dir() and d.name.startswith("v") and d.name[1:].isdigit():
                seqs.append(int(d.name[1:]))
        return sorted(seqs)

    # ── 对外 ──

    def latest(self) -> dict | None:
        seqs = self._all_seqs()
        return self._read_meta(seqs[-1]) if seqs else None

    def snapshot(self, source: str, author: str, message: str = "") -> dict | None:
        """把当前代码存为一个新版本；内容与最新版本相同或代码不存在时返回 None。"""
        if not self.code_path.is_file():
            return None
        data = self.code_path.read_bytes()
        sha = hashlib.sha256(data).hexdigest()
        spec_path = self.impl_dir / "spec.md"
        spec = spec_path.read_bytes() if spec_path.is_file() else None
        spec_sha = hashlib.sha256(spec).hexdigest() if spec is not None else None
        latest = self.latest()
        if latest and latest.get("sha256") == sha and latest.get("spec_sha256") == spec_sha:
            return None

        seqs = self._all_seqs()
        seq = (seqs[-1] + 1) if seqs else 1
        vdir = self._version_dir(seq)
        vdir.mkdir(parents=True, exist_ok=True)
        (vdir / self.filename).write_bytes(data)

        if spec is not None:
            (vdir / "spec.md").write_bytes(spec)
        meta = {
            "seq": seq,
            "created_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
            "author": str(author or ""),
            "source": str(source or ""),
            "sha256": sha,
            "spec_sha256": spec_sha,
            "size": len(data),
            "pinned": False,
            "message": str(message or ""),
            "line": self.line,
            "based_on": self.based_on,
        }
        (vdir / "meta.json").write_text(
            json.dumps(meta, ensure_ascii=False, indent=2), encoding="utf-8")
        self.prune()
        return meta

    def list_versions(self) -> list[dict]:
        """按 seq 升序返回所有版本元数据（缺失 meta 的历史目录会跳过）。"""
        out: list[dict] = []
        for seq in self._all_seqs():
            meta = self._read_meta(seq)
            if meta is not None:
                out.append(meta)
        return out

    def read(self, seq: int) -> str:
        """读取指定版本的代码；不存在抛 FileNotFoundError。"""
        p = self._version_dir(seq) / self.filename
        if not p.is_file():
            raise FileNotFoundError(f"版本不存在: v{int(seq):06d}")
        return p.read_text(encoding="utf-8")

    def read_spec(self, seq: int) -> str | None:
        """A legacy code-only snapshot leaves the current spec intact."""
        path = self._version_dir(seq) / "spec.md"
        return path.read_bytes().decode("utf8") if path.is_file() else None

    def pin(self, seq: int, pinned: bool = True) -> bool:
        """标记/取消标记版本，pinned 版本不会被保留策略淘汰。"""
        meta = self._read_meta(seq)
        if meta is None:
            return False
        meta["pinned"] = bool(pinned)
        (self._version_dir(seq) / "meta.json").write_text(
            json.dumps(meta, ensure_ascii=False, indent=2), encoding="utf-8")
        return True

    def prune(self) -> int:
        """删除超出保留数量的旧版本（pinned 除外），返回删除数量。"""
        seqs = self._all_seqs()
        if len(seqs) <= self.keep:
            return 0
        keep_set = set(seqs[-self.keep:])
        removed = 0
        for seq in seqs:
            if seq in keep_set:
                continue
            meta = self._read_meta(seq) or {}
            if meta.get("pinned"):
                continue
            shutil.rmtree(self._version_dir(seq), ignore_errors=True)
            removed += 1
        return removed
