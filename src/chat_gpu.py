# -*- coding: utf-8 -*-
"""Ollama 模型生命周期与显存探测（主进程专用，**不导入 torch**）。

背景：8GB 笔记本上 9B q4 权重 6.55GB，与 GPT-SoVITS（~4.5GB）无法共存。
本模块只负责三件事，业务编排在 chat_agent / gpu_headroom：

1. ``resident()``      —— 当前哪些模型还在显存里（1.5s TTL + stale-ok）
2. ``unload_all()``    —— 把 Ollama 侧模型全部请出显存（超时只 WARN，不抛）
3. ``probe_vram()``    —— 显存总量/余量，NVIDIA→AMD→none 三路降级，永不抛

设计约束（两机共用仓库）：
- 主进程没有 torch，禁用 ``torch.cuda.mem_get_info``；需要时走 nvidia-smi / rocm-smi。
- AMD 的 ``rocm-smi`` 常常拿不到 free，这时 ``free_gb`` 返回 None，由调用方按 total 分档，
  **不要**把 None 当 0 处理。
- 探测失败一律返回 ``backend="none"``，绝不抛异常打断请求。
- ``keep_alive`` 按显存容量分档：小卡上 Composer 用完即卸，大卡可留驻。
"""
from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import time
import urllib.request

OLLAMA_URL = (os.getenv("TOOLBOX_OLLAMA_URL") or "http://127.0.0.1:11434").rstrip("/")

# 双档模型：Router 跑 CPU（零显存、常驻），Composer 跑 GPU（独占、用完即卸）
ROUTER_MODEL = os.getenv("TOOLBOX_CHAT_ROUTER_MODEL") or "qwen35-08b-daxiaojie-v3:latest"
COMPOSER_MODEL = os.getenv("TOOLBOX_CHAT_COMPOSER_MODEL") or "qwen3.5:9b-q4_K_M"

_PING_TIMEOUT = float(os.getenv("TOOLBOX_OLLAMA_PING_TIMEOUT") or "3")
_PS_TTL = 1.5
_VRAM_TTL = 2.0

_ps_cache = {"at": 0.0, "data": []}
_vram_cache = {"at": 0.0, "data": None}


# --------------------------------------------------------------------------- HTTP
def _get_json(path: str, timeout: float = _PING_TIMEOUT):
    req = urllib.request.Request(OLLAMA_URL + path)
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return json.loads(resp.read())


def _post_json(path: str, payload: dict, timeout: float = _PING_TIMEOUT):
    req = urllib.request.Request(
        OLLAMA_URL + path,
        data=json.dumps(payload).encode("utf-8"),
        headers={"Content-Type": "application/json"},
    )
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return json.loads(resp.read())


def health() -> dict:
    """Ollama 是否在线 + 可用模型名。失败返回 ok=False，不抛。"""
    try:
        data = _get_json("/api/tags")
        names = [m.get("name", "") for m in data.get("models", [])]
        return {"ok": True, "models": names, "url": OLLAMA_URL,
                "router_ready": _has_model(names, ROUTER_MODEL),
                "composer_ready": _has_model(names, COMPOSER_MODEL)}
    except Exception as exc:
        return {"ok": False, "models": [], "url": OLLAMA_URL, "error": str(exc),
                "router_ready": False, "composer_ready": False}


def _has_model(names, wanted: str) -> bool:
    base = wanted.split(":")[0]
    return any(n == wanted or n.split(":")[0] == base for n in names)


# --------------------------------------------------------------------------- 驻留
def resident(force: bool = False) -> list:
    """当前驻留显存的模型 [{name, size_vram, size}]，1.5s TTL；失败返回上次快照。"""
    now = time.time()
    if not force and now - _ps_cache["at"] < _PS_TTL:
        return _ps_cache["data"]
    try:
        data = _get_json("/api/ps")
        models = [
            {
                "name": m.get("name", ""),
                "size_vram": int(m.get("size_vram") or 0),
                "size": int(m.get("size") or 0),
            }
            for m in (data.get("models") or [])
        ]
        _ps_cache.update(at=now, data=models)
        return models
    except Exception:
        # stale-ok：查询失败沿用上次结果，避免误判「卡已空」
        return _ps_cache["data"]


def gpu_resident_names() -> list:
    """仍在显存里的模型名（size_vram > 0）。"""
    return [m["name"] for m in resident() if m["size_vram"] > 0]


