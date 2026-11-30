"""WS-99 (#288) — test_ws75_pipeline 성능 시험 전용 격리 worker(시험 보조, 제품 아님).

원래 시험과 같은 순서·입력·표본 수(빈 레지스트리 5회 → 값 4개 등록 → 5회, 매번 차가운 메모, 각 경로 최솟값)로
`_route` 의 벽시계를 잰다. 러너 부하가 이 측정을 밀어내 벽시계 차가 부풀었다(10/20 실패) — 새 자식에서 부하의 몫만 걷어낸다.

* macOS: 이 측정 스레드를 사용자 상호작용 QoS 로 올려 러너의 바쁜 프로세스가 선점하지 못하게 한다(clock='qos-wall').
* Linux: /proc/self/schedstat 의 실행 대기(run-queue, 이 스레드)를 각 표본 벽시계에서 뺀다(clock='schedstat').
* 둘 다 아니면 원래 시험과 같은 벽시계(clock='wall').

어느 쪽이든 계산 시간과 잠든·막힌 시간은 그대로 남으므로, 처음 등록 비용·매회 비용 회귀는 부하에서도 같은 크기로 보인다.
출력: 마지막 줄 `WS99_PERF_CHILD=<json>` — empty·four 는 각 경로 5 표본 최솟값(ms).
"""
from __future__ import annotations

import asyncio
import ctypes
import json
import sys
import threading
import time
from typing import Any, Callable, Dict, List, Optional

_SCHEDSTAT = "/proc/self/schedstat"
_QOS_CLASS_USER_INTERACTIVE = 0x21


def _run_queue_wait() -> Optional[Callable[[], int]]:
    """Linux: schedstat 둘째 값 = 실행 대기 누적 ns(실행 중에 읽으면 지금까지의 대기가 모두 정산돼 있다)."""
    if not sys.platform.startswith("linux"):
        return None

    def read() -> int:
        with open(_SCHEDSTAT) as f:
            return int(f.read().split()[1])
    try:
        read()
    except (OSError, ValueError, IndexError):
        return None
    return read


def _raise_qos() -> bool:
    """macOS: 이 스레드를 USER_INTERACTIVE QoS 로(권한 불필요). 실패하면 False — 벽시계 그대로."""
    if sys.platform != "darwin":
        return False
    try:
        return ctypes.CDLL("/usr/lib/libSystem.dylib").pthread_set_qos_class_self_np(_QOS_CLASS_USER_INTERACTIVE, 0) == 0
    except (OSError, AttributeError):
        return False


async def _measure(runs: int = 5) -> Dict[str, Any]:
    import test_ws75_pipeline as m

    wait = _run_queue_wait()
    clock = "schedstat" if wait else ("qos-wall" if _raise_qos() else "wall")
    data = m._big_observe(200_000)
    m.secret_registry.clear()
    out: Dict[str, Any] = {"clock": clock, "samples": {}}

    async def best(path: str) -> float:  # 원래 `_best`: 같은 입력·같은 표본 수, 매번 차가운 메모
        samples: List[Dict[str, float]] = []
        for _ in range(runs):
            m.public_url._CONTENT_MEMO = (-1, {})
            w0 = wait() if wait else 0
            t0 = time.perf_counter_ns()
            await m._route(20_000, m.ActionType.OBSERVE_PAGE, data)
            t1 = time.perf_counter_ns()
            w1 = wait() if wait else 0
            samples.append({"wall": (t1 - t0) / 1e6, "wait": (w1 - w0) / 1e6})
        out["samples"][path] = samples
        return min(s["wall"] - s["wait"] for s in samples)

    out["empty"] = await best("empty")
    m.secret_registry.register_secret_values(["SYNTHperfA1234", "SYNTHperfB5678", "4k2q"])
    m.secret_registry.register_url("http://h/?token=SYNTHperfC9012")
    out["four"] = await best("four")
    out["threads"] = threading.active_count()
    return out


if __name__ == "__main__":
    result = asyncio.run(_measure())
    print("WS99_PERF_CHILD=" + json.dumps(result), flush=True)
