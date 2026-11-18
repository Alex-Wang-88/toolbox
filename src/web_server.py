#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Flask API for the image-to-video workflow."""

import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
import threading
import uuid
import ctypes
import json
import importlib.util
import zipfile
from functools import wraps
from task_queue import TaskQueue

from flask import Flask, jsonify, request, send_from_directory, send_file, current_app
from flask_cors import CORS

from document_converter import LARGE_GENERATION_CONFIRM_COUNT, SUPPORTED_EXTENSIONS, count_upload_screens, save_upload_as_images
from hardware_profile import detect_hardware, estimate_label, estimate_seconds, record_actual_run, FIRST_LOAD_OVERHEAD
from voice_registry import (
    CLONE_LANGUAGE_LABELS,
    VoiceRegistry,
    Validation,
    normalize_voice_language,
    normalize_voice_type,
)
from ffmpeg_util import resolve_ffmpeg, resolve_ffprobe
from audio_transcriber import transcribe_audio
import gpu_setup
from gpu_arbiter import gpu_arbiter
from resource_mode import MODE_VIDEO, MODE_IMAGEGEN, MODE_VIDEOGEN, ModeBusyError, mode_manager
from imagegen_client import imagegen_runner, check_ready as imagegen_check_ready
from videogen_client import (
    videogen_runner,
    check_ready as videogen_check_ready,
    clamp_params as videogen_clamp_params,
    profile_limits as videogen_profile_limits,
    resolve_comfy_input_dir as videogen_input_dir,
    safe_image_name as videogen_safe_image_name,
)
import mimetypes
import math
from urllib.parse import urlsplit


app = Flask(__name__)
# CORS 限制为本地来源（安全：不监听 0.0.0.0，只允许本地页面调用）
CORS(app, resources={r"/*": {"origins": [
    "http://127.0.0.1:5000",
    "http://localhost:5000",
]}})

# ---- 本地接口守卫 ----
# 服务虽只监听 127.0.0.1，但恶意网页仍能用「简单请求」（无预检的表单/POST，
# 浏览器自动带 Origin/Referer）跨站触发删除/取消等写接口，且存在 DNS rebinding。
# 因此要求：
# 1) Host 头必须是 127.0.0.1 / localhost（回环主机名）；
# 2) 带 Origin 或 Referer 的请求，其源必须是 http://127.0.0.1:<port> 或
#    http://localhost:<port>（端口取自 request.host）——浏览器直接访问本服务的
#    请求天然满足（Origin 同源），不受影响；
# 3) 不带这两个头的请求（curl / 本机工具）放行。
_LOCAL_HOSTNAMES = ("127.0.0.1", "localhost")


def _split_host_port(host_header: str):
    """从 Host 头解析 (主机名, 端口)，不合法返回 ("", -1)。"""
    host = (host_header or "").strip().lower()
    if not host or host.startswith("["):  # 空值 / IPv6 字面量：本地服务不接受
        return "", -1
    name, sep, port_str = host.rpartition(":")
    if not sep:
        return host, 80  # 未带端口，按 http 默认端口
    if not port_str.isdigit():
        return "", -1
    return name, int(port_str)


def _is_local_origin(origin: str, port: int) -> bool:
    """Origin/Referer 是否指向 http://127.0.0.1:<port> 或 http://localhost:<port>。"""
    try:
        parts = urlsplit(origin)
    except ValueError:
        return False
    if (parts.scheme or "").lower() != "http":
        return False
    if (parts.hostname or "").lower() not in _LOCAL_HOSTNAMES:
        return False
    return (parts.port if parts.port is not None else 80) == port


@app.before_request
def _reject_cross_site_request():
    name, port = _split_host_port(request.host)
    if name not in _LOCAL_HOSTNAMES:
        return jsonify({"error": "仅允许通过 http://127.0.0.1 或 localhost 访问"}), 403
    # 浏览器发出的跨站/同站请求都会带 Origin（fetch/POST）或 Referer（导航），
    # 取其一校验；都没有则视为本机工具直连，放行。
    origin = request.headers.get("Origin") or request.headers.get("Referer") or ""
    if origin and not _is_local_origin(origin, port):
        return jsonify({"error": "已拒绝跨源请求"}), 403
    return None

# 路径中枢：所有运行时目录的单一事实来源（修复打包态路径 bug 与 OUTPUT 默认值不一致）
from paths import (
    PROJECT_ROOT,
    SRC_DIR,
    DATA_ROOT,
    STATIC_DIR,
    UPLOAD_FOLDER,
    OUTPUT_FOLDER,
    OUTPUT_SETTINGS_FILE,
    ensure_runtime_dirs,
)
from singing_voice import (
    DEFAULT_DIFFUSION_STEPS,
    MAX_SEMITONE_SHIFT,
    MAX_UPLOAD_BYTES,
    MIN_SEMITONE_SHIFT,
    SingingVCError,
    probe_pitch_profile,
    run_conversion,
    status as singing_vc_status,
    suggest_pitch_shift,
    validate_source as validate_singing_source,
)
from singing_separation import (
    mix_audio,
    separate_song,
    shift_pitch,
    status as singing_separation_status,
)
from ncm_converter import (
    MAX_UPLOAD_BYTES as NCM_MAX_UPLOAD_BYTES,
    NCMError,
    convert_ncm,
    inspect_ncm,
    status as ncm_converter_status,
)
from audio_converter import (
    OUTPUT_FORMATS as AUDIO_OUTPUT_FORMATS,
    AudioConversionError,
    convert_audio,
    inspect_audio,
    status as audio_conversion_status,
)

# 开发模式下把 src/ 加入 import 搜索路径（打包后 PyInstaller 自动处理）
if not getattr(sys, "frozen", False):
    if SRC_DIR not in sys.path:
        sys.path.insert(0, SRC_DIR)

ensure_runtime_dirs()
mode_manager.register_imagegen_stopper(imagegen_runner.stop)
mode_manager.register_videogen_stopper(videogen_runner.stop)

SUBTITLE_MODES = {"on", "off"}
BACKGROUND_MUSIC_DIR = os.path.join(DATA_ROOT, "background_music")
BACKGROUND_MUSIC_EXTENSIONS = {".mp3", ".wav", ".m4a", ".aac"}
BACKGROUND_MUSIC_MAX_BYTES = 50 * 1024 * 1024
os.makedirs(BACKGROUND_MUSIC_DIR, exist_ok=True)

AUDIO_CONVERTER_MAX_FILES = 20
AUDIO_CONVERTER_MAX_TOTAL_BYTES = 1024 * 1024 * 1024

# 语音注册表（默认/预设静态常量 + 克隆清单持久化）与上传校验器
VOICE_REGISTRY = VoiceRegistry(DATA_ROOT)
VOICE_VALIDATION = Validation()

tasks = {}
task_queue = TaskQueue(tasks)


def enqueue_task(task_id, target, args=(), kwargs=None, *, kind, title, page,
                 mode=None, cleanup=None, priority=0):
    # Resource switching happens at execution time, never on page navigation.
    prepare = (lambda: mode_manager.ensure(mode, source="queue")) if mode else None
    task_queue.submit(task_id, target, args, kwargs, kind=kind, title=title,
                      page=page, prepare=prepare, cleanup=cleanup, priority=priority)


def queued_request(kind, title, page, *, mode=None, sync_only=False, priority=0):
    """Queue legacy JSON responses, retaining synchronous API compatibility.

    Spool uploads to disk before returning 202: Flask closes request uploads
    at teardown, so a copied request context alone is insufficient.
    """
    def decorate(fn):
        @wraps(fn)
        def wrapped(*args, **kwargs):
            is_async = bool((request.get_json(silent=True) or {}).get("async"))
            if sync_only and is_async:
                return fn(*args, **kwargs)
            temp_dir = tempfile.mkdtemp(prefix="queued_request_")
            body_path = os.path.join(temp_dir, "request.body")
            environ = request.environ.copy()
            try:
                with open(body_path, "wb") as handle:
                    if request.is_json:
                        handle.write(request.get_data(cache=True))
                    else:
                        shutil.copyfileobj(request.stream, handle, length=1024 * 1024)
                if request.mimetype in {"multipart/form-data", "application/x-www-form-urlencoded"}:
                    with open(body_path, "rb") as stream:
                        with app.request_context({**environ, "wsgi.input": stream}):
                            is_async = _parse_singing_bool(request.form.get("async"))
            except Exception:
                shutil.rmtree(temp_dir, ignore_errors=True)
                raise
            finished = threading.Event()
            response_data = {}
            task_id = str(uuid.uuid4())
            tasks[task_id] = {"progress": 0, "logs": [], "result": None}

            def execute():
                with open(body_path, "rb") as stream:
                    environ["wsgi.input"] = stream
                    with app.request_context(environ):
                        response = app.make_response(fn(*args, **kwargs))
                        payload = response.get_json() or {}
                        response_data.update(body=payload, status=response.status_code)
                        task = tasks[task_id]
                        task["result"] = payload
                        if response.status_code >= 400:
                            task.update(status="failed", stage="failed", message=(
                                payload.get("error") or payload.get("reason") or "任务失败"))
                        response.close()

            def release():
                shutil.rmtree(temp_dir, ignore_errors=True)
                finished.set()

            enqueue_task(task_id, execute, kind=kind, title=title, page=page,
                         mode=mode, cleanup=release, priority=priority)
            if is_async:
                return jsonify({"task_id": task_id}), 202
            finished.wait()
            return jsonify(response_data.get("body") or {"error": tasks[task_id]["message"]}), response_data.get("status", 409)
        return wrapped
    return decorate


gpu_setup.set_task_store(tasks)
# GPU 语音加速：当前进行中的安装任务 id（与 tasks 字典联动，供状态端点读取进度）
gpu_install_task_id = None
client_state_lock = threading.Lock()

# 全局生成锁：串行化所有会写入模块级共享状态（_last_all_segments）与固定路径
# SRT 的生成路径（/api/generate、/api/tts/quick with_video、批量生成），避免并
# 发任务互相污染字幕/配音时间轴。注意加锁顺序：generation_lock（外层）→ gpu_arbiter（内层）。
generation_lock = threading.Lock()
manuscript_lock = threading.Lock()
client_generation = 0


def enable_dpi_awareness():
    """Windows 专属：启用高 DPI 适配，避免界面模糊。Mac/Linux 无需处理。"""
    if os.name != "nt":
        return
    try:
        ctypes.windll.shcore.SetProcessDpiAwareness(2)
    except Exception:
        try:
            ctypes.windll.user32.SetProcessDPIAware()
        except Exception:
            pass


enable_dpi_awareness()


def mark_client_alive():
    global client_generation
    with client_state_lock:
        client_generation += 1
        return client_generation


def exit_if_client_stays_closed(close_generation):
    # 宽限期覆盖页面之间跳转的加载时间：新页面会立刻上报 client-alive 并继续
    # 心跳（见 static/app_common.js），因此只有真正关掉窗口才会保持“静默”。
    time.sleep(6)
    with client_state_lock:
        # A refresh reports alive immediately and again through the heartbeat.
        # Ignore a single late request that was already in flight while closing.
        should_exit = client_generation < close_generation + 2
    if should_exit and getattr(sys, "frozen", False):
        os._exit(0)


def load_output_folder():
    try:
        import json
        if os.path.exists(OUTPUT_SETTINGS_FILE):
            with open(OUTPUT_SETTINGS_FILE, "r", encoding="utf-8") as f:
                path = json.load(f).get("output_folder")
                if path:
                    return path
    except Exception:
        pass
    return OUTPUT_FOLDER


def save_output_folder(path):
    import json
    with open(OUTPUT_SETTINGS_FILE, "w", encoding="utf-8") as f:
        json.dump({"output_folder": path}, f, ensure_ascii=False, indent=2)


def get_output_folder():
    path = os.path.abspath(load_output_folder())
    os.makedirs(path, exist_ok=True)
    os.makedirs(os.path.join(path, "video"), exist_ok=True)
    return path


def choose_output_folder(initial_dir):
    """跨平台打开文件夹选择对话框。"""
    import tkinter as tk
    from tkinter import filedialog

    root = tk.Tk()
    root.withdraw()
    root.attributes("-topmost", True)
    try:
        return filedialog.askdirectory(title="选择视频输出文件夹", initialdir=initial_dir)
    finally:
        root.destroy()


def open_path_cross_platform(path: str) -> bool:
    """跨平台打开文件/文件夹。返回是否成功。"""
    try:
        if sys.platform == "darwin":
            subprocess.Popen(["open", path], close_fds=True)
        elif os.name == "nt":
            os.startfile(path)
        else:
            subprocess.Popen(["xdg-open", path], close_fds=True)
        return True
    except Exception as exc:
        print(f"打开失败：{exc}")
        return False


def resource_path(relative_path):
    """返回打包后嵌入资源的路径（PyInstaller _MEIPASS）。"""
    base_path = getattr(sys, "_MEIPASS", STATIC_DIR)
    return os.path.join(base_path, relative_path)


def assert_not_cancelled(task_id):
    if tasks.get(task_id, {}).get("cancel_requested"):
        tasks[task_id]["status"] = "cancelled"
        tasks[task_id]["message"] = "任务已取消"
        raise RuntimeError("任务已取消")


def update_task_progress(task_id, progress, message, stage=None, log=False, indeterminate=None):
    """原子化更新前端任务状态，并保留少量分阶段日志。"""
    task = tasks.get(task_id)
    if task is None:
        return
    task["progress"] = max(0, min(100, int(round(progress))))
    task["message"] = str(message or "处理中...")
    task["updated_at"] = time.time()
    if stage:
        task["stage"] = stage
    if indeterminate is not None:
        task["indeterminate"] = bool(indeterminate)
    if log:
        logs = task.setdefault("logs", [])
        entry = {"time": time.strftime("%H:%M:%S"), "message": task["message"], "stage": stage or task.get("stage")}
        if not logs or logs[-1].get("message") != entry["message"]:
            logs.append(entry)
            del logs[:-80]


def make_tts_progress_callback(task_id, start=60, end=78, prefix="生成克隆配音"):
    """把分段 TTS 的真实完成量映射到视频任务进度区间。"""
    last = {"message": None}

    def report(done, total, message):
        total = max(1, int(total or 1))
        done = max(0, min(total, int(done or 0)))
        progress = start + (end - start) * done / total
        display = f"{prefix}：{message}"
        working = done < total and ("正在" in display or "等待" in display or "加载" in display)
        update_task_progress(
            task_id, progress, display, stage="tts", log=display != last["message"],
            indeterminate=working,
        )
        last["message"] = display

    return report


def estimate_generation_request(image_count, subtitle_mode, voice="default", character_count=0, speech_speed=1.0, profile=None, cache_hint=None):
    """估算整条生成链路；Edge 云端与本地克隆分别使用对应模型。

    Args:
        cache_hint: 缓存提示
            None/False → 冷启动（含 TTS 合成，保守默认）
            True      → 热启动（缓存命中，仅视频合成）
            "auto"    → 自动判断（有 warm 样本时用 warm rate）

    Edge TTS 最多 8 路并发，不能套用本地克隆引擎的逐段推理历史样本。
    """
    if _voice_is_edge(voice):
        return estimate_edge_generation_request(
            image_count, subtitle_mode, character_count, speech_speed
        )
    base = estimate_seconds(image_count, subtitle_mode, profile, cache_hint=cache_hint)
    if not image_count:
        return base
    # 仅冷启动时补模型加载固定开销；warm 轨不需要（模型已常驻 + TTS 被缓存跳过）
    if cache_hint is not True:
        base += FIRST_LOAD_OVERHEAD
    return base


def estimate_edge_generation_request(image_count, subtitle_mode, character_count=0, speech_speed=1.0):
    """估算 Edge TTS 云端并发请求与视频编码耗时。"""
    image_count = max(0, int(image_count or 0))
    if image_count == 0:
        return 0
    try:
        character_count = max(0, int(character_count or 0))
    except (TypeError, ValueError):
        character_count = 0
    if character_count == 0:
        character_count = image_count * 150
    try:
        speech_speed = max(0.7, min(1.5, float(speech_speed or 1.0)))
    except (TypeError, ValueError):
        speech_speed = 1.0

    request_waves = math.ceil(image_count / 8)
    edge_api_seconds = request_waves * 8.0 + character_count / 100.0
    narration_seconds = character_count / (4.5 * speech_speed)
    encode_realtime_factor = 0.04 if subtitle_mode != "off" else 0.02
    video_seconds = 6.0 + image_count * 0.8 + narration_seconds * encode_realtime_factor
    return max(1, int(math.ceil(edge_api_seconds + video_seconds)))


def _voice_is_edge(voice):
    """按注册类型判断 Edge 云端音色，不能只判断 id 是否为 default。"""
    meta = VOICE_REGISTRY.get_voice(voice or "default")
    return bool(meta and meta.type == "cloud_parallel")


def sanitize_filename_part(value, fallback="视频"):
    value = (value or "").strip()
    value = re.sub(r'[\x00-\x1f\x7f\\/:*?"<>|]+', "", value)
    value = re.sub(r"\s+", " ", value).strip(" .")
    return value[:80] or fallback


def strip_video_extension(value):
    value = (value or "").strip()
    for ext in (".mp4", ".mov", ".m4v", ".avi", ".mkv", ".webm"):
        if value.lower().endswith(ext):
            return value[:-len(ext)].strip()
    return value


def unique_video_filename(base_name, suffix):
    video_dir = os.path.join(get_output_folder(), "video")
    os.makedirs(video_dir, exist_ok=True)
    safe_base = sanitize_filename_part(strip_video_extension(base_name))
    safe_suffix = sanitize_filename_part(suffix, "")
    stem = f"{safe_base}_{safe_suffix}" if safe_suffix else safe_base
    filename = f"{stem}.mp4"
    if not os.path.exists(os.path.join(video_dir, filename)):
        return filename

    timestamp = time.strftime("%Y%m%d_%H%M%S")
    filename = f"{stem}_{timestamp}.mp4"
    counter = 2
    while os.path.exists(os.path.join(video_dir, filename)):
        filename = f"{stem}_{timestamp}_{counter}.mp4"
        counter += 1
    return filename


def build_video_filename(base_name, variant=None):
    variant_labels = {
        "subtitles": "带字幕",
        "plain": "无字幕",
    }
    return unique_video_filename(base_name, variant_labels.get(variant, variant or ""))


