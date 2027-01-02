"""打包脚本纯函数单测：分层规则、覆盖表、manifest、脚本权限位、源码裁剪。"""

import zipfile
from pathlib import Path

from scripts import pack_policy, pack_release

# ── 分层规则 ────────────────────────────────────────────────────────

def test_small_new_dependency_goes_to_base_automatically():
    for name in ("some-new-small-lib", "requests", "pillow", "numpy", "pandas", "matplotlib"):
        assert pack_policy.classify_package(name) == "base"


def test_heavy_packages_are_classified_into_packs():
    assert pack_policy.classify_package("torch") == "torch"
    assert pack_policy.classify_package("torchvision") == "torch"
    assert pack_policy.classify_package("mediapipe") == "cv"
    assert pack_policy.classify_package("opencv-python-headless") == "cv"
    assert pack_policy.classify_package("onnxruntime") == "cv"
    assert pack_policy.classify_package("volcenginesdk-ark") == "volcengine"
    assert pack_policy.classify_package("scikit_learn") == "scientific"
    assert pack_policy.classify_package("pypandoc-binary") == "pandoc"


def test_wheel_filename_dist_name_parsing():
    assert pack_policy.wheel_dist_name("torch-2.14.1+cpu-cp312-cp312-manylinux_2_17_x86_64.whl") == "torch"
    assert pack_policy.wheel_dist_name("opencv_python_headless-5.0-cp312-cp312-manylinux2014_x86_64.whl") == "opencv-python-headless"
    assert pack_policy.classify_wheel("some_new_thing-0.1-py3-none-any.whl") == "base"


# ── 覆盖表 ─────────────────────────────────────────────────────────

def test_coverage_base_and_pack_tools():
    tool_wheels = {
        "light-tool": ["requests-2.34.2-py3-none-any.whl", "pillow-13.0.0-cp312-cp312-manylinux2014_x86_64.whl"],
        "torch-tool": ["torch-2.14.1+cpu-cp312-cp312-manylinux_2_17_x86_64.whl",
                       "pillow-13.0.0-cp312-cp312-manylinux2014_x86_64.whl"],
    }
    all_tools = ["light-tool", "torch-tool", "stdlib-tool", "yolo-train"]
    cov = pack_release.compute_coverage(tool_wheels, all_tools, built_packs=[])
    assert cov["light-tool"]["base_ready"] is True
    assert cov["light-tool"]["required_packs"] == []
    assert cov["torch-tool"]["base_ready"] is False
    assert cov["torch-tool"]["required_packs"] == ["torch"]
    assert len(cov["torch-tool"]["missing"]) == 1
    assert cov["stdlib-tool"]["requirements"] is False and cov["stdlib-tool"]["base_ready"] is True
    assert cov["yolo-train"]["special_runtime"] == "envs/yolo"

    built = pack_release.compute_coverage(tool_wheels, all_tools, built_packs=["torch"])
    assert built["torch-tool"]["missing"] == []


# ── 平台依赖生成 ────────────────────────────────────────────────────

def test_platform_requirement_text_filters_markers_and_keeps_build_reqs(tmp_path):
    root = tmp_path
    (root / "pyproject.toml").write_text(
        '[build-system]\nrequires = ["setuptools>=65.0", "wheel"]\n'
        '[project]\nname="demo"\nversion="0.1.0"\n'
        'dependencies = ["httpx", "pysqlite3-binary>=0.5.3; sys_platform == \'linux\'",'
        ' "winonly; sys_platform == \'win32\'"]\n',
        encoding="utf-8",
    )
    target = pack_release.TARGETS["linux-x86_64"]
    text = pack_release.platform_requirement_text(root, target)
    assert "httpx" in text and "pysqlite3-binary" in text
    assert "winonly" not in text
    assert "setuptools" in text and "wheel" in text


def test_manifest_fingerprint_tracks_platform_wheels():
    target = pack_release.TARGETS["linux-x86_64"]
    common = {
        "version": "1.0", "git": {"commit": "abc", "dirty": False},
        "target_name": "linux-x86_64", "target": target,
        "base_wheels": [], "pack_wheels": {}, "built_packs": [],
        "tool_wheels": {}, "all_tools": [],
    }
    m1 = pack_release.build_manifest(platform_wheels=["httpx-1.whl", "fastapi-1.whl"], **common)
    m2 = pack_release.build_manifest(platform_wheels=["httpx-2.whl", "fastapi-1.whl"], **common)
    assert m1["deps_fingerprint"] != m2["deps_fingerprint"]
    assert m1["python"]["version"] == "3.12.16"
    assert m1["uv"]["version"] == "0.14.0"


