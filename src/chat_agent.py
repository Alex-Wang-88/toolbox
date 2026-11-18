# -*- coding: utf-8 -*-
"""AI 对话的编排层：会话、意图路由、工具注册与执行。

双档模型（用户 2026-11-17 拍板）：
- **Router**：``qwen35-08b-daxiaojie-v3`` 跑 **CPU**（num_gpu=0，零显存），负责把自然语言
  转成工具调用。路由阶段不入队、不碰 GPU，硬超时 2s，超时降级规则匹配。
  （2026-11-18 起：原 ``qwen35-08b-base`` 已清理，改用保留权重重建的同尺寸模型）
- **Composer**：``qwen3.5:9b-q4_K_M`` 跑 **GPU**，只在「一句话成片」这类需要长文
  编排时使用，用完即卸。

路由协议沿用 ``scripts/poc_agent_router_test.py`` 验证过的单行 JSON：
``{"tool": "...", "params": {...}, "reply": "...", "followup": [...]}``
——45 条用例实测解析失败 0 次，比原生 function calling 更省 token 也更可控。

纯聊天/能力介绍类消息在进 Router 前就地接住（``_SMALLTALK_RULES``，2026-11-18）：
不建任务、不依赖 Router 健康，Router 离线时照样能答「你能做什么」。

执行分三档（``kind``）：
- ``reply``  纯聊天 / clarify / reject：同步返回，不产生任务
- ``task``   直接执行：建任务条目 + 入队，前端拿 task_id 看进度
- ``confirm`` 需用户确认（预留；MVP 走 task + 可取消）
"""
from __future__ import annotations

import json
import os
import re
import time
import uuid

import chat_gpu
import gpu_headroom

try:
    from paths import DATA_ROOT
except Exception:  # pragma: no cover
    DATA_ROOT = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "app_data")

SESSIONS_DIR = os.path.join(DATA_ROOT, "chat_sessions")

# 0.8B CPU 冷加载 + 生成一行 JSON 通常 3-10s；2.5s 会把绝大多数轮次误判成超时。
ROUTER_TIMEOUT = float(os.getenv("TOOLBOX_CHAT_ROUTER_TIMEOUT", "15"))
MAX_TURNS_KEPT = int(os.getenv("TOOLBOX_CHAT_HISTORY_TURNS", "12"))

# ---------------------------------------------------------------------------
# 路由提示词：从 POC 的加固版搬来（45 条用例上调过），补 4 个工具
# ---------------------------------------------------------------------------
ROUTER_SPEC = """\
你是「音视频工具箱」的入口助手。用户用自然语言提需求，可能带附件。你要判断该调用哪个工具，并从对话里抽取参数。

## 可用工具
- video_from_material  素材转讲解视频：把图片/PDF/PPT/Word等素材变成带配音和字幕的讲解视频。参数: files(素材文件列表), voice(音色,可选), speed(语速倍率,可选)
- plan_video  一句话成片：给一个主题，自动搜资料搜图并编排逐页讲解视频。参数: theme(主题), pages(页数3-6,可选)
- imagegen  AI生图：按文字描述生成图片。参数: prompt
- videogen  AI视频生成：按文字描述或单张首帧图片生成视频片段。参数: prompt, image(可选首帧)
- tts  语音合成：把一段文字读出来生成音频。参数: text(要读的文字), voice(音色,可选), speed(语速倍率,可选)
- singing  AI唱歌：把一首歌换成本地音色演唱，输入必须是歌曲音频。参数: song(歌曲文件), voice(音色,可选)
- audio_convert  音频格式转换：WAV/MP3/FLAC/M4A/AAC/OGG/Opus互转，支持NCM解码。参数: files(音频列表), format(目标格式)
- voice_manage  音色管理：上传参考音频创建克隆音色，或查看已有音色。参数: action(create|list), ref_audio(参考音频), name(新音色名)
- transcribe  音频转文稿：把录音等音频文件识别成文字稿。参数: file
- cutout  抠图：去掉图片背景，输出透明底图片。参数: file, model(可选 birefnet|isnet|u2net)
- chain  视频链式续写：把多段视频按首尾帧拼接成长镜头。参数: videos(视频列表)
- queue_status  查看任务队列和生成进度。参数: 无
- cancel_task  取消排队中或执行中的任务。参数: task_id
- clarify  信息不足，需要向用户追问。参数: question(追问内容)
- reject  请求超出本工具箱能力。参数: reason

## 判断要点（必须遵守）
1. params 只能填用户明确说出的信息。严禁编造：没有提到的文件名不要写、用户没指定的音色不要填、用户说的话里没有的数字不要猜。
2. 需要输入文件但用户没给（如唱歌没给歌曲文件、创建音色没给参考音频）→ 用 clarify 一次问清最关键的一项。
3. 用户的输入不是「让工具箱做一件事」时——闲聊、提问、写文章、查资料、订票——一律 reject，哪怕你能回答。
4. 要朗读/生成的文字内容只取用户明确引用的部分，不要把用户的指令句混进 text/prompt。
5. 多个需求时，只输出第一个工具，其余放进 followup 字段。

## 输出
只输出一行JSON，禁止解释、禁止markdown代码块：
{"tool": "工具名", "params": {...}}
可选附加字段: followup(后续步骤数组), reply(简短回应用户)
"""