def allowed_file(filename):
    return "." in filename and filename.rsplit(".", 1)[1].lower() in SUPPORTED_EXTENSIONS


def file_stem(filename):
    return os.path.splitext(os.path.basename(filename or ""))[0]


def strip_audio_extension(value):
    """Remove an audio extension when a user pastes one into a title field."""
    value = (value or "").strip()
    root, extension = os.path.splitext(value)
    if extension.lower() in {".ncm", ".wav", ".mp3", ".flac", ".m4a", ".aac", ".ogg", ".opus", ".wma", ".aiff", ".aif", ".ape", ".amr", ".caf"}:
        return root.strip()
    return value


def _probe_audio_title(path):
    """Read an embedded local audio title without contacting an online service."""
    ffprobe = resolve_ffprobe()
    if not ffprobe or not os.path.isfile(path):
        return ""
    try:
        result = subprocess.run(
            [
                ffprobe, "-v", "error",
                "-show_entries", "format_tags=title",
                "-of", "json", path,
            ],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=15,
        )
        if result.returncode != 0:
            return ""
        payload = json.loads(result.stdout or "{}")
        tags = (payload.get("format") or {}).get("tags") or {}
        for key, value in tags.items():
            if str(key).strip().lower() in {"title", "tit2", "inam"}:
                title = str(value or "").strip()
                if title:
                    return title
    except (OSError, ValueError, TypeError, json.JSONDecodeError, subprocess.TimeoutExpired):
        pass
    return ""


def resolve_singing_song_name(requested_name, source_name, source_path=None):
    """Resolve a stable song title without guessing artist/title order."""
    requested = sanitize_filename_part(strip_audio_extension(requested_name), "")
    if requested:
        return requested

    if source_path and os.path.splitext(source_path)[1].lower() == ".ncm":
        try:
            ncm_title = inspect_ncm(source_path).get("title", "")
            ncm_title = sanitize_filename_part(strip_audio_extension(ncm_title), "")
            if ncm_title:
                return ncm_title
        except NCMError:
            pass

    metadata_title = sanitize_filename_part(strip_audio_extension(_probe_audio_title(source_path)), "") if source_path else ""
    if metadata_title:
        return metadata_title

    return sanitize_filename_part(strip_audio_extension(file_stem(source_name)), "未命名歌曲")


def build_singing_filename(song_name, voice_name, source_name=""):
    """Build the user-facing WAV name; internal storage remains task-id based."""
    song_part = sanitize_filename_part(strip_audio_extension(song_name), "")
    if not song_part:
        song_part = sanitize_filename_part(strip_audio_extension(file_stem(source_name)), "未命名歌曲")
    voice_part = sanitize_filename_part(voice_name, "克隆音色")
    return f"{song_part} - {voice_part}.wav"


def resolve_output_base_name(requested_name, ai_filename):
    custom = sanitize_filename_part(strip_video_extension(requested_name), "")
    if custom:
        return custom
    ai_name = sanitize_filename_part(strip_video_extension(ai_filename), "")
    return ai_name or "图片视频"


def add_output(task_id, label, path, variant=None):
    item = {
        "label": label,
        "path": path,
        "open_url": f"/api/open-video/{task_id}/{variant}" if variant else f"/api/open-video/{task_id}",
    }
    tasks[task_id].setdefault("outputs", []).append(item)
    tasks[task_id]["output_path"] = path


def normalize_image_items(data):
    raw_items = data.get("image_items") or []
    if raw_items:
        items = []
        for index, item in enumerate(raw_items):
            if not isinstance(item, dict):
                continue
            file_path = item.get("file") or item.get("path")
            if not file_path:
                continue
            items.append({
                "file": file_path,
                "name": item.get("name") or os.path.basename(file_path),
                "order": index + 1,
                "importance": item.get("importance") or "normal",
                "transition": item.get("transition") or "none",
            })
        return items

    return [
        {
            "file": file_path,
            "name": os.path.basename(file_path),
            "order": index + 1,
            "importance": "normal",
            "transition": "none",
        }
        for index, file_path in enumerate(data.get("files") or [])
    ]


def run_video_generation(
    task_id, image_items, subtitle_mode, voice="default",
    manuscript_override=None, speech_speed=1.0, output_mode="1080p",
    voice_volume=1.0, background_music_path=None,
    background_music_volume=0.15,
):
    """Run one background generation task.

    manuscript_override: 可选的前端编辑后逐页文稿列表（[{file, text}, ...]），
    顺序与 image_items 一致。若提供且长度匹配，则跳过 AI 文案生成，直接用它作为旁白来源。
    output_mode: 固定为 "1080p"，保留参数仅用于内部调用兼容。
    """
    started_at = time.time()
    image_files = [item["file"] for item in image_items]
    generation_lock.acquire()
    try:
        tasks[task_id]["status"] = "processing"
        update_task_progress(task_id, 10, "准备生成环境...", stage="prepare", log=True)

        sys.path.insert(0, os.path.dirname(__file__))
        import toolbox as pipeline

        pipeline.OUTPUT_FOLDER = get_output_folder()
        pipeline.init_output_folders()

        assert_not_cancelled(task_id)
        if manuscript_override is not None:
            # 文稿审阅阶段已经完成了图床上传和 AI 调用。视频合成只需要本地图片，
            # 不应再次依赖外部图床，否则既浪费时间，也会让已审好的任务因图床波动失败。
            update_task_progress(task_id, 20, "正在核对本地图片...", stage="prepare", log=True)
            image_info_list = [
                {"file_path": file_path, "image_url": "", "global_id": index + 1}
                for index, file_path in enumerate(image_files)
            ]
        else:
            update_task_progress(task_id, 20, "正在上传图片...", stage="upload", log=True)
            image_info_list = pipeline.batch_upload_images(image_files)
            if len(image_info_list) != len(image_files):
                raise Exception(f"图片上传失败：成功 {len(image_info_list)}/{len(image_files)}，请稍后重试")

        for idx, image_info in enumerate(image_info_list):
            if idx < len(image_items):
                image_info.update({
                    "name": image_items[idx].get("name") or os.path.basename(image_info["file_path"]),
                    "order": idx + 1,
                    "importance": image_items[idx].get("importance") or "normal",
                    "transition": image_items[idx].get("transition") or "none",
                })

        assert_not_cancelled(task_id)
        if manuscript_override is not None:
            # 使用前端编辑后的逐页文稿，跳过 AI 文案生成
            update_task_progress(task_id, 45, "已采用确认后的逐页文稿", stage="manuscript", log=True)
            speech_dict = {
                i + 1: (item.get("text") if isinstance(item, dict) else str(item or ""))
                for i, item in enumerate(manuscript_override)
            }
            video_filename = tasks[task_id].get("requested_output_name") or ""
        else:
            # 默认路径：调用 AI 智能体生成逐页话术
            update_task_progress(task_id, 40, "正在生成 AI 文案...", stage="manuscript", log=True)
            speech_result = pipeline.generate_full_speech_result(image_info_list)
            speech_dict = speech_result["speech"]
            video_filename = speech_result.get("video_filename")
        output_base_name = resolve_output_base_name(
            tasks[task_id].get("requested_output_name"),
            video_filename,
        )
        tasks[task_id]["output_base_name"] = output_base_name

        assert_not_cancelled(task_id)
        is_edge_voice = _voice_is_edge(voice)
        voice_label = "云端配音" if is_edge_voice else "克隆配音"
        update_task_progress(
            task_id, 58,
            f"正在准备{voice_label}..." + ("" if is_edge_voice else "首次使用可能需要加载模型"),
            stage="tts", log=True,
        )
        tts_progress_callback = None if is_edge_voice else make_tts_progress_callback(task_id)
        # 跨进程 GPU 串行锁：避免与本地克隆训练抢卡
        if not is_edge_voice:
            update_task_progress(task_id, 59, "等待本地语音引擎，随后按段生成配音...", stage="tts", log=True, indeterminate=True)
        gpu_arbiter.acquire(block=True)
        try:
            audio_info_list = pipeline.batch_generate_tts(
                speech_dict,
                image_info_list,
                voice=voice,
                data_root=DATA_ROOT,
                speech_speed=speech_speed,
                progress_callback=tts_progress_callback,
            )
        finally:
            gpu_arbiter.release()

        assert_not_cancelled(task_id)
        update_task_progress(task_id, 80, "配音完成，正在生成字幕时间轴...", stage="subtitle", log=True)
        srt_path = pipeline.generate_srt_subtitle(audio_info_list)

        # 重构后默认只输出一个带字幕视频 + SRT 文件
        # subtitle_mode: "on" = 带字幕, "off" = 无字幕（不再有 "all" 双版本）
        include_subtitles = (subtitle_mode != "off")
        assert_not_cancelled(task_id)
        update_task_progress(task_id, 90, "正在合成 1080p 视频...", stage="video", log=True, indeterminate=True)
        variant = "subtitles" if include_subtitles else "plain"
        output_path = pipeline.generate_video(
            image_info_list,
            audio_info_list,
            srt_path,
            output_filename=build_video_filename(output_base_name, variant),
            include_subtitles=include_subtitles,
            mode=output_mode,
            voice_volume=voice_volume,
            background_music_path=background_music_path,
            background_music_volume=background_music_volume,
        )
        add_output(task_id, "带字幕视频" if include_subtitles else "无字幕视频", output_path, variant)

        assert_not_cancelled(task_id)
        tasks[task_id]["status"] = "completed"
        update_task_progress(task_id, 100, "视频生成完成", stage="completed", log=True, indeterminate=False)
        # 检测是否缓存命中（所有 TTS 段均为 cached/cached_file → warm）
        is_cache_hit = False
        if not is_edge_voice and audio_info_list:
            all_cached = all(
                getattr(s, "status", "") in ("cached", "cached_file")
                for s in audio_info_list
            )
            is_cache_hit = bool(audio_info_list) and all_cached
        record_actual_run(len(image_files), subtitle_mode, int(time.time() - started_at),
                          cache_hit=is_cache_hit)
    except Exception as exc:
        if tasks.get(task_id, {}).get("status") != "cancelled":
            tasks[task_id]["status"] = "failed"
            update_task_progress(task_id, tasks[task_id].get("progress", 0), f"生成失败：{exc}", stage="failed", log=True)
            print(f"任务失败：{exc}")
    finally:
        generation_lock.release()


# 一句话自动编排（话题→搜素材→逐页文稿）：独立模块 + 依赖注入，避免主文件膨胀
from topic_video_api import register_topic_video
register_topic_video(
    app,
    tasks=tasks, enqueue_task=enqueue_task,
    update_progress=update_task_progress, assert_not_cancelled=assert_not_cancelled,
    static_dir=STATIC_DIR,
)

# AI 对话：chat-first 首页 + 工具编排（与 topic_video 同一模式：依赖注入避免循环导入）
from chat_api import register_chat
register_chat(
    app,
    tasks=tasks, enqueue_task=enqueue_task, task_queue=task_queue,
    update_progress=update_task_progress, assert_not_cancelled=assert_not_cancelled,
    static_dir=STATIC_DIR, upload_folder=UPLOAD_FOLDER, static_files={},
)


@app.route("/")
def chat_index():
    """根路径是 AI 对话（chat-first）。素材转视频向导保留在 /materials 等路径。"""
    response = send_from_directory(STATIC_DIR, "chat.html")
    response.headers["Cache-Control"] = "no-store, no-cache, must-revalidate, max-age=0"
    response.headers["Pragma"] = "no-cache"
    return response


@app.route("/materials")
@app.route("/manuscript")
@app.route("/generate")
def index():
    return send_from_directory(STATIC_DIR, "index.html")


@app.route("/tts")
def tts_page():
    return send_from_directory(STATIC_DIR, "tts.html")


@app.route("/singing")
def singing_page():
    response = send_from_directory(STATIC_DIR, "singing.html")
    # This page contains the UI and inline script for the singing workflow.
    # Avoid keeping an older version in the browser after a local update.
    response.headers["Cache-Control"] = "no-store, no-cache, must-revalidate, max-age=0"
    response.headers["Pragma"] = "no-cache"
    return response


@app.route("/audio-converter")
@app.route("/ncm-converter")
def audio_converter_page():
    response = send_from_directory(STATIC_DIR, "audio_converter.html")
    # The converter page is part of the local desktop workflow and should pick
    # up HTML/JS changes immediately after a development restart.
    response.headers["Cache-Control"] = "no-store, no-cache, must-revalidate, max-age=0"
    response.headers["Pragma"] = "no-cache"
    return response


@app.route("/voice_clip_editor.js")
def voice_clip_editor_script():
    return send_from_directory(STATIC_DIR, "voice_clip_editor.js")


@app.route("/voice_clone_form.js")
def voice_clone_form_script():
    return send_from_directory(STATIC_DIR, "voice_clone_form.js")


@app.route("/favicon.ico")
def favicon():
    """站点图标：浏览器自动请求，缺省返回 404 会污染控制台。"""
    response = send_from_directory(STATIC_DIR, "favicon.ico")
    response.headers["Cache-Control"] = "no-store, no-cache, must-revalidate, max-age=0"
    return response


@app.route("/ui.css")
def ui_stylesheet():
    """全站统一的界面样式（设计令牌与公共组件）。"""
    response = send_from_directory(STATIC_DIR, "ui.css")
    response.headers["Cache-Control"] = "no-store, no-cache, must-revalidate, max-age=0"
    return response


@app.route("/theme.js")
def theme_script():
    """全站统一的界面设置脚本（明暗模式 + 主题色）。"""
    response = send_from_directory(STATIC_DIR, "theme.js")
    response.headers["Cache-Control"] = "no-store, no-cache, must-revalidate, max-age=0"
    return response


@app.route("/app_common.js")
def app_common_script():
    """全站公共脚本（客户端心跳 + 异步任务会话恢复）。"""
    response = send_from_directory(STATIC_DIR, "app_common.js")
    response.headers["Cache-Control"] = "no-store, no-cache, must-revalidate, max-age=0"
    return response


# ==================== MOSS-Image 生图（独立界面 + GPU 模式互斥） ====================
@app.route("/workspace.js")
def workspace_script():
    return send_from_directory(STATIC_DIR, "workspace.js", max_age=0)


@app.route("/imagegen")
def imagegen_page():
    response = send_from_directory(STATIC_DIR, "imagegen.html")
    response.headers["Cache-Control"] = "no-store, no-cache, must-revalidate, max-age=0"
    response.headers["Pragma"] = "no-cache"
    return response


@app.route("/videogen")
def videogen_page():
    response = send_from_directory(STATIC_DIR, "videogen.html")
    response.headers["Cache-Control"] = "no-store, no-cache, must-revalidate, max-age=0"
    response.headers["Pragma"] = "no-cache"
    return response


def _ensure_video_mode():
    """音视频/TTS 入口兜底：确保不在生图模式。忙时返回 False（调用方转 409）。"""
    try:
        mode_manager.ensure(MODE_VIDEO, source="api")
        return True
    except ModeBusyError:
        return False


@app.route("/api/mode", methods=["GET"])
def get_resource_mode():
    return jsonify({"success": True, "data": mode_manager.status()})


@app.route("/api/mode", methods=["POST"])
def set_resource_mode():
    data = request.get_json(silent=True) or {}
    mode = (data.get("mode") or "").strip()
    if task_queue.busy and mode != mode_manager.mode:
        return jsonify({"success": False, "error": "队列运行期间由任务自动切换资源模式"}), 409
    try:
        result = mode_manager.set_mode(mode, source="ui")
    except ValueError as exc:
        return jsonify({"success": False, "error": str(exc)}), 400
    except ModeBusyError as exc:
        return jsonify({"success": False, "error": str(exc), "data": mode_manager.status()}), 409
    payload = mode_manager.status()
    payload.update(result)
    return jsonify({"success": True, "data": payload})


@app.route("/api/imagegen/status", methods=["GET"])
def imagegen_status():
    ready, err = imagegen_check_ready()
    return jsonify({
        "success": True,
        "data": {
            "ready": ready, "error": err or None,
            "mode": mode_manager.status(),
            "limits": {"width": [512, 768, 1024], "height": [512, 768, 1024],
                       "steps": [4, 50], "guidance": [1.0, 8.0], "prompt_max": 2000},
        },
    })


@app.route("/api/videogen/status", methods=["GET"])
def videogen_status():
    ready, err = videogen_check_ready()
    return jsonify({
        "success": True,
        "data": {
            "ready": ready, "error": err or None,
            "mode": mode_manager.status(),
            # limits 由当前 profile 下发：8GB 档自动收窄分辨率/帧数/步数，
            # 16GB full 档字段与旧版完全一致，前端无需按机器硬编码。
            "limits": videogen_profile_limits(),
        },
    })


def _imagegen_int(data, key, default, low, high, allowed=None):
    try:
        value = int(data.get(key, default))
    except (TypeError, ValueError):
        value = default
    value = max(low, min(high, value))
    if allowed is not None and value not in allowed:
        value = default
    return value


def _imagegen_worker(task_id, params, output_dir):
    generation_lock.acquire()
    gpu_acquired = False
    try:
        with mode_manager.task_scope(MODE_IMAGEGEN, source="imagegen"):
            gpu_acquired = gpu_arbiter.acquire(block=True, timeout=1800)
            if not gpu_acquired:
                raise RuntimeError("GPU 正忙（训练中），请稍后重试")

            def progress(event, data):
                task = tasks.get(task_id)
                if task is None:
                    return
                if task.get("cancel_requested"):
                    imagegen_runner.stop()
                    return
                if event == "stage":
                    stage = data.get("stage", "sampling")
                    update_task_progress(task_id, 5 if stage == "loading" else 10,
                                         data.get("message", "处理中..."),
                                         stage=stage, log=True, indeterminate=True)
                elif event == "progress":
                    step = max(0, int(data.get("step", 0)))
                    total = max(1, int(data.get("total", 1)))
                    pct = 10 + int(85 * min(step, total) / total)
                    update_task_progress(task_id, pct, f"采样中 {step}/{total}",
                                         stage="sampling", indeterminate=False)
                elif event == "error":
                    update_task_progress(task_id, task.get("progress", 0),
                                         data.get("message", "生成失败"),
                                         stage="error", log=True)

            update_task_progress(task_id, 2, "准备生图环境...", stage="loading",
                                 log=True, indeterminate=True)
            ok, payload, error = imagegen_runner.run(params, output_dir, progress)

            task = tasks.get(task_id)
            if task is None:
                return
            if task.get("cancel_requested"):
                task.update({"status": "cancelled", "message": "任务已取消", "stage": "cancelled"})
                return
            if not ok:
                task.update({"status": "error", "message": error or "生成失败", "stage": "error"})
                return
            payload = payload or {}
            task.update({
                "status": "done", "progress": 100, "message": "生成完成",
                "stage": "done", "indeterminate": False,
                "_file_path": payload.get("path", ""),
                "result": {
                    "filename": payload.get("filename"), "elapsed": payload.get("elapsed"),
                    "width": payload.get("width"), "height": payload.get("height"),
                    "steps": payload.get("steps"), "seed": payload.get("seed"),
                },
            })
            update_task_progress(task_id, 100, "生成完成", stage="done", log=True)
    except ModeBusyError as exc:
        task = tasks.get(task_id)
        if task is not None:
            task.update({"status": "error", "message": str(exc), "stage": "error"})
    except Exception as exc:
        task = tasks.get(task_id)
        if task is not None:
            task.update({"status": "error", "message": f"生成失败：{exc}", "stage": "error"})
        print(f"[ERROR] 生图任务失败: {exc}")
    finally:
        if gpu_acquired:
            gpu_arbiter.release()
        generation_lock.release()


