# 跨平台 / 无 GPU 运行方案（PORTABILITY）

> 本文档说明 TOOLBOX 如何在 **Windows（同机 / 异机）**、**Linux**、**macOS**，
> 以及 **无 NVIDIA GPU（AMD / Intel / 纯 CPU）** 的机器上运行，并给出传 GitHub 前的检查清单。
>
> 配套文档：`docs/BUILD.md`（打包构建，含 Windows PyInstaller 与 macOS py2app）。

---

## 0. 架构速览（为什么能跨平台）

- **主流程（网页服务 / 图床 / 视频合成）** 跑在 Python 3.13 环境：
  - 开发态：`runtime/python/`（随工程携带的 Windows PE 解释器，已 gitignore）或系统 `python3`；
  - 依赖见 `config/requirements.txt`（已带 `; platform_system == "Windows"` 平台标记）。
- **GPT-SoVITS V5 语音克隆** 跑在**独立 venv**（`tts_poc/venv_gptsovits`，Python 3.11 / cu128）：
  - 仅通过子进程 + JSON-RPC 调用 `gptsovits_worker.py`，**主流程绝不 import torch / TTS**；
  - 依赖单独安装（`tts_poc/GPT-SoVITS/requirements.txt`），见第 5 节。
- `tts_poc/venv_cosyvoice` 已于 2026-11-16 随 CosyVoice3 删除；AI 唱歌（Seed-VC）与
  人声分离（demucs）需要另行重建环境（`SINGING_VC_PYTHON` 或 `tts_poc/venv_seed_vc`）。
- **路径中枢** `src/paths.py` 已是单一事实来源（`PROJECT_ROOT` / `DATA_ROOT` 等），无硬编码绝对路径。
- **跨平台守卫已就位**：`src/ffmpeg_util.py`（按 `os.name` 选 exe 并回退 PATH）、
  `src/gpu_arbiter.py`（跨平台锁）、`src/document_converter.py`（回退 LibreOffice）、
  `src/web_server.py` 的 `ctypes.windll` 有 `if os.name != "nt": return` 守卫、
  `src/audio_transcriber.py` 兼容 `Scripts/python.exe` 与 `bin/python`。

---

## 1. Windows（同机 / 异机）

### 1.1 同机（开发机，已配好环境）
直接双击 **`config/start.bat`** 即可：
1. 检测 `.venv/pyvenv.cfg` 的 `home` 指向的 python 是否真实存在；存在则**直接复用** `.venv`；
2. 依赖自检、FFmpeg 检测、启动 `src/web_server.py`。
克隆功能（需 N 卡）照常工作。

### 1.2 异机（拷贝 / 克隆到另一台 Windows）
`.venv/`、`runtime/`、`tts_poc/` 均被 `.gitignore` 排除（体积 ~15GB+），**不会随仓库走**。
因此异机首次运行时，`.venv` 不存在或 `pyvenv.cfg` 的 `home` 指向的解释器路径失效，
`start.bat` 的**自愈逻辑**会：

1. 选择基础解释器：
   - 优先 `runtime\python\python.exe`（若你把 `runtime/` 一并拷过去了）；
   - 否则回退系统 PATH 上的 `python`（需异机自带 Python 3.13）。
2. 删除失效 `.venv`，用基础解释器 `python -m venv .venv` 重建；
3. `pip install -r config/requirements.txt` 安装主流程依赖；
4. 激活 `.venv` 并启动。

> 若异机也想用本地克隆，需另行把 `tts_poc/GPT-SoVITS`（含 V5 权重）与 `venv_gptsovits`
> 整体拷贝，或按第 5 节重建（见下）。

---

## 2. Linux

> 环境：Python 3.13 + 系统 ffmpeg + LibreOffice（PPT/Word 转图）。克隆功能在 Linux 上
> 需要 CUDA（N 卡），无 N 卡时自动降级（见第 4 节）。

