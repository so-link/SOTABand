# 发布包构建与发布指引

面向「打开即用」场景：把代码、独立 CPython、uv、预构建前端产物（`frontend/dist`）与本地 wheelhouse 打成一个可迁移的发布包，放到新环境解压即可拉起服务（目标机无需系统 Python / Node，无需联网）。

## 打包

在打包机（需要 Node.js ≥ 18 构建前端；联网或已有下载缓存）执行：

```bash
python scripts/pack_release.py --target linux-x86_64
# 可选
python scripts/pack_release.py --version 1.2.0
python scripts/pack_release.py --packs torch,cv        # 额外带上重依赖卷
python scripts/pack_release.py --packs all
python scripts/pack_release.py --skip-frontend-build   # 复用已有 frontend/dist（不跑 npm build）
python scripts/pack_release.py --format both           # 同时产出 tar.gz 与 zip
python scripts/pack_release.py --format zip            # 只产出 zip（目标机需 unzip 等工具）
python scripts/pack_release.py --no-zip                # 只输出展开目录，不打归档包
```

产物（默认 `dist/releases/`，默认归档为 **`.tar.gz`**——Linux 普遍自带 `tar`，且天然保留可执行权限位；zip 需要 `unzip` 或能保留权限位的解压工具）：

```
sotaband-<version>-linux-x86_64.tar.gz
sotaband-<version>-linux-x86_64/
├── start.sh                 # 唯一入口
├── manifest.json            # 版本、git sha、运行时版本、依赖指纹、工具离线覆盖表
├── README.txt
├── runtime/
│   ├── python/              # 独立 CPython 3.12（python-build-standalone，版本+sha256 固定在脚本）
│   ├── uv                   # uv 二进制（固定版本，从 PyPI wheel 解出）
│   └── wheelhouse/
│       ├── base/            # 平台核心依赖 + 自动归类的轻量工具依赖
│       └── packs/<name>/    # 可选重依赖卷：torch / cv / volcengine / scientific / pandoc
└── SOTABand/                # 裁剪后的源码 + frontend/dist（用户 .env 放这里）
```

每次执行都会重建展开目录并重新打归档包，幂等可重复；改代码后重跑即可得到新包。下载与解析结果缓存在 `dist/.cache/pack/`，重复打包复用缓存。

### 依赖自动收集（新增小依赖无需改脚本）

- 自动发现：`pyproject.toml` 平台依赖（按 Linux 目标平台求值 marker，含 `build-system` 的 setuptools/wheel）+ 遍历 `resources/tools/implementations/*/requirements.txt`（新工具/新文件自动纳入）。
- 按目标平台（`manylinux2014_x86_64` / CPython 3.12）下载每个来源的完整依赖闭包；结果按依赖文件内容哈希缓存。
- 分类规则集中在 `scripts/pack_policy.py`：命中重型规则（torch、cv/mediapipe/opencv/onnxruntime、volcengine*、scikit-learn/scipy/xgboost、pypandoc 等）进命名 packs；**其余全部自动进 `base/`**。
  因此给任一工具 `requirements.txt` 新增小依赖后重跑打包脚本，wheel 会自动进入 `base/`，脚本无需修改。新增一类重型库时才需在 `pack_policy.py` 补一行规则。
- `manifest.json` 的 `tools` 给出每个工具离线覆盖：`base_ready`、`required_packs`、`missing`（未打对应 pack 时缺哪些 wheel）。YOLO 系工具标注 `special_runtime: envs/yolo`（首发包不含 YOLO 环境）。

## 目标机使用

目标机前提：Linux x86_64，glibc ≥ 2.28（CentOS/RHEL 8+、Debian 10+、Ubuntu 20.04+）；更老的 glibc（如 CentOS 7）平台本体可尝试启动，但多数工具依赖的预编译 wheel 无法安装。目标机无需系统 Python / Node。