@app.route("/api/imagegen/generate", methods=["POST"])
def imagegen_generate():
    data = request.get_json(silent=True) or {}
    prompt = (data.get("prompt") or "").strip()
    if not prompt:
        return jsonify({"error": "缺少提示词"}), 400
    if len(prompt) > 2000:
        return jsonify({"error": "提示词过长（最多 2000 字）"}), 400
    ready, err = imagegen_check_ready()
    if not ready:
        return jsonify({"error": err}), 503
    try:
        guidance = float(data.get("guidance", 3.0))
    except (TypeError, ValueError):
        guidance = 3.0
    params = {
        "prompt": prompt,
        "width": _imagegen_int(data, "width", 1024, 512, 1024, allowed={512, 768, 1024}),
        "height": _imagegen_int(data, "height", 1024, 512, 1024, allowed={512, 768, 1024}),
        "steps": _imagegen_int(data, "steps", 30, 4, 50),
        "guidance": max(1.0, min(8.0, guidance)),
        "seed": _imagegen_int(data, "seed", 42, 0, 2 ** 31 - 1),
    }
    output_dir = os.path.join(get_output_folder(), "imagegen")
    os.makedirs(output_dir, exist_ok=True)
    task_id = str(uuid.uuid4())
    tasks[task_id] = {
        "status": "pending", "progress": 0, "message": "排队中...",
        "stage": "queued", "indeterminate": True, "result": None,
        "logs": [{"time": time.strftime("%H:%M:%S"), "message": "生图任务已进入队列", "stage": "queued"}],
    }
    enqueue_task(task_id, _imagegen_worker, (task_id, params, output_dir),
                 kind="imagegen", title=prompt[:48], page="/imagegen", mode=MODE_IMAGEGEN)
    return jsonify({"task_id": task_id}), 202


@app.route("/api/imagegen/file/<task_id>", methods=["GET"])
def imagegen_file(task_id):
    task = tasks.get(task_id)
    if task is None or task.get("status") != "done":
        return jsonify({"error": "图片不存在"}), 404
    path = task.get("_file_path") or ""
    root = os.path.realpath(os.path.join(get_output_folder(), "imagegen"))
    real = os.path.realpath(path) if path else ""
    try:
        allowed = bool(real) and os.path.commonpath([root, real]) == root
    except ValueError:
        allowed = False
    if not allowed or not os.path.isfile(real):
        return jsonify({"error": "图片文件无效"}), 404
    return send_file(real, mimetype="image/png", as_attachment=True,
                     download_name=os.path.basename(real))


@app.route("/api/imagegen/preview/<path:filename>", methods=["GET"])
def imagegen_preview(filename):
    name = os.path.basename(filename)
    if name != filename or not name.lower().endswith(".png"):
        return jsonify({"error": "文件名无效"}), 400
    path = os.path.join(os.path.realpath(os.path.join(get_output_folder(), "imagegen")), name)
    if not os.path.isfile(path):
        return jsonify({"error": "图片不存在"}), 404
    return send_file(path, mimetype="image/png")


@app.route("/api/imagegen/history", methods=["GET"])
def imagegen_history():
    root = os.path.join(get_output_folder(), "imagegen")
    items = []
    if os.path.isdir(root):
        for name in os.listdir(root):
            if not name.lower().endswith(".png"):
                continue
            path = os.path.join(root, name)
            try:
                stat = os.stat(path)
            except OSError:
                continue
            items.append({"filename": name, "size": stat.st_size,
                          "mtime": time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(stat.st_mtime)),
                          "_ts": stat.st_mtime})
    items.sort(key=lambda x: x["_ts"], reverse=True)
    for item in items:
        item.pop("_ts", None)
    return jsonify({"success": True, "data": items[:30]})


# ===================== 视频生成（MiniMax H3 / ComfyUI）=====================
def _videogen_worker(task_id, params, output_dir):
    generation_lock.acquire()
    gpu_acquired = False
    try:
        with mode_manager.task_scope(MODE_VIDEOGEN, source="videogen"):
            gpu_acquired = gpu_arbiter.acquire(block=True, timeout=1800)
            if not gpu_acquired:
                raise RuntimeError("GPU 正忙（训练中），请稍后重试")

            def progress(event, data):
                task = tasks.get(task_id)
                if task is None:
                    return
                if task.get("cancel_requested"):
                    videogen_runner.stop()
                    return
                if event == "stage":
                    stage = data.get("stage", "sampling")
                    update_task_progress(task_id, 5 if stage == "loading" else 10,
                                         data.get("message", "处理中..."),
                                         stage=stage, log=True, indeterminate=True)
                elif event == "progress":
                    step = max(0, int(data.get("step", 0)))
                    total = max(1, int(data.get("total", 1)))
                    pct = 10 + int(85 * min(step, total) / total)
                    update_task_progress(task_id, pct, f"采样中 {step}/{total}",
                                         stage="sampling", indeterminate=False)
                elif event == "error":
                    update_task_progress(task_id, task.get("progress", 0),
                                         data.get("message", "生成失败"),
                                         stage="error", log=True)

            update_task_progress(task_id, 2, "准备视频推理环境...", stage="loading",
                                 log=True, indeterminate=True)
            ok, payload, error = videogen_runner.run(params, output_dir, progress)

            task = tasks.get(task_id)
            if task is None:
                return
            if task.get("cancel_requested"):
                task.update({"status": "cancelled", "message": "任务已取消", "stage": "cancelled"})
                return
            if not ok:
                task.update({"status": "error", "message": error or "生成失败", "stage": "error"})
                return
            payload = payload or {}
            task.update({
                "status": "done", "progress": 100, "message": "生成完成",
                "stage": "done", "indeterminate": False,
                "_file_path": payload.get("path", ""),
                "result": {
                    "filename": payload.get("filename"), "elapsed": payload.get("elapsed"),
                    "width": payload.get("width"), "height": payload.get("height"),
                    "length": payload.get("length"), "steps": payload.get("steps"),
                    "seed": payload.get("seed"),
                },
            })
            update_task_progress(task_id, 100, "生成完成", stage="done", log=True)
    except ModeBusyError as exc:
        task = tasks.get(task_id)
        if task is not None:
            task.update({"status": "error", "message": str(exc), "stage": "error"})
    except Exception as exc:
        task = tasks.get(task_id)
        if task is not None:
            task.update({"status": "error", "message": f"生成失败：{exc}", "stage": "error"})
        print(f"[ERROR] 视频生成任务失败: {exc}")
    finally:
        if gpu_acquired:
            gpu_arbiter.release()
        generation_lock.release()


VIDEOGEN_IMAGE_MAX_MB = 20
VIDEOGEN_IMAGE_EXTS = {".png", ".jpg", ".jpeg", ".webp", ".bmp"}


@app.route("/api/videogen/upload", methods=["POST"])
def videogen_upload():
    """首帧 / 尾帧 / 参考图上传：直接存进 ComfyUI 的 input 目录。

    ComfyUI 的 LoadImage 节点只能读 <comfy>/input 下的文件，所以不能只存在业务侧
    目录。文件名随机化后返回，工作流按名字引用（clamp_params 会校验文件确实存在）。
    """
    file = request.files.get("file")
    if not file or not file.filename:
        return jsonify({"error": "请选择图片"}), 400
    ext = os.path.splitext(file.filename)[1].lower()
    if ext not in VIDEOGEN_IMAGE_EXTS:
        return jsonify({"error": "仅支持 png / jpg / jpeg / webp / bmp"}), 400
    try:
        file.stream.seek(0, os.SEEK_END)
        size = file.stream.tell()
        file.stream.seek(0)
    except Exception:
        size = 0
    if size <= 0:
        return jsonify({"error": "图片为空"}), 400
    if size > VIDEOGEN_IMAGE_MAX_MB * 1024 * 1024:
        return jsonify({"error": f"图片过大，上限 {VIDEOGEN_IMAGE_MAX_MB}MB"}), 413
    target_dir = videogen_input_dir()
    try:
        os.makedirs(target_dir, exist_ok=True)
        name = "tb_%s%s" % (uuid.uuid4().hex[:12], ext)
        file.save(os.path.join(target_dir, name))
    except OSError as exc:
        return jsonify({"error": f"保存失败: {exc}"}), 500
    return jsonify({"filename": name, "size": size})


@app.route("/api/videogen/input/<path:name>", methods=["GET"])
def videogen_input_file(name):
    """回显已上传的输入图（前端缩略图用）。"""
    safe = videogen_safe_image_name(name)
    root = os.path.realpath(videogen_input_dir())
    path = os.path.realpath(os.path.join(root, safe)) if safe else ""
    try:
        allowed = bool(path) and os.path.commonpath([root, path]) == root
    except ValueError:
        allowed = False
    if not allowed or not os.path.isfile(path):
        return jsonify({"error": "图片不存在"}), 404
    return send_file(path, max_age=3600)


@app.route("/api/videogen/generate", methods=["POST"])
def videogen_generate():
    data = request.get_json(silent=True) or {}
    ready, err = videogen_check_ready()
    if not ready:
        return jsonify({"error": err}), 503
    params, err = videogen_clamp_params(data)
    if err:
        return jsonify({"error": err}), 400
    if params["seed"] < 0:
        params["seed"] = int(time.time() * 1000) % (2 ** 31)
    output_dir = os.path.join(get_output_folder(), "videogen")
    os.makedirs(output_dir, exist_ok=True)
    task_id = str(uuid.uuid4())
    tasks[task_id] = {
        "status": "pending", "progress": 0, "message": "排队中...",
        "stage": "queued", "indeterminate": True, "result": None,
        "logs": [{"time": time.strftime("%H:%M:%S"), "message": "视频生成任务已进入队列", "stage": "queued"}],
    }
    enqueue_task(task_id, _videogen_worker, (task_id, params, output_dir),
                 kind="videogen", title=params["prompt"][:48], page="/videogen",
                 mode=MODE_VIDEOGEN)
    return jsonify({"task_id": task_id}), 202


@app.route("/api/videogen/file/<task_id>", methods=["GET"])
def videogen_file(task_id):
    task = tasks.get(task_id)
    if task is None or task.get("status") != "done":
        return jsonify({"error": "视频不存在"}), 404
    path = task.get("_file_path") or ""
    root = os.path.realpath(os.path.join(get_output_folder(), "videogen"))
    real = os.path.realpath(path) if path else ""
    try:
        allowed = bool(real) and os.path.commonpath([root, real]) == root
    except ValueError:
        allowed = False
    if not allowed or not os.path.isfile(real):
        return jsonify({"error": "视频文件无效"}), 404
    return send_file(real, mimetype="video/mp4", as_attachment=True,
                     download_name=os.path.basename(real))


@app.route("/api/videogen/preview/<path:filename>", methods=["GET"])
def videogen_preview(filename):
    name = os.path.basename(filename)
    if name != filename or not name.lower().endswith(".mp4"):
        return jsonify({"error": "文件名无效"}), 400
    path = os.path.join(os.path.realpath(os.path.join(get_output_folder(), "videogen", "comfy")), name)
    if not os.path.isfile(path):
        return jsonify({"error": "视频不存在"}), 404
    # 浏览器内播放需要 Range 支持（拖动进度条）
    return _ranged_file_response(path)


@app.route("/api/videogen/history", methods=["GET"])
def videogen_history():
    root = os.path.join(get_output_folder(), "videogen", "comfy")
    items = []
    if os.path.isdir(root):
        for dirpath, _dirnames, filenames in os.walk(root):
            for name in filenames:
                if not name.lower().endswith(".mp4"):
                    continue
                path = os.path.join(dirpath, name)
                try:
                    stat = os.stat(path)
                except OSError:
                    continue
                items.append({"filename": name, "size": stat.st_size,
                              "mtime": time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(stat.st_mtime)),
                              "_ts": stat.st_mtime})
    items.sort(key=lambda x: x["_ts"], reverse=True)
    for item in items:
        item.pop("_ts", None)
    return jsonify({"success": True, "data": items[:30]})



@app.route("/api/client-alive", methods=["POST"])
def client_alive():
    mark_client_alive()
    return jsonify({"success": True})


@app.route("/api/client-close", methods=["POST"])
def client_close():
    with client_state_lock:
        close_generation = client_generation
    threading.Thread(
        target=exit_if_client_stays_closed,
        args=(close_generation,),
        daemon=True,
    ).start()
    return ("", 204)


@app.route("/api/upload", methods=["POST"])
@queued_request("material_upload", "导入并拆分素材", "/materials")
def upload_files():
    if "files" not in request.files:
        return jsonify({"error": "没有收到素材文件"}), 400

    files = request.files.getlist("files")
    if not files:
        return jsonify({"error": "没有选择素材文件"}), 400
    confirmed_large = request.form.get("confirm_large") == "1"

    uploaded_files = []
    uploaded_items = []
    for file in files:
        if file and allowed_file(file.filename):
            converted = save_upload_as_images(file, UPLOAD_FOLDER, len(uploaded_files))
            source_name = file.filename
            source_count = len(converted)
            for offset, image_path in enumerate(converted):
                display_name = source_name
                if source_count > 1:
                    display_name = f"{file_stem(source_name)} - 第{offset + 1}页{os.path.splitext(image_path)[1]}"
                uploaded_items.append({
                    "file": image_path,
                    "name": display_name,
                    "source_name": source_name,
                    "preview_url": f"/api/preview/{os.path.basename(image_path)}",
                })
            uploaded_files.extend(converted)

    if not uploaded_files:
        return jsonify({"error": "没有有效的素材文件"}), 400

    if len(uploaded_files) > LARGE_GENERATION_CONFIRM_COUNT and not confirmed_large:
        return jsonify({
            "success": False,
            "requires_confirmation": True,
            "count": len(uploaded_files),
            "files": uploaded_files,
            "items": uploaded_items,
            "message": f"当前素材会生成 {len(uploaded_files)} 张画面，生成时间可能较长，是否继续？",
        }), 409

    return jsonify({"success": True, "count": len(uploaded_files), "files": uploaded_files, "items": uploaded_items})


@app.route("/api/preview/<filename>", methods=["GET"])
def preview_image(filename):
    safe_name = os.path.basename(filename)
    return send_from_directory(UPLOAD_FOLDER, safe_name)


@app.route("/api/inspect", methods=["POST"])
def inspect_files():
    if "files" not in request.files:
        return jsonify({"error": "没有收到素材文件"}), 400

    files = request.files.getlist("files")
    count_dir = tempfile.mkdtemp(prefix="inspect_", dir=UPLOAD_FOLDER)

    try:
        total = 0
        items = []
        for file in files:
            if file and allowed_file(file.filename):
                count = count_upload_screens(file, count_dir)
                total += count
                items.append({"name": file.filename, "count": count})
        return jsonify({"success": True, "count": total, "items": items})
    finally:
        shutil.rmtree(count_dir, ignore_errors=True)


@app.errorhandler(ValueError)
def handle_value_error(exc):
    return jsonify({"error": str(exc)}), 400


@app.errorhandler(RuntimeError)
def handle_runtime_error(exc):
    return jsonify({"error": str(exc)}), 500


@app.route("/api/hardware", methods=["GET"])
def hardware():
    force = request.args.get("force") == "1"
    profile = detect_hardware(force=force)
    return jsonify(profile)


@app.route("/api/config", methods=["GET"])
def get_config():
    """返回 GPU / 性能相关只读信息，供前端展示。torch 等重依赖函数内延迟导入。"""
    config = {
        "gpu_accel": False,
        "whisper_model": "base",
        "whisper_available": False,
        # 音频转文稿引擎：qwen3（本地 Qwen3-ASR-1.7B 常驻服务）/ whisper（兜底）
        "asr_engine": "whisper",
        "asr_qwen_available": False,
        "asr_qwen_server_ready": False,
        "asr_qwen_reason": "",
        "nvenc_supported": False,
        "nvenc_preset": "p1",
        "nvenc_cq": 23,
        "cuda_device": None,
    }
    try:
        sys.path.insert(0, os.path.dirname(__file__))
        import toolbox as pipeline

        config["gpu_accel"] = bool(pipeline.can_use_gpu_video())
        config["whisper_model"] = pipeline.WHISPER_MODEL_SIZE
        config["nvenc_preset"] = pipeline.NVENC_PRESET
        config["nvenc_cq"] = pipeline.NVENC_CQ
        hardware_capable, gpu_name, _ = gpu_setup.detect_hardware_capable()
        # 本地语音克隆的独立算力探测：支持 NVIDIA CUDA 与 AMD ROCm 两种后端。
        # 注意不要复用上面的 hardware_capable —— 它同时被 NVENC 与 faster-whisper(CUDA)
        # 复用，而这两者在 AMD 上不可用。
        clone_capable, clone_backend, clone_name, clone_vram = (
            gpu_setup.detect_clone_gpu_capable(
                force=request.args.get("force") == "1"
            )
        )
        config["clone_gpu_available"] = bool(clone_capable)
        config["clone_gpu_backend"] = clone_backend or None
        config["clone_gpu_name"] = clone_name or None
        config["clone_gpu_vram_gb"] = clone_vram or None
        config["whisper_available"] = bool(
            pipeline.USE_GPU_ACCEL
            and hardware_capable
            and importlib.util.find_spec("faster_whisper") is not None
        )
        try:
            encoders = subprocess.run(
                [resolve_ffmpeg(), "-hide_banner", "-encoders"],
                capture_output=True,
                text=True,
                timeout=15,
            )
            config["nvenc_supported"] = bool(
                config["gpu_accel"]
                and hardware_capable
                and encoders.returncode == 0
                and "h264_nvenc" in (encoders.stdout or "")
            )
        except Exception:
            config["nvenc_supported"] = False

        if pipeline.USE_GPU_ACCEL:
            try:
                import torch
                if torch.cuda.is_available():
                    config["cuda_device"] = torch.cuda.get_device_name(0)
                else:
                    config["cuda_device"] = gpu_name or None
            except Exception:
                config["cuda_device"] = gpu_name or None
        else:
            config["cuda_device"] = None

        # 音频转文稿引擎状态（纯文件系统检查 + 一次本地 health 探测，很快）
        try:
            from audio_transcriber import asr_status

            status = asr_status()
            config["asr_engine"] = status["engine"]
            config["asr_qwen_available"] = status["qwen_available"]
            config["asr_qwen_server_ready"] = status["qwen_server_ready"]
            config["asr_qwen_reason"] = status["qwen_reason"]
        except Exception:
            pass
    except Exception:
        pass
    return jsonify(config)


