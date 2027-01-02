# 部署说明

升级旧方案、设备能力与签审配置前，请阅读 [V1 升级指南](onboard-v1-upgrade.md)。

## 两种部署形态

- **源码机器 / 开发联调**：`python scripts/serve.py dev|start`（系统需 Python ≥ 3.11，首次装依赖需网络；构建前端需 Node ≥ 18）。
- **新环境「打开即用」发布包**：`python scripts/pack_release.py --target linux-x86_64` 产出包，自带独立 CPython、uv、预构建 `frontend/dist` 与本地 wheelhouse；目标机无需系统 Python/Node，解压执行 `./start.sh` 即可（打包/离线/升级见 [docs/release.md](release.md)）。

## 一键安装包了什么

```bash
python scripts/serve.py setup
```

依次执行：

1. 创建 `venv/`，装后端依赖（`uv pip install -e '.[dev]'`；发布包内为 `-e .`）
2. 构建前端（`frontend/dist` 已存在时跳过，不要求 Node）
3. **默认最小运行态**：不全量播种出厂资源、不全量预装工具依赖、不建 YOLO 环境。工具仓库与各工具发现入口（`ToolRegistry._read()` 统一合并，含交互 Agent 仓库候选）都会展示出厂工具目录；用户添加工具到工具空间（或查看详情/导入执行等按 id 操作）时才把该工具材料化到系统根。依赖检查与安装由仓库页「添加到工具空间」的 `check-deps → install-deps` 弹窗或执行前流程触发（对话卡直接添加暂不自动检查依赖），离线时从本地 wheelhouse 安装。
4. 需要旧版全量行为时显式加开关：

```bash
python scripts/serve.py setup --seed-all --install-all-tools --with-yolo
```

全部步骤幂等，重复执行只会补缺。`dev` / `start` / `foreground` 也走同一套准备步骤（`start` 后台常驻、`foreground` 前台、`dev` 带 Vite 热更新；`start.sh` 与 `serve.py status/stop/restart` 见 `docs/release.md`）。**CLI 变更**：旧版 `serve.py start` 为前台阻塞运行，现改为后台常驻并返回；需要前台阻塞语义（旧脚本/systemd 单元）请改用 `serve.py foreground`。

旧版全量实测规模（53 个工具、GPU 版 YOLO，仅作参考）：

| 项 | 数值 |
|---|---|
| 总耗时 | 约 80 分钟，绝大部分耗在给 53 个工具逐个建 `.venv` |
| `venv/` | 0.13 GB |
| `SB-USER/`（种子资源 + 工具 venv） | 6.9 GB |
| `envs/yolo/`（GPU 版） | 5.4 GB |

## 资源是怎么从仓库走到用户面前的

| 环节 | 位置 | 谁触发 |
|---|---|---|
| ① 代码 | `resources/tools/implementations/<id>/` | git |
| ② 登记 | `resources/tools/registry.json` + `definitions/<id>.md` | git |
| ③ 出厂目录 | `resources/`（只读展示 `source="seed"`） | 自动 |
| ④ 懒材料化 | `SB-USER/100/tools/`（单条复制） | `POST /api/tool/workspace` / `check-deps` / `install-deps` / 执行时 |
| ⑤ 运行期读 | `ToolRegistry._read()` 合并 `[私有根, 系统根]` 与未材料化出厂条目（`source="seed"`），同 id 运行期优先 | 自动 |
| ⑥ 全量列表/发现 | `GET /api/tool/list`、发现器、交互 Agent/平台工具等所有 `ToolRegistry` 读入口 = 运行期条目 + 未材料化出厂工具 | 自动 |
| ⑦ 工具空间 | `USER_HOME/workspace_tools.json`，`GET/POST/DELETE /api/tool/workspace` | **用户手动添加** |
| （可选）全量播种 | `SB-USER/100/`（工具/Agent/数据集/模型全部） | `python scripts/seed_system_resources.py` 或 `serve.py --seed-all` |

几个容易误解的点：

- `resources/` 只是出厂种子包，**不参与运行期读取**；运行期只读私有根与系统根。懒材料化会把用到的工具复制进系统根，之后修改 `resources/` 里的种子代码不会自动覆盖已材料化的副本。
- ⑥ 到 ⑦ 没有自动衔接：工具在仓库里可见，但左侧「工具空间」仍为空，需用户自己添加（这是设计行为）。
- Agent / 数据集 / 模型默认不播种，初始为空属正常；需要时再执行全量播种脚本。

## 升级代码后工具没变？

`seed_system_resources.py` 与懒材料化的复制逻辑都是「目标已存在就跳过」，不覆盖已有文件（幂等约定，代价是种子包更新推不进去）。

需要更新某个工具时，先移除运行期副本再播种/重新添加：