# 工具注册表：name -> {description, needs_file, mode, reply_only}
TOOLS = {
    "video_from_material": {"desc": "素材转讲解视频", "needs_file": True, "mode": "video"},
    "plan_video": {"desc": "一句话成片", "needs_file": False, "mode": "video"},
    "imagegen": {"desc": "AI 生图", "needs_file": False, "mode": "imagegen"},
    "videogen": {"desc": "AI 视频生成", "needs_file": False, "mode": "videogen"},
    "tts": {"desc": "语音合成", "needs_file": False, "mode": "video"},
    "singing": {"desc": "AI 唱歌", "needs_file": True, "mode": "video"},
    "audio_convert": {"desc": "音频格式转换", "needs_file": True, "mode": "video"},
    "voice_manage": {"desc": "音色管理", "needs_file": True, "mode": "video"},
    "transcribe": {"desc": "音频转文稿", "needs_file": True, "mode": "video"},
    "cutout": {"desc": "抠图", "needs_file": True, "mode": "video"},
    "chain": {"desc": "视频链式续写", "needs_file": True, "mode": "video"},
    "queue_status": {"desc": "查看队列", "needs_file": False, "mode": None},
    "cancel_task": {"desc": "取消任务", "needs_file": False, "mode": None},
    "clarify": {"desc": "追问", "needs_file": False, "mode": None, "reply_only": True},
    "reject": {"desc": "超出能力", "needs_file": False, "mode": None, "reply_only": True},
}

# 未接通的工具：先给到达路径，不让路由崩掉
PENDING_TOOLS = {
    "singing": ("/singing", "AI 唱歌"),
    "voice_manage": ("/tts#advanced/voice", "音色管理"),
    "chain": ("/queue", "视频链式续写"),
    "video_from_material": ("/materials", "素材转视频"),
}