@app.route("/api/estimate", methods=["POST"])
def estimate():
    data = request.get_json(silent=True) or {}
    image_count = data.get("image_count", 0)
    subtitle_mode = data.get("subtitle_mode", "on")
    voice = data.get("voice", "default") or "default"
    character_count = data.get("character_count", 0)
    speech_speed = data.get("speech_speed", 1.0)
    cache_hint = data.get("cache_hint")  # None/False=cold, True=warm, "auto"
    profile = detect_hardware()
    seconds = estimate_generation_request(
        image_count, subtitle_mode, voice, character_count, speech_speed, profile,
        cache_hint=cache_hint,
    )
    is_edge = _voice_is_edge(voice)
    # 只有本地克隆才有 TTS 缓存命中的 warm 轨。
    warm_seconds = None
    if not is_edge and image_count:
        warm_seconds = estimate_generation_request(
            image_count, subtitle_mode, voice, character_count, speech_speed, profile,
            cache_hint=True,
        )
    result = {
        "seconds": seconds,
        "label": estimate_label(seconds),
        "warm_seconds": warm_seconds,
        "warm_label": estimate_label(warm_seconds) if warm_seconds else None,
        "profile": profile,
        "voice_mode": "cloud" if is_edge else "clone",
    }
    return jsonify(result)


@app.route("/api/output-folder", methods=["GET", "POST"])
def output_folder():
    if request.method == "POST":
        if task_queue.busy:
            return jsonify({"error": "请在队列空闲后更改输出目录"}), 409
        try:
            data = request.get_json(silent=True) or {}
            path = (data.get("path") or "").strip()
            if not path:
                return jsonify({"error": "输出目录路径不能为空"}), 400
            save_output_folder(path)
            return jsonify({"path": get_output_folder()})
        except Exception as exc:
            return jsonify({"error": str(exc)}), 400
    return jsonify({"path": get_output_folder()})


@app.route("/api/select-output-folder", methods=["POST"])
def select_output_folder():
    if task_queue.busy:
        return jsonify({"error": "请在队列空闲后更改输出目录"}), 409
    try:
        initial_dir = get_output_folder()
        selected = choose_output_folder(initial_dir)
        if selected:
            save_output_folder(selected)
            os.environ["TOOLBOX_OUTPUT_FOLDER"] = selected
        return jsonify({"success": True, "path": get_output_folder()})
    except Exception as exc:
        return jsonify({"error": str(exc)}), 500


@app.route("/api/generate", methods=["POST"])
def generate_video_task():
    data = request.get_json(silent=True) or {}
    image_items = normalize_image_items(data)
    if not image_items:
        return jsonify({"error": "没有图片文件"}), 400
    missing_files = [
        item["file"]
        for item in image_items
        if not os.path.isfile(item["file"])
    ]
    if missing_files:
        return jsonify({
            "error": "部分图片文件不存在，请重新上传素材",
            "missing_count": len(missing_files),
        }), 400
    if len(image_items) > LARGE_GENERATION_CONFIRM_COUNT and not data.get("confirm_large"):
        return jsonify({
            "error": f"当前素材会生成 {len(image_items)} 张画面，请确认后再生成",
            "requires_confirmation": True,
            "count": len(image_items),
        }), 409

    subtitle_mode = data.get("subtitle_mode", "on")
    if subtitle_mode not in SUBTITLE_MODES:
        return jsonify({"error": "字幕模式无效"}), 400

    voice = data.get("voice", "default") or "default"
    manuscript_override = data.get("manuscript")

    # 全局语速倍率（1.0 = 原速）；范围钳制到 0.7~1.5，与前端滑块一致。
    try:
        speech_speed = float(data.get("speech_speed", 1.0))
    except (TypeError, ValueError):
        speech_speed = 1.0
    speech_speed = max(0.7, min(1.5, speech_speed))
    voice_volume = _clamp_float(data.get("voice_volume", 1.0), 1.0, 0.0, 2.0)
    background_music_volume = _clamp_float(
        data.get("background_music_volume", 0.15), 0.15, 0.0, 1.0
    )
    background_music_id = str(data.get("background_music_id") or "")
    background_music_path = None
    if background_music_id:
        background_music_path = _background_music_path(background_music_id)
        if not background_music_path:
            return jsonify({"error": "背景音乐不存在或已失效，请重新上传"}), 400

    if manuscript_override is not None:
        if not isinstance(manuscript_override, list) or len(manuscript_override) != len(image_items):
            return jsonify({"error": "文稿页数与图片数量不一致，请重新生成文稿"}), 400
        for index, item in enumerate(manuscript_override):
            if not isinstance(item, dict) or not isinstance(item.get("text"), str):
                return jsonify({"error": f"第 {index + 1} 页文稿格式无效"}), 400

    voice_ok, voice_error = _tts_check_voice(voice)
    if not voice_ok:
        status = 409 if "不可用" in voice_error else 400
        return jsonify({"error": voice_error}), status

    # 主界面统一输出 1080p；忽略旧客户端或历史会话中的 720p 参数。
    output_mode = "1080p"

    task_id = str(uuid.uuid4())
    tasks[task_id] = {
        "status": "pending",
        "progress": 0,
        "message": "准备中...",
        "output_path": None,
        "download_url": None,
        "outputs": [],
        "subtitle_mode": subtitle_mode,
        "voice": voice,
        "speech_speed": speech_speed,
        "voice_volume": voice_volume,
        "background_music_id": background_music_id or None,
        "background_music_volume": background_music_volume,
        "output_mode": output_mode,
        "requested_output_name": data.get("output_name", ""),
        "source_names": data.get("source_names", []),
        "output_base_name": None,
        "cancel_requested": False,
        "indeterminate": False,
        "stage": "queued",
        "logs": [{"time": time.strftime("%H:%M:%S"), "message": "任务已进入队列", "stage": "queued"}],
        "created_at": time.time(),
    }

    enqueue_task(
        task_id, run_video_generation,
        args=(task_id, image_items, subtitle_mode, voice),
        kwargs={
            "manuscript_override": manuscript_override,
            "speech_speed": speech_speed,
            "output_mode": output_mode,
            "voice_volume": voice_volume,
            "background_music_path": background_music_path,
            "background_music_volume": background_music_volume,
        }, kind="video", title=data.get("output_name") or "讲解视频",
        page="/generate", mode=MODE_VIDEO,
    )

    return jsonify({"success": True, "task_id": task_id})


def _manuscript_result(image_items, speech_result):
    speech_map = speech_result.get("speech") or {}
    manuscript = []
    for idx, item in enumerate(image_items):
        gid = idx + 1
        text = speech_map.get(gid, "") if isinstance(speech_map, dict) else ""
        manuscript.append({
            "page": gid,
            "file": item["file"],
            "name": item.get("name") or os.path.basename(item["file"]),
            "preview_url": f"/api/preview/{os.path.basename(item['file'])}",
            "text": text,
        })
    return {
        "success": True,
        "video_filename": speech_result.get("video_filename") or "",
        "manuscript": manuscript,
    }


def _manuscript_generation_worker(task_id, image_items):
    """后台上传图片并调用 AI，持续报告可确认进度和未知耗时阶段。"""
    manuscript_lock.acquire()
    try:
        tasks[task_id]["status"] = "processing"
        update_task_progress(task_id, 5, "准备图片与 AI 请求...", stage="prepare", log=True, indeterminate=False)
        sys.path.insert(0, os.path.dirname(__file__))
        import toolbox as pipeline
        pipeline.OUTPUT_FOLDER = get_output_folder()
        pipeline.init_output_folders()

        image_files = [item["file"] for item in image_items]

        def upload_progress(done, total, message, indeterminate=False):
            assert_not_cancelled(task_id)
            ratio = done / max(1, total)
            update_task_progress(
                task_id, 10 + ratio * 35, message,
                stage="image_upload", log=True, indeterminate=indeterminate,
            )

        image_info_list = pipeline.batch_upload_images(image_files, progress_callback=upload_progress)
        if len(image_info_list) != len(image_files):
            raise RuntimeError(f"图片上传失败：成功 {len(image_info_list)}/{len(image_files)}，请稍后重试")

        update_task_progress(task_id, 48, "图片已上传，准备分批生成文稿...", stage="ai", log=True, indeterminate=False)

        def ai_progress(done, total, message, indeterminate=False):
            assert_not_cancelled(task_id)
            if total:
                progress = 50 + 42 * done / max(1, total)
            else:
                progress = max(52, tasks[task_id].get("progress", 52))
            update_task_progress(
                task_id, progress, message,
                stage="ai", log=True, indeterminate=indeterminate,
            )

        speech_result = pipeline.generate_full_speech_result(image_info_list, progress_callback=ai_progress)
        update_task_progress(task_id, 96, "AI 文稿已返回，正在整理逐页内容...", stage="finalize", log=True, indeterminate=False)
        result = _manuscript_result(image_items, speech_result)
        tasks[task_id]["result"] = result
        tasks[task_id]["status"] = "completed"
        update_task_progress(task_id, 100, "逐页文稿生成完成", stage="completed", log=True, indeterminate=False)
    except Exception as exc:
        if tasks.get(task_id, {}).get("status") != "cancelled":
            tasks[task_id]["status"] = "failed"
            update_task_progress(
                task_id, tasks[task_id].get("progress", 0),
                f"生成文稿失败：{exc}", stage="failed", log=True, indeterminate=False,
            )
    finally:
        manuscript_lock.release()


@app.route("/api/generate-manuscript", methods=["POST"])
@queued_request("manuscript", "生成逐页文稿", "/manuscript", sync_only=True)
def generate_manuscript():
    """先上传图片并生成逐页 AI 文稿，返回可编辑的 manuscript 列表（不做视频）。"""
    data = request.get_json(silent=True) or {}
    image_items = normalize_image_items(data)
    if not image_items:
        return jsonify({"success": False, "error": "没有图片文件"}), 400

    missing_files = [
        item["file"]
        for item in image_items
        if not os.path.isfile(item["file"])
    ]
    if missing_files:
        return jsonify({
            "success": False,
            "error": "部分图片文件不存在，请重新上传素材",
            "missing_count": len(missing_files),
        }), 400

    if data.get("async"):
        task_id = str(uuid.uuid4())
        tasks[task_id] = {
            "status": "pending", "progress": 0, "message": "文稿任务排队中...",
            "stage": "queued", "indeterminate": False, "result": None,
            "cancel_requested": False,
            "logs": [{"time": time.strftime("%H:%M:%S"), "message": "文稿任务已进入队列", "stage": "queued"}],
        }
        enqueue_task(
            task_id, _manuscript_generation_worker,
            args=(task_id, image_items), kind="manuscript", title="生成逐页文稿", page="/manuscript",
        )
        return jsonify({"success": True, "task_id": task_id}), 202

    try:
        sys.path.insert(0, os.path.dirname(__file__))
        import toolbox as pipeline

        pipeline.OUTPUT_FOLDER = get_output_folder()
        pipeline.init_output_folders()

        image_files = [item["file"] for item in image_items]
        image_info_list = pipeline.batch_upload_images(image_files)
        if len(image_info_list) != len(image_files):
            return jsonify({
                "success": False,
                "error": f"图片上传失败：成功 {len(image_info_list)}/{len(image_files)}，请稍后重试",
            }), 500

        speech_result = pipeline.generate_full_speech_result(image_info_list)
        return jsonify(_manuscript_result(image_items, speech_result))
    except Exception as exc:
        return jsonify({"success": False, "error": f"生成文稿失败：{exc}"}), 500


@app.route("/api/status/<task_id>", methods=["GET"])
def get_status(task_id):
    if task_id not in tasks:
        return jsonify({"error": "任务不存在"}), 404
    # Internal task fields may contain local filesystem paths used only by
    # download routes.  Keep those out of the browser-facing status payload.
    public_task = {
        key: value for key, value in tasks[task_id].items()
        if not key.startswith("_")
    }
    return jsonify(public_task)


@app.route("/queue")
def queue_page():
    return send_from_directory(STATIC_DIR, "queue.html", max_age=0)


@app.route("/api/queue")
def queue_status():
    response = jsonify(task_queue.snapshot())
    response.headers["Cache-Control"] = "no-store"
    return response


@app.route("/api/cancel/<task_id>", methods=["POST"])
def cancel_task(task_id):
    if task_id not in tasks:
        return jsonify({"error": "任务不存在"}), 404

    if task_queue.cancel(task_id):
        return jsonify({"success": True})

    return jsonify({"error": "任务无法取消"}), 400


@app.route("/api/cleanup", methods=["POST"])
def cleanup():
    if task_queue.busy:
        return jsonify({"error": "队列仍有任务，请完成或取消后再清理素材"}), 409
    try:
        if os.path.exists(UPLOAD_FOLDER):
            shutil.rmtree(UPLOAD_FOLDER)
        os.makedirs(UPLOAD_FOLDER, exist_ok=True)
        return jsonify({"success": True})
    except Exception as exc:
        return jsonify({"error": str(exc)}), 500


def find_task_output(task_id, variant=None):
    if task_id not in tasks:
        return None
    outputs = tasks[task_id].get("outputs") or []
    for item in outputs:
        if variant is None or item.get("open_url", "").endswith(f"/{variant}"):
            return item.get("path")
    return tasks[task_id].get("output_path")


@app.route("/api/open-output-folder/<task_id>", methods=["POST"])
def open_output_folder(task_id):
    output_path = find_task_output(task_id)
    folder = os.path.dirname(output_path) if output_path else os.path.join(get_output_folder(), "video")
    if not os.path.exists(folder):
        return jsonify({"error": "输出文件夹不存在"}), 404
    open_path_cross_platform(folder)
    return jsonify({"success": True})


@app.route("/api/open-video/<task_id>", methods=["POST"])
@app.route("/api/open-video/<task_id>/<variant>", methods=["POST"])
def open_video(task_id, variant=None):
    output_path = find_task_output(task_id, variant)
    if not output_path or not os.path.exists(output_path):
        return jsonify({"error": "视频文件不存在"}), 404
    open_path_cross_platform(output_path)
    return jsonify({"success": True})


@app.route("/api/download")
@app.route("/api/download/<task_id>")
@app.route("/api/download/<task_id>/<variant>")
def download_file(task_id=None, variant=None):
    if task_id:
        video_path = find_task_output(task_id, variant)
        video_dir = os.path.dirname(video_path) if video_path else os.path.join(get_output_folder(), "video")
        filename = os.path.basename(video_path) if video_path else ""
    else:
        video_dir = os.path.join(get_output_folder(), "video")
        filename = "output.mp4"
        video_path = os.path.join(video_dir, filename)
    if not os.path.exists(video_path):
        return jsonify({"error": "视频文件不存在"}), 404
    return send_from_directory(video_dir, filename, as_attachment=True)


# 支持 Range 的视频/文件流式响应（前端 <video> 拖动进度需要）
def _ranged_file_response(path: str, as_attachment: bool = False, download_name: str = "", media_type=None):
    """以支持 HTTP Range 的方式流式返回文件（用于浏览器内预览视频/下载）。"""
    if not os.path.isfile(path):
        return jsonify({"error": "文件不存在"}), 404
    size = os.path.getsize(path)
    mime = media_type or mimetypes.guess_type(path)[0] or "application/octet-stream"
    range_hdr = request.headers.get("Range", "")
    if not range_hdr:
        send_kwargs = {
            "mimetype": mime,
            "as_attachment": as_attachment,
            "conditional": True,
        }
        if as_attachment and download_name:
            send_kwargs["download_name"] = os.path.basename(download_name)
        resp = send_file(path, **send_kwargs)
        return resp

    # 解析 Range: bytes=start-end
    try:
        unit, rng = range_hdr.split("=", 1)
        if unit.strip().lower() != "bytes":
            raise ValueError
        parts = rng.split("-")
        start = int(parts[0]) if parts[0] else 0
        end = int(parts[1]) if len(parts) > 1 and parts[1] else size - 1
        end = min(end, size - 1)
    except Exception:
        return jsonify({"error": "无效的 Range 请求"}), 400
    if start < 0 or start > end or start >= size:
        return jsonify({"error": "无效的 Range 范围"}), 416

    length = end - start + 1
    with open(path, "rb") as f:
        f.seek(start)
        data = f.read(length)
    resp = current_app.response_class(
        data, 206, mimetype=mime,
        content_type=mime,
        direct_passthrough=False,
    )
    resp.headers.set("Content-Range", f"bytes {start}-{end}/{size}")
    resp.headers.set("Accept-Ranges", "bytes")
    resp.headers.set("Content-Length", str(length))
    if as_attachment:
        from urllib.parse import quote
        safe_download_name = os.path.basename(download_name or path)
        resp.headers.set(
            "Content-Disposition",
            f"attachment; filename*=UTF-8''{quote(safe_download_name)}",
        )
    return resp


# ===================== 通用音频转换 =====================

