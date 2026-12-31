"""navigate 2단계 대기의 끝에 겹쳐 시작하는 readyState 판독 (WS-110 B, #290).

2단계(load·networkidle)가 마감까지 다 쓰면 판독에는 유예 50ms 만 남아, 문서가 이미 열렸는데도 부하에서 실패로 끝났다.
대기를 줄이면 마감 직전에 오는 정상 load 를 잃으므로, 대기는 그대로 두고 끝부분에서 판독만 겹쳐 시작한다.

겹친 판독은 **렌더러를 깨우는 일만** 한다. 그 값은 시간 초과 전에 평가돼 그 뒤 바뀐 문서(document.open·이동)를 모르므로 늘
버린다 — 성공의 근거는 시간 초과 뒤에 새로 시작한 판독뿐이다. 여기서는 깨웠는지(woke)와 떠나는 중인지(leaving)만 알려 준다.
"""

from __future__ import annotations

import asyncio
from typing import Any, Awaitable, Callable, List, Optional, Tuple


class LateRead:
    """navigate 하나의 겹친 판독. goto 전에 만들고(떠나는 문서 요청을 처음부터 본다) 모든 출구에서 close() 한다."""

    def __init__(self, page: Any, read: Callable[[], Awaitable[Any]], loop: asyncio.AbstractEventLoop) -> None:
        self._read, self._loop = read, loop
        self._frame = getattr(page, "main_frame", None)
        #: 주 프레임 문서 요청 중 아직 커밋도 실패도 하지 않은 것 — 있으면 지금 문서는 떠나는 중이다.
        self._leaving: List[Any] = []
        self._task: Optional["asyncio.Task[Any]"] = None
        #: 겹친 판독을 시작한 적이 있는가 — 단계가 바뀌어도 남는다(렌더러는 이미 깨어났다).
        self.woke = False
        self._undo: List[Tuple[Any, str, Any]] = []
        emitter = getattr(getattr(self._frame, "_impl_obj", None), "_event_emitter", None)
        if emitter is None or not callable(getattr(page, "on", None)):
            return
        for target, event, handler in ((page, "request", self._on_request), (page, "requestfailed", self._on_failed),
                                       (emitter, "navigated", self._on_navigated)):
            try:
                target.on(event, handler)
            except Exception:  # noqa: BLE001 — 걸지 못함: 겹친 판독을 쓰지 않는다(기존 판독만)
                self._unwatch()
                return
            self._undo.append((target, event, handler))

    # -- 떠나는 중인 문서 요청 ----------------------------------------------------------

    def _on_request(self, request: Any) -> None:
        try:
            if request.is_navigation_request() and request.frame is self._frame:
                before = request.redirected_from
                self._leaving = [r for r in self._leaving if r is not before] + [request]
        except Exception:  # noqa: BLE001 — 프레임을 모르는 요청: 이 문서의 이동이 아니다
            pass

    def _on_failed(self, request: Any) -> None:
        self._leaving = [r for r in self._leaving if r is not request]

    def _on_navigated(self, event: Any) -> None:
        document = event.get("newDocument") if isinstance(event, dict) else None
        if not isinstance(document, dict):
            return  # 같은 문서 안 이동(해시·pushState)
        done = document.get("request")
        self._leaving = [r for r in self._leaving
                         if done is None or (done is not r._impl_obj  # noqa: SLF001 — 이벤트는 내부 객체(또는 채널)를 싣는다
                                             and done is not getattr(r._impl_obj, "_channel", None))]  # noqa: SLF001

    @property
    def leaving(self) -> bool:
        """주 프레임이 이미 다른 문서로 떠나는 중인가(동기)."""
        return bool(self._leaving)

    # -- 판독 --------------------------------------------------------------------------

    def arm(self, delay_s: float) -> None:
        """delay_s 뒤에 판독을 시작한다. 앞 단계의 것은 버린다."""
        self.disarm()
        if self._undo:
            self._task = self._loop.create_task(self._run(max(0.0, delay_s)))

    async def _run(self, delay_s: float) -> None:
        await asyncio.sleep(delay_s)
        self.woke = True
        await self._read()  # 값은 쓰지 않는다

    def disarm(self) -> None:
        task, self._task = self._task, None
        if task is not None:
            task.cancel()
            # 기다리지 않는다 — 취소된 작업은 루프가 끝낸다. 그 사이 난 판독 오류만 여기서 거둔다(미회수 경고 방지).
            task.add_done_callback(lambda t: t.cancelled() or t.exception())

    def _unwatch(self) -> None:
        undo, self._undo = self._undo, []
        for target, event, handler in undo:
            try:
                target.remove_listener(event, handler)
            except Exception:  # noqa: BLE001 — 닫힌 페이지: 무해
                pass

    def close(self) -> None:
        """리스너와 작업을 놓는다. **동기** — 정리 중에 취소돼도 뒤의 해제가 빠지지 않는다."""
        self._unwatch()
        self.disarm()
