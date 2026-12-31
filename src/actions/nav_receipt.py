"""이번 navigate 가 연 문서의 응답을 받았는가 — DCL 시간 초과 안내용 기록 (WS-110 A, #311).

탭의 '마지막 문서 상태'는 이전 페이지의 것일 수 있어 근거가 되지 못한다(DNS 실패에도 옛 200 이 남는다). goto 직전부터 이
이동의 주 프레임 최초 요청 → 리다이렉트 사슬 → 최종 응답 → 그 요청으로 커밋된 문서를 **요청 객체의 동일성**으로 잇는다.
이벤트만 듣고 페이지를 읽지 않는다. 주소·본문·헤더 값은 보관하지 않는다.
"""

from __future__ import annotations

from typing import Any, List, Optional, Tuple

_HTML_TYPES = ("text/html", "application/xhtml+xml")


class NavReceipt:
    """goto 하나의 기록. 확인이 끝나면 close() — 여러 번 불러도 무해하다."""

    def __init__(self, page: Any) -> None:
        self.page = page
        self._frame = getattr(page, "main_frame", None)
        #: 이 이동 동안 주 프레임이 시작한 문서 요청(리다이렉트 홉 제외) — 둘 이상이면 어느 것이 이 goto 인지 모른다.
        self._starts: List[Any] = []
        #: 이상 없는 HTML 응답을 받은 요청.
        self._answered: List[Any] = []
        #: 커밋된 새 문서마다 그 요청(내부 객체, 없으면 None).
        self._commits: List[Any] = []
        #: goto 가 시간 초과로 끝난 순간의 (요청 수, 커밋 수) — 그 뒤 달라지면 다른 문서의 이야기다.
        self._frozen: Optional[Tuple[int, int]] = None
        self._undo: List[Tuple[Any, str, Any]] = []
        emitter = getattr(getattr(self._frame, "_impl_obj", None), "_event_emitter", None)
        if emitter is None or not callable(getattr(page, "on", None)):
            return
        for target, event, handler in ((page, "request", self._on_request), (page, "response", self._on_response),
                                       (emitter, "navigated", self._on_navigated)):
            try:
                target.on(event, handler)
            except Exception:  # noqa: BLE001 — 걸지 못함: 증명 없음(기존 안내)
                self.close()
                return
            self._undo.append((target, event, handler))

    def _own_document(self, request: Any) -> bool:
        return request.is_navigation_request() and request.frame is self._frame

    def _on_request(self, request: Any) -> None:
        try:
            if self._own_document(request) and request.redirected_from is None:
                self._starts.append(request)
        except Exception:  # noqa: BLE001 — 프레임을 모르는 요청: 이 탭의 문서로 세지 않는다
            pass

    def _on_response(self, response: Any) -> None:
        try:
            kind = response.headers.get("content-type", "").split(";", 1)[0].strip().lower()
            attached = "attachment" in response.headers.get("content-disposition", "").lower()
            if (self._own_document(response.request) and 200 <= response.status < 400
                    and kind in _HTML_TYPES and not attached):
                self._answered.append(response.request)
        except Exception:  # noqa: BLE001 — 읽지 못한 응답은 근거가 아니다
            pass

    def _on_navigated(self, event: Any) -> None:
        if isinstance(event, dict) and "newDocument" in event and "error" not in event:
            self._commits.append((event["newDocument"] or {}).get("request"))

    def freeze(self) -> None:
        """goto 가 시간 초과로 끝났다 — 지금까지의 문서만 이 이동의 것이다."""
        self._frozen = (len(self._starts), len(self._commits))

    def holds(self) -> bool:
        """시간 초과 순간에 이 goto 의 문서가 응답과 함께 커밋돼 있었고 **지금도** 그 문서인가(동기, 왕복 없음)."""
        if not self._undo or self._frozen != (1, 1) or self._frozen != (len(self._starts), len(self._commits)):
            return False
        committed = self._commits[0]
        for request in self._answered:
            impl = request._impl_obj  # noqa: SLF001 — 커밋 이벤트는 내부 객체(또는 그 채널)를 싣는다
            if committed is None or (committed is not impl and committed is not getattr(impl, "_channel", None)):
                continue
            while request.redirected_from is not None:
                request = request.redirected_from
            return request is self._starts[0]
        return False

    def close(self) -> None:
        undo, self._undo = self._undo, []
        for target, event, handler in undo:
            try:
                target.remove_listener(event, handler)
            except Exception:  # noqa: BLE001 — 닫힌 페이지: 무해
                pass