def _audio_converter_output_filename(title, source_name, output_format, used_names):
    """Choose a stable title-based name and avoid same-batch collisions."""
    base = sanitize_filename_part(
        strip_audio_extension(title) or file_stem(source_name),
        "未命名歌曲",
    )
    extension = str(output_format or "wav").lower().lstrip(".")
    candidate = f"{base}.{extension}"
    counter = 2
    while candidate.casefold() in used_names:
        candidate = f"{base} ({counter}).{extension}"
        counter += 1
    used_names.add(candidate.casefold())
    return candidate


def _save_audio_converter_files():
    """Store uploads; recognize contents only when the queued job executes."""
    uploaded = request.files.getlist("files") or request.files.getlist("file")
    uploaded = [item for item in uploaded if item and item.filename]
    if not uploaded:
        return None, None, "请选择至少一个音频文件"
    if len(uploaded) > AUDIO_CONVERTER_MAX_FILES:
        return None, None, f"一次最多转换 {AUDIO_CONVERTER_MAX_FILES} 个音频文件"

    total_size = 0
    temp_dir = tempfile.mkdtemp(prefix="audio_converter_", dir=UPLOAD_FOLDER)
    items = []
    try:
        for index, file in enumerate(uploaded):
            source_name = os.path.basename(file.filename or "")
            file.seek(0, os.SEEK_END)
            size = file.tell()
            file.seek(0)
            if size <= 0:
                raise ValueError(f"{source_name} 文件为空")
            if size > NCM_MAX_UPLOAD_BYTES:
                raise ValueError(
                    f"{source_name} 超过 {NCM_MAX_UPLOAD_BYTES // (1024 * 1024)}MB 限制"
                )
            total_size += size
            if total_size > AUDIO_CONVERTER_MAX_TOTAL_BYTES:
                raise ValueError(
                    f"本次文件总大小不能超过 {AUDIO_CONVERTER_MAX_TOTAL_BYTES // (1024 * 1024)}MB"
                )
            source_path = os.path.join(temp_dir, f"source_{index:03d}.audio")
            file.save(source_path)
            items.append({
                "source_path": source_path,
                "source_name": source_name,
                "size_bytes": size,
            })
    except Exception as exc:
        shutil.rmtree(temp_dir, ignore_errors=True)
        return None, None, str(exc)
    return temp_dir, items, ""


def _audio_converter_worker(task_id, temp_dir, source_items, output_format):
    """Convert a batch sequentially and expose progress through ``tasks``."""
    task = tasks.get(task_id)
    if not task:
        shutil.rmtree(temp_dir, ignore_errors=True)
        return

    output_dir = os.path.join(get_output_folder(), "audio_converter", task_id)
    os.makedirs(output_dir, exist_ok=True)
    used_names = set()
    public_items = []
    output_files = []
    total = max(1, len(source_items))
    try:
        task["status"] = "processing"
        update_task_progress(
            task_id, 1, f"准备转换 {len(source_items)} 个音频文件...",
            stage="prepare", log=True, indeterminate=False,
        )
        for index, item in enumerate(source_items):
            assert_not_cancelled(task_id)
            start_progress = index * 100.0 / total
            end_progress = (index + 1) * 100.0 / total
            update_task_progress(
                task_id, start_progress, f"正在读取第 {index + 1}/{total} 个文件...",
                stage="inspect", log=True, indeterminate=True,
            )
            public_item = {
                "index": index,
                "source_name": item["source_name"],
                "status": "processing",
                "filename": "",
                "title": "",
                "artist": "",
                "album": "",
                "error": "",
            }
            output_path = ""
            try:
                info = inspect_audio(item["source_path"])
                public_item["title"] = info.get("title", "")
                public_item["artist"] = info.get("artist", "")
                public_item["album"] = info.get("album", "")
                filename = _audio_converter_output_filename(
                    public_item["title"], item["source_name"], output_format, used_names,
                )
                output_path = os.path.join(output_dir, filename)

                def on_progress(progress, message, _start=start_progress, _end=end_progress, _index=index):
                    assert_not_cancelled(task_id)
                    inner = max(0.0, min(100.0, float(progress or 0.0)))
                    overall = _start + (_end - _start) * inner / 100.0
                    stage = "inspect" if inner < 10 else ("decode" if inner < 76 else "transcode")
                    update_task_progress(
                        task_id, overall,
                        f"{_index + 1}/{total} · {message}",
                        stage=stage, log=False, indeterminate=stage == "transcode",
                    )

                converted = convert_audio(
                    item["source_path"],
                    output_path,
                    output_format=output_format,
                    progress_callback=on_progress,
                )
                public_item.update({
                    "status": "completed",
                    "filename": filename,
                    "download_url": f"/api/audio-converter/file/{task_id}/{index}?download=1",
                    "audio_url": f"/api/audio-converter/file/{task_id}/{index}",
                    "source_format": converted.get("source_format", ""),
                    "output_format": output_format,
                    "duration_sec": converted.get("duration_sec", 0),
                })
            except (AudioConversionError, NCMError, OSError, ValueError) as exc:
                public_item["status"] = "failed"
                public_item["error"] = str(exc) or "转换失败"
            public_items.append(public_item)
            output_files.append(
                output_path
                if public_item["status"] == "completed" and os.path.isfile(output_path)
                else None
            )
            completed = index + 1
            update_task_progress(
                task_id, completed * 100.0 / total,
                f"已完成 {completed}/{total} 个文件",
                stage="file_completed", log=True, indeterminate=False,
            )

        successful = [item for item in public_items if item["status"] == "completed"]
        if not successful:
            detail = next(
                (item.get("error") for item in public_items if item.get("error")),
                "没有文件转换成功",
            )
            task["status"] = "failed"
            task["result"] = {"format": output_format, "items": public_items}
            update_task_progress(task_id, 100, f"音频转换失败：{detail}", stage="failed", log=True)
            return

        archive_path = ""
        if len(successful) > 1:
            archive_name = f"音频转换结果_{time.strftime('%Y%m%d_%H%M%S')}.zip"
            archive_path = os.path.join(output_dir, archive_name)
            with zipfile.ZipFile(archive_path, "w", compression=zipfile.ZIP_DEFLATED) as archive:
                for item, file_path in zip(public_items, output_files):
                    if item.get("status") == "completed" and file_path:
                        archive.write(file_path, arcname=item["filename"])

        task["result"] = {
            "format": output_format,
            "items": public_items,
            "success_count": len(successful),
            "failed_count": len(public_items) - len(successful),
            "zip_filename": os.path.basename(archive_path) if archive_path else "",
            "zip_url": f"/api/audio-converter/archive/{task_id}?download=1" if archive_path else "",
        }
        task["_output_files"] = output_files
        task["_archive_path"] = archive_path
        task["status"] = "completed"
        summary = f"音频转换完成：{len(successful)}/{len(public_items)} 个文件"
        update_task_progress(task_id, 100, summary, stage="completed", log=True, indeterminate=False)
    except Exception as exc:
        if task.get("status") != "cancelled":
            task["status"] = "failed"
            update_task_progress(
                task_id, task.get("progress", 0), f"音频转换失败：{exc}",
                stage="failed", log=True, indeterminate=False,
            )
        print(f"音频转换任务失败：{exc}")
    finally:
        shutil.rmtree(temp_dir, ignore_errors=True)


@app.route("/api/audio-converter/status", methods=["GET"])
def audio_converter_status():
    payload = audio_conversion_status()
    payload["max_files"] = AUDIO_CONVERTER_MAX_FILES
    payload["max_total_mb"] = AUDIO_CONVERTER_MAX_TOTAL_BYTES // (1024 * 1024)
    return jsonify(payload)


@app.route("/api/audio-converter/convert", methods=["POST"])
def audio_converter_convert():
    readiness = audio_conversion_status()
    if not readiness.get("ready"):
        return jsonify({"error": readiness.get("reason") or "音频转换器未就绪", "engine": readiness}), 503
    if not _parse_singing_bool(request.form.get("consent")):
        return jsonify({"error": "请确认仅转换你拥有使用权的本地文件"}), 400
    output_format = (request.form.get("format") or "wav").strip().lower().lstrip(".")
    if output_format not in AUDIO_OUTPUT_FORMATS:
        return jsonify({"error": "不支持的输出格式，请选择页面列出的音频格式"}), 400
    if output_format not in readiness.get("output_formats", []):
        return jsonify({"error": "本机暂不支持该输出格式，请选择其他格式"}), 503
    temp_dir, source_items, reason = _save_audio_converter_files()
    if reason:
        return jsonify({"error": reason}), 400

    task_id = str(uuid.uuid4())
    tasks[task_id] = {
        "type": "audio_conversion",
        "status": "pending",
        "progress": 0,
        "message": "音频转换任务排队中...",
        "stage": "queued",
        "indeterminate": False,
        "result": None,
        "format": output_format,
        "file_count": len(source_items),
        "cancel_requested": False,
        "_output_files": [],
        "_archive_path": "",
        "logs": [{
            "time": time.strftime("%H:%M:%S"),
            "message": "音频转换任务已进入队列",
            "stage": "queued",
        }],
    }
    enqueue_task(
        task_id, _audio_converter_worker,
        args=(task_id, temp_dir, source_items, output_format),
        kind="audio_conversion", title=f"转换 {len(source_items)} 个音频 → {output_format.upper()}", page="/audio-converter",
        cleanup=lambda: shutil.rmtree(temp_dir, ignore_errors=True),
    )
    return jsonify({
        "task_id": task_id,
        "format": output_format,
        "file_count": len(source_items),
    }), 202


@app.route("/api/audio-converter/file/<task_id>/<int:index>", methods=["GET"])
def audio_converter_file(task_id, index):
    if not re.fullmatch(r"[0-9a-f-]{36}", str(task_id or "")):
        return jsonify({"error": "文件不存在"}), 404
    task = tasks.get(str(task_id)) or {}
    output_files = task.get("_output_files") or []
    if index < 0 or index >= len(output_files) or not output_files[index]:
        return jsonify({"error": "文件不存在或任务尚未完成"}), 404
    path = output_files[index]
    result_items = (task.get("result") or {}).get("items") or []
    result_item = next((item for item in result_items if item.get("index") == index), {})
    return _ranged_file_response(
        path,
        as_attachment=request.args.get("download") == "1",
        download_name=result_item.get("filename") or os.path.basename(path),
        media_type=AUDIO_OUTPUT_FORMATS.get(result_item.get("output_format") or task.get("format"), {}).get("mime"),
    )


@app.route("/api/audio-converter/archive/<task_id>", methods=["GET"])
def audio_converter_archive(task_id):
    if not re.fullmatch(r"[0-9a-f-]{36}", str(task_id or "")):
        return jsonify({"error": "文件不存在"}), 404
    task = tasks.get(str(task_id)) or {}
    path = task.get("_archive_path") or ""
    if not path or not os.path.isfile(path):
        return jsonify({"error": "压缩包不存在或任务尚未完成"}), 404
    return send_file(
        path,
        mimetype="application/zip",
        as_attachment=True,
        download_name=os.path.basename(path),
    )


# ===================== 背景音乐管理 =====================

def _clamp_float(value, default, minimum, maximum):
    try:
        number = float(value)
    except (TypeError, ValueError):
        number = default
    if not math.isfinite(number):
        number = default
    return max(minimum, min(maximum, number))


def _background_music_path(music_id):
    """由不透明 ID 解析背景音乐路径；不接受客户端文件路径。"""
    music_id = str(music_id or "")
    if not re.fullmatch(r"bgm_[0-9a-f]{16}", music_id):
        return None
    for ext in BACKGROUND_MUSIC_EXTENSIONS:
        candidate = os.path.join(BACKGROUND_MUSIC_DIR, music_id + ext)
        if os.path.isfile(candidate):
            return candidate
    return None


def _probe_background_music(path):
    ffprobe = resolve_ffprobe()
    if not ffprobe:
        return False, 0.0, "FFprobe 不可用，无法校验背景音乐"
    try:
        result = subprocess.run(
            [
                ffprobe, "-v", "error", "-select_streams", "a:0",
                "-show_entries", "stream=codec_type:format=duration",
                "-of", "json", path,
            ],
            capture_output=True, text=True, encoding="utf-8", errors="replace",
            timeout=30,
        )
        payload = json.loads(result.stdout or "{}") if result.returncode == 0 else {}
        streams = payload.get("streams") or []
        duration = float((payload.get("format") or {}).get("duration") or 0.0)
        if not streams or streams[0].get("codec_type") != "audio" or duration <= 0:
            return False, 0.0, "文件不包含可解码的音轨"
        return True, duration, ""
    except Exception:
        return False, 0.0, "背景音乐解析失败"


@app.route("/api/background-music", methods=["POST"])
def upload_background_music():
    file = request.files.get("file")
    if not file or not file.filename:
        return jsonify({"error": "没有选择背景音乐"}), 400
    ext = os.path.splitext(file.filename)[1].lower()
    if ext not in BACKGROUND_MUSIC_EXTENSIONS:
        return jsonify({"error": "不支持的格式，仅支持 MP3、WAV、M4A、AAC"}), 400
    file.seek(0, os.SEEK_END)
    size = file.tell()
    file.seek(0)
    if size <= 0:
        return jsonify({"error": "背景音乐文件为空"}), 400
    if size > BACKGROUND_MUSIC_MAX_BYTES:
        return jsonify({"error": "背景音乐文件不能超过 50MB"}), 413

    music_id = "bgm_" + uuid.uuid4().hex[:16]
    target = os.path.join(BACKGROUND_MUSIC_DIR, music_id + ext)
    keep_file = False
    try:
        file.save(target)
        valid, duration, reason = _probe_background_music(target)
        if not valid:
            return jsonify({"error": reason}), 400
        keep_file = True
        return jsonify({
            "music_id": music_id,
            "name": os.path.basename(file.filename),
            "duration": round(duration, 2),
            "preview_url": f"/api/background-music/{music_id}",
        }), 201
    finally:
        if not keep_file and os.path.isfile(target):
            try:
                os.remove(target)
            except OSError:
                pass


@app.route("/api/background-music/<music_id>", methods=["GET"])
def stream_background_music(music_id):
    path = _background_music_path(music_id)
    if not path:
        return jsonify({"error": "背景音乐不存在"}), 404
    return _ranged_file_response(path)


@app.route("/api/background-music/<music_id>", methods=["DELETE"])
def delete_background_music(music_id):
    if any(t.get("background_music_id") == music_id and t.get("status") in {"pending", "processing"} for t in list(tasks.values())):
        return jsonify({"error": "队列中的视频正在使用这段音乐，请完成或取消任务后移除"}), 409
    path = _background_music_path(music_id)
    if not path:
        return jsonify({"error": "背景音乐不存在"}), 404
    for attempt in range(5):
        try:
            os.remove(path)
            break
        except PermissionError:
            if attempt == 4:
                return jsonify({"error": "背景音乐正在试听，请停止播放后重试"}), 409
            time.sleep(0.05)
    return jsonify({"success": True})


# ===================== 语音管理（Edge 云端并行 + 本地克隆）=====================

@app.route("/api/voices", methods=["GET"])
def list_voices():
    # 跨进程刷新：见 9873 微调服务新登记的音色
    VOICE_REGISTRY.reload()
    settings = gpu_setup.load_gpu_voice_settings(DATA_ROOT)
    gpu_enabled = bool(settings.get("enabled", False))
    from tts_engine_settings import get_clone_engine
    active_engine = get_clone_engine(DATA_ROOT)
    # 克隆引擎只剩 GPT-SoVITS V5（CosyVoice3 已整体移除），engines 保留为
    # 单键字典，前端沿用 engines[clone_engine].ready 的读法。
    gsv_dep_ok, _gsv_dir = gpu_setup.check_dependency_gptsovits()
    engines = {
        "gptsovits": {
            "ready": gpu_enabled and gsv_dep_ok,
            "reason": "" if (gpu_enabled and gsv_dep_ok) else (
                "未启用本地克隆（主页 GPU 加速开关未开启）" if not gpu_enabled
                else "GPT-SoVITS V5 依赖未就绪：仓库/权重/venv 缺失"
            ),
        },
    }
    clone_ready = bool(engines.get(active_engine, {}).get("ready"))
    clone_reason = engines.get(active_engine, {}).get("reason", "")

    def _ref_audio_ready(meta):
        """克隆音色的参考音频是否真的还在磁盘上。

        注册表里存的可能是相对 voice_dir 的路径，也可能是历史遗留的绝对路径；
        两种都要实地检查，否则音色清单会谎报"可用"。
        """
        rel = getattr(meta, "ref_audio", "") or ""
        if not rel:
            return False
        path = rel if os.path.isabs(rel) else os.path.join(VOICE_REGISTRY.voice_dir, rel)
        return os.path.isfile(path)

    def _voice_state(meta):
        """返回 (available, availability_reason, singing_available)。

        优先级：引擎未就绪 > 参考音频缺失。引擎问题更根本，先说引擎。
        """
        if meta.type == "cloud_parallel":
            return True, "", False
        if meta.type != "gptsovits":
            return False, f"未知音色类型：{meta.type}", False
        ref_ok = _ref_audio_ready(meta)
        if not clone_ready:
            return False, clone_reason, False
        if not ref_ok:
            return False, "参考音频缺失，请重新上传该音色", False
        return True, "", meta.status == "ready"

    voices = []
    for v in VOICE_REGISTRY.list_voices():
        available, reason, singing_ok = _voice_state(v)
        voices.append({
            "id": v.id,
            "name": v.name,
            "type": v.type,
            "status": v.status,
            "deletable": v.deletable,
            "available": available,
            "availability_reason": reason,
            # 唱歌转换只用落盘的参考音频，不要求在本次请求里启用 TTS Worker。
            "singing_available": singing_ok,
            "language": getattr(v, "language", "") or "",
            "language_label": (
                CLONE_LANGUAGE_LABELS.get(getattr(v, "language", ""), "")
                if v.type == "gptsovits" else ""
            ),
            "edge_voice": getattr(v, "edge_voice", "") or "",
            "gender": getattr(v, "gender", "") or "",
            # 旧数据里的 group 可能仍是 cosyvoice3，统一归一化后返回
            "group": normalize_voice_type(getattr(v, "group", "")) or (
                "gptsovits" if v.type == "gptsovits" else "edge"
            ),
        })
    return jsonify({
        "voices": voices,
        "clone_engine": active_engine,
        "engines": engines,
        "active_engine_ready": clone_ready,
    })


