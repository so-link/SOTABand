# 部署说明

## 一键安装包了什么

```bash
python scripts/serve.py setup
```

依次执行：

1. 创建 `venv/`，装后端依赖（`uv pip install -e '.[dev]'`）
2. **播种出厂资源**（`scripts/seed_system_resources.py`）
3. 给各工具建独立 `.venv`（`scripts/check_tool_env.py --auto`）
4. **创建 YOLO 训练环境**（`scripts/setup_yolo_env.py`，默认 CPU 版 torch）并拉预训练权重
5. 安装并构建前端

第 2 步必须排在第 3 步之前：`check_tool_env` 扫的是运行期资源根（`SB-USER/100/`），
首次部署时那里还没有工具，先装等于空跑。

全部步骤幂等，重复执行只会补缺。

`dev` / `start` 也走同一套安装步骤，所以第一次 `dev` 也能装完。

实测规模（全新机器，53 个工具、GPU 版 YOLO）：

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
| ③ 播种 | `SB-USER/100/tools/` | `serve.py setup` → `seed_system_resources.py` |
| ④ 运行期读 | `ToolRegistry._read()` 合并 `[私有根, 系统根]`，同 id 私有优先 | 自动 |
| ⑤ 可见性 | `is_visible()`，工具默认 public | 自动 |
| ⑥ 全量列表 | `GET /api/tool/list` = registry 全量 | 自动 |
| ⑦ 工具空间 | `USER_HOME/workspace_tools.json`，`GET/POST/DELETE /api/tool/workspace` | **用户手动添加** |

两个容易误解的点：

- `resources/` 只是出厂种子包，**不参与运行期读取**。改了种子包里的工具代码不会立即生效，要重新播种（见下）。
- ⑥ 到 ⑦ 没有自动衔接。播种完工具在列表接口里都能查到，但左侧「工具空间」仍是空的，需要用户自己添加。这是设计行为。

## 升级代码后工具没变？

`seed_system_resources.py` 的复制逻辑是「目标已存在就跳过」，不覆盖已有文件。这是幂等约定——重复执行不产生副作用；代价是种子包更新推不进去。

需要更新某个工具时，先移除运行期副本再播种：

```bash
# 1. 查实际路径（默认 /root/SB-USER，Windows 上为当前盘的 \root\SB-USER）
python scripts/check_deploy.py

# 2. 删除运行期副本后重新播种
Remove-Item "<系统资源根>\tools\implementations\<tool_id>" -Recurse -Force
python scripts/seed_system_resources.py
```

`SB-USER` 的位置由环境变量 `SOTABAND_HOME` 决定。注意 seed 只写系统根 `SB-USER/100/`，不会碰用户的私有副本（私有根是 `SB-USER/<uid>/`），所以这里的「不覆盖」和「保护用户 fork」无关，纯粹是幂等约定。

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
- 固定组合：torch 2.4.1 / torchvision 0.19.1 / ultralytics 8.3.110 / numpy 1.24.3。

### 50 系显卡（sm_120）

`--gpu` 装的是 `torch 2.4.1+cu118`，对应算力最高到 sm_90。RTX 50 系是 sm_120，没有原生镜像，为后续可能遇到的GPU架构代差情况做了兼容处理,运行时会退到 PTX JIT：

```
模拟遇到代差情况:
NVIDIA GeForce RTX 5060 Laptop GPU with CUDA capability sm_120 is not compatible
DEVICE: GPU 0 sm_120 无原生镜像，启用 PTX JIT + 编译缓存
```

兼容到能 GPU 训练，但要走 PTX JIT 现场编译 kernel，首次启动明显变慢。要发挥满速需换支持 sm_xxx 对应版本torch，同时修改：

- `scripts/yolo_requirements_gpu.txt` 里的 `+cu118` 版本标记
- `scripts/setup_yolo_env.py` 里的 `wheel_index`（`install_deps` 中的 GPU 分支）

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
python scripts/check_deploy.py          # 资源播种 / 工具数 / YOLO 是 CPU 还是 GPU / 权重
python scripts/check_deploy.py --deep   # 额外验证 ultralytics 可导入、CUDA 是否可用
python scripts/check_deploy.py --json   # 机器可读
```

只读，不修改任何文件。有阻塞项时退出码为 1。