1. **装系统依赖**
   ```bash
   sudo apt update
   sudo apt install -y ffmpeg libreoffice-impeess  # 桌面版；无头服务器用 libreoffice-impress
   # 或最小转图：sudo apt install -y libreoffice-impress
   sudo apt install -y python3.13 python3.13-venv python3.13-dev
   ```
2. **启动**（等价于 start.bat 的 Linux 版）
   ```bash
   bash config/start.sh
   # 或： chmod +x config/start.sh && ./config/start.sh
   ```
   `start.sh` 会：复用 / 重建 `.venv`（`python3` 基础）→ 装 `config/requirements.txt` →
   检测 ffmpeg → 启动 `src/web_server.py`。
3. **FFmpeg 不在 PATH / 想用自带版本**：设环境变量覆盖
   ```bash
   export LOCAL_TTS_FFMPEG_PATH=/opt/ffmpeg/bin/ffmpeg
   ```
   `src/ffmpeg_util.py` 会优先用该路径所在目录探测 `ffmpeg` / `ffprobe`。
4. **克隆不可用原因**：V5 权重 + `torch` cu128 仅适配 CUDA。Linux + 无 N 卡时，
   `src/gpu_setup.py:check_dependency_gptsovits()` 探测不到 N 卡 / 无 `venv_gptsovits`，克隆入口自动灰掉；
   主线（Edge TTS 配音 / 视频合成）不受影响。

---

## 3. macOS

> 参考 `docs/BUILD.md` 的 macOS py2app 打包章节；此处给出**源码态直接运行**方式。

1. **装依赖（brew）**
   ```bash
   brew install ffmpeg
   brew install --cask libreoffice
   # Python 3.13（推荐用 pyenv 或 brew install python@3.13）
   ```
2. **启动**
   ```bash
   ./config/start.sh
   ```
   `start.sh` 在 macOS 上的 `uname` 分支会提示 `brew install ffmpeg`。
3. **打包为 .app**：按 `docs/BUILD.md` 的 py2app 流程
   （`py2applet --make-setup src/app_launcher.py` → 编辑 `setup.py` 排除 `win32com/pywin32` →
   `python setup.py py2app`）。注意 py2app **必须在 macOS 机器上执行**。
4. **克隆**：同 Linux，依赖 CUDA，macOS 无 N 卡时不可用；主线功能正常。

---

## 4. 无 NVIDIA GPU（AMD / Intel / 纯 CPU）

**主线自动降级 CPU，无需任何配置**：

- 视频合成、Edge TTS 配音、`faster-whisper` 本地字幕对齐走 CPU；
- `src/gpu_setup.py:detect_hardware_capable()` 用 `nvidia-smi` 判定 N 卡，
  **不依赖 torch**，无 GPU 机器安全返回 `(False, ...)`，不会崩溃；
- 克隆（GPT-SoVITS V5）在无 N 卡时由 `check_dependency_gptsovits()` 门禁自动禁用，前端入口灰掉。

**克隆降级替代方案**：无 N 卡时创建克隆音色请改用 **Edge TTS** 的预设音色（无需本地模型）。

**强制 CPU 变体（可选）**：构建无依赖版 / 明确声明环境时，可设
```bash
export APP_VARIANT=cpu
```
（`variant.txt` 为构建变体标记，已被 `.gitignore` 排除，属临时状态，不影响源码可移植性。）

**torch / onnxruntime 跨平台说明**（重要，勿改默认）：
- `venv_gptsovits` 内是 `torch 2.11.0+cu128`（实测 `torch.cuda.is_available()` 为 True），
  V5 推理依赖它，**保持不动**以保证当前 Windows + N 卡开发环境可用；