# ===================== 快速 / 批量 TTS 生成（生成输出区新增通道）=====================
def _tts_clamp_speed(value):
    try:
        value = float(value)
    except (TypeError, ValueError):
        value = 1.0
    return max(0.7, min(1.5, value))


def _tts_check_voice(voice):
    """校验音色；Edge 云端不依赖 GPU，本地克隆才检查运行环境（按激活引擎）。"""
    meta = VOICE_REGISTRY.get_voice(voice or "default")
    if meta is None:
        return False, "所选音色不存在，请重新选择"
    if meta.type == "cloud_parallel":
        return True, ""
    settings = gpu_setup.load_gpu_voice_settings(DATA_ROOT)
    if not settings.get("enabled", False):
        return False, "所选本地音色不可用，请先开启 GPU 语音加速并完成依赖安装"
    dep_ok, _ = gpu_setup.check_dependency_for()
    if not dep_ok:
        return False, "GPT-SoVITS V5 依赖未就绪，请检查仓库 / 权重 / venv（见 docs/PORTABILITY.md）"
    rel = getattr(meta, "ref_audio", "") or ""
    ref_path = rel if os.path.isabs(rel) else os.path.join(VOICE_REGISTRY.voice_dir, rel)
    if not rel or not os.path.isfile(ref_path):
        return False, "该音色的参考音频缺失，请重新上传后再使用"
    return True, ""


def _concat_audio_files(paths, out_path):
    """用 ffmpeg concat demuxer 把多段音频拼成单个文件（按扩展名选择编码器）。"""
    ffmpeg = resolve_ffmpeg()
    if not ffmpeg or not paths:
        return False
    out_path = os.path.abspath(out_path)
    os.makedirs(os.path.dirname(out_path), exist_ok=True)
    list_path = out_path + ".concat.txt"
    try:
        with open(list_path, "w", encoding="utf-8") as f:
            for p in paths:
                f.write(f"file '{os.path.abspath(p)}'\n")
        codec = ["-codec:a", "libmp3lame"] if out_path.lower().endswith(".mp3") else ["-c", "copy"]
        res = subprocess.run(
            [ffmpeg, "-y", "-f", "concat", "-safe", "0", "-i", list_path, *codec, out_path],
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
        )
        return res.returncode == 0 and os.path.exists(out_path)
    except Exception:
        return False
    finally:
        try:
            os.remove(list_path)
        except OSError:
            pass


def _apply_output_volume(path, volume):
    """调整最终交付音频音量，不改写 TTS 分段缓存。"""
    ffmpeg = resolve_ffmpeg()
    if not ffmpeg or not os.path.isfile(path):
        return False
    volume = _clamp_float(volume, 1.0, 0.0, 2.0)
    stem, ext = os.path.splitext(path)
    temp_path = f"{stem}.volume-{uuid.uuid4().hex[:8]}{ext}"
    try:
        result = subprocess.run(
            [
                ffmpeg, "-y", "-i", path,
                "-af", f"volume={volume:.4f},alimiter=limit=0.95:level=0:latency=1",
                "-codec:a", "libmp3lame", "-q:a", "2", temp_path,
            ],
            capture_output=True, text=True, encoding="utf-8", errors="replace",
        )
        if result.returncode != 0 or not os.path.isfile(temp_path):
            return False
        os.replace(temp_path, path)
        return True
    finally:
        if os.path.isfile(temp_path):
            try:
                os.remove(temp_path)
            except OSError:
                pass


def _resolve_quick_image(image):
    """解析快速生成可选图片路径（限制在输出/上传目录内，防穿越）。"""
    if not image or not isinstance(image, str):
        return None
    candidates = [image, os.path.join(get_output_folder(), image), os.path.join(UPLOAD_FOLDER, image)]
    allowed_roots = [os.path.realpath(get_output_folder()), os.path.realpath(UPLOAD_FOLDER)]
    for c in candidates:
        c = os.path.abspath(c)
        try:
            inside = any(os.path.commonpath([r, c]) == r for r in allowed_roots)
        except ValueError:
            inside = False
        if inside and os.path.isfile(c):
            return c
    return None


def _quick_generate_worker(
    task_id, text, voice, speed, voice_volume=1.0,
    with_video=False, image=None,
):
    """TTS 页面单段后台任务，提供真实的分段进度。"""
    generation_lock.acquire()
    gpu_acquired = False
    try:
        tasks[task_id]["status"] = "processing"
        update_task_progress(task_id, 10, "准备语音引擎...", stage="prepare", log=True)
        sys.path.insert(0, os.path.dirname(__file__))
        import toolbox as pipeline
        pipeline.OUTPUT_FOLDER = get_output_folder()
        pipeline.init_output_folders()

        update_task_progress(task_id, 18, "等待语音引擎资源...", stage="tts", log=True, indeterminate=True)
        gpu_acquired = gpu_arbiter.acquire(block=True, timeout=1800)
        if not gpu_acquired:
            raise RuntimeError("GPU 正忙（训练中），请稍后重试")

        callback = None if _voice_is_edge(voice) else make_tts_progress_callback(
            task_id, 20, 84, "单段配音"
        )
        audio_info_list = pipeline.batch_generate_tts(
            {1: text}, None, voice=voice, data_root=DATA_ROOT,
            speech_speed=speed, progress_callback=callback,
        )
        segs = pipeline._last_all_segments
        seg_paths = [
            s.audio_path for s in segs
            if getattr(s, "status", "") in ("generated", "cached", "cached_file")
            and s.audio_path and os.path.isfile(s.audio_path)
        ]
        if not seg_paths:
            raise RuntimeError("生成失败：无音频产出")

        update_task_progress(task_id, 90, "正在合并音频片段...", stage="finalize", log=True, indeterminate=True)
        qid = uuid.uuid4().hex[:12]
        audio_out = os.path.join(get_output_folder(), f"quick_{qid}.mp3")
        if not _concat_audio_files(seg_paths, audio_out):
            raise RuntimeError("音频拼接失败")
        if not _apply_output_volume(audio_out, voice_volume):
            raise RuntimeError("音频音量处理失败")

        result = {"audio_url": f"/api/tts/file/quick_{qid}.mp3"}
        if with_video:
            img_path = _resolve_quick_image(image)
            srt_path = pipeline.generate_srt_subtitle(audio_info_list)
            update_task_progress(task_id, 94, "正在生成配套视频...", stage="video", log=True)
            try:
                pipeline.generate_video(
                    [{"file_path": img_path, "global_id": 1, "name": os.path.basename(img_path)}],
                    audio_info_list, srt_path,
                    output_filename=f"quick_{qid}.mp4", include_subtitles=True, mode="1080p",
                    voice_volume=voice_volume,
                )
                result["video_url"] = f"/api/tts/file/video/quick_{qid}.mp4"
            except Exception as exc:
                result["video_error"] = str(exc)

        tasks[task_id]["result"] = result
        tasks[task_id]["status"] = "completed"
        update_task_progress(task_id, 100, "音频生成完成", stage="completed", log=True, indeterminate=False)
    except Exception as exc:
        tasks[task_id]["status"] = "failed"
        update_task_progress(task_id, tasks[task_id].get("progress", 0), f"音频生成失败：{exc}", stage="failed", log=True)
    finally:
        if gpu_acquired:
            gpu_arbiter.release()
        generation_lock.release()


def _batch_generate_worker(task_id, lines, voice, speed):
    """批量生成后台线程：逐行 batch_generate_tts -> 复制结果 -> manifest -> ZIP。"""
    generation_lock.acquire()
    try:
        import toolbox as pipeline
        pipeline.OUTPUT_FOLDER = get_output_folder()
        pipeline.init_output_folders()

        tasks[task_id]["status"] = "processing"
        tasks[task_id]["progress"] = 10
        tasks[task_id]["message"] = "准备批量生成..."

        speech_dict = {i + 1: (lines[i] or "") for i in range(len(lines))}
        out_dir = os.path.join(get_output_folder(), f"batch_{task_id}")
        os.makedirs(out_dir, exist_ok=True)

        # 跨进程 GPU 串行锁（与 9873 训练互斥）
        gpu_arbiter.acquire(block=True)
        try:
            update_task_progress(task_id, 30, "准备分段生成配音...", stage="tts", log=True, indeterminate=True)
            audio_info_list = pipeline.batch_generate_tts(
                speech_dict, None, voice=voice, data_root=DATA_ROOT, speech_speed=speed,
                progress_callback=(
                    None if _voice_is_edge(voice)
                    else make_tts_progress_callback(task_id, 30, 88, "批量配音")
                ),
            )
        finally:
            gpu_arbiter.release()

        segs = pipeline._last_all_segments
        manifest = []
        produced = 0
        for idx, line in enumerate(lines):
            seg_for_page = [
                s for s in segs
                if int(getattr(s, "page_id", 0)) == idx + 1
                and getattr(s, "status", "") in ("generated", "cached", "cached_file")
                and s.audio_path and os.path.isfile(s.audio_path)
            ]
            if not seg_for_page:
                manifest.append({"index": idx, "text": line, "audio": None, "duration": 0.0})
                continue
            src = [s.audio_path for s in seg_for_page]
            ext = (os.path.splitext(src[0])[1] or ".mp3").lstrip(".")
            dst = os.path.join(out_dir, f"{idx}.{ext}")
            if len(src) == 1:
                shutil.copyfile(src[0], dst)
            elif not _concat_audio_files(src, dst):
                dst = src[0]  # 拼接失败则退化为首段
            dur = sum(float(getattr(s, "audio_duration", 0.0)) for s in seg_for_page)
            manifest.append({
                "index": idx, "text": line,
                "audio": os.path.basename(dst), "duration": round(dur, 2),
            })
            produced += 1

        with open(os.path.join(out_dir, "manifest.json"), "w", encoding="utf-8") as f:
            json.dump(
                {"voice": voice, "speed": speed, "count": len(lines), "items": manifest},
                f, ensure_ascii=False, indent=2,
            )

        # 打包 ZIP（逐条音频 + manifest）
        zip_path = os.path.join(get_output_folder(), f"batch_{task_id}.zip")
        with zipfile.ZipFile(zip_path, "w", zipfile.ZIP_DEFLATED) as zf:
            for root, _, files in os.walk(out_dir):
                for fn in files:
                    fp = os.path.join(root, fn)
                    zf.write(fp, os.path.relpath(fp, out_dir))

        tasks[task_id]["status"] = "completed"
        update_task_progress(task_id, 100, f"批量生成完成：{produced}/{len(lines)} 条", stage="completed", log=True)
        tasks[task_id]["zip_url"] = f"/api/tts/file/batch_{task_id}.zip"
        tasks[task_id]["result"] = {
            "produced": produced,
            "total": len(lines),
            "download_url": f"/api/tts/file/batch_{task_id}.zip",
        }
    except Exception as exc:
        tasks[task_id]["status"] = "failed"
        tasks[task_id]["message"] = f"批量生成失败：{exc}"
        print(f"批量生成失败：{exc}")
    finally:
        generation_lock.release()


@app.route("/api/tts/quick", methods=["POST"])
@queued_request("tts", "单段配音", "/tts", mode=MODE_VIDEO, sync_only=True)
def tts_quick():
    """快速生成单段：{text, voice, speed?, voice_volume?, with_video?, image?}。"""
    if not (request.get_json(silent=True) or {}).get("async") and not _ensure_video_mode():
        return jsonify({"error": "生图任务进行中，请等完成后再使用音视频功能"}), 409
    data = request.get_json(silent=True) or {}
    text = (data.get("text") or "").strip()
    if not text:
        return jsonify({"error": "缺少文本"}), 400
    voice = data.get("voice") or "default"
    speed = _tts_clamp_speed(data.get("speed", 1.0))
    voice_volume = _clamp_float(data.get("voice_volume", 1.0), 1.0, 0.0, 2.0)
    with_video = bool(data.get("with_video"))
    image = data.get("image") or None

    ok, msg = _tts_check_voice(voice)
    if not ok:
        return jsonify({"error": msg}), 409 if "不可用" in msg else 400
    if with_video and not _resolve_quick_image(image):
        return jsonify({"error": "生成视频需提供有效的 image 路径"}), 400

    if data.get("async"):
        task_id = str(uuid.uuid4())
        tasks[task_id] = {
            "status": "pending", "progress": 0, "message": "排队中...",
            "stage": "queued", "indeterminate": False, "result": None,
            "voice_volume": voice_volume,
            "voice": voice,
            "logs": [{"time": time.strftime("%H:%M:%S"), "message": "单段配音任务已进入队列", "stage": "queued"}],
        }
        enqueue_task(
            task_id, _quick_generate_worker,
            args=(task_id, text, voice, speed, voice_volume, with_video, image),
            kind="tts", title=text[:48], page="/tts", mode=MODE_VIDEO,
        )
        return jsonify({"task_id": task_id}), 202

    sys.path.insert(0, os.path.dirname(__file__))
    import toolbox as pipeline
    pipeline.OUTPUT_FOLDER = get_output_folder()
    pipeline.init_output_folders()

    # 跨进程 GPU 串行锁：覆盖 TTS + 视频编码全程，避免与 9873 训练抢卡
    # 外层 generation_lock 串行化所有写入 _last_all_segments / 固定 SRT 路径的生成路径
    generation_lock.acquire()
    if not gpu_arbiter.acquire(block=True, timeout=1800):
        generation_lock.release()
        return jsonify({"error": "GPU 正忙（训练中），请稍后重试"}), 429
    try:
        audio_info_list = pipeline.batch_generate_tts(
            {1: text}, None, voice=voice, data_root=DATA_ROOT, speech_speed=speed,
        )
        segs = pipeline._last_all_segments
        seg_paths = [
            s.audio_path for s in segs
            if getattr(s, "status", "") in ("generated", "cached", "cached_file")
            and s.audio_path and os.path.isfile(s.audio_path)
        ]
        if not seg_paths:
            return jsonify({"error": "生成失败：无音频产出"}), 500

        qid = uuid.uuid4().hex[:12]
        audio_out = os.path.join(get_output_folder(), f"quick_{qid}.mp3")
        if not _concat_audio_files(seg_paths, audio_out):
            return jsonify({"error": "音频拼接失败"}), 500
        if not _apply_output_volume(audio_out, voice_volume):
            return jsonify({"error": "音频音量处理失败"}), 500

        result = {"audio_url": f"/api/tts/file/quick_{qid}.mp3"}
        if with_video:
            img_path = _resolve_quick_image(image)
            srt_path = pipeline.generate_srt_subtitle(audio_info_list)
            try:
                pipeline.generate_video(
                    [{"file_path": img_path, "global_id": 1, "name": os.path.basename(img_path)}],
                    audio_info_list, srt_path,
                    output_filename=f"quick_{qid}.mp4", include_subtitles=True, mode="1080p",
                    voice_volume=voice_volume,
                )
                result["video_url"] = f"/api/tts/file/video/quick_{qid}.mp4"
            except Exception as e:
                result["video_error"] = str(e)
        return jsonify(result)
    finally:
        gpu_arbiter.release()
        generation_lock.release()


@app.route("/api/tts/batch", methods=["POST"])
def tts_batch():
    """批量生成：{lines[], voice, speed?} -> {task_id}（后台线程，复用 /api/status/<task_id> 轮询）。"""
    data = request.get_json(silent=True) or {}
    lines = [str(x) for x in (data.get("lines") or []) if str(x).strip()]
    if not lines:
        return jsonify({"error": "缺少文本行"}), 400
    if len(lines) > 500:
        return jsonify({"error": "单次批量上限 500 行"}), 400
    voice = data.get("voice") or "default"
    speed = _tts_clamp_speed(data.get("speed", 1.0))
    ok, msg = _tts_check_voice(voice)
    if not ok:
        return jsonify({"error": msg}), 409 if "不可用" in msg else 400

    task_id = str(uuid.uuid4())
    tasks[task_id] = {
        "status": "pending", "progress": 0, "message": "排队中...",
        "outputs": [], "zip_url": None, "result": None,
        "voice": voice,
        "stage": "queued",
        "indeterminate": False,
        "logs": [{"time": time.strftime("%H:%M:%S"), "message": "批量任务已进入队列", "stage": "queued"}],
    }
    enqueue_task(
        task_id, _batch_generate_worker,
        args=(task_id, lines, voice, speed), kind="tts_batch",
        title=f"批量配音 · {len(lines)} 段", page="/tts", mode=MODE_VIDEO,
    )
    return jsonify({"task_id": task_id})


@app.route("/api/tts/file/<path:rel>", methods=["GET"])
def tts_file(rel):
    """提供快速/批量生成产物（音频 / 视频 / ZIP）。限制在 OUTPUT_FOLDER 内。"""
    base = os.path.realpath(get_output_folder())
    target = os.path.realpath(os.path.join(base, rel))
    try:
        inside = os.path.commonpath([base, target]) == base
    except ValueError:
        inside = False
    if not inside or not os.path.isfile(target):
        return jsonify({"error": "文件不存在"}), 404
    return send_file(target, as_attachment=False)


# ===================== AI 唱歌 / Singing VC =====================

def _parse_singing_bool(value):
    return str(value or "").strip().lower() in ("1", "true", "yes", "on")


def _parse_singing_int(value, default, minimum, maximum):
    try:
        number = int(float(value))
    except (TypeError, ValueError):
        number = default
    return max(minimum, min(maximum, number))


def _resolve_singing_voice_reference(voice_id):
    """Resolve only a registered local clone reference for Singing VC."""
    VOICE_REGISTRY.reload()
    meta = VOICE_REGISTRY.get_voice(voice_id or "")
    if meta is None:
        return None, None, "所选音色不存在，请先在 TTS 页面创建克隆音色"
    if getattr(meta, "type", "") != "gptsovits":
        return None, None, "AI 唱歌需要本地克隆音色（云端 Edge 音色没有参考音频）"
    if getattr(meta, "status", "ready") != "ready":
        return None, None, "所选克隆音色还没有准备好，请稍后重试"
    rel = getattr(meta, "ref_audio", "") or ""
    if not rel:
        return None, None, "所选克隆音色没有可用的参考音频"

    voice_root = os.path.realpath(VOICE_REGISTRY.voice_dir)
    candidate = os.path.realpath(rel if os.path.isabs(rel) else os.path.join(voice_root, rel))
    allowed_roots = [
        voice_root,
        os.path.realpath(os.path.join(PROJECT_ROOT, "test_inputs")),
        os.path.realpath(os.path.join(PROJECT_ROOT, "audio_assets")),
        os.path.realpath(os.path.join(PROJECT_ROOT, "training_assets")),
    ]
    try:
        inside = any(os.path.commonpath([root, candidate]) == root for root in allowed_roots)
    except ValueError:
        inside = False
    if not inside:
        return None, None, "克隆音色参考音频路径无效"
    if not os.path.isfile(candidate):
        return None, None, "克隆音色参考音频不存在，请重新创建该音色"
    return meta, candidate, ""


