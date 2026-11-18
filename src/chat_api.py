# -*- coding: utf-8 -*-
"""AI 对话的 HTTP 接口（Blueprint）。

与 ``topic_video_api`` 同一模式：依赖注入，避免 web_server 继续膨胀与循环导入。

返回契约（2026-11-17 冻结）：
- **200**：终态结果本身，永不带 ``task_id``
  ``{kind: reply|confirm|task, text, conversation_id, tool_calls?, suggestions?}``
- **202**：同形状超集 + ``task_id`` / ``queued_ahead``，前端拿到后自行
  ``fetch`` → ``TaskResume.watch``（**不要**用 ``TaskResume.request``，它会丢掉 202 体）

路由阶段跑 0.8B @ CPU（零显存），不入队；只有执行工具才产生任务。
"""
from __future__ import annotations

import os
import time

from flask import Blueprint, jsonify, request, send_from_directory

import chat_agent
import chat_gpu
import gpu_headroom

blueprint = Blueprint("chat", __name__)

_state: dict = {}


def register_chat(app, *, tasks, enqueue_task, task_queue, update_progress,
                  assert_not_cancelled, static_dir, upload_folder, static_files):
    """挂载对话路由并注入全站依赖。"""
    _state.update(tasks=tasks, enqueue_task=enqueue_task, task_queue=task_queue,
                  update_progress=update_progress, assert_not_cancelled=assert_not_cancelled,
                  static_dir=static_dir, upload_folder=upload_folder,
                  static_files=static_files or {})
    chat_agent.configure(
        tasks=tasks, enqueue_task=enqueue_task, task_queue=task_queue,
        update_progress=update_progress, assert_not_cancelled=assert_not_cancelled,
        static_dir=static_dir, upload_folder=upload_folder,
    )
    app.register_blueprint(blueprint)


def _no_store(response):
    response.headers["Cache-Control"] = "no-store, no-cache, must-revalidate, max-age=0"
    response.headers["Pragma"] = "no-cache"
    return response


# --------------------------------------------------------------------------- 页面
@blueprint.route("/chat")
def chat_page():
    return _no_store(send_from_directory(_state["static_dir"], "chat.html"))


@blueprint.route("/chat.js")
def chat_script():
    return send_from_directory(_state["static_dir"], "chat.js", max_age=0)


# --------------------------------------------------------------------------- 会话
@blueprint.route("/api/chat/session", methods=["POST"])
def chat_session():
    data = request.get_json(silent=True) or {}
    conversation_id = str(data.get("conversation_id") or "").strip()
    session = chat_agent.load_session(conversation_id) if conversation_id else None
    created = session is None
    if session is None:
        session = chat_agent.new_session()
    return jsonify({
        "conversation_id": session["id"],
        "created": created,
        "messages": session.get("messages") or [],
    })


@blueprint.route("/api/chat/messages", methods=["POST"])
def chat_messages():
    data = request.get_json(silent=True) or {}
    text = str(data.get("text") or "")
    attachments = data.get("attachments") or []
    if not isinstance(attachments, list):
        attachments = []
    conversation_id = str(data.get("conversation_id") or "").strip() or None

    try:
        result = chat_agent.handle_message(conversation_id, text, attachments)
    except Exception as exc:
        # 路由阶段绝不 5xx：异常也降级成一句可读回复
        return jsonify({
            "kind": "reply",
            "text": f"我这边处理时出错了：{exc}",
            "conversation_id": conversation_id or "",
            "tool_calls": [],
            "suggestions": [],
        })

    if not result.get("ok"):
        return jsonify({"error": result.get("error") or "处理失败"}), result.get("status", 400)

    body = {
        "kind": result.get("kind") or "reply",
        "text": result.get("text") or "",
        "conversation_id": result.get("conversation_id") or "",
        "tool_calls": result.get("tool_calls") or [],
        "suggestions": result.get("suggestions") or [],
        "warnings": result.get("warnings") or [],
    }
    task_id = result.get("task_id")
    if task_id:
        snapshot = _state["task_queue"].snapshot()
        body["task_id"] = task_id
        # waiting_count 含刚提交的任务，且 active 不算「等待」；前端提示要的是真正排在前面的数量。
        ids = [item.get("task_id") for item in (snapshot.get("tasks") or [])]
        ahead = 0
        if task_id in ids:
            ahead = ids.index(task_id)
            if snapshot.get("active_task_id") and ahead > 0:
                ahead -= 1
        body["queued_ahead"] = max(0, ahead)
        return jsonify(body), 202
    return jsonify(body), 200


# --------------------------------------------------------------------------- 状态
@blueprint.route("/api/chat/state", methods=["GET"])
def chat_state():
    """状态条数据。Router 与 Composer 必须分开报——Router 是 CPU 常驻（size_vram=0），
    不能因为「有驻留」就显示「9B 已占显存」。"""
    resident = chat_gpu.resident()
    composer = [m["name"] for m in resident if m["size_vram"] > 0]
    router_warm = any(m["name"] == chat_gpu.ROUTER_MODEL and m["size_vram"] == 0
                      for m in resident) or any(
        m["name"] == chat_gpu.ROUTER_MODEL for m in resident)
    health = chat_gpu.health()
    gpu = gpu_headroom.gpu_status()
    snapshot = _state["task_queue"].snapshot()
    return jsonify({
        "ollama": health,
        "router_model": chat_gpu.ROUTER_MODEL,
        "composer_model": chat_gpu.COMPOSER_MODEL,
        "router_warm": bool(router_warm),
        "composer_resident": composer,
        "vram": gpu.get("vram"),
        "tier": gpu.get("tier"),
        "tts_loaded": gpu.get("tts_loaded"),
        "asr_running": gpu.get("asr_running"),
        "queue": {
            "active_task_id": snapshot.get("active_task_id"),
            "waiting_count": snapshot.get("waiting_count") or 0,
        },
    })


# --------------------------------------------------------------------------- 上传
@blueprint.route("/api/chat/upload", methods=["POST"])
def chat_upload():
    files = request.files.getlist("files")
    if not files:
        return jsonify({"error": "没有收到文件"}), 400
    target_dir = _state["upload_folder"]
    os.makedirs(target_dir, exist_ok=True)
    saved = []
    for file in files:
        name = os.path.basename(file.filename or "").strip()
        if not name:
            continue
        # 保留原名便于模型识别，前缀时间戳避免覆盖
        safe_name = f"{int(time.time())}_{len(saved)}_{name}"
        path = os.path.join(target_dir, safe_name)
        try:
            file.save(path)
        except Exception as exc:
            return jsonify({"error": f"保存文件失败：{exc}"}), 500
        lower = name.lower()
        if lower.endswith((".png", ".jpg", ".jpeg", ".webp", ".bmp", ".gif")):
            kind = "image"
        elif lower.endswith((".mp3", ".wav", ".flac", ".m4a", ".aac", ".ogg", ".opus", ".ncm")):
            kind = "audio"
        elif lower.endswith((".mp4", ".mov", ".mkv", ".webm")):
            kind = "video"
        else:
            kind = "file"
        saved.append({"file": os.path.abspath(path), "name": name, "kind": kind,
                      "preview_url": f"/api/preview/{safe_name}" if kind == "image" else ""})
    return jsonify({"files": saved})