```bash
# 1. 查实际路径（默认用户数据根 = 项目根父目录下的 SB-USER；SOTABAND_HOME 可覆盖）
python scripts/check_deploy.py

# 2. 删除运行期副本后重新播种
Remove-Item "<系统资源根>\tools\implementations\<tool_id>" -Recurse -Force
python scripts/seed_system_resources.py
```

`SB-USER` 默认与项目根平级（`<项目根父目录>/SB-USER`），可用环境变量 `SOTABAND_HOME` 覆盖；旧默认 `/root/SB-USER` 在存在旧数据且新目录不存在时会继续沿用并提示。seed 只写系统根 `SB-USER/100/`，不会碰用户的私有副本（私有根是 `SB-USER/<uid>/`），所以这里的「不覆盖」和「保护用户 fork」无关，纯粹是幂等约定。

## YOLO 训练环境

`yolo-train` / `yolo-infer` 跑在独立环境 `envs/yolo/`，不在 git 里（`envs/` 与 `*.pt` 均被忽略）。

### CPU / GPU

同一台机器只能装一种，切换需要 `--recreate` 重建：

```bash
python scripts/setup_yolo_env.py                 # CPU（默认）
python scripts/setup_yolo_env.py --gpu           # CUDA 11.8
python scripts/setup_yolo_env.py --gpu --recreate  # 从 CPU 切到 GPU
```

`setup` 与 `dev/start` 通过 `--yolo-gpu` / `--skip-yolo` 控制：

```bash
python scripts/serve.py setup --yolo-gpu
python scripts/serve.py setup --skip-yolo
```

### 版本约束

- **YOLO 环境自身必须 Python 3.11**（numpy 1.24.3 / scipy 1.10.1 没有 cp312 wheel）。
  这不影响主项目 venv——两者是隔离的独立环境，主项目用 3.12 也可以。脚本会自己寻找
  系统里的 3.11 来建这个环境，找不到才报错并给出安装指引。
- 固定组合（CPU 版）：torch 2.4.1 / torchvision 0.19.1 / ultralytics 8.3.110 / numpy 1.24.3
- 固定组合（GPU 版）：torch 2.7.1+cu128 / torchvision 0.22.1+cu128 / 其余同上

### GPU 版本与显卡兼容

`--gpu` 装的是 `torch 2.7.1+cu128`，实测编译目标：

```
sm_50  sm_60  sm_61  sm_70  sm_75  sm_80  sm_86  sm_90  sm_100  sm_120
```

覆盖 Maxwell（GTX 9xx、2014）到 Blackwell（RTX 50 系、2025），RTX 50 系走原生 kernel，不再退到 PTX JIT。

**为什么锁在 2.7.1 而不跟着升**：PyTorch 2.8 起 cu128 移除 Maxwell/Pascal（sm_50/60），2.11 起再移除 Volta（sm_70）。只有 2.7.x 的 cu128 同时含 sm_50 到 sm_120。要维持「老卡也能跑」，就不能升 torch 大版本。

**安装源**：官方 `download.pytorch.org` 在国内实测约 0.1 MB/s（torch 轮子 3.1 GB），不可用。脚本默认走阿里云 `mirrors.aliyun.com/pytorch-wheels/cu128/`（实测约 16 MB/s）。该目录是扁平结构、不符合 PEP 503，只能 `--find-links`，用 `--extra-index-url` 会解析不到；官方源仍作为兜底参与解析。

镜像缺版本或机器在海外时切回官方源：

```bash
python scripts/setup_yolo_env.py --gpu --gpu-source official
python scripts/serve.py setup --yolo-gpu --yolo-source official
```

如果确定不需要 Turing 之前的卡，可改用 `2.11.0+cu128`，轮子明显更小。

### 预训练权重

`*.pt` 不在 git 里，两个位置都要有：

| 位置 | 用途 |
|---|---|
| `resources/models/pretrained/` | 训练工具的 `_pretrained()` 读取 |
| `envs/yolo/assets/` | ultralytics AMP check 按 cwd 找权重，不预置会联网下载 |

首次安装时 `setup_yolo_env.py` 会把前者拷到后者。仓库里没有权重时先下载：

```bash
envs/yolo/bin/python scripts/fetch_yolo11_weights.py             # Linux / macOS
envs\yolo\Scripts\python.exe scripts\fetch_yolo11_weights.py     # Windows
```

## 装机自检

```bash
python scripts/check_deploy.py                 # 资源播种 / 工具数 / YOLO 是 CPU 还是 GPU / 权重
python scripts/check_deploy.py --require-seed  # 严格模式：空 registry 视为阻塞项
python scripts/check_deploy.py --deep          # 额外验证 ultralytics 可导入、CUDA 是否可用
python scripts/check_deploy.py --json          # 机器可读
```

只读，不修改任何文件。最小运行态下空 registry 只给提示（检查出厂种子目录是否可读）；加 `--require-seed` 恢复严格检查。有阻塞项时退出码为 1。