def _save_singing_source(source_label="导唱"):
    """Save and validate a singing source in a task-owned temporary directory."""
    file = request.files.get("source") or request.files.get("file")
    if not file or not file.filename:
        return None, None, None, None, f"请选择{source_label}音频"
    ext = os.path.splitext(file.filename)[1].lower()
    if ext not in (".ncm", ".wav", ".mp3"):
        return None, None, None, None, f"仅支持 NCM、WAV 或 MP3 {source_label}文件"
    file.seek(0, os.SEEK_END)
    size = file.tell()
    file.seek(0)
    if size <= 0:
        return None, None, None, None, f"{source_label}文件为空"
    if size > MAX_UPLOAD_BYTES:
        return None, None, None, None, f"{source_label}文件不能超过 100MB"

    temp_dir = tempfile.mkdtemp(prefix="singing_source_", dir=UPLOAD_FOLDER)
    source_path = os.path.join(temp_dir, "source" + ext)
    try:
        file.save(source_path)
        if ext == ".ncm":
            validation = {
                "ok": True,
                "container": "ncm",
                "size_mb": round(size / (1024 * 1024), 1),
                "duration_sec": 0.0,
            }
        else:
            validation = validate_singing_source(source_path)
        if not validation.get("ok"):
            shutil.rmtree(temp_dir, ignore_errors=True)
            return None, None, None, None, validation.get("reason") or f"{source_label}文件校验失败"
        return temp_dir, source_path, validation, os.path.basename(file.filename), ""
    except Exception as exc:
        shutil.rmtree(temp_dir, ignore_errors=True)
        return None, None, None, None, f"保存{source_label}失败：{exc}"


def _singing_generate_worker(
    task_id,
    temp_dir,
    source_path,
    target_path,
    voice_id,
    source_name,
    song_name,
    source_mode,
    semi_tone_shift,
    diffusion_steps,
    auto_f0_adjust,
    auto_pitch=True,
):
    """Run one Singing VC job while keeping GPU work serialized."""
    generation_lock.acquire()
    gpu_acquired = False
    work_dir = None
    try:
        task = tasks.get(task_id)
        if not task:
            return
        task["status"] = "processing"
        update_task_progress(
            task_id, 8, "准备歌声转换引擎...", stage="prepare", log=True,
            indeterminate=True,
        )
        if task.get("cancel_requested"):
            task["status"] = "cancelled"
            update_task_progress(task_id, 0, "任务已取消", stage="cancelled", log=True)
            return

        update_task_progress(
            task_id, 18, "等待 GPU 资源（与本地语音克隆互斥）...",
            stage="prepare", log=True, indeterminate=True,
        )
        gpu_acquired = gpu_arbiter.acquire(block=True, timeout=1800)
        if not gpu_acquired:
            raise SingingVCError("GPU 正忙，请稍后重试")

        work_dir = os.path.join(get_output_folder(), "singing", f"{task_id}_work")
        os.makedirs(work_dir, exist_ok=True)

        converted_source = source_path
        if os.path.splitext(source_path)[1].lower() == ".ncm":
            update_task_progress(
                task_id, 24, "正在本机解码 NCM 音频...", stage="decode_ncm",
                log=True, indeterminate=False,
            )

            def on_ncm_progress(progress, message):
                update_task_progress(
                    task_id, 24 + min(6.0, max(0.0, float(progress or 0.0)) * 0.06),
                    message, stage="decode_ncm", log=False, indeterminate=False,
                )

            decoded_source = os.path.join(work_dir, "ncm_source.wav")
            convert_ncm(
                source_path,
                decoded_source,
                output_format="wav",
                progress_callback=on_ncm_progress,
            )
            decoded_validation = validate_singing_source(decoded_source)
            if not decoded_validation.get("ok"):
                raise SingingVCError(decoded_validation.get("reason") or "NCM 解码后的音频无法使用")
            tasks[task_id]["source_duration_sec"] = decoded_validation.get("duration_sec", 0.0)
            converted_source = decoded_source
            update_task_progress(
                task_id, 30, "NCM 解码完成，准备歌声转换...", stage="decode_ncm",
                log=True, indeterminate=False,
            )

        assert_not_cancelled(task_id)
        separation = None
        if source_mode == "original":
            update_task_progress(
                task_id, 30, "正在从原曲中分离人声与伴奏；首次运行可能需要下载分离模型...",
                stage="separate", log=True, indeterminate=True,
            )

            def on_separation_log(_line):
                update_task_progress(
                    task_id, 36, "正在分离原曲人声与伴奏...", stage="separate",
                    log=False, indeterminate=True,
                )

            separation = separate_song(
                converted_source,
                os.path.join(work_dir, "separation"),
                progress_callback=on_separation_log,
            )
            converted_source = separation["vocals_path"]
            update_task_progress(
                task_id, 48, "人声分离完成，正在转换目标音色...",
                stage="convert", log=True, indeterminate=True,
            )
        else:
            update_task_progress(
                task_id, 30, "正在加载歌声转换模型；首次运行可能需要下载模型...",
                stage="convert", log=True, indeterminate=True,
            )

        # ===== 自动音域匹配：把人声与伴奏整体移调到目标音色的舒适音区 =====
        effective_shift = semi_tone_shift
        pitch_note = ""
        if auto_pitch and semi_tone_shift == 0:
            update_task_progress(
                task_id, 50, "正在分析音域，自动匹配音高...",
                stage="pitch", log=True, indeterminate=True,
            )
            profile = probe_pitch_profile(converted_source, target_path)
            if profile.get("ok"):
                suggested, reason = suggest_pitch_shift(profile)
                effective_shift = suggested
                pitch_note = (
                    f"自动移调 {suggested:+d} 半音（{reason}）"
                    if suggested else f"音高无需调整（{reason}）"
                )
                tasks[task_id]["auto_pitch_shift"] = suggested
                update_task_progress(
                    task_id, 52, pitch_note,
                    stage="pitch", log=True, indeterminate=False,
                )
            else:
                update_task_progress(
                    task_id, 52, f"音域分析跳过：{profile.get('error') or '未知原因'}",
                    stage="pitch", log=False, indeterminate=False,
                )

        assert_not_cancelled(task_id)
        def on_engine_log(_line):
            update_task_progress(
                task_id, 82, "正在完成歌声音色转换...", stage="convert",
                log=False, indeterminate=True,
            )

        converted = run_conversion(
            converted_source,
            target_path,
            work_dir,
            semi_tone_shift=effective_shift,
            diffusion_steps=diffusion_steps,
            auto_f0_adjust=False if auto_pitch or source_mode == "original" else auto_f0_adjust,
            progress_callback=on_engine_log,
        )

        assert_not_cancelled(task_id)
        final_audio = converted["path"]
        final_duration = converted.get("duration_sec", 0.0)
        if source_mode == "original":
            accompaniment_path = separation["accompaniment_path"]
            if effective_shift:
                update_task_progress(
                    task_id, 92, f"正在把伴奏同步移调 {effective_shift:+d} 半音...",
                    stage="mix", log=True, indeterminate=True,
                )
                shifted = shift_pitch(
                    accompaniment_path,
                    effective_shift,
                    os.path.join(work_dir, "accompaniment_shifted.wav"),
                )
                accompaniment_path = shifted["path"]
            update_task_progress(
                task_id, 93, "正在把转换后的人声混回原伴奏...",
                stage="mix", log=True, indeterminate=True,
            )
            mixed = mix_audio(
                converted["path"],
                accompaniment_path,
                os.path.join(work_dir, "mixed.wav"),
            )
            final_audio = mixed["path"]
            final_duration = mixed.get("duration_sec", final_duration)

        assert_not_cancelled(task_id)
        update_task_progress(
            task_id, 96, "正在整理 WAV 输出...", stage="finalize", log=True,
            indeterminate=True,
        )
        output_dir = os.path.join(get_output_folder(), "singing")
        os.makedirs(output_dir, exist_ok=True)
        final_path = os.path.join(output_dir, f"{task_id}.wav")
        shutil.copyfile(final_audio, final_path)
        voice_name = task.get("voice_name") or voice_id
        result = {
            "audio_url": f"/api/singing/file/{task_id}",
            "download_url": f"/api/singing/file/{task_id}?download=1",
            "filename": build_singing_filename(song_name, voice_name, source_name),
            "song_name": song_name,
            "duration_sec": final_duration,
            "source_name": source_name,
            "source_mode": source_mode,
            "mode_label": "原曲模式" if source_mode == "original" else "已分离人声",
            "voice_id": voice_id,
            "semi_tone_shift": semi_tone_shift,
            "pitch_shift_applied": effective_shift,
            "pitch_note": pitch_note,
            "auto_pitch": auto_pitch,
            "diffusion_steps": diffusion_steps,
        }
        task["result"] = result
        task["status"] = "completed"
        update_task_progress(
            task_id, 100, "AI 唱歌转换完成", stage="completed", log=True,
            indeterminate=False,
        )
    except Exception as exc:
        task = tasks.get(task_id)
        if task and task.get("status") != "cancelled":
            task["status"] = "failed"
            update_task_progress(
                task_id, task.get("progress", 0), f"AI 唱歌失败：{exc}",
                stage="failed", log=True, indeterminate=False,
            )
        print(f"AI 唱歌任务失败：{exc}")
    finally:
        if gpu_acquired:
            gpu_arbiter.release()
        if work_dir:
            shutil.rmtree(work_dir, ignore_errors=True)
        shutil.rmtree(temp_dir, ignore_errors=True)
        generation_lock.release()


@app.route("/api/singing/status", methods=["GET"])
def singing_status():
    engine = singing_vc_status()
    separation = singing_separation_status()
    ncm = ncm_converter_status()
    payload = dict(engine)
    payload["separation"] = separation
    payload["ncm"] = ncm
    payload["ncm_ready"] = bool(ncm.get("ready"))
    payload["allowed_extensions"] = sorted(
        set(payload.get("allowed_extensions") or []) | {".ncm"}
    )
    payload["original_mode_ready"] = bool(engine.get("ready") and separation.get("ready"))
    return jsonify(payload)


@app.route("/api/singing/convert", methods=["POST"])
def singing_convert():
    """Queue Singing VC: source audio + registered local clone voice."""
    engine = singing_vc_status()
    if not engine.get("ready"):
        return jsonify({"error": engine.get("reason") or "AI 唱歌引擎未就绪", "engine": engine}), 503

    source_mode = (request.form.get("source_mode") or request.form.get("mode") or "vocal").strip().lower()
    if source_mode not in {"original", "vocal"}:
        return jsonify({"error": "source_mode 只支持 original 或 vocal"}), 400
    separation = None
    if source_mode == "original":
        separation = singing_separation_status()
        if not separation.get("ready"):
            return jsonify({
                "error": separation.get("reason") or "原曲模式需要先配置人声分离环境",
                "engine": engine,
                "separation": separation,
            }), 503

    source_file = request.files.get("source") or request.files.get("file")
    source_ext = os.path.splitext((source_file.filename if source_file else "") or "")[1].lower()
    if source_ext == ".ncm":
        ncm_ready = ncm_converter_status()
        if not ncm_ready.get("ready"):
            return jsonify({
                "error": ncm_ready.get("reason") or "NCM 解码器未就绪",
                "ncm": ncm_ready,
            }), 503

    if not _parse_singing_bool(request.form.get("consent")):
        return jsonify({"error": "请确认你拥有导唱与目标声音的使用授权"}), 400

    voice_id = (request.form.get("voice_id") or request.form.get("voice") or "").strip()
    requested_song_name = (request.form.get("song_name") or "").strip()
    meta, target_path, reason = _resolve_singing_voice_reference(voice_id)
    if reason:
        return jsonify({"error": reason}), 400

    source_label = "原曲" if source_mode == "original" else "导唱"
    temp_dir, source_path, validation, source_name, source_reason = _save_singing_source(source_label)
    if source_reason:
        return jsonify({"error": source_reason}), 400
    song_name = resolve_singing_song_name(requested_song_name, source_name, source_path)

    semi_tone_shift = _parse_singing_int(
        request.form.get("semi_tone_shift", 0), 0,
        MIN_SEMITONE_SHIFT, MAX_SEMITONE_SHIFT,
    )
    diffusion_steps = _parse_singing_int(
        request.form.get("diffusion_steps", DEFAULT_DIFFUSION_STEPS),
        DEFAULT_DIFFUSION_STEPS, 4, 80,
    )
    auto_f0_adjust = _parse_singing_bool(request.form.get("auto_f0_adjust"))
    # 自动音域匹配默认开启；前端显式传 auto_pitch=false 时才尊重手动音高值
    auto_pitch_raw = request.form.get("auto_pitch")
    auto_pitch = True if auto_pitch_raw is None else _parse_singing_bool(auto_pitch_raw)
    task_id = str(uuid.uuid4())
    tasks[task_id] = {
        "type": "singing_vc",
        "status": "pending",
        "progress": 0,
        "message": "排队中...",
        "stage": "queued",
        "indeterminate": False,
        "result": None,
        "voice_id": voice_id,
        "voice_name": getattr(meta, "name", voice_id),
        "source_name": source_name,
        "song_name": song_name,
        "source_mode": source_mode,
        "source_duration_sec": validation.get("duration_sec", 0.0),
        "semi_tone_shift": semi_tone_shift,
        "diffusion_steps": diffusion_steps,
        "auto_f0_adjust": auto_f0_adjust,
        "auto_pitch": auto_pitch,
        "logs": [{
            "time": time.strftime("%H:%M:%S"),
            "message": "AI 唱歌任务已进入队列",
            "stage": "queued",
        }],
    }
    # Keep the submitted reference stable if the voice is changed later.
    queued_reference = os.path.join(temp_dir, "target_reference.wav")
    shutil.copyfile(target_path, queued_reference)
    enqueue_task(
        task_id, _singing_generate_worker,
        args=(
            task_id, temp_dir, source_path, queued_reference, voice_id, source_name,
            song_name, source_mode, semi_tone_shift, diffusion_steps, auto_f0_adjust,
            auto_pitch,
        ),
        kind="singing_vc", title=song_name, page="/singing", mode=MODE_VIDEO,
        cleanup=lambda: shutil.rmtree(temp_dir, ignore_errors=True),
    )
    return jsonify({
        "task_id": task_id,
        "voice_id": voice_id,
        "voice_name": getattr(meta, "name", voice_id),
        "song_name": song_name,
        "source_mode": source_mode,
        "source_duration_sec": validation.get("duration_sec", 0.0),
    }), 202


@app.route("/api/singing/file/<task_id>", methods=["GET"])
def singing_file(task_id):
    if not re.fullmatch(r"[0-9a-f-]{36}", str(task_id or "")):
        return jsonify({"error": "文件不存在"}), 404
    path = os.path.join(get_output_folder(), "singing", f"{task_id}.wav")
    task = tasks.get(str(task_id)) or {}
    result = task.get("result") or {}
    download_name = result.get("filename") or f"ai_singing_{str(task_id)[:8]}.wav"
    return _ranged_file_response(
        path,
        as_attachment=request.args.get("download") == "1",
        download_name=download_name,
    )


@app.route("/api/voices/upload", methods=["POST"])
def upload_voice():
    if "file" not in request.files:
        return jsonify({"ok": False, "reason": "没有收到音频文件"}), 400
    file = request.files["file"]
    if not file or file.filename == "":
        return jsonify({"ok": False, "reason": "没有选择音频文件"}), 400
    ext = os.path.splitext(file.filename)[1].lower()
    if ext not in VOICE_VALIDATION.ALLOWED_EXT:
        return jsonify({"ok": False, "reason": f"不支持的格式（仅 {', '.join(VOICE_VALIDATION.ALLOWED_EXT)}）"}), 400
    file.seek(0, os.SEEK_END)
    size = file.tell()
    file.seek(0)
    size_mb = size / (1024 * 1024)
    if size_mb > VOICE_VALIDATION.MAX_SIZE_MB:
        return jsonify({"ok": False, "reason": f"文件过大，上限 {VOICE_VALIDATION.MAX_SIZE_MB}MB（当前 {size_mb:.1f}MB）"}), 413
    upload_id = "u_" + uuid.uuid4().hex[:10]
    save_path = os.path.join(UPLOAD_FOLDER, f"voice_{upload_id}{ext}")
    file.save(save_path)
    result = VOICE_VALIDATION.validate_file(save_path)
    if not result["ok"]:
        try:
            os.remove(save_path)
        except OSError:
            pass
        return jsonify(result)
    return jsonify({
        "ok": True,
        "upload_id": upload_id,
        "name": file.filename,
        "duration_sec": result.get("duration_sec", 0),
        "size_mb": round(size_mb, 1),
    })


def _voice_clip_options(form):
    """Parse the optional user-confirmed clip and light-denoise controls."""
    raw_start = (form.get("clip_start_sec") or "").strip()
    raw_duration = (form.get("clip_duration_sec") or "").strip()
    denoise = (form.get("denoise") or "").lower() in ("1", "true", "yes", "on")
    if not raw_start and not raw_duration:
        return {"clip_start": None, "clip_duration": None, "denoise": denoise}, ""
    if not raw_start or not raw_duration:
        return None, "裁剪起点和时长必须同时提供"
    try:
        clip_start = float(raw_start)
        clip_duration = float(raw_duration)
    except ValueError:
        return None, "裁剪参数无效"
    if not math.isfinite(clip_start) or not math.isfinite(clip_duration):
        return None, "裁剪参数无效"
    return {
        "clip_start": clip_start,
        "clip_duration": clip_duration,
        "denoise": denoise,
    }, ""