def unload_model(name: str, timeout: float = 10.0) -> bool:
    """卸载单个模型。keep_alive=0 会让 Ollama 在请求返回后立即释放。"""
    if not name:
        return False
    try:
        _post_json("/api/generate", {"model": name, "keep_alive": 0}, timeout=timeout)
        return True
    except Exception as exc:
        print(f"[WARN] 卸载模型 {name} 失败: {exc}")
        return False


def unload_all(timeout: float = 8.0, poll: float = 0.3, gpu_only: bool = True) -> dict:
    """把 Ollama 侧驻留模型请出显存。

    ``gpu_only=True``（默认）只卸真正占显存的（``size_vram > 0``）。**不要**无差别卸载
    ——Router 是 CPU 常驻（keep_alive=30m，size_vram=0），每轮踢掉它等于白付 1-3s 冷加载。
    ``gpu_only=False`` 时连纯 CPU 驻留一起卸（退出/重置场景用）。

    返回 ``{ok, unloaded, remaining, elapsed, warning}``；超时只记 warning，不抛异常
    ——调用方（gpu_headroom）还要继续停 TTS/ASR，不能因为 Ollama 慢就整体失败。
    """
    started = time.time()
    models = resident(force=True)
    if gpu_only:
        names = [m["name"] for m in models if m.get("name") and m["size_vram"] > 0]
    else:
        names = [m["name"] for m in models if m.get("name")]
    if not names:
        return {"ok": True, "unloaded": [], "remaining": [], "elapsed": 0.0, "warning": ""}

    unloaded = [n for n in names if unload_model(n)]
    deadline = started + max(1.0, timeout)
    remaining = []
    while time.time() < deadline:
        remaining = gpu_resident_names()
        if not remaining:
            break
        time.sleep(poll)

    # 再刷一次缓存，别让后续判断读到卸载前的旧快照
    resident(force=True)
    warning = ""
    if remaining:
        warning = f"Ollama 模型仍在显存: {', '.join(remaining)}（{timeout:.0f}s 超时）"
        print(f"[WARN] {warning}")
    return {"ok": not remaining, "unloaded": unloaded, "remaining": remaining,
            "elapsed": round(time.time() - started, 2), "warning": warning}


# --------------------------------------------------------------------------- 显存探测
def _silent_kwargs():
    if os.name != "nt":
        return {}
    startupinfo = subprocess.STARTUPINFO()
    startupinfo.dwFlags |= subprocess.STARTF_USESHOWWINDOW
    startupinfo.wShowWindow = 0
    return {"creationflags": subprocess.CREATE_NO_WINDOW, "startupinfo": startupinfo}


def probe_vram(force: bool = False) -> dict:
    """显存探测。返回 {backend, total_gb, free_gb, source}；失败 backend='none'，不抛。

    ``free_gb`` 可能为 None（AMD 常见），调用方需按 total 分档而不是拿 None 当 0。
    """
    now = time.time()
    cached = _vram_cache["data"]
    if not force and cached and now - _vram_cache["at"] < _VRAM_TTL:
        return cached

    info = {"backend": "none", "total_gb": None, "free_gb": None, "source": "none"}

    exe = shutil.which("nvidia-smi")
    if exe:
        try:
            out = subprocess.run(
                [exe, "--query-gpu=memory.total,memory.free",
                 "--format=csv,noheader,nounits"],
                capture_output=True, text=True, timeout=3, **_silent_kwargs(),
            )
            if out.returncode == 0 and out.stdout.strip():
                first = out.stdout.strip().splitlines()[0]
                parts = [p.strip() for p in first.split(",")]
                total_mib, free_mib = float(parts[0]), float(parts[1])
                info = {"backend": "cuda",
                        "total_gb": round(total_mib / 1024.0, 1),
                        "free_gb": round(free_mib / 1024.0, 1),
                        "source": "nvidia-smi"}
        except Exception:
            pass

    if info["backend"] == "none":
        exe = shutil.which("rocm-smi")
        if exe:
            try:
                out = subprocess.run([exe, "--showmeminfo", "vram", "--json"],
                                     capture_output=True, text=True, timeout=3,
                                     **_silent_kwargs())
                if out.returncode == 0 and out.stdout.strip():
                    data = json.loads(out.stdout)
                    total_gb = None
                    used_gb = None
                    for card in data.values():
                        if not isinstance(card, dict):
                            continue
                        for key, raw in card.items():
                            # rocm-smi 的键形如 "VRAM Total Memory (B)" /
                            # "VRAM Total Used Memory (B)"。若只看 "total" 会把
                            # 「已用」也当成总容量，16G 卡会被误判成已满。
                            norm = re.sub(r"[^a-z0-9]+", "_", str(key).lower())
                            try:
                                num = float(raw)
                            except (TypeError, ValueError):
                                continue
                            if "used" in norm:
                                if used_gb is None:
                                    used_gb = num / (1024.0 ** 3)
                            elif "vram_total" in norm or norm == "total_vram":
                                total_gb = num / (1024.0 ** 3)
                    if total_gb:
                        free_gb = None
                        if used_gb is not None:
                            free_gb = round(max(0.0, total_gb - used_gb), 1)
                        info = {"backend": "rocm", "total_gb": round(total_gb, 1),
                                "free_gb": free_gb, "source": "rocm-smi"}
            except Exception:
                pass

    _vram_cache.update(at=now, data=info)
    return info