- 无 N 卡机器若要在该 venv 内跑（一般没必要，因为主线不依赖 torch），可改装 CPU / ROCm 版：
  ```bash
  pip install torch==2.11.0+cpu torchaudio==2.11.0+cpu --index-url https://download.pytorch.org/whl/cpu
  pip install onnxruntime==1.27.0   # 非 -gpu
  # AMD 卡：按 config/requirements-gptsovits-rocm.txt 的说明装 ROCm 版 torch
  ```
  该改动**仅本机生效**（tts_poc/ 已 gitignore），不会污染仓库默认依赖。

---

## 5. 模型权重分发（`tts_poc/GPT-SoVITS` + `venv_gptsovits`）

`tts_poc/`（含 `GPT-SoVITS` 仓库、V5 权重、`venv_gptsovits`，以及 `Seed-VC` 源码）
被 `.gitignore` 排除，**不进 GitHub**。分发方式二选一：

1. **整体拷贝**：把 `tts_poc/` 目录从开发机直接拷到目标机的项目根下（保持
   `tts_poc/GPT-SoVITS/GPT_SoVITS/pretrained_models/` 权重齐全：`s1v3.ckpt`、
   `gsv-v5-pretrained/s2Gv5turbo.pth`、`gsv-v5-pretrained/vocoder.pth`、
   `chinese-hubert-base`、`chinese-roberta-wwm-ext-large`）；
2. **下载脚本**：提供一个从对象存储 / HuggingFace 拉取权重的脚本（本仓库未内置，按需自行补充）。

> 仅当目标机是 Windows + N 卡且需要克隆时才必须分发 `tts_poc/`；单纯跑主线（Linux/macOS/无 GPU）
> 不需要它。

---

## 6. `.env` 处理

- **切勿提交真实 Key**：`.env` 已被 `.gitignore` 排除（第 9 行）；`.env` 含 `TOOLBOX_API_KEY` 等密钥。
- **生成方式**：从模板复制后填写
  ```bash
  cp config/.env.example .env
  # 编辑 .env，填入真实 API Key / 地址
  ```
- 程序启动时自动加载项目根 `.env`（开发态）或 exe 同目录 `.env`（打包态）。
- 提交时只保留 `config/.env.example`（**不含真实值**）。

---

## 7. 传 GitHub 前检查清单

> 由质量门神（quality-gate）逐项核验；本清单覆盖“可干净推送”的硬性要求。

- [ ] `.gitignore` 已排除：`.env`、`*.env`、`runtime/`、`tts_poc/`、`audio_assets/`、
      `training_assets/`、`test_inputs/`、`video-dubbing/`、`app_data/`、`output/`、
      `.venv/`、`hardware_profile.json`、`runtime_profile.json`、`variant.txt`、`bin/`。
      （均已确认在 `.gitignore` 中。）
- [ ] `git status` 不应列出：`.env`、`.venv/`、`venv_cosyvoice/`、`runtime/`、`tts_poc/`、
      `src/hardware_profile.json`、`app_data/` 等。
- [ ] 源码中**无 `C:\Users\12992` 字面量**（`toolbox.py` 字体已改为 `WINDIR` 推导；
      `src/hardware_profile.json` 已删除；如仍有 Windows 候选路径必须位于 `os.name=='nt'` 守卫内）。
- [ ] 依赖跨平台：根 `requirements.txt` 的 `pywin32` 已加 `; platform_system == "Windows"`；
      `config/requirements.txt` 已带平台标记。`tts_poc/requirements.txt` 的 `pynini`
      已从本地 wheel 改为 PyPI 包名（该文件被 gitignore，本地生效）。
- [ ] 启动脚本：`config/start.bat`（Windows 自愈）与 `config/start.sh`（Linux/macOS 等价，已设可执行位）
      均已就位；`*.sh` / `*.bat` 行尾由 `.gitattributes` 强制（LF / CRLF）。
- [ ] 克隆解释器解析：`multi_tts_voice.py` 与 `gpu_setup.py` 已支持 `Scripts/python.exe` →
      `bin/python` → `sys.executable` 回退，Linux/macOS 不再因“找不到 .exe”崩溃。