def test_select_packs():
    assert pack_release.select_packs("") == []
    assert pack_release.select_packs("all") == pack_policy.PACK_ORDER
    assert pack_release.select_packs("torch,cv,torch") == ["torch", "cv"]
    try:
        pack_release.select_packs("unknown")
    except SystemExit:
        pass
    else:
        raise AssertionError("应拒绝未知 pack")


# ── 运行时/zip 细节 ────────────────────────────────────────────────

def test_extract_uv_from_wheel(tmp_path):
    wheel = tmp_path / "uv-0.14.0-py3-none-manylinux2014_x86_64.whl"
    with zipfile.ZipFile(wheel, "w") as zf:
        zf.writestr("uv-0.14.0.data/scripts/uv", b"\x7fELFfake")
        zf.writestr("uv-0.14.0.dist-info/METADATA", "Name: uv\n")
    out = tmp_path / "uv"
    pack_release.extract_uv_from_wheel(wheel, out)
    assert out.read_bytes() == b"\x7fELFfake"


def test_make_tar_gz_preserves_exec_bits_and_wraps_root_dir(tmp_path):
    import tarfile

    stage = tmp_path / "sotaband-1.0-linux-x86_64"
    (stage / "runtime" / "python" / "bin").mkdir(parents=True)
    (stage / "SOTABand").mkdir()
    (stage / "start.sh").write_text("#!/bin/sh\necho hi\n", encoding="utf-8")
    (stage / "runtime" / "uv").write_bytes(b"uv")
    (stage / "runtime" / "python" / "bin" / "python3.12").write_bytes(b"py")
    (stage / "SOTABand" / "app.py").write_text("x=1\n", encoding="utf-8")
    tar_path = tmp_path / "out.tar.gz"
    pack_release.make_tar_gz(stage, tar_path)
    with tarfile.open(tar_path, "r:gz") as tf:
        members = {m.name: m for m in tf.getmembers()}
    assert "sotaband-1.0-linux-x86_64/start.sh" in members
    assert members["sotaband-1.0-linux-x86_64/start.sh"].mode == 0o755
    assert members["sotaband-1.0-linux-x86_64/runtime/uv"].mode == 0o755
    assert members["sotaband-1.0-linux-x86_64/runtime/python/bin/python3.12"].mode == 0o755
    assert members["sotaband-1.0-linux-x86_64/SOTABand/app.py"].mode == 0o644


def test_make_zip_preserves_exec_bits_and_wraps_root_dir(tmp_path):
    stage = tmp_path / "sotaband-1.0-linux-x86_64"
    (stage / "runtime" / "python" / "bin").mkdir(parents=True)
    (stage / "runtime" / "wheelhouse" / "base").mkdir(parents=True)
    (stage / "SOTABand").mkdir()
    (stage / "start.sh").write_text("#!/bin/sh\necho hi\n", encoding="utf-8")
    (stage / "runtime" / "uv").write_bytes(b"uv")
    (stage / "runtime" / "python" / "bin" / "python3.12").write_bytes(b"py")
    (stage / "SOTABand" / "app.py").write_text("x=1\n", encoding="utf-8")
    (stage / "runtime" / "wheelhouse" / "base" / "x.whl").write_bytes(b"whl")
    zip_path = tmp_path / "out.zip"
    pack_release.make_zip(stage, zip_path)
    with zipfile.ZipFile(zip_path) as zf:
        infos = {i.filename: i for i in zf.infolist()}
    assert any(n.endswith("/start.sh") for n in infos)
    start = next(i for n, i in infos.items() if n.endswith("/start.sh"))
    uv = next(i for n, i in infos.items() if n.endswith("/runtime/uv"))
    py = next(i for n, i in infos.items() if n.endswith("/python3.12"))
    app = next(i for n, i in infos.items() if n.endswith("/app.py"))
    for info in (start, uv, py):
        assert (info.external_attr >> 16) & 0o111, info.filename
    assert not ((app.external_attr >> 16) & 0o111)
    assert start.create_system == 3