# ---------------------------------------------------------------------------
# 纯聊天守卫：在进 Router 之前就地接住问候/致谢/能力介绍类消息。
# 为什么放在模型之前：0.8B Router 对「一句话」「介绍」这类词高度敏感，
# 实测「你好，用一句话介绍你能做什么」会被路由成 plan_video 建成片任务，
# 而这类消息的正确行为是直接回答，不产生任何任务。
# 规则必须窄：问候/致谢整句锚定；能力问题必须同时出现第二人称与能力词；
# 不设「介绍你」类规则，避免误伤「生成一个介绍你自己的视频」这种真任务。
# ---------------------------------------------------------------------------
_CAPABILITIES_REPLY = (
    "我是本地创作工作台的入口助手。我能做的是：素材转视频、一句话成片、AI 生图、"
    "AI 视频生成、语音合成、AI 唱歌、音频转换、抠图、音频转文稿，也能随时帮你查任务进度。\n\n"
    "用一句话说需求就行，比如「帮我做一个介绍张仲景的视频」。"
)
_SMALLTALK_RULES = [
    (re.compile(r"(你|您)(是谁|能(做|干)(什么|啥)|会(做|干)(什么|啥)|能帮我做什么"
                r"|有什么(功能|能力|本事)|有(哪些)(功能|能力|本事))"),
     _CAPABILITIES_REPLY),
    (re.compile(r"^(你好|您好|hello|hi|嗨|哈喽|在吗|在不在|早上好|下午好|晚上好)"
                r"[呀啊哈哇哦,，。!！~? ]*$"),
     "你好！用一句话说说你想做什么，我来调用对应的功能。"),
    (re.compile(r"^(谢谢|多谢|感谢|辛苦了?)[呀啊哈哇哦啦了,，。!！~ ]*$"),
     "不客气，随时找我。"),
    (re.compile(r"^(再见|拜拜|晚安|回见)[呀啊哈哇哦啦了,，。!！~ ]*$"),
     "再见，任务会继续在后台跑，随时回来看进度。"),
]
_SMALLTALK_MAX_LEN = 120  # 超长输入视为正经需求，不再做闲聊判断


def _smalltalk_reply(text: str) -> str | None:
    stripped = (text or "").strip()
    if not stripped or len(stripped) > _SMALLTALK_MAX_LEN:
        return None
    for pattern, reply in _SMALLTALK_RULES:
        if pattern.search(stripped):
            return reply
    return None

_state: dict = {}


# --------------------------------------------------------------------------- 基础设施
def configure(*, tasks, enqueue_task, task_queue, update_progress,
              assert_not_cancelled, static_dir, upload_folder):
    _state.update(tasks=tasks, enqueue_task=enqueue_task, task_queue=task_queue,
                  update_progress=update_progress, assert_not_cancelled=assert_not_cancelled,
                  static_dir=static_dir, upload_folder=upload_folder)
    os.makedirs(SESSIONS_DIR, exist_ok=True)


def _tasks():
    return _state["tasks"]


def _new_id(prefix: str) -> str:
    return f"{prefix}_{uuid.uuid4().hex[:12]}"


# --------------------------------------------------------------------------- 会话
def new_session() -> dict:
    session = {"id": _new_id("conv"), "messages": [], "created_at": time.time()}
    _save_session(session)
    return session


def load_session(conversation_id: str) -> dict | None:
    path = os.path.join(SESSIONS_DIR, f"{conversation_id}.json")
    if not os.path.isfile(path):
        return None
    try:
        with open(path, "r", encoding="utf-8") as handle:
            return json.load(handle)
    except Exception:
        return None


def _save_session(session: dict) -> None:
    try:
        os.makedirs(SESSIONS_DIR, exist_ok=True)
        path = os.path.join(SESSIONS_DIR, f"{session['id']}.json")
        with open(path, "w", encoding="utf-8") as handle:
            json.dump(session, handle, ensure_ascii=False, indent=1)
    except Exception as exc:
        print(f"[WARN] 保存会话失败: {exc}")


def append_message(session: dict, role: str, text: str, extra: dict | None = None) -> None:
    message = {"role": role, "text": text, "at": time.time()}
    if extra:
        message.update(extra)
    session["messages"].append(message)
    # 只保留最近 N 轮（user+assistant 各算一条）
    limit = MAX_TURNS_KEPT * 2
    if len(session["messages"]) > limit:
        session["messages"] = session["messages"][-limit:]
    _save_session(session)


