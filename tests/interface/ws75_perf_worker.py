"""WS-99 (#288) — test_ws75_pipeline 성능 시험 전용 격리 worker(시험 보조, 제품 아님).

원래 시험과 같은 순서(빈 레지스트리 5회 → 값 4개 등록 → 5회, 매번 차가운 메모)로 `_route` 를 재되, 각 표본의 벽시계에서
**실행 대기(run-queue) 시간만** 뺀다. 러너 부하는 CPU 를 기다리는 시간을 늘려 벽시계를 부풀리지만(10/20 실패),
제품이 실제로 쓰는 시간(CPU 계산 + 자는/막힌 시간)은 그대로 남는다 — 그래서 매회 비용·처음 등록 비용 회귀는 부하에서도
같은 크기로 보인다. 실행 대기는 프로세스 단위로만 읽히는 OS(macOS)가 있어 스레드 하나인 새 자식에서 잰다.

출력: 마지막 줄 `WS99_PERF_CHILD=<json>`. 실행 대기를 읽을 수 없는 OS 는 clock='wall'(원래 시험과 같은 벽시계).
"""
from __future__ import annotations

import asyncio
import ctypes
import ctypes.util
import json
import os
import sys
import threading
import time
from typing import Any, Callable, Dict, List, Optional


def _schedstat_wait() -> Optional[Callable[[], int]]:
    """Linux: /proc/self/schedstat 둘째 값 = run-queue 대기 ns(이 스레드)."""
    path = "/proc/self/schedstat"
    try:
        with open(path) as f:
            int(f.read().split()[1])
    except (OSError, ValueError, IndexError):
        return None

    def read() -> int:
        with open(path) as f:
            return int(f.read().split()[1])
    return read


def _rusage_wait() -> Optional[Callable[[], int]]:
    """macOS: proc_pid_rusage(RUSAGE_INFO_V4) 의 runnable(실행 가능 — 실행 중 포함) − (user+system) = 실행 대기 ns."""
    if sys.platform != "darwin":
        return None
    try:
        lib = ctypes.CDLL(ctypes.util.find_library("proc") or "/usr/lib/libproc.dylib")
        system = ctypes.CDLL("/usr/lib/libSystem.dylib")
    except OSError:
        return None

    class _Info(ctypes.Structure):  # struct rusage_info_v4 (sys/resource.h)
        _fields_ = [("uuid", ctypes.c_uint8 * 16)] + [(f"f{i}", ctypes.c_uint64) for i in range(36)]

    class _Timebase(ctypes.Structure):
        _fields_ = [("numer", ctypes.c_uint32), ("denom", ctypes.c_uint32)]

    tb = _Timebase()
    if system.mach_timebase_info(ctypes.byref(tb)) != 0 or not tb.denom:
        return None
    user, sys_, runnable = 0, 1, 34  # ri_user_time, ri_system_time, ri_runnable_time (mach 시간 단위)
    pid = os.getpid()

    def read() -> int:
        info = _Info()
        if lib.proc_pid_rusage(pid, 4, ctypes.byref(info)) != 0:
            raise OSError("proc_pid_rusage")
        ticks = getattr(info, f"f{runnable}") - getattr(info, f"f{user}") - getattr(info, f"f{sys_}")
        return ticks * tb.numer // tb.denom
    try:
        read()
    except OSError:
        return None
    return read


def _mark(wait: Optional[Callable[[], int]]) -> "tuple[int, int]":
    """표본 경계. OS 는 실행 중인 구간의 대기·CPU 를 문맥 전환 때 정산한다 — 짧게 잠들어(막힘) 정산을 끝낸 뒤 읽는다.
    잠든 시간은 막힌 시간이라 양 끝에서 같은 크기로 들어가 비교(four − empty)에서 상쇄된다."""
    if wait is None:
        return time.perf_counter_ns(), 0
    time.sleep(0.0005)
    return time.perf_counter_ns(), wait()


async def _measure(runs: int = 5) -> Dict[str, Any]:
    import test_ws75_pipeline as m

    wait = _schedstat_wait() or _rusage_wait()
    clock = "wall" if wait is None else ("schedstat" if sys.platform.startswith("linux") else "rusage")
    data = m._big_observe(200_000)
    m.secret_registry.clear()

    async def best() -> float:  # 원래 `_best`: 같은 입력·같은 표본 수, 매번 차가운 메모
        samples: List[Dict[str, float]] = []
        for _ in range(runs):
            m.public_url._CONTENT_MEMO = (-1, {})
            t0, w0 = _mark(wait)
            await m._route(20_000, m.ActionType.OBSERVE_PAGE, data)
            t1, w1 = _mark(wait)
            samples.append({"wall": (t1 - t0) / 1e6, "wait": (w1 - w0) / 1e6})
        out.setdefault("samples", []).append(samples)
        return min(s["wall"] - s["wait"] for s in samples)

    out: Dict[str, Any] = {"clock": clock}
    out["empty"] = await best()
    m.secret_registry.register_secret_values(["SYNTHperfA1234", "SYNTHperfB5678", "4k2q"])
    m.secret_registry.register_url("http://h/?token=SYNTHperfC9012")
    out["four"] = await best()
    out["threads"] = threading.active_count()
    return out


if __name__ == "__main__":
    result = asyncio.run(_measure())
    print("WS99_PERF_CHILD=" + json.dumps(result), flush=True)
