# -*- coding: utf-8 -*-
"""跨进程 GPU 串行仲裁（文件锁）。

设计要点：
- 5000（生成输出区）与 9873（训练调试区）共用同一把跨进程锁，避免两服务抢卡 OOM。
- 与既有进程内 ``multi_tts_voice._gpu_lock``（threading.Lock，防 5000 内并发）互补：
  进程内锁防线程并发，本文件锁防进程间并发。
- 跨平台：Windows 用 msvcrt 文件锁（LK_NBLCK/LK_UNLCK），POSIX 用 fcntl.flock。
- 提供阻塞 / 非阻塞 / 超时三种 acquire 语义；release 必须与 acquire 配对。

锁文件路径默认落在 ``app_data/gpu_arbiter.lock``（与 voices.json 同根目录），
确保 5000 与 9873 解析到同一文件（跨进程互斥的关键）。

并发语义（2026-11-17 重写）：
- **阻塞等待绝不持内部锁**。旧实现 ``with self._local: _lock_blocking()`` 在同进程
  两线程竞争时会自死锁（等待方持着 ``_local`` 睡觉，持有方 release 也需要 ``_local``）。
  现在改为「短临界区 + 锁外 sleep 轮询」。
- **真重入**。旧实现用 ``_held: bool``，同线程二次 acquire 直接返回 True，但任一
  release 都会解锁，造成「外层还以为持有、实际已放开」。现在用 ``_depth`` 计数 +
  ``_owner`` 线程标识，只有归零才真正解锁。
- **不用 msvcrt.LK_LOCK 阻塞**。Windows 下该函数内部重试约 10 次（≈10 秒）后抛
  OSError，``block=True, timeout=None`` 会直接炸掉调用方而不是继续排队。统一改为
  ``LK_NBLCK`` + 外层轮询。
"""

import os
import time
import threading

try:
    import msvcrt
    _HAVE_MSVC = True
except Exception:  # pragma: no cover - 非 Windows 环境
    _HAVE_MSVC = False

try:
    import fcntl
    _HAVE_FCNTL = True
except Exception:  # pragma: no cover - 非 POSIX 环境
    _HAVE_FCNTL = False


def _default_app_data() -> str:
    """解析 app_data 目录（统一复用 paths 中枢，与 web_server / finetune_app 一致）。"""
    from paths import DATA_ROOT
    return DATA_ROOT


class GpuArbiter:
    """跨进程 GPU 串行锁，支持可重入与阻塞/超时/非阻塞三种语义。"""

    def __init__(self, lock_path: str = None):
        self.lock_path = lock_path or os.path.join(_default_app_data(), "gpu_arbiter.lock")
        self._fh = None
        self._depth = 0
        self._owner = None
        # 只保护内部计数与句柄，临界区内不做任何阻塞操作
        self._state_lock = threading.Lock()
        self._unsupported_warned = False

    # ------------------------------------------------------------------ 内部
    def _open(self):
        d = os.path.dirname(self.lock_path)
        if d:
            os.makedirs(d, exist_ok=True)
        # a+b 模式：msvcrt 文件锁范式（与 voice_registry._cross_process_lock 一致）。
        # 关键：空文件的 msvcrt.locking 无法真正互斥（无可锁字节），
        # 因此确保文件至少含 1 字节，并将指针置于 0，使 LK_NBLCK 锁定同一字节触发冲突。
        fh = open(self.lock_path, "a+b")
        try:
            fh.seek(0, os.SEEK_END)
            if fh.tell() == 0:
                fh.write(b"\x00")
                fh.flush()
        except Exception:
            pass
        fh.seek(0)
        return fh

    def _warn_unsupported(self):
        if self._unsupported_warned:
            return
        self._unsupported_warned = True
        print("[WARN] 当前环境不支持跨进程 GPU 锁，已退化为非互斥模式")

    def _try_lock_locked(self) -> bool:
        """尝试获取文件锁。调用方必须持有 ``_state_lock``。

        成功时把 ``_depth`` 置 1 并记录 owner；失败返回 False 且保持原状。
        这里只做非阻塞锁（LK_NBLCK / LOCK_NB），绝不会在临界区内阻塞。
        """
        if self._depth > 0:
            return False
        try:
            if self._fh is None:
                self._fh = self._open()
            if _HAVE_MSVC:
                msvcrt.locking(self._fh.fileno(), msvcrt.LK_NBLCK, 1)
            elif _HAVE_FCNTL:
                fcntl.flock(self._fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            else:
                self._warn_unsupported()
            self._depth = 1
            self._owner = threading.get_ident()
            return True
        except (OSError, IOError):
            return False

    # ------------------------------------------------------------------ 公开
    @property
    def held(self) -> bool:
        """当前是否持有锁（仅用于诊断展示）。"""
        with self._state_lock:
            return self._depth > 0

    def acquire(self, block: bool = True, timeout: float = None, poll: float = 0.2) -> bool:
        """获取 GPU 锁。

        - block=True, timeout=None：一直轮询直到获取（后台任务用）。
        - block=True, timeout=N：最多等待 N 秒，超时返回 False。
        - block=False：立即返回是否获取成功。
        - 同一线程重复 acquire 会累加引用计数，需等量 release 才真正解锁。
        """
        me = threading.get_ident()

        with self._state_lock:
            if self._depth > 0 and self._owner == me:
                self._depth += 1
                return True
            if self._try_lock_locked():
                return True

        if not block:
            return False

        deadline = None if timeout is None else time.time() + timeout
        while True:
            # 短临界区：只做一次非阻塞尝试
            with self._state_lock:
                if self._depth > 0 and self._owner == me:
                    self._depth += 1
                    return True
                if self._try_lock_locked():
                    return True
            # 锁外等待，保证持有者能顺利 release
            if deadline is not None and time.time() >= deadline:
                return False
            time.sleep(poll)

    def release(self) -> None:
        """释放 GPU 锁（幂等；引用计数归零才真正解锁）。"""
        fh = None
        with self._state_lock:
            if self._depth <= 0:
                return
            self._depth -= 1
            if self._depth > 0:
                return
            self._owner = None
            fh = self._fh
            self._fh = None

        # 解锁与关句柄放在临界区外，避免持有 _state_lock 时做系统调用
        if fh is not None:
            try:
                if _HAVE_MSVC:
                    msvcrt.locking(fh.fileno(), msvcrt.LK_UNLCK, 1)
                elif _HAVE_FCNTL:
                    fcntl.flock(fh.fileno(), fcntl.LOCK_UN)
            except Exception:
                pass
            # 关闭文件句柄，避免跨进程文件锁在 Windows 下长期占用导致无法清理
            try:
                fh.close()
            except Exception:
                pass


# 跨进程单例：两服务 import 同一模块路径时共享同一锁文件路径
gpu_arbiter = GpuArbiter()