- [ ] `config/.env.example` 已包含所需变量且**无真实密钥**；真实 `.env` 未被跟踪。
- [ ] 文档：`docs/PORTABILITY.md`（本文件）与 `docs/BUILD.md` 内容一致、无过期路径。

---

## 8. 已知残留 / 局限（诚实记录）

- `tts_poc/`（含 `GPT-SoVITS` 权重、`venv_gptsovits`、`Seed-VC`）被 gitignore，
  **不会进 GitHub**；目标机需按第 5 节自行拷贝或重建。
- **2026-11-16 起 CosyVoice3 已整体移除**：`tts_poc/models/CosyVoice3-0.5B`（9.1GB）、
  `tts_poc/CosyVoice` 仓库、`tts_poc/venv_cosyvoice`、`cosyvoice3_worker.py`、
  `requirements-cosyvoice-rocm.txt` 与 `tts_poc/cosyvoice_poc.py` / `requirements.txt` 均已删除。
- **由此产生的连带缺口（诚实记录）**：AI 唱歌（Seed-VC）、人声/伴奏分离（demucs）、
  音高提取（RMVPE）原先都跑在 `venv_cosyvoice` 里，现在需要重建独立环境
  （`SINGING_VC_PYTHON` / `tts_poc/venv_seed_vc`）才能恢复，页面会如实显示不可用。
- `app_data/hardware_profile.json`（运行时画像）内含探测到的 `ffmpeg_path` 绝对路径，
  但位于 `app_data/`（已 gitignore），**不会提交**；源码逻辑优先返回 PATH 裸命令名，不再主动落盘绝对路径。
- 语音克隆（GPT-SoVITS V5）**硬性依赖 CUDA**，Linux/macOS/无 N 卡机器上不可用，
  属设计预期，由门禁自动禁用，不影响主线。
- `runtime/python/` 为 Windows PE 解释器，仅 Windows 可用；Linux/macOS 自愈逻辑回退系统 `python3`。

## 9. 两机协作（桌面 16GB + 笔记本 8GB）

开发机是台式（RX 9070 XT 16GB），另一台是笔记本（RTX 5060 8GB）。两台机器
**共用同一个仓库、同一条 main 分支**，差异只落在「环境」上，因此不引入分支、
也不新建仓库——分支不携带被 gitignore 的目录，建第二份仓库只会让 40+ 个共享文件
长期分叉。

### 9.1 什么进 git，什么不进

进入版本控制（轻量、可复现）：

```
videogen_poc/README.md              环境说明
videogen_poc/download_weights.py    权重下载（ModelScope，断点续传）
videogen_poc/run_poc.py             POC 直跑脚本
videogen_poc/workflows/*.json       已验证的 API 格式工作流
```

被 gitignore（重、机器相关，共约 50GB+）：

```
videogen_poc/ComfyUI/      源码（按 README 克隆或解压）
videogen_poc/venv_comfy/   推理 venv（Python 3.12 + torch cu128/rocm）
videogen_poc/models/       权重 ~47.4GB
videogen_poc/output/       产物
tts_poc/                   克隆引擎的 venv + 权重
.venv/                     主流程 venv
```

原则：**代码走 git，环境走脚本 + 一次性拷贝**。不要把权重塞进仓库或 Release
（GitHub 单文件上限 100MB，LFS 也有配额），也没必要——`download_weights.py`
已经是可断点续传的幂等脚本。

### 9.2 两台机器各自能跑什么

| 功能 | 台式 16GB | 笔记本 8GB |
|---|---|---|
| 图片视频合成、Edge TTS、字幕对齐、音频转换 | 可以 | 可以 |
| 生图（MOSS-Image，峰值约 4GB） | 可以 | 可以（慢） |
| 本地语音克隆（GPT-SoVITS V5，约 4.5GB） | 可以 | 可以（慢） |
| **MiniMax H3 视频生成（full 档）** | **可以** | **不行** |
| MiniMax H3 视频生成（lowvram8g 档） | 可以（无需切换） | **可以 · 已实测 PASS**（无声 / 480p / 5s，8.9 分钟/条） |

