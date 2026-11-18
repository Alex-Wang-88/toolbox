# -*- coding: utf-8 -*-
"""GPU 腾空编排：在加载占显存的大模型之前，把不该常驻的东西请出去。

为什么需要它：``resource_mode`` 只在**模式切换**时停资源（video / imagegen / videogen），
覆盖不到「同一个 video 模式内部」的争抢。8GB 卡上会互相踩的有四类：

| 占用者 | 典型显存 | 现状 |
|---|---|---|
| GPT-SoVITS Worker | ~4.5GB | 常驻，从不主动卸载（只是 work 结束）|
| Qwen3-ASR 常驻服务 | ~3.5GB | 靠 900s 空闲自杀，任务来了不会让 |
| ComfyUI（videogen） | ~16GB | 模式级启停，切走才杀 |
| Ollama 9B（Composer） | 6.55GB | keep_alive=0 用完即卸 |

统一入口 ``ensure_gpu_headroom(reason)``：按「代价最小的先停」顺序腾空间——
先卸 Ollama（本来就用完即卸），再卸 TTS 模型（保留 worker 进程，避免 30-60s 冷启动），
最后才停 ASR / 生成器。返回结构里说清停了谁、腾没腾出来。

设计约束：
- 主进程**不 import torch**，显存判断走 ``chat_gpu.probe_vram``（可能返回 None）。
- ``get_state()`` 出错时按「**可能已加载**」处理（fail-closed），再调一次幂等的
  ``unload_model()``；不能因为状态查询失败就漏掉一个占着 4.5GB 的 worker。
- 遍历实例必须拿 ``_instances_lock`` 快照，**不要**调 ``get_instance``（那会创建新实例）。
- 任何一步失败都不阻断后续步骤：腾空间是尽力而为，调用方按最终探测结果决策。
"""
from __future__ import annotations

import time
from contextlib import contextmanager

import chat_gpu

_LOADED_STATES = {"READY", "LOADED", "MODEL_LOADED"}


# --------------------------------------------------------------------------- TTS
def _tts_clients() -> list:
    """(engine_name, client) 快照。不触发实例创建。"""
    try:
        from multi_tts_voice import MultiTtsWorkerClient
    except Exception:
        return []
    try:
        return MultiTtsWorkerClient.snapshot_instances()
    except Exception:
        return []


def _tts_maybe_loaded(client) -> bool:
    """worker 是否**可能**占着显存。无法确认时按已加载处理（fail-closed）。"""
    try:
        probe = getattr(client, "probe_loaded", None)
        if callable(probe):
            return probe(timeout=2.0) is not False
    except Exception:
        return True
    # 老版本客户端没有 probe_loaded，退回 get_state（已知 fail-open，仅兜底）
    try:
        if not client.is_alive():
            return False
    except Exception:
        return True
    try:
        state = client.get_state() or {}
    except Exception:
        return True
    if state.get("model_loaded"):
        return True
    return str(state.get("state") or "").upper() in _LOADED_STATES


def loaded_tts_engines() -> list:
    return [name for name, client in _tts_clients() if _tts_maybe_loaded(client)]


def unload_tts_models() -> list:
    """卸载已加载的 TTS 模型，保留 worker 进程。返回被卸载的引擎名。"""
    stopped = []
    for name, client in _tts_clients():
        if not _tts_maybe_loaded(client):
            continue
        try:
            client.unload_model()
            stopped.append(name)
        except Exception as exc:
            print(f"[WARN] 卸载 TTS 模型 {name} 失败: {exc}")
    return stopped


# --------------------------------------------------------------------------- ASR
def asr_running() -> bool:
    try:
        from audio_transcriber import server_alive
        return bool(server_alive())
    except Exception:
        return False


def stop_asr(timeout: float = 6.0) -> bool:
    """让常驻 ASR 服务退出，释放 ~3.5GB。没有该服务在跑时返回 False。"""
    try:
        from audio_transcriber import shutdown_server
    except Exception:
        return False
    try:
        return bool(shutdown_server(timeout=timeout))
    except Exception as exc:
        print(f"[WARN] 关闭 ASR 服务失败: {exc}")
        return False


# --------------------------------------------------------------------------- 生成器
def stop_generators() -> list:
    """停掉生图与 ComfyUI 视频推理进程（模式级资源，代价最大，按需调用）。"""
    stopped = []
    for module_name, runner_name, label in (
        ("imagegen_client", "imagegen_runner", "生图进程"),
        ("videogen_client", "videogen_runner", "视频推理服务"),
    ):
        try:
            module = __import__(module_name, fromlist=[runner_name])
            runner = getattr(module, runner_name, None)
            if runner is not None and runner.stop():
                stopped.append(label)
        except Exception as exc:
            print(f"[WARN] 停止{label}失败: {exc}")
    return stopped


