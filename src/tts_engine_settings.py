# -*- coding: utf-8 -*-
"""本地克隆引擎设置（唯一引擎：GPT-SoVITS V5）。

存储在 data_root/tts_engine_settings.json：
    {"clone_engine": "gptsovits"}

历史沿革：
2026-11-16 之前此处是 GPT-SoVITS V5 / CosyVoice3 双引擎切换。CosyVoice3 已整体
移除，取值只剩 ``gptsovits`` 一个。读写接口保留（前端与调用方仍在用），并兼容
旧数据：文件里遗留的 ``"cosyvoice3"`` 在读取时归一化为 ``gptsovits``，升级后
不需要手工改 app_data，也不会因为取值非法而回落。

设计要点：
- 跨进程安全：msvcrt 文件锁（仿 voice_registry._cross_process_lock）。
- 不导入任何具体引擎模块（保持轻量、可被 gpu_setup / web_server 安全引用）。
- 引擎就绪性由 gpu_setup.check_dependency_for(engine) 单独判定；
  本模块只负责持久化用户的选择，不做依赖探测。
"""

import json
import os
from contextlib import contextmanager

try:
    import msvcrt
    _HAVE_MSVCRL = True
except Exception:  # 非 Windows 环境降级为无文件锁
    _HAVE_MSVCRL = False

CLONE_ENGINE_GPTSOVITS = "gptsovits"
# 旧取值：仅用于读取归一化，不再出现在 CLONE_ENGINES 里（前端无法再选到）。
LEGACY_CLONE_ENGINE_COSYVOICE3 = "cosyvoice3"
LEGACY_CLONE_ENGINE_ALIASES = {
    LEGACY_CLONE_ENGINE_COSYVOICE3: CLONE_ENGINE_GPTSOVITS,
}

CLONE_ENGINES = (CLONE_ENGINE_GPTSOVITS,)
DEFAULT_CLONE_ENGINE = CLONE_ENGINE_GPTSOVITS

_VALID_ENGINES = set(CLONE_ENGINES)


def normalize_clone_engine(value) -> str:
    """把任意历史取值归一化为当前合法引擎名；无法识别返回空串。"""
    engine = str(value or "").strip().lower()
    engine = LEGACY_CLONE_ENGINE_ALIASES.get(engine, engine)
    return engine if engine in _VALID_ENGINES else ""


def _settings_path(data_root: str) -> str:
    return os.path.join(data_root, "tts_engine_settings.json")


@contextmanager
def _cross_process_lock(path: str):
    """极简跨进程文件锁（Windows msvcrt），无新增依赖。"""
    if not _HAVE_MSVCRL:
        yield
        return
    lock_path = path + ".lock"
    f = open(lock_path, "a+")
    try:
        msvcrt.locking(f.fileno(), msvcrt.LK_LOCK, 1)
        yield
    finally:
        try:
            msvcrt.locking(f.fileno(), msvcrt.LK_UNLCK, 1)
        except Exception:
            pass
        try:
            f.close()
        except Exception:
            pass


def get_clone_engine(data_root: str) -> str:
    """读取当前克隆引擎；文件缺失/损坏/旧值一律归一化到默认引擎（不自动回写）。"""
    path = _settings_path(data_root)
    if os.path.isfile(path):
        try:
            with open(path, "r", encoding="utf-8") as f:
                data = json.load(f)
            engine = normalize_clone_engine((data or {}).get("clone_engine", ""))
            if engine:
                return engine
        except Exception:
            pass
    return DEFAULT_CLONE_ENGINE


def set_clone_engine(data_root: str, engine: str) -> str:
    """写入克隆引擎，返回实际生效值；非法值抛 ValueError。

    旧取值 ``cosyvoice3`` 会被接受并落盘为 ``gptsovits``（幂等升级），
    以免仍是旧配置的调用方在升级后直接报错。
    """
    normalized = normalize_clone_engine(engine)
    if not normalized:
        raw = (engine or "").strip().lower()
        raise ValueError(f"未知克隆引擎: {raw}（可选: {'/'.join(CLONE_ENGINES)}）")
    path = _settings_path(data_root)
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with _cross_process_lock(path):
        payload = {"clone_engine": normalized}
        tmp = path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(payload, f, ensure_ascii=False, indent=2)
        os.replace(tmp, path)
    return normalized