# --------------------------------------------------------------------------- 路由
_FALLBACK_RULES = [
    (re.compile(r"(队列|进度|排队|跑到哪)"), "queue_status", {}),
    (re.compile(r"(取消|停掉|终止).*(任务)"), "cancel_task", {}),
    (re.compile(r"(生成|画|来).*(图|图片|插画)"), "imagegen", {}),
    (re.compile(r"(转|换).*(格式)"), "audio_convert", {}),
]


def _theme_supported_by_text(theme: str, text: str) -> bool:
    """成片主题必须能在用户原话里找到字面依据（相邻双字出现其一）。

    为什么用双字包含而不是语义判断：主进程没有轻量嵌入模型可用，而 0.8B Router
    在裸意图下会编造参数——规范禁止也没拦住（实测「帮我做个视频」被填了
    「个人成长」直接建任务），服务端只能做确定性校验。概括式改写（「唐朝」→
    「大唐盛世」）会被判为不符而追问一轮，这比白烧一次搜素材+9B 编排的
    真机管线便宜得多。
    """
    t = re.sub(r"\s", "", str(theme or ""))
    src = re.sub(r"\s", "", str(text or ""))
    if not t:
        return False
    if len(t) < 2:
        return t in src
    return any(t[i:i + 2] in src for i in range(len(t) - 1))


def route(text: str, attachments: list) -> dict:
    """0.8B @ CPU 路由。超时/失败降级到规则匹配，绝不阻塞。"""
    # 纯聊天/能力介绍不进 Router，也不依赖 Router 健康（离线时照样能答「你能做什么」）
    if not attachments:
        smalltalk = _smalltalk_reply(text)
        if smalltalk:
            return {"tool": "chat", "params": {"text": smalltalk}, "reply": smalltalk,
                    "followup": [], "warnings": []}

    health = chat_gpu.health()
    if not health.get("router_ready"):
        return _rule_route(text, ["路由模型未就绪，已用规则匹配"])

    user_text = text
    if attachments:
        names = "、".join(a.get("name") or a.get("file", "") for a in attachments)
        user_text = f"{text}\n\n【用户已附加文件】{names}"

    messages = [
        {"role": "system", "content": ROUTER_SPEC},
        {"role": "user", "content": user_text},
    ]
    try:
        result = chat_gpu.chat_stream(
            chat_gpu.ROUTER_MODEL, messages,
            num_gpu=0, keep_alive=chat_gpu.keep_alive_for("router"),
            # 与 POC 一致：think=false + 限长，避免 base 模型把 token 全花在思考上。
            think=False,
            options={"temperature": 0.1, "num_ctx": 2048, "num_predict": 256},
            timeout=ROUTER_TIMEOUT,
            total_timeout=ROUTER_TIMEOUT,
        )
    except Exception as exc:
        return _rule_route(text, [f"路由模型不可用（{exc}），已用规则匹配"])

    parsed = _parse_route(result.get("content") or "")
    if not parsed:
        return _rule_route(text, ["路由输出无法解析，已用规则匹配"])
    # 成片主题防编造闸门（见 _theme_supported_by_text）：不符 → 转为追问
    if parsed["tool"] == "plan_video":
        theme = str(parsed["params"].get("theme") or "").strip()
        if not _theme_supported_by_text(theme, text):
            return {"tool": "clarify",
                    "params": {"question": "想做什么主题的片子？比如「介绍故宫」。"},
                    "reply": "", "followup": [],
                    "warnings": ["主题与原话不符，已转为追问"]}
    return parsed


def _parse_route(raw: str) -> dict | None:
    try:
        from topic_video import extract_json
        data = extract_json(raw)
    except Exception:
        data = None
    if not data or not isinstance(data, dict):
        return None
    tool = str(data.get("tool") or "").strip()
    if tool not in TOOLS:
        return None
    params = data.get("params")
    if not isinstance(params, dict):
        params = {}
    followup = data.get("followup")
    return {
        "tool": tool,
        "params": params,
        "reply": str(data.get("reply") or "").strip(),
        "followup": followup if isinstance(followup, list) else [],
        "warnings": [],
    }