H3 官方 INT8 档在台式上就要 ~16GB 显存（DiT 全载约 20GB，靠 ComfyUI 动态卸载）+ 35GB
内存，8GB 显存的笔记本塞不进这套权重。笔记本改走 **`VIDEOGEN_PROFILE=lowvram8g`**：
W4A8 剪枝 DiT（11.68GB）+ Qwen3-VL-4B INT4（2.62GB）+ ClipProj 投影（0.47GB）
+ int8 视频 VAE（2.62GB），必需权重约 17.4GB；文本编码器显存 15.7GB → 约 4.5GB。
档位定义在 `config/videogen_profiles.json`，`full` 档行为与引入档位前完全一致
（7 组参数/工作流用例做过逐节点比对，零回归）。

代价要写清楚：**默认无音轨**（8GB 档摘掉音频 VAE / VAEDecodeAudio）、分辨率上限
768×448、时长上限 124 帧（约 5 秒）、步数上限 8、长中文提示词理解略降。
本机系统内存只有 31GB（实测空闲约 11GB），是比显存更紧的瓶颈，
建议先把页面文件调到 32–48GB 并关掉浏览器等占内存程序。

`videogen_client.check_ready()` 按当前档位校验权重清单；缺文件时给出明确原因并禁用
按钮，不会崩溃。`/api/videogen/status` 下发的 `limits`（含 profile、resolutions、
durations、step_options、audio）驱动 `/videogen` 页选项，页面不含任何机器硬编码。

### 9.3 笔记本跑 H3 的四条路

1. **本机 lowvram8g 档**（**2026-11-12 端到端实测 PASS**）：`.env` 设 `VIDEOGEN_PROFILE=lowvram8g`，
   跑 `.venv\Scripts\python.exe videogen_poc\download_weights.py --profile lowvram8g --workers 32`
   下 5 个必需权重（17.4GB 主权重 + 1.8GB Turbo LoRA，实测 34 分钟，支持断点续传），
   再按 README 第七节建 venv + ComfyUI-ClipProj。
   实测：RTX 5060 8GB 上 576×320 / 73 帧 / 8 步一条 **534 秒**，产物 207KB、无音轨；
   S1 服务探活与 S2 出片均通过，S3 页面端到端未测。
2. **不装，台式跑**（零成本）：把上面那项设回 `full`，出片时切到台式。
3. **远程调用台式 ComfyUI**（推荐但尚未实现）：`videogen_client` 目前把
   `base_url` 写死为 `127.0.0.1:<port>`；加一个 `VIDEOGEN_HOST` 环境变量指向台式
   即可让笔记本做薄客户端，笔记本侧不装任何权重。占用的是台式 GPU。
4. **更激进的 GGUF Q2_K/Q3_K**（备选）：有实测报告指出 H3 的 GGUF 分块在
   hidden size 2688 上会退化、每步需反量化，Q4_K_M 反而慢于 INT8 ConvRot；
   不建议作为首选，只在 lowvram8g 档仍 OOM 时再试。

### 9.4 日常 git 流

```bash
# 任一台，开工前
git pull
# 收工：显式暂存目标文件，推送前做一次密钥扫描
git add <本次改动的文件>
git commit -m "..."
git push
```

因为重资产都被 gitignore，任一台机器上都不会误提交 50GB 环境；
唯一要注意的是**首次在新机器上拉代码后，`videogen_poc/` 只有几个轻量文件**，
需要照 `videogen_poc/README.md` 补齐 ComfyUI / venv / 权重；
`config/videogen_profiles.json` 是两端共享的档位定义，改它等于改两台机器的行为。

> `variant.txt` / `APP_VARIANT=cpu` 是**打包时的构建变体**标记（见第 4 节），
> 与「两台开发机」无关，不要用它来区分台式/笔记本。