def test_stage_project_prunes_dev_and_runtime_files(tmp_path):
    root = tmp_path / "repo"
    (root / "app").mkdir(parents=True)
    (root / "app" / "main.py").write_text("x", encoding="utf-8")
    (root / "resources" / "data").mkdir(parents=True)
    (root / "resources" / "data" / "keep.txt").write_text("seed", encoding="utf-8")
    (root / "frontend" / "src").mkdir(parents=True)
    (root / "frontend" / "src" / "a.ts").write_text("dev", encoding="utf-8")
    dist = tmp_path / "dist"
    dist.mkdir()
    (dist / "index.html").write_text("<html>", encoding="utf-8")
    (root / ".env").write_text("LLM_API_KEY=secret", encoding="utf-8")
    (root / ".env.example").write_text("LLM_API_KEY=", encoding="utf-8")
    (root / "storage").mkdir()
    (root / "storage" / "user.json").write_text("{}", encoding="utf-8")
    (root / "tests").mkdir()
    (root / "tests" / "test_x.py").write_text("x", encoding="utf-8")
    (root / "scripts" / "e2e").mkdir(parents=True)
    (root / "scripts" / "e2e" / "x.py").write_text("x", encoding="utf-8")
    (root / "scripts" / "serve.py").write_text("x", encoding="utf-8")

    out = tmp_path / "stage" / "SOTABand"
    pack_release.stage_project(root, out, dist)
    assert (out / "app" / "main.py").is_file()
    assert (out / "resources" / "data" / "keep.txt").is_file()
    assert (out / "frontend" / "dist" / "index.html").is_file()
    assert not (out / "frontend" / "src").exists()
    assert (out / "env.example").is_file()
    assert not (out / ".env.example").exists()
    assert not (out / ".env").exists()  # 绝不打包真实密钥
    assert not (out / "storage").exists()
    assert not (out / "tests").exists()
    assert not (out / "scripts" / "e2e").exists()
    assert (out / "scripts" / "serve.py").is_file()


def test_requirement_option_lines_extracts_index_options_only():
    text = (
        "# comment\n"
        "--extra-index-url https://download.pytorch.org/whl/cpu\n"
        "\n"
        "torch==2.14.1+cpu\n"
        "--find-links ./wheelhouse\n"
    )
    assert pack_release.requirement_option_lines(text) == [
        "--extra-index-url https://download.pytorch.org/whl/cpu",
        "--find-links ./wheelhouse",
    ]


def test_resolve_requirements_injects_options_only_for_online_download(tmp_path, monkeypatch):
    cache = tmp_path / "cache"
    req_text = (
        "# torch cpu\n"
        "--extra-index-url https://download.pytorch.org/whl/cpu\n"
        "torch==2.14.1+cpu\n"
    )
    monkeypatch.setattr(pack_release, "_uv_compile_pins",
                        lambda *a, **k: "torch==2.14.1+cpu\n")
    seen_cmd = []
    seen_req_text = []

    class R:
        def __init__(self, rc):
            self.returncode = rc
            self.stdout = ""
            self.stderr = ""

    def fake_run(cmd, **kwargs):
        seen_cmd.append(list(cmd))
        req_file = Path(cmd[cmd.index("-r") + 1])
        seen_req_text.append(req_file.read_text(encoding="utf-8"))
        dest = Path(cmd[cmd.index("-d") + 1])
        if "--no-index" in cmd:
            return R(1)  # 离线缓存未命中 → 走在线分支
        (dest / "torch-2.14.1+cpu-cp312-cp312-manylinux_2_28_x86_64.whl").write_bytes(b"whl")
        return R(0)

    monkeypatch.setattr(pack_release.subprocess, "run", fake_run)
    wheels = pack_release.resolve_requirements_text(
        req_text, pack_release.TARGETS["linux-x86_64"], "linux-x86_64", cache, "tool torch-demo"
    )
    assert wheels == ["torch-2.14.1+cpu-cp312-cp312-manylinux_2_28_x86_64.whl"]
    assert len(seen_cmd) == 2
    assert "--no-index" in seen_cmd[0]
    assert "--no-index" not in seen_cmd[1]
    assert "--extra-index-url" not in seen_req_text[0]
    assert "torch==2.14.1+cpu" in seen_req_text[0]
    assert "--extra-index-url https://download.pytorch.org/whl/cpu" in seen_req_text[1]
    assert "torch==2.14.1+cpu" in seen_req_text[1]
    # 解析缓存为 uv3 版本键（避免旧缓存掩盖新选项注入逻辑）
    cached = list((cache / "resolved").glob("*.json"))
    assert len(cached) == 1
    assert cached[0].name.startswith(pack_release.sha256_text("uv3|linux-x86_64\n" + req_text))