def _rule_route(text: str, warnings: list) -> dict:
    for pattern, tool, params in _FALLBACK_RULES:
        if pattern.search(text):
            return {"tool": tool, "params": params, "reply": "", "followup": [],
                    "warnings": warnings}
    return {"tool": "clarify", "params": {"question": "请再说清楚一点：你想让我做哪件事？"},
            "reply": "", "followup": [], "warnings": warnings}


# --------------------------------------------------------------------------- 工具执行
def execute(tool: str, params: dict, session: dict, attachments: list) -> dict:
    """执行工具。返回 ``{kind, text, task_id?, tool_calls}``。

    **绝不回调自身 HTTP**：所有 submit 走本地函数，否则单线程队列会自死锁。
    """
    if tool == "chat":
        # 纯聊天守卫的就地回复（见 _SMALLTALK_RULES）：不建任务、不查文件
        return {"kind": "reply", "text": str(params.get("text") or "")}
    if tool == "clarify":
        question = str(params.get("question") or "需要你补充一点信息。").strip()
        return {"kind": "reply", "text": question}
    if tool == "reject":
        reason = str(params.get("reason") or "").strip()
        text = "这件事我这边做不了。"
        if reason:
            text += f"\n\n（{reason}）"
        text += "\n\n我能做的是：素材转视频、一句话成片、生图、视频生成、配音、唱歌、音频转换、抠图、音频转文稿。"
        return {"kind": "reply", "text": text}
    if tool == "queue_status":
        return {"kind": "reply", "text": _queue_summary()}
    if tool == "cancel_task":
        return {"kind": "reply", "text": _cancel_task(str(params.get("task_id") or ""))}
    if tool in PENDING_TOOLS:
        page, label = PENDING_TOOLS[tool]
        return {"kind": "reply",
                "text": f"「{label}」还需要在专用页面里完成（要上传文件或调参数）。\n\n[打开{label}]({page})"}

    handler = _HANDLERS.get(tool)
    if handler is None:
        return {"kind": "reply", "text": "这个功能还没接上，你可以先在左侧功能区操作。"}

    # 需要文件但没给 → 追问
    meta = TOOLS.get(tool) or {}
    if meta.get("needs_file") and not _collect_files(params, attachments):
        return {"kind": "reply",
                "text": "还需要你提供文件（可以直接把文件拖进对话框，或点输入框旁的回形针）。"}

    merged = dict(params)
    if attachments and not merged.get("files"):
        merged["files"] = [a.get("file") for a in attachments if a.get("file")]
    try:
        return handler(merged, session, attachments)
    except Exception as exc:
        return {"kind": "reply", "text": f"执行失败：{exc}"}


def _collect_files(params: dict, attachments: list) -> list:
    files = []
    for key in ("files", "file", "song", "ref_audio", "image", "videos"):
        value = params.get(key)
        if isinstance(value, list):
            files.extend([v for v in value if v])
        elif value:
            files.append(value)
    files.extend([a.get("file") for a in attachments if a.get("file")])
    # 防幻觉：只保留磁盘上真实存在的文件。0.8B 在用户没给文件时会编造文件名
    # （实测「转换一下音频格式」被填了幻觉路径直接建任务，任务注定失败）；
    # 聊天上传的附件是 abspath 且真实存在（见 chat_api.chat_upload），不会被误滤。
    real = []
    for item in files:
        try:
            if item and os.path.isfile(item):
                real.append(item)
        except OSError:
            continue
    return real