# --------------------------------------------------------------------------- 编排
def ensure_gpu_headroom(reason: str = "task", *, need_gb: float | None = None,
                        include_chat: bool = False,
                        extra_unloaders: bool = False) -> dict:
    """为大模型腾出显存。尽力而为，失败不抛。

    参数：
        reason:          诊断用，会出现在返回与日志里
        need_gb:         期望可用显存（GB）。**<=0 直接短路**，不碰任何 worker——
                         Router 跑 CPU 的场景（聊天、路由）就该走这条路，
                         避免「边听克隆配音边聊天」把 TTS 权重误杀。
        include_chat:    是否连 Ollama 的 GPU 模型一起卸（生成任务让位时开）
        extra_unloaders: 是否额外停生成器（生图/ComfyUI）
    """
    if need_gb is not None and need_gb <= 0 and not include_chat and not extra_unloaders:
        return {"skipped": True, "reason": "无需显存腾让", "freed": [], "notes": [],
                "vram": chat_gpu.probe_vram(), "elapsed": 0.0, "ok": True}

    started = time.time()
    freed, notes = [], []

    if include_chat:
        info = chat_gpu.unload_all()
        if info.get("unloaded"):
            freed.append("ollama:" + ",".join(info["unloaded"]))
        if info.get("warning"):
            notes.append(info["warning"])

    try:
        tts_stopped = unload_tts_models()
        if tts_stopped:
            freed.append("tts:" + ",".join(tts_stopped))
    except Exception as exc:
        notes.append(f"卸载 TTS 模型异常：{exc}")

    try:
        if stop_asr():
            freed.append("asr")
    except Exception as exc:
        notes.append(f"关闭 ASR 异常：{exc}")

    if extra_unloaders:
        try:
            gen_stopped = stop_generators()
            if gen_stopped:
                freed.append("generators:" + ",".join(gen_stopped))
        except Exception as exc:
            notes.append(f"停止生成器异常：{exc}")

    vram = chat_gpu.probe_vram(force=True)
    ok = True
    if need_gb is not None and need_gb > 0:
        free = vram.get("free_gb")
        if free is not None and free < need_gb:
            ok = False
            notes.append(f"显存仍不足：需要 {need_gb:.1f}GB，当前可用 {free:.1f}GB")
        elif free is None:
            notes.append("无法读取可用显存（AMD 或缺驱动），按放行处理")

    return {
        "ok": ok,
        "reason": reason,
        "freed": freed,
        "notes": notes,
        "vram": vram,
        "elapsed": round(time.time() - started, 2),
    }


# --------------------------------------------------------------------------- 互斥窗口
@contextmanager
def queue_exclusive(reason: str = "task", *, need_gb: float | None = None,
                    include_chat: bool = True, include_generators: bool = False,
                    timeout: float = 120.0):
    """**队列内 worker** 用：取跨进程 arbiter + 腾空，退出时释放。

    不要在里面再套 ``generation_lock``：那是普通 Lock，7 个 worker 已经持有，
    重入必死锁（重入由 ``thread_exclusive`` 负责）。
    """
    from gpu_arbiter import gpu_arbiter
    if not gpu_arbiter.acquire(block=True, timeout=timeout):
        raise RuntimeError("GPU 正被其它进程占用（可能是本地训练服务），请稍后再试")
    try:
        yield ensure_gpu_headroom(reason, need_gb=need_gb, include_chat=include_chat,
                                  extra_unloaders=include_generators)
    finally:
        gpu_arbiter.release()


@contextmanager
def thread_exclusive(reason: str = "task", *, need_gb: float | None = None,
                     include_chat: bool = True, timeout: float = 120.0):
    """**请求线程**用：先 ``generation_lock``，再复用 ``queue_exclusive``。

    目前 chat 一轮走队列，暂未使用；保留给未来的同步/流式端点。
    """
    import web_server
    lock = web_server.generation_lock
    lock.acquire()
    try:
        with queue_exclusive(reason, need_gb=need_gb, include_chat=include_chat,
                             timeout=timeout) as info:
            yield info
    finally:
        lock.release()


def gpu_status() -> dict:
    """供前端状态条展示：显存、档位、各占用者。"""
    return {
        "vram": chat_gpu.probe_vram(),
        "tier": chat_gpu.vram_tier(),
        "ollama_gpu": chat_gpu.gpu_resident_names(),
        "tts_loaded": loaded_tts_engines(),
        "asr_running": asr_running(),
    }