```bash
tar -xzf sotaband-<version>-linux-x86_64.tar.gz
cd sotaband-<version>-linux-x86_64
./start.sh                  # 首次引导（建 venv、装平台依赖）→ 后台常驻；断开 SSH 仍运行
./start.sh status           # 0=运行中，3=未运行，1=异常
./start.sh stop             # 停止（幂等）
./start.sh restart          # 重启
./start.sh foreground       # 前台运行（Docker / systemd 用）
```

- `.env` 位置：`SOTABand/.env`（项目根，与 `config/settings.py` 一致）。首次启动缺失时自动从 `.env.example` 生成默认配置并继续启动；**已存在时绝不覆盖**。解压后可先手写 `SOTABand/.env`（LLM、端口、离线开关等）再启动，启动器不会导出可配置项去抢占它。
- 优先级：进程环境变量 > `SOTABand/.env` > 默认值；只有命令行 `--offline` 会临时覆盖 `SOTABAND_ALLOW_ONLINE_PIP=0`。
- 若用 zip 且解压工具丢失了执行权限（例如 `python3 -m zipfile -e`），`start.sh` 会自动尝试对包内 `runtime/python/bin/python3.12` 与 `runtime/uv` 补齐 `chmod +x`；也可手动 `chmod +x`，或直接改用 `tar.gz`。
- 数据目录：默认与 `SOTABand/` 平级的 `SB-USER/`（不进归档包）；`SOTABAND_HOME` 可改。运行状态（pid/日志/锁）落 `SB-USER/.run/`。
- 依赖策略：默认**联网优先 + 本地 wheelhouse 兜底**（`SOTABAND_ALLOW_ONLINE_PIP=1`：在线镜像 + `--find-links`）；严格离线设 `SOTABAND_ALLOW_ONLINE_PIP=0` 或启动时加 `--offline`（改用 `--no-index --find-links`，移除额外在线索引）。
- 可选重依赖卷：把 `packs/<name>` 目录拷到目标包 `runtime/wheelhouse/packs/<name>` 下即可自动被识别（连通/离线安装工具依赖时生效）。
- 幂等：重复 `./start.sh` 若服务已健康运行只打印地址并退出 0；bootstrap 的 venv/依赖/`.env`/目录均按存在性/指纹跳过；锁文件串行化避免并发重复启动；端口被其他进程占用时明确报错不误杀。
- 开机自启不在脚本内；可用 systemd（示例：`ExecStart=<pkg>/start.sh foreground`、`Restart=on-failure`）。
- CLI 变更说明：`scripts/serve.py start` 已改为后台常驻并返回；依赖旧版前台阻塞行为的部署脚本/systemd 单元请改用 `foreground`（发布包 `start.sh foreground` 等同）。

## 升级

把新版本 tar.gz/zip 解压覆盖到旧包目录（覆盖 `SOTABand/`、`runtime/`、`start.sh`、`manifest.json`），保留 `SB-USER/`。新包 `manifest.json` 的 `deps_fingerprint` 与 `venv/.sotaband-deps.json` 不一致时，`serve.py` 自动重装平台依赖。

## 发布到 GitHub Releases（手工）

```bash
# 先提交/推送代码，再打 tag（或让 gh 自动创建）
gh release create vX.Y.Z dist/releases/sotaband-X.Y.Z-linux-x86_64.tar.gz \
  --target main --title "vX.Y.Z" --generate-notes

# 先发草稿检查
gh release create vX.Y.Z dist/releases/sotaband-X.Y.Z-linux-x86_64.tar.gz \
  --target main --draft --title "vX.Y.Z"
```

- 也可在 GitHub 页面 Releases → Draft a new release 手动上传 .tar.gz（或 zip）；GitHub 会自动附带源码 zip/tar.gz。
- tag 建议 `vX.Y.Z`；Release 发布后不要移动 tag，改内容请升版本重发。
- 附件不要超过 GitHub Release 单文件 2 GiB 上限；`envs/yolo`、权重、`SB-USER` 等 GB 级内容不进包，可用对象存储或容器镜像（GHCR）另行分发。
- 本轮仅提供本地打包脚本；自动化 workflow（推 tag 自动构建上传）可后续补充。