def _queue_summary() -> str:
    snapshot = _state["task_queue"].snapshot()
    tasks = snapshot.get("tasks") or []
    active = next((t for t in tasks if t.get("task_id") == snapshot.get("active_task_id")), None)
    waiting = [t for t in tasks if t.get("status") == "pending"]
    lines = []
    if active:
        lines.append(f"正在执行：{active.get('title') or '任务'} · {active.get('message') or ''}")
    else:
        lines.append("当前没有正在执行的任务。")
    if waiting:
        lines.append(f"排队中：{len(waiting)} 项")
    if not lines:
        return "队列是空的。"
    return "\n".join(lines)


def _cancel_task(task_id: str) -> str:
    if not task_id:
        return "请告诉我要取消哪个任务（可以说任务标题，我先帮你找）。"
    if _state["task_queue"].cancel(task_id):
        return "已提交取消。正在执行的任务会在当前步骤结束后停下。"
    return "没找到可以取消的任务，可能已经结束了。"


# --------------------------------------------------------------------------- 各工具实现
def _submit(kind: str, title: str, page: str, mode: str | None, worker,
            args: tuple, session: dict, *, priority: int = 10) -> dict:
    """建任务条目并入队。返回 kind=task 的结果。"""
    task_id = _new_id("chat")
    tasks = _tasks()
    tasks[task_id] = {
        "status": "pending", "progress": 0, "message": "已加入队列",
        "stage": "queued", "indeterminate": True,
        "cancel_requested": False, "logs": [],
        "type": kind, "title": title, "page": page,
        "conversation_id": session["id"], "partial_text": "",
        # result 必须一开始就预置：前端 onDone 会直接读它重建卡片；
        # tool_calls 在 handle_message 里回填，保证刷新后卡片仍有来源信息。
        "result": {"conversation_id": session["id"], "kind": "task",
                   "text": "", "tool_calls": []},
    }
    _state["enqueue_task"](task_id, worker, args=(task_id,) + args,
                           kind=kind, title=title, page=page, mode=mode,
                           priority=priority)
    return {"kind": "task", "text": f"已开始：{title}", "task_id": task_id,
            "tool_calls": []}


def _progress(task_id: str):
    update = _state["update_progress"]

    def report(pct, message, stage=None):
        update(task_id, pct, message, stage=stage, log=True)
    return report


def _handle_tts(params: dict, session: dict, attachments: list) -> dict:
    text = str(params.get("text") or "").strip()
    if not text:
        return {"kind": "reply", "text": "要读哪段文字？把内容发给我就行。"}
    voice = str(params.get("voice") or "default")
    speed = float(params.get("speed") or 1.0)

    def worker(task_id):
        import web_server
        web_server._quick_generate_worker(task_id, text, voice, speed, 1.0, False, None)

    return _submit("tts", text[:32], "/tts", "video", worker, (),
                   session)


def _handle_imagegen(params: dict, session: dict, attachments: list) -> dict:
    prompt = str(params.get("prompt") or "").strip()
    if not prompt:
        return {"kind": "reply", "text": "想画什么？给我一个画面描述。"}

    def worker(task_id):
        import web_server
        from imagegen_client import imagegen_runner
        output_dir = os.path.join(web_server.get_output_folder(), "imagegen")
        os.makedirs(output_dir, exist_ok=True)
        web_server._imagegen_worker(task_id, {
            "prompt": prompt, "width": 1024, "height": 1024,
            "steps": 30, "guidance": 3.0, "seed": 42,
        }, output_dir)

    return _submit("imagegen", prompt[:32], "/imagegen", "imagegen", worker, (),
                   session)


def _handle_videogen(params: dict, session: dict, attachments: list) -> dict:
    prompt = str(params.get("prompt") or "").strip()
    if not prompt:
        return {"kind": "reply", "text": "想生成什么画面？给我一句描述。"}

    def worker(task_id):
        import web_server
        from videogen_client import clamp_params
        output_dir = os.path.join(web_server.get_output_folder(), "videogen")
        os.makedirs(output_dir, exist_ok=True)
        clamped, err = clamp_params({"prompt": prompt})
        if err:
            raise RuntimeError(err)
        web_server._videogen_worker(task_id, clamped, output_dir)

    return _submit("videogen", prompt[:32], "/videogen", "videogen", worker, (),
                   session)


