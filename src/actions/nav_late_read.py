"""navigate 2단계 대기의 끝에 겹쳐 시작하는 readyState 판독 (WS-110 B, #290).

2단계(load·networkidle)가 마감까지 다 쓰면 판독에는 유예 50ms 만 남아, 문서가 이미 열렸는데도 부하에서 실패로 끝났다.
대기를 줄이면 마감 직전에 오는 정상 load 를 잃으므로, 대기는 그대로 두고 끝부분에서 판독만 겹쳐 시작한다.

쓸 수 있는 값은 **시간 초과 순간에 아직 진행 중이던** 판독뿐이다 — 먼저 끝난 값은 그 뒤 바뀐 문서를 모르므로 버린다.
"""

from __future__ import annotations

import asyncio
from typing import Any, Awaitable, Callable, List, Optional, Tuple


class LateRead:
    """navigate 하나의 겹친 판독. goto 전에 만들고(떠나는 문서 요청을 처음부터 본다) 모든 출구에서 close() 한다."""

    def __init__(self, page: Any, commits: Callable[[], Optional[int]], read: Callable[[], Awaitable[Any]],
                 loop: asyncio.AbstractEventLoop) -> None:
        self._page, self._commits, self._read, self._loop = page, commits, read, loop
        self._frame = getattr(page, "main_frame", None)
        #: 주 프레임 문서 요청 중 아직 커밋도 실패도 하지 않은 것 — 있으면 지금 문서는 떠나는 중이다.
        self._leaving: List[Any] = []
        self._task: Optional["asyncio.Task[Any]"] = None
        self._retired: List["asyncio.Task[Any]"] = []
        #: 판독을 실제로 시작한 때의 커밋 수(시작 전이면 None).
        self._began: Optional[int] = None
        #: 판독이 끝난 시각.
        self._ended = 0.0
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

    # -- 판독 --------------------------------------------------------------------------

    def arm(self, delay_s: float) -> None:
        """delay_s 뒤에 판독을 시작한다. 앞 단계의 것은 버린다."""
        self.disarm()
        if self._undo:
            self._task = self._loop.create_task(self._run(max(0.0, delay_s)))

    async def _run(self, delay_s: float) -> Any:
        await asyncio.sleep(delay_s)
        self._began = self._commits()
        try:
            return await self._read()
        finally:
            self._ended = self._loop.time()

    def disarm(self) -> None:
        task, self._task, self._began = self._task, None, None
        if task is not None:
            task.cancel()
            self._retired.append(task)

    def running(self) -> Optional["asyncio.Task[Any]"]:
        """시작했고 아직 끝나지 않은 판독 — 없으면 None(시작 전·이미 끝난 값은 버린다)."""
        if self._task is None or self._began is None or self._task.done():
            return None
        return self._task

    def proven(self, deadline: float) -> Optional[str]:
        """끝난 판독이 **지금 문서**의 열린 상태를 증명하는가(동기). 아니면 None."""
        task = self._task
        if task is None or not task.done() or task.cancelled() or task.exception() is not None:
            return None
        if self._ended > deadline or self._leaving or self._began != self._commits():
            return None
        value = task.result()
        return value if value in ("interactive", "complete") else None

    @property
    def woke(self) -> bool:
        """겹친 판독을 시작한 적이 있는가."""
        return self._began is not None

    def _unwatch(self) -> None:
        undo, self._undo = self._undo, []
        for target, event, handler in undo:
            try:
                target.remove_listener(event, handler)
            except Exception:  # noqa: BLE001 — 닫힌 페이지: 무해
                pass

    async def close(self) -> None:
        self._unwatch()
        self.disarm()
        retired, self._retired = self._retired, []
        if retired:
            await asyncio.gather(*retired, return_exceptions=True)
