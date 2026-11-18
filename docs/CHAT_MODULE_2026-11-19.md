# AI 对话模块（chat-first 首页，2026-11-17 ~ 11-19）

## 问题与结果

工具箱的功能入口分散在各个页面，8GB 显卡上 GPT-SoVITS（~4.5GB）、Qwen3-ASR（~3.5GB）、
Ollama 9B（6.55GB）还会互相挤爆显存。结果：根路径换成对话页，用户用一句话说需求，
本地模型判断该调用哪个工具并直接建任务；显存腾空有统一入口；对话轮次在队列里可插队。

- **双档模型**（2026-11-17 拍板）：Router（`qwen35-08b-daxiaojie-v3`，用户微调）跑
  **CPU**（num_gpu=0，零显存）把自然语言转成工具调用；Composer（`qwen3.5:9b-q4_K_M`）
  跑 **GPU**，只在「一句话成片」等长文编排时加载，用完即卸。
- **纯聊天守卫**（2026-11-18 补）：问候/致谢/能力介绍类消息在进 Router 前就地回复，
  不建任务。起因是实测「你好，用一句话介绍你能做什么」被 0.8B 误路由成 plan_video
  建成片任务——Router 对「一句话」这类工具名字眼高度敏感。
- **GPU 腾空编排**：加载占显存的大模型前按「代价最小的先停」顺序请出常驻者
  （先卸 Ollama → 再卸 TTS 模型保留 worker → 最后停 ASR/生成器）。
- **队列优先级**：对话轮次等交互任务用高优先级插到「下一个」，执行中任务永不打断。

## 操作位置

- `src/chat_agent.py`：编排层。会话存储（`app_data/chat_sessions/`，只留最近 12 轮）、
  路由（模型 → 失败/超时/解析失败三路降级到规则匹配）、工具注册表与执行。
  路由协议沿用 POC 验证过的单行 JSON（45 条用例解析失败 0 次）。
  **防编造闸门**（2026-11-19）：①成片主题必须在用户原话里找到相邻双字依据
  （`_theme_supported_by_text`），否则转追问——0.8B 在「帮我做个视频」这类裸意图下
  实测会捏造主题「个人成长」直接建任务；②`_collect_files` 只保留磁盘上真实存在的
  文件——实测「转换一下音频格式」被填了幻觉文件名建了注定失败的任务。
- `src/chat_api.py`：HTTP Blueprint，依赖注入。返回契约冻结：200 终态本身；
  202 同形状超集 + `task_id`，前端自行 `fetch` → `TaskResume.watch`。
- `src/chat_gpu.py`：Ollama 模型生命周期与显存探测（主进程不 import torch；
  NVIDIA→AMD→none 三路降级，探测失败返回 `backend="none"` 绝不抛）。
- `src/gpu_headroom.py`：`ensure_gpu_headroom(reason, need_gb)`，状态查询失败按
  「可能已加载」处理（fail-closed）。
- `src/task_queue.py` + `tests/test_queue_priority.py`：优先级插队，相同优先级稳定 FIFO。
- `src/gpu_arbiter.py`：跨进程 GPU 文件锁并发语义重写（锁外等待防自死锁、真重入计数）。
- `src/qwen_asr_server.py` + `src/audio_transcriber.py`：ASR 常驻服务加 `/shutdown`
  显存释放端点，供腾空使用（不用干等 900s 空闲自杀）。
- `src/topic_video.py`：模型名唯一事实来源改为 `chat_gpu`，对话与成片共用同一对模型。
- `static/chat.html` / `static/chat.js`：对话前端（任务卡、运行状态面板、输入法 Enter、
  发送期间禁用新会话）。`src/web_server.py`：根路径 chat-first，`/favicon.ico` 落地。

## 验证（2026-11-19，内置浏览器 GUI 实测）

- 首页加载、侧栏导航跳转、运行状态面板（显存 7.7/8.0GB、档位 8g、队列状态）。
- 对话全链路：发消息 → 「正在理解…」→ 任务卡；发送期间新会话/发送按钮禁用；
  任务失败（配图不足）信息在对话与 `/queue` 两处清晰回显——**对话→建任务→队列→
  失败反馈端到端打通**。Ollama 冷启动时上述流程即真实发生（Router 0.8B @ CPU）。
- 「新会话」重置正常；CosyVoice 移除后在 TTS 页只剩 Edge TTS + GPT-SoVITS 两组音色。
- 单元测试：`tests/test_chat_routing.py` 13 项（纯聊天守卫、防编造闸门、文件存在性
  过滤、execute(chat) 不产生任务）；全套 277+ 通过（详见 git 记录）。
- **需求模糊 → 追问（2026-11-19 真机实测，Ollama 在线）**：「帮我处理一下这个」→
  Router 规范追问要文件/主题/描述；「帮我唱歌」→ 引导到唱歌页（PENDING_TOOLS）；
  「帮我做个视频」→ 修复前被编造主题建成片任务，修复后追问主题；「转换一下音频
  格式」→ 修复前幻觉文件名建注定失败的任务，修复后追问文件；回归后队列 0 任务。
- 已知工具侧记录：本次 GUI 测试中内建浏览器的合成鼠标/键盘事件投递在中途失效
  （同一元素两种点击路径均失效，直接访问与 CDP 级操作正常），属测试环境问题而非
  页面缺陷——侧栏为纯 `<a href>`，无 preventDefault 拦截，几何与 inert 状态均正常。
  受影响测试点改用 goto + 只读 DOM 完成。

## 边界与后续

- `singing / voice_manage / chain / video_from_material` 是引导页面的 PENDING_TOOLS：
  对话里给出到达路径，不在对话内传文件。
- `confirm` 执行档已预留（契约含 confirm），MVP 走 task + 可取消。