def vram_tier() -> str:
    """按显存总量分档：8g / 16g / 24g / unknown。"""
    total = probe_vram().get("total_gb")
    if not total:
        return "unknown"
    if total < 10:
        return "8g"
    if total < 20:
        return "16g"
    return "24g"


def keep_alive_for(role: str) -> str:
    """keep_alive 策略。

    - router：跑 CPU，零显存，卸载只会白付一次冷加载 → 默认 30m 常驻。
    - composer：GPU 独占，用户要求「用完即卸」→ 默认 0。
    两者都可被 ``TOOLBOX_CHAT_ROUTER_KEEP_ALIVE`` / ``TOOLBOX_CHAT_COMPOSER_KEEP_ALIVE`` 覆盖。
    """
    env = os.getenv(f"TOOLBOX_CHAT_{role.upper()}_KEEP_ALIVE")
    if env is not None and str(env).strip() != "":
        return str(env).strip()
    if role == "router":
        return "30m"
    return "0"


# --------------------------------------------------------------------------- 推理
def chat_stream(model: str, messages: list, *, num_gpu=None, keep_alive=None,
                options: dict | None = None, timeout: float = 300.0,
                total_timeout: float | None = None, think: bool | None = None,
                on_token=None) -> dict:
    """流式调用 ``/api/chat``，返回 ``{content, tool_calls, thinking}``。

    ``timeout`` 是 urllib 的 **socket 空闲超时**，模型持续吐 token 时不会触发；
    ``total_timeout`` 才是整轮推理的硬上限，Router 必须传它，否则 base 模型
    不收尾时会一直占用 CPU，把「快速路由」变成卡死请求。
    ``on_token(piece)`` 用于把增量写进任务表（前端轮询 ``/api/status`` 取 partial_text）。
    流中任意单行解析失败都跳过，不中断整轮。
    """
    payload = {"model": model, "messages": messages, "stream": True}
    # 0.8B 档默认会先输出 thinking，把 num_predict 额度吃光后 content 为空。
    # 路由只需要一行 JSON，必须显式关掉。
    if think is not None:
        payload["think"] = bool(think)
    opts = dict(options or {})
    if num_gpu is not None:
        opts["num_gpu"] = int(num_gpu)
    if opts:
        payload["options"] = opts
    if keep_alive is not None:
        payload["keep_alive"] = str(keep_alive)

    req = urllib.request.Request(
        OLLAMA_URL + "/api/chat",
        data=json.dumps(payload).encode("utf-8"),
        headers={"Content-Type": "application/json"},
    )
    content_parts, tool_calls, thinking = [], [], []
    started = time.time()
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        for raw in resp:
            if total_timeout is not None and time.time() - started > total_timeout:
                raise TimeoutError(f"推理超过 {total_timeout:g}s，已中止")
            line = raw.decode("utf-8", "ignore").strip()
            if not line:
                continue
            try:
                chunk = json.loads(line)
            except json.JSONDecodeError:
                continue
            message = chunk.get("message") or {}
            piece = message.get("content") or ""
            if piece:
                content_parts.append(piece)
                if on_token:
                    try:
                        on_token(piece)
                    except Exception:
                        pass
            if message.get("thinking"):
                thinking.append(message["thinking"])
            for call in (message.get("tool_calls") or []):
                tool_calls.append(call)
            if chunk.get("done"):
                break
    resident(force=True)  # 刷新驻留快照，供状态条与让位判断使用
    return {"content": "".join(content_parts), "tool_calls": tool_calls,
            "thinking": "".join(thinking)}