def _handle_plan_video(params: dict, session: dict, attachments: list) -> dict:
    theme = str(params.get("theme") or "").strip()
    if not theme:
        return {"kind": "reply", "text": "想做什么主题的片子？比如「介绍故宫」。"}
    pages = params.get("pages")

    def worker(task_id):
        import topic_video
        import web_server
        from gpu_arbiter import gpu_arbiter
        report = _progress(task_id)
        # 编排阶段要给 9B 独占：run_topic_pipeline 内部是裸调 Ollama，不经过 arbiter，
        # 9873 训练服务持锁时再叠一个 9B 会直接 OOM。锁只包编排，不包视频生成——
        # run_video_generation 自己会取 arbiter，嵌套会踩「内层 release 放掉外层」。
        report(3, "等待 GPU（可能有本机训练或其他任务占用）...", stage="prepare")
        if not gpu_arbiter.acquire(block=True, timeout=120):
            raise RuntimeError("GPU 被占用（可能是本地训练服务），请稍后再试")
        try:
            # 9B 要 6.5GB，必须先把 TTS(4.5G)/ASR(3.5G)/生图/ComfyUI 请出去，否则必 OOM。
            # need_gb 给 7.0 是让 ensure 在腾空后回探测一次：腾不出来就别硬上，
            # 否则 Ollama 会自己 offload 到 CPU，速度掉到感人还不报错。
            report(5, "释放显存给编排模型...", stage="prepare")
            head = gpu_headroom.ensure_gpu_headroom("composer", need_gb=7.0,
                                                    include_chat=True,
                                                    extra_unloaders=True)
            # ensure_* 是 best-effort，腾不出来不抛；决策权在这里。不判 ok 的话
            # Ollama 会自己 offload 到 CPU（慢到不可用）或直接裸抛 OOM 英文错误。
            if not head.get("ok"):
                detail = "；".join(head.get("notes") or []) or "显存不足"
                raise RuntimeError(f"无法加载编排模型：{detail}，请等当前任务结束后重试")
            result = topic_video.run_topic_pipeline(
                theme, page_count=pages, progress=report,
                cancelled=lambda: _state["assert_not_cancelled"](task_id),
            )
            payload = result["generate_payload"]
            # keep_alive=0 是「请求返回后异步卸载」，这时 9B 可能还占着 6.5GB；
            # 紧接着 TTS 要拉 4.5GB，不等它真退出就会 OOM。
            report(90, "编排完成，等待编排模型释放显存...", stage="cleanup")
            chat_gpu.unload_all(gpu_only=True)
        finally:
            gpu_arbiter.release()

        report(92, "开始生成视频...", stage="video")
        web_server.run_video_generation(
            task_id, payload["image_items"], payload["subtitle_mode"],
            voice=payload.get("voice", "default"),
            manuscript_override=payload["manuscript"],
            speech_speed=payload.get("speech_speed", 1.0),
        )

    # 产物是视频，page 指向队列页——那里无状态也能看到进度与下载链接
    return _submit("topic_plan", f"一句话成片：{theme[:24]}", "/queue", "video",
                   worker, (), session)


def _handle_audio_convert(params: dict, session: dict, attachments: list) -> dict:
    files = _collect_files(params, attachments)
    fmt = str(params.get("format") or "wav").lower()

    def worker(task_id):
        import audio_converter
        import web_server
        report = _progress(task_id)
        out_dir = os.path.join(web_server.get_output_folder(), "audio_converter")
        os.makedirs(out_dir, exist_ok=True)
        report(10, "开始转换...", stage="convert")
        outputs = []
        for index, path in enumerate(files):
            target = os.path.join(out_dir, f"{os.path.splitext(os.path.basename(path))[0]}.{fmt}")
            audio_converter.convert_audio(path, target, target_format=fmt)
            outputs.append(target)
            report(10 + int(80 * (index + 1) / max(1, len(files))), "转换中...", stage="convert")
        result = _tasks()[task_id].get("result") or {}
        result["files"] = outputs
        _tasks()[task_id]["result"] = result

    return _submit("audio_conversion", f"转换 {len(files)} 个音频", "/audio-converter",
                   "video", worker, (), session)