def _save_voice_request_file(prefix):
    """Validate request metadata and save its audio into a disposable directory."""
    file = request.files.get("file")
    if not file or not file.filename:
        return None, None, None, (jsonify({"ok": False, "reason": "请选择参考音频"}), 400)
    ext = os.path.splitext(file.filename)[1].lower()
    if ext not in VOICE_VALIDATION.ALLOWED_EXT:
        return None, None, None, (jsonify({"ok": False, "reason": "仅支持 WAV 或 MP3 音频"}), 400)
    file.seek(0, os.SEEK_END)
    size = file.tell()
    file.seek(0)
    if size <= 0 or size > VOICE_VALIDATION.MAX_SIZE_MB * 1024 * 1024:
        reason = f"音频文件为空或超过 {VOICE_VALIDATION.MAX_SIZE_MB}MB"
        return None, None, None, (jsonify({"ok": False, "reason": reason}), 400)
    temp_dir = tempfile.mkdtemp(prefix=prefix, dir=UPLOAD_FOLDER)
    source_path = os.path.join(temp_dir, f"source{ext}")
    file.save(source_path)
    validation = VOICE_VALIDATION.validate_file(source_path)
    if not validation["ok"]:
        shutil.rmtree(temp_dir, ignore_errors=True)
        return None, None, None, (jsonify(validation), 400)
    return temp_dir, source_path, validation, None


@app.route("/api/voices/analyze", methods=["POST"])
@queued_request("voice_analyze", "分析参考音频", "/tts#advanced/voice")
def analyze_voice_reference():
    """Return the recommended 3~15 second voice region for the editor."""
    temp_dir, source_path, validation, error = _save_voice_request_file("voice_analyze_")
    if error:
        return error
    try:
        analysis = VOICE_VALIDATION.analyze_clone_ref(source_path)
        if not analysis["ok"]:
            return jsonify(analysis), 400
        return jsonify({
            "ok": True,
            "source_duration_sec": validation["duration_sec"],
            "recommended_start_sec": round(analysis["start_sec"], 2),
            "recommended_duration_sec": round(analysis["duration_sec"], 2),
        })
    finally:
        shutil.rmtree(temp_dir, ignore_errors=True)


@app.route("/api/voices/preview", methods=["POST"])
def preview_voice_reference():
    """Render the selected clip with optional light denoise for user audition."""
    options, reason = _voice_clip_options(request.form)
    if reason:
        return jsonify({"ok": False, "reason": reason}), 400
    temp_dir, source_path, _validation, error = _save_voice_request_file("voice_preview_")
    if error:
        return error
    prepared_path = os.path.join(temp_dir, "preview.wav")
    prepared = VOICE_VALIDATION.prepare_clone_ref(
        source_path,
        prepared_path,
        clip_start=options["clip_start"],
        clip_duration=options["clip_duration"],
        denoise=options["denoise"],
    )
    if not prepared["ok"]:
        shutil.rmtree(temp_dir, ignore_errors=True)
        return jsonify(prepared), 400
    response = send_file(prepared_path, mimetype="audio/wav", as_attachment=False)
    response.headers["X-Voice-Clip-Start"] = str(prepared["clip_start_sec"])
    response.headers["X-Voice-Clip-Duration"] = str(prepared["duration_sec"])
    response.headers["X-Voice-Denoised"] = "1" if prepared["denoised"] else "0"
    response.call_on_close(lambda: shutil.rmtree(temp_dir, ignore_errors=True))
    return response


@app.route("/api/voices/transcribe", methods=["POST"])
@queued_request("voice_transcribe", "识别参考音频逐字稿", "/tts#advanced/voice", mode=MODE_VIDEO)
def transcribe_voice_reference():
    """Prepare the same reference clip used by cloning, then transcribe it locally."""
    language = normalize_voice_language(request.form.get("language"))
    if language is None:
        return jsonify({"ok": False, "reason": "不支持的参考音频语言"}), 400
    options, reason = _voice_clip_options(request.form)
    if reason:
        return jsonify({"ok": False, "reason": reason}), 400
    temp_dir, source_path, _validation, error = _save_voice_request_file("voice_stt_")
    if error:
        return error
    prepared_path = os.path.join(temp_dir, "speaker.wav")
    try:
        prepared = VOICE_VALIDATION.prepare_clone_ref(
            source_path,
            prepared_path,
            clip_start=options["clip_start"],
            clip_duration=options["clip_duration"],
            denoise=options["denoise"],
        )
        if not prepared["ok"]:
            return jsonify(prepared), 400
        recognized = transcribe_audio(prepared_path, language=language)
        return jsonify({
            "ok": True,
            "text": recognized["text"],
            "language": recognized.get("language") or "",
            "processing": prepared,
        })
    except Exception as exc:
        return jsonify({
            "ok": False,
            "reason": f"自动语音识别失败：{exc}",
            "needs_ref_text": True,
        }), 422
    finally:
        shutil.rmtree(temp_dir, ignore_errors=True)


@app.route("/api/voices/create", methods=["POST"])
@queued_request("voice_create", "创建克隆音色", "/tts#advanced/voice", mode=MODE_VIDEO)
def create_voice():
    """上传、自动剪切并注册一个 GPT-SoVITS V5 零样本克隆音色。"""
    file = request.files.get("file")
    name = (request.form.get("name") or "").strip()
    ref_text = (request.form.get("ref_text") or "").strip()
    language = normalize_voice_language(request.form.get("language"))
    consent = (request.form.get("consent") or "").lower() in ("1", "true", "yes", "on")
    clip_options, clip_reason = _voice_clip_options(request.form)

    if not file or not file.filename:
        return jsonify({"ok": False, "reason": "请选择参考音频"}), 400
    if not name:
        return jsonify({"ok": False, "reason": "请填写音色名称"}), 400
    if len(name) > 30:
        return jsonify({"ok": False, "reason": "音色名称不能超过 30 个字符"}), 400
    if len(ref_text) > 500:
        return jsonify({"ok": False, "reason": "参考音频逐字稿不能超过 500 个字符"}), 400
    if language is None:
        return jsonify({"ok": False, "reason": "不支持的参考音频语言"}), 400
    if not consent:
        return jsonify({"ok": False, "reason": "请确认已获得声音使用授权"}), 400
    if clip_reason:
        return jsonify({"ok": False, "reason": clip_reason}), 400

    ext = os.path.splitext(file.filename)[1].lower()
    if ext not in VOICE_VALIDATION.ALLOWED_EXT:
        return jsonify({
            "ok": False,
            "reason": f"不支持该格式，仅可上传 {', '.join(VOICE_VALIDATION.ALLOWED_EXT)}",
        }), 400

    file.seek(0, os.SEEK_END)
    size = file.tell()
    file.seek(0)
    if size <= 0:
        return jsonify({"ok": False, "reason": "音频文件为空"}), 400
    if size > VOICE_VALIDATION.MAX_SIZE_MB * 1024 * 1024:
        return jsonify({
            "ok": False,
            "reason": f"文件过大，上限 {VOICE_VALIDATION.MAX_SIZE_MB}MB",
        }), 413

    VOICE_REGISTRY.reload()
    if any(v.name.strip().casefold() == name.casefold() for v in VOICE_REGISTRY.list_voices()):
        return jsonify({"ok": False, "reason": "已有同名音色，请换一个名称"}), 409

    voice_id = "clone_" + uuid.uuid4().hex[:8]
    voice_dir = os.path.join(VOICE_REGISTRY.voice_dir, voice_id)
    temp_path = os.path.join(UPLOAD_FOLDER, f"voice_create_{voice_id}{ext}")
    wav_path = os.path.join(voice_dir, "speaker.wav")
    try:
        file.save(temp_path)
        validation = VOICE_VALIDATION.validate_file(temp_path)
        if not validation["ok"]:
            shutil.rmtree(voice_dir, ignore_errors=True)
            return jsonify(validation), 400

        prepared = VOICE_VALIDATION.prepare_clone_ref(
            temp_path,
            wav_path,
            clip_start=clip_options["clip_start"],
            clip_duration=clip_options["clip_duration"],
            denoise=clip_options["denoise"],
        )
        if not prepared["ok"]:
            shutil.rmtree(voice_dir, ignore_errors=True)
            return jsonify(prepared), 400

        stored_language = language
        transcription = {"auto_generated": False, "text": ref_text, "language": language}
        if len(ref_text) < 2:
            try:
                recognized = transcribe_audio(wav_path, language=language)
                ref_text = recognized["text"]
                detected_language = normalize_voice_language(
                    recognized.get("language"), default="auto"
                ) or "auto"
                if language == "auto":
                    stored_language = detected_language
                transcription = {
                    "auto_generated": True,
                    "text": ref_text,
                    "language": recognized.get("language") or stored_language,
                }
            except Exception as exc:
                shutil.rmtree(voice_dir, ignore_errors=True)
                return jsonify({
                    "ok": False,
                    "reason": f"未填写逐字稿，自动语音识别也未完成：{exc}",
                    "needs_ref_text": True,
                }), 422

        ref_audio_rel = os.path.join(voice_id, "speaker.wav")
        VOICE_REGISTRY.add_clone(
            name=name,
            ref_audio_rel=ref_audio_rel,
            duration_sec=prepared["duration_sec"],
            language=stored_language,
            ref_text=ref_text,
            voice_id=voice_id,
            voice_type="gptsovits",
        )
        return jsonify({
            "ok": True,
            "voice": {
                "id": voice_id,
                "name": name,
                "type": "gptsovits",
                "status": "ready",
                "deletable": True,
                "language": stored_language,
                "language_label": CLONE_LANGUAGE_LABELS.get(stored_language, ""),
            },
            "processing": {
                "source_duration_sec": prepared["source_duration_sec"],
                "duration_sec": prepared["duration_sec"],
                "clip_start_sec": prepared["clip_start_sec"],
                "auto_trimmed": prepared["auto_trimmed"],
                "denoised": prepared["denoised"],
            },
            "transcription": transcription,
        }), 201
    except Exception as exc:
        shutil.rmtree(voice_dir, ignore_errors=True)
        return jsonify({"ok": False, "reason": f"创建音色失败：{exc}"}), 500
    finally:
        try:
            os.remove(temp_path)
        except OSError:
            pass








@app.route("/api/voices/<voice_id>/rename", methods=["POST"])
def rename_voice(voice_id):
    data = request.get_json(silent=True) or {}
    new_name = (data.get("name") or "").strip()
    if not new_name:
        return jsonify({"error": "缺少 name"}), 400
    if voice_id in ("default",):
        return jsonify({"error": "默认音色不可重命名"}), 409
    if VOICE_REGISTRY.rename_clone(voice_id, new_name):
        return jsonify({"success": True})
    return jsonify({"error": "音色不存在或不可修改"}), 404


@app.route("/api/voices/<voice_id>", methods=["DELETE"])
def delete_voice(voice_id):
    if any((t.get("voice_id") or t.get("voice")) == voice_id and t.get("status") in {"pending", "processing"} for t in list(tasks.values())):
        return jsonify({"error": "队列中的任务正在使用该音色，请完成或取消任务后删除"}), 409
    if voice_id in ("default",):
        return jsonify({"error": "默认音色不可删除"}), 409
    if VOICE_REGISTRY.delete_clone(voice_id):
        return jsonify({"success": True})
    return jsonify({"error": "音色不存在"}), 404


@app.route("/api/voices/<voice_id>/download", methods=["GET"])
def download_voice(voice_id):
    """导出已训练（克隆）音色的参考音频文件。default/预设音色不支持。"""
    meta = VOICE_REGISTRY.get_voice(voice_id)
    if meta is None:
        return jsonify({"error": "音色不存在"}), 404
    # 仅本地克隆音色支持导出参考音频（cloud_parallel 是云端模型，本地无文件）
    if getattr(meta, "type", "") != "gptsovits":
        return jsonify({"error": "仅支持导出本地克隆音色的参考音频"}), 400

    rel = getattr(meta, "ref_audio", "")
    if not rel:
        return jsonify({"error": "克隆音色缺少参考音频路径"}), 404

    voice_root = os.path.realpath(VOICE_REGISTRY.voice_dir)
    abs_path = os.path.realpath(rel if os.path.isabs(rel) else os.path.join(voice_root, rel))
    # 新音色必须位于托管目录；兼容历史音色时，仅额外允许项目内的音频素材目录。
    allowed_roots = [
        voice_root,
        os.path.realpath(os.path.join(PROJECT_ROOT, "test_inputs")),
        os.path.realpath(os.path.join(PROJECT_ROOT, "audio_assets")),
        os.path.realpath(os.path.join(PROJECT_ROOT, "training_assets")),
    ]
    try:
        path_allowed = any(os.path.commonpath([root, abs_path]) == root for root in allowed_roots)
    except ValueError:
        path_allowed = False
    if not path_allowed:
        return jsonify({"error": "参考音频路径无效"}), 400
    if not os.path.isfile(abs_path):
        return jsonify({"error": "参考音频文件不存在"}), 404

    extension = os.path.splitext(abs_path)[1] or ".wav"
    download_name = sanitize_filename_part(getattr(meta, "name", "克隆音色"), "克隆音色") + extension
    return send_file(abs_path, as_attachment=True, download_name=download_name)






















# TTS 缓存目录 + 本地克隆引擎仓库目录（供缓存统计/清理直接使用）
_TTS_CACHE_DIR = os.path.join(DATA_ROOT, "tts_cache")
_CLONE_MODEL_DIR = os.path.normpath(
    os.path.join(PROJECT_ROOT, "tts_poc", "GPT-SoVITS")
)


@app.route("/api/tts-cache/stats", methods=["GET"])
def tts_cache_stats():
    """获取 TTS 缓存统计信息。"""
    try:
        from tts_cache import TtsCacheManager
        cache = TtsCacheManager(_TTS_CACHE_DIR, _CLONE_MODEL_DIR)
        stats = cache.get_stats()
        return jsonify({"success": True, "data": stats})
    except Exception as exc:
        return jsonify({"success": False, "error": str(exc)}), 500


@app.route("/api/tts-cache/clear", methods=["POST"])
def tts_cache_clear():
    """清理 TTS 配音缓存。"""
    try:
        from tts_cache import TtsCacheManager
        cache = TtsCacheManager(_TTS_CACHE_DIR, _CLONE_MODEL_DIR)
        count = cache.invalidate_all()
        return jsonify({"success": True, "data": {"cleared": count}})
    except Exception as exc:
        return jsonify({"success": False, "error": str(exc)}), 500


# ===================== 克隆引擎状态（GPT-SoVITS V5）=====================
def _clone_engines_status():
    """克隆引擎就绪状态（CosyVoice3 移除后只剩 GPT-SoVITS V5 一个键）。"""
    settings = gpu_setup.load_gpu_voice_settings(DATA_ROOT)
    gpu_enabled = bool(settings.get("enabled", False))
    gsv_dep_ok, _ = gpu_setup.check_dependency_gptsovits()
    return {
        "gptsovits": {
            "ready": gpu_enabled and gsv_dep_ok,
            "reason": "" if (gpu_enabled and gsv_dep_ok) else (
                "未启用本地克隆（主页 GPU 加速开关未开启）" if not gpu_enabled
                else "GPT-SoVITS V5 依赖未就绪：仓库/权重/venv 缺失"
            ),
        },
    }


@app.route("/api/tts/clone-engine", methods=["GET"])
def tts_clone_engine_get():
    """返回当前克隆引擎与各引擎就绪状态。"""
    from tts_engine_settings import get_clone_engine
    return jsonify({
        "success": True,
        "data": {
            "clone_engine": get_clone_engine(DATA_ROOT),
            "engines": _clone_engines_status(),
        },
    })


@app.route("/api/tts/clone-engine", methods=["PUT"])
def tts_clone_engine_set():
    """设置克隆引擎。

    CosyVoice3 移除后只剩 GPT-SoVITS V5，接口保留以兼容既有前端与脚本：
    传入 ``gptsovits``（或历史值 ``cosyvoice3``）都会被接受并落盘为 gptsovits，
    因此不会再发生引擎切换，也不存在双 Worker 争显存的问题。
    """
    from tts_engine_settings import get_clone_engine, set_clone_engine, CLONE_ENGINES
    if task_queue.busy:
        return jsonify({"success": False, "error": "请在队列空闲后再修改克隆引擎设置"}), 409
    data = request.get_json(silent=True) or {}
    try:
        previous = get_clone_engine(DATA_ROOT)
        active = set_clone_engine(DATA_ROOT, data.get("engine") or "")
    except ValueError:
        available = "/".join(CLONE_ENGINES)
        return jsonify({"success": False, "error": f"未知克隆引擎（可选: {available}）"}), 400
    return jsonify({
        "success": True,
        "data": {"clone_engine": active, "previous": previous, "engines": _clone_engines_status()},
    })


# 程序退出时关闭 Worker 进程（克隆引擎 Worker 为子进程，需显式回收以释放 GPU 显存）
import atexit


def _shutdown_worker_on_exit():
    """程序退出时关闭克隆引擎 Worker 子进程（GPT-SoVITS V5），释放 GPU 显存。

    Worker 常驻并占用显存，正常退出（Ctrl+C / 进程结束）不会自动向 Worker 发
    shutdown，Windows 下子进程也不随父进程自动终止，会残留为孤儿进程持续占卡。
    这里显式调用 shutdown_all（内部发 CMD_SHUTDOWN 并用 taskkill /F /T 回收）。
    """
    try:
        from multi_tts_voice import MultiTtsWorkerClient
        MultiTtsWorkerClient.shutdown_all()
    except Exception as exc:  # 退出阶段尽力清理，任何异常都不应阻止退出
        print(f"[WARN] 退出时关闭 Worker 失败: {exc}")
    try:
        imagegen_runner.stop()
    except Exception as exc:
        print(f"[WARN] 退出时关闭生图进程失败: {exc}")
    try:
        videogen_runner.stop()
    except Exception as exc:
        print(f"[WARN] 退出时关闭视频推理进程失败: {exc}")


atexit.register(_shutdown_worker_on_exit)


if __name__ == "__main__":
    print("==========================================")
    print("    TOOLBOX - Web 服务")
    print("==========================================")
    print("访问地址: http://127.0.0.1:5000")
    print("按 Ctrl+C 停止服务")
    print("==========================================\n")
    # 关闭 debug + reloader：debug 模式会暴露 Werkzeug debugger（Pin 泄漏），
    # reloader 会启动父子进程导致 GPT-SoVITS Worker 被启动两次占双倍显存。
    # 推荐通过 start.bat / app_launcher.py 启动（已是 debug=False）。
    app.run(host="127.0.0.1", port=5000, debug=False, use_reloader=False)