def _handle_cutout(params: dict, session: dict, attachments: list) -> dict:
    files = _collect_files(params, attachments)
    model = str(params.get("model") or "birefnet")

    def worker(task_id):
        import image_cutout
        import web_server
        report = _progress(task_id)
        out_dir = os.path.join(web_server.get_output_folder(), "cutout")
        os.makedirs(out_dir, exist_ok=True)
        report(10, "开始抠图...", stage="cutout")
        outputs = image_cutout.cutout_paths(files, out_dir, model=model)
        report(95, "抠图完成", stage="cutout")
        result = _tasks()[task_id].get("result") or {}
        result["files"] = [str(p) for p in (outputs or [])]
        _tasks()[task_id]["result"] = result

    return _submit("cutout", f"抠图 {len(files)} 张", "/", "video", worker, (), session)


def _handle_transcribe(params: dict, session: dict, attachments: list) -> dict:
    files = _collect_files(params, attachments)
    if not files:
        return {"kind": "reply", "text": "把要识别的音频发给我。"}

    def worker(task_id):
        import audio_transcriber
        report = _progress(task_id)
        report(20, "识别中...", stage="transcribe")
        text = audio_transcriber.transcribe_audio(files[0])
        result = _tasks()[task_id].get("result") or {}
        result["text"] = text
        _tasks()[task_id]["result"] = result

    return _submit("voice_transcribe", "音频转文稿", "/tts", "video", worker, (), session)


_HANDLERS = {
    "tts": _handle_tts,
    "imagegen": _handle_imagegen,
    "videogen": _handle_videogen,
    "plan_video": _handle_plan_video,
    "audio_convert": _handle_audio_convert,
    "cutout": _handle_cutout,
    "transcribe": _handle_transcribe,
}


# --------------------------------------------------------------------------- 一轮对话
def handle_message(conversation_id: str | None, text: str,
                   attachments: list | None = None) -> dict:
    """处理一条用户消息。返回给 API 层直接 jsonify 的字典。"""
    text = (text or "").strip()
    attachments = attachments or []
    if not text and not attachments:
        return {"ok": False, "error": "说点什么吧", "status": 400}

    session = load_session(conversation_id) if conversation_id else None
    if session is None:
        session = new_session()
    append_message(session, "user", text, {"attachments": attachments} if attachments else None)

    routed = route(text, attachments)
    tool = routed["tool"]
    outcome = execute(tool, routed["params"], session, attachments)
    outcome.setdefault("tool_calls", [])
    # task_id 必须落到每一条 tool_call 上：多个工具时前端靠它区分进度来源
    outcome["tool_calls"].insert(0, {
        "tool": tool, "params": routed["params"],
        "task_id": outcome.get("task_id"),
    })

    task_id = outcome.get("task_id")
    if task_id:
        task = _tasks().get(task_id)
        if task is not None:
            result = task.get("result") or {}
            result["tool_calls"] = outcome["tool_calls"]
            task["result"] = result

    reply_text = outcome.get("text") or routed.get("reply") or ""
    append_message(session, "assistant", reply_text,
                   {"tool_calls": outcome["tool_calls"],
                    "task_id": outcome.get("task_id")})
    return {
        "ok": True,
        "conversation_id": session["id"],
        "kind": outcome["kind"],
        "text": reply_text,
        "task_id": outcome.get("task_id"),
        "tool_calls": outcome["tool_calls"],
        "warnings": routed.get("warnings") or [],
    }
