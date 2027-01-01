"""19종 액션 디스패처 (PRD §4.1, §4.3).

`contracts.ActionDispatcherProtocol` 구현체.

실행 흐름 (PRD §4.3):

    [1] Staleness 검증 (dispatch 이전)
         |- 통과 -> [2]
         `- 실패 -> 자가 치유 사다리 -> 대체 요소로 [2] (부작용 없으므로 안전)
    [2] CDP 이벤트 발송
    [3] 사후조건 검증
         |- 통과 -> success
         `- 미충족 -> retry_safe 판정
                      |- Yes -> 치유 후 1회 재시도
                      `- No  -> 즉시 중단 (이중 제출 방지)

핵심 원칙: dispatch 이후 실패에서 click/submit을 재시도하지 않는다.
결제가 두 번 실행되는 것보다 실패를 보고하는 편이 낫다.

`ActionResult`는 Stage 0에서 동결된 계약이므로 필수 필드
(`current_url`, `snapshot_epoch`, `tab_id`, `retry_safe`)를 항상 채운다.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import os
import re
import time
from contextvars import ContextVar
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional, Sequence, Tuple

from contracts import ActionResult, ActionType, ErrorCode
from playwright.async_api import ElementHandle as PlaywrightElementHandle
from playwright.async_api import Locator as PlaywrightLocator
from playwright.async_api import TimeoutError as PlaywrightTimeoutError
from perception.engine import ElementHandle, PerceptionEngine
from perception.sanitizer import ACCESSIBLE_NAME_JS
from security.secrets import KEY_PATTERN as SECRET_KEY_PATTERN

from actions.covered_click import (
    COVER_CORE_JS,
    COVER_JUDGE_ALL_JS,
    COVER_JUDGE_JS,
    COVERED_CLICK_BUDGET_MS,
    COVERED_MESSAGE,
    COVERED_POINT_TIMEOUT_MS,
    click_point_view,
    covered_by_view,
    is_pointer_intercept,
    parse_judge,
    public_error_text,
)
from actions.found_point import CLICKING, FoundPoint, screen_changed
from actions.healing import (
    FailurePhase,
    HealingCandidate,
    HealingResult,
    heal,
    identity_change_refused,
    is_retry_safe,
)
from actions.verification import (
    PageStateSnapshot,
    PostConditionResult,
    StalenessReason,
    _normalize_url,
    capture_state,
    safe_page_text,
    verify_post_condition,
    verify_staleness,
)

logger = logging.getLogger(__name__)

#: WS-69: navigate 2단계 남은 시간 측정용 시계(시험이 이 이름만 바꿔 끼운다 — time.monotonic 전역 교체는 이벤트 루프를 깬다).
_monotonic = time.monotonic
#: navigate 추가 판독(readyState)이 쓸 수 있는 timeout_ms 너머 유예(WS-69 R2) — 반환 ≤ timeout_ms + 100ms.
_NAV_READ_GRACE_S = 0.05
#: WS-93 (#271-2, 사용자 결정 A): 계약 기본 timeout_ms(NavigateInput 15000)의 networkidle 은 load 뒤 최대 3초만 더 기다린다.
#: 서버가 기본값을 채우므로(model_dump) '명시'는 기본값과 다른 값으로만 구분된다(리뷰 B3) — 그 값은 기준 그대로.
_NAV_IDLE_CAP_MS = 3000.0
_NAV_IDLE_CAP_DEFAULT_TIMEOUT_MS = 15000

#: 요소를 대상으로 하지 않는 액션 (staleness 검증 대상 아님)
_ELEMENTLESS_ACTIONS = frozenset(
    {
        ActionType.OBSERVE_PAGE,
        ActionType.TAKE_SCREENSHOT,
        ActionType.NAVIGATE,
        ActionType.GO_BACK,
        ActionType.RELOAD,
        ActionType.SCROLL,
        ActionType.PRESS_KEY,
        ActionType.WAIT_FOR,
        ActionType.EXTRACT,
        ActionType.SWITCH_FRAME,
        ActionType.HANDLE_DIALOG,
        ActionType.TAB_CONTROL,
    }
)

#: 에포크를 증가시키는 액션 (PRD §4.2)
EPOCH_BUMPING_ACTIONS = frozenset(
    {ActionType.NAVIGATE, ActionType.GO_BACK, ActionType.RELOAD, ActionType.SWITCH_FRAME}
)

#: 효과 없는 클릭 뒤 한 번 더 기다렸다 다시 보는 시간. 실측(s11_popup) — 새 탭은
#: click()이 반환되고 20~50ms 뒤에 생겼다. 늦게 렌더링되는 효과도 이 안에 들면
#: 잡힌다. 효과가 이미 잡힌 클릭은 기다리지 않는다.
POPUP_GRACE_MS = 150

#: WS-97 (#280): 효과가 전혀 없는 click 만 이만큼(클릭 반환·이동 대기 뒤부터) POPUP_GRACE_MS 주기로 다시 본다.
#: 실측(리뷰 fixture): 실제 사이트의 click → 요청 → 응답 → 이동·새 탭·렌더링이 1~3초. 2000 은 2.8초 fetch 뒤
#: 이동·렌더(③b·③c)와 첫 응답 2.5초 새 탭(④a)을 놓쳤다. 효과가 이미 있으면 들어가지 않는다(정상 클릭 대기 0) —
#: 비용은 진짜 무반응 클릭만 +이만큼(그동안 작업 공간 락을 잡는다).
LATE_EFFECT_WINDOW_MS = 3000
#: WS-97 B/02: 창이 효과 없이 끝난 click 의 서버 꼬리(차단 판정)가 미결 문서를 기다리는 여유 — click 호출 시작부터
#: LATE_EFFECT_WINDOW_MS + 이만큼까지(창 + 창 안 이동 대기는 LATE_EFFECT_WINDOW_MS 안). 넘기면 판정 실패와 같은
#: challenge=None + reobserve_required.
LATE_EFFECT_TAIL_MS = 500


def click_unsatisfied_message(reason: str = "", *, window_entered: bool, document_aborted: bool = False) -> str:
    """WS-97 B4: click 사후조건 미충족(E_TIMEOUT) 문구 — dispatcher·server_signals 두 생산자가 이것만 쓴다.

    R4(R3 검증 지적 R1): window_entered 가 거짓이면(늦은 효과 창이 돌지 않은 즉시 판정) 기준 문구를 바이트까지 그대로 —
    `사후조건 미충족({reason}). click는 재시도 시 …` (reason 은 기준과 같은 판정 설명). 창 진입 전 봉투는 기준과 같다.
    window_entered 가 참(창이 끝까지 강한 근거 없이 끝남 — _late_outcome "none")일 때만 아래 3초 고정 문구(페이지 글자 0).
    document_aborted(data.nav_aborted — 문서 요청을 보냈지만 204·중단으로 새 문서가 없음)면 '확인 가능한 효과 없음' 대신
    그 사실. (인자 이름은 data 키와 다르게 둔다 — 키워드 인자도 WS-51 census 의 동적 생산자로 세진다.)
    v3: 늦은 효과 창은 강한 근거(이동·새 탭)만 보므로 글자만 바뀐 늦은 효과는 이 문구로 남는다. R3(사용자 결정 A): 대상 요소
    상태(aria-expanded·aria-pressed·checked·value)도 창 안 근거가 아니다 — 버튼 상태만 바뀐 늦은 효과도 이 문구.
    """
    if not window_entered:
        return f"사후조건 미충족({reason}). {ActionType.CLICK.value}는 재시도 시 부작용이 중복될 수 있어 중단합니다."
    if document_aborted:
        what = "문서 요청은 보냈지만 새 문서가 열리지 않음 — 응답 204·중단"
    else:
        what = (f"클릭 뒤 {LATE_EFFECT_WINDOW_MS / 1000:g}초 동안 확인 가능한 효과(이동·새 탭)가 보이지 않음"
                " — 화면 글자나 버튼 상태만 바뀌었을 수 있음")
    return (f"사후조건 미충족({what}). click 은 재시도 시 부작용이 중복될 수 있어 중단합니다 — "
            "다시 누르기 전에 observe_page·tab_control list 로 결과를 확인하세요.")


def _late_normal_doc(url: Any) -> bool:
    """WS-97 v3: 늦은 효과 창의 문서 근거가 될 수 있는 정상 문서인가 — 오류 문서(chrome-error://, unreachableUrl 도 이 주소로
    보인다)·about:blank 등 about: 문서·빈 주소는 아니다."""
    u = str(url or "")
    return bool(u) and not u.startswith(("chrome-error://", "about:"))


def _late_same_but_fragment(a: str, b: str) -> bool:
    """두 주소가 조각(#…)만 다른가(해시 갱신은 창 안 근거가 아니다 — B/05)."""
    return _normalize_url(a.split("#", 1)[0]) == _normalize_url(b.split("#", 1)[0])


class _LateDocStatus:
    """WS-97 R2 (검증 B3): 창 동안 문서 응답 상태(브라우저 쪽 response 이벤트 — 페이지가 바꿀 수 없다). 프레임마다 마지막
    문서 응답의 status 만 둔다. 응답을 못 봤거나 status >= 400 이면 그 프레임의 새 문서는 창 안 근거가 아니다."""

    def __init__(self, page: Any) -> None:
        self.page = page
        self.last: Dict[int, Tuple[Any, int]] = {}
        self.active = False
        try:
            page.on("response", self._on)
            self.active = True
        except Exception:  # noqa: BLE001 — 가짜 페이지: 응답 상태 없음(문서 근거 없음)
            pass

    def _on(self, response: Any) -> None:
        try:
            if response.request.resource_type != "document":
                return
            frame = response.frame
            status = int(response.status)
        except Exception:  # noqa: BLE001 — 응답 객체 판독 실패: 이 응답은 근거가 되지 않는다
            return
        self.last[id(frame)] = (frame, status)

    def ok(self, frame: Any) -> bool:
        entry = self.last.get(id(frame))
        return entry is not None and entry[0] is frame and entry[1] < 400

    def close(self) -> None:
        if self.active:
            self.active = False
            try:
                self.page.remove_listener("response", self._on)
            except Exception:  # noqa: BLE001 — 닫힌 탭
                pass


class _OpenWatch:
    """WS-97 B/01·B/04: 한 최상위 탭의 팝업 생성 기록 — 자발 popup 규칙과 첫 응답이 늦은 새 탭(Page.windowOpen).

    액션의 popup 리스너가 붙어 있는 동안(in_action > 0)의 생성은 그 액션 몫이고, 그 밖의 생성(타이머 광고 등)은 자발이다.
    자발 생성을 한 번이라도 본 탭은 늦은 효과 창 안의 popup 을 근거로 치지 않는다. Playwright popup 이벤트는 새 탭의 첫
    응답 뒤에 와서(5초 응답이면 5초 뒤) 액션이 끝난 뒤 도착할 수 있다 — 액션 중 windowOpen 으로 이미 센 생성(pending)이면
    자발로 세지 않는다. 세션·리스너 실패는 조용히(windowOpen 없음 = popup 이벤트만)."""

    def __init__(self, page: Any) -> None:
        self.page = page
        self.session: Any = None
        self.in_action = 0
        self.spontaneous = False
        self.pending = 0
        self.action_opens = 0

    def on_popup(self, _popup: Any) -> None:
        if self.pending > 0:
            self.pending -= 1
            return
        if self.in_action <= 0:
            self.spontaneous = True

    def on_window_open(self, _event: Any) -> None:
        if self.in_action > 0:
            self.pending += 1
            self.action_opens += 1
        else:
            self.spontaneous = True


#: 스크롤 중 문서가 바뀌었을 때 Playwright 예외 메시지(WS-24 F1 로컬 재현).
_CONTEXT_DESTROYED = "Execution context was destroyed"
#: 그때 새 문서 로드를 기다리는 상한 — 짧게(스텝 지연을 키우지 않게).
_SCROLL_RELOAD_WAIT_MS = 5000
#: WS-102 (#314): 기존 150ms 유예 안 보조 판독 간격(약 50·100ms 시점) — 새 고정 대기 아님.
_SCROLL_SAMPLE_S = 0.05
#: 움직임을 본 스크롤만: 정착 폴링 간격·안정 구간(이 시간 동안 위치 불변이어야 정착)·추가 상한(단조 deadline).
_SCROLL_SETTLE_POLL_S = 0.05
_SCROLL_SETTLE_STABLE_S = 0.1
_SCROLL_SETTLE_CAP_S = 1.5
#: 보조·정착 판독: 높이·위치 + 문서 표지(performance.timeOrigin — 새 문서의 위치를 이 스크롤의 위치로 쓰지 않게).
_SCROLL_DOC_STATE_JS = (
    "(() => { const el = document.scrollingElement || document.documentElement;"
    " return [el ? el.scrollHeight : 0, Math.round(window.scrollY || (el ? el.scrollTop : 0) || 0),"
    " performance.timeOrigin]; })()"
)


def _scroll_doc_state(v: Any) -> Tuple[Any, Optional[int], Any]:
    """_SCROLL_DOC_STATE_JS 판독 → (높이, 위치|None, 문서 표지|None)."""
    if isinstance(v, (list, tuple)) and len(v) == 3:
        try:
            return v[0], int(v[1]), v[2]
        except (TypeError, ValueError):
            return v[0], None, v[2]
    return v, None, None
#: 문서 높이 — body 가 아직 없는 순간(새 문서 head 수신 중)에도 null 에 걸리지 않게
#: scrollingElement → documentElement 순으로 본다(WS-24 F1 로컬 재현).
_SCROLL_HEIGHT_JS = (
    "(() => { const el = document.scrollingElement || document.documentElement;"
    " return el ? el.scrollHeight : 0; })()"
)
#: 문서 높이 + 세로 스크롤 위치(WS-30b: 스크롤이 실제로 움직였는지).
_SCROLL_STATE_JS = (
    "(() => { const el = document.scrollingElement || document.documentElement;"
    " return [el ? el.scrollHeight : 0, Math.round(window.scrollY || (el ? el.scrollTop : 0) || 0)]; })()"
)
#: 스크롤이 움직이지 않았을 때 결과 data.hint (정보만 — 성공 판정은 그대로).
SCROLL_NO_EFFECT_HINT = (
    "스크롤 위치가 바뀌지 않았습니다(이미 끝이거나 이 페이지는 창 스크롤이 없음). "
    "새 항목이 필요하면 '더 보기' 버튼 등을 observe_page 로 찾으세요."
)
#: WS-50: 마지막 탭을 닫으면 브라우저가 꺼지므로 빈 탭으로 바꿔 둔다 — 그 사실을 알리는 한 줄.
LAST_TAB_REPLACED_HINT = (
    "마지막 탭이라 빈 탭(about:blank)을 먼저 열고 닫았습니다(브라우저 유지) — 다음은 navigate 로 이동하세요."
)
#: WS-50: Playwright 가 닫힌 페이지·컨텍스트·브라우저에 대해 내는 오류 문구(TargetClosedError).
_TARGET_CLOSED = "has been closed"


def _is_target_closed(exc: BaseException) -> bool:
    """닫힌 페이지·컨텍스트·브라우저로 인한 실패인가(TargetClosedError 또는 같은 문구)."""
    return type(exc).__name__ == "TargetClosedError" or _TARGET_CLOSED in str(exc)


class RelatedNav:
    """WS-83 R2(R1-B1): 관계 탭 마지막 주 프레임 문서 요청의 결과 — 내부 상태(MCP 응답 출구 아님). 서버가 오류 문서 판정에 읽는다."""

    __slots__ = ("req", "url", "status", "failure", "done")

    def __init__(self, req: Any, url: str) -> None:
        self.req = req
        self.url = url
        self.status: Optional[int] = None
        self.failure: Optional[str] = None
        self.done = False


#: WS-92 (#247): navigate 다중 커밋 부분 성공의 커밋 수 상한 — 넘으면 클라이언트 리다이렉트 고리로 보고 기존 실패.
_NAV_MAX_DOCUMENTS = 3


def _multi_commit_settled(documents: Any, before_read: Any, url: Any) -> bool:
    """navigate 2단계 시간 초과에서 문서가 2..3회 커밋된 경우를 부분 성공으로 올려도 되는가 (WS-92, #247).

    클라이언트 이동(스크립트·meta refresh·같은 주소 reload)은 커밋이 2회 이상이다. (1) 커밋 수가 2.._NAV_MAX_DOCUMENTS
    (4회 이상 = 고리), (2) readyState 판독 전후 커밋 수가 같고(판독 값이 지금 문서의 것 — DCL 직후 parser-blocked 둘째
    문서·판독 중 커밋 차단), (3) 지금 주 프레임 주소가 http(s)(about:·data:·blob: 제외)일 때만. 마지막 await 뒤 동기로
    부른다. readyState·오류 문서 판정은 호출부의 기존 확인이 그대로 한다.
    """
    return (isinstance(documents, int) and 2 <= documents <= _NAV_MAX_DOCUMENTS and documents == before_read
            and str(url or "").startswith(("http://", "https://")))


def _is_error_document(url: Any) -> bool:
    """주 프레임이 브라우저 오류 문서(이동 실패 화면, chrome-error://chromewebdata/)인가 (WS-69 R1)."""
    return str(url or "").startswith("chrome-error://")


#: WS-98 (#259): 요청하지 않은 빈 문서로 끝난 navigate 의 고정 실패 문구(주소·원인 원문 없음).
UNREQUESTED_BLANK_MESSAGE = "요청하지 않은 빈 문서로 이동이 끝남(about:blank) — 다시 관찰하거나 같은 주소로 다시 시도하세요."


def _unrequested_blank(requested: Any, final_url: Any) -> bool:
    """WS-98 (#259): 요청 주소가 about:blank 가 아닌데 대상의 최종 주소가 정확히 about:blank 인가.

    data:·about:srcdoc·about:blank#… 등은 판단하지 않는다(기존 동작 보존). 요청을 읽지 못하면 False."""
    if not isinstance(requested, str) or not requested.strip():
        return False
    return str(final_url or "") == "about:blank" and requested.strip().lower() != "about:blank"


def _page_closed(page: Any) -> bool:
    """Page 가 확실히 닫혔는가(WS-83). 가짜 페이지·읽기 실패는 닫히지 않은 것으로 본다(is_closed() 가 정확히 True 일 때만)."""
    is_closed = getattr(page, "is_closed", None)
    if not callable(is_closed):
        return False
    try:
        return is_closed() is True
    except Exception:  # noqa: BLE001
        return False


#: WS-83(B4): 대상 탭이 닫혀 opener(없으면 남은 첫 탭)로 돌아왔다는 고정 안내(주소·제목 없음).
TAB_CLOSED_HINT = ("이 탭이 닫혀 opener(없으면 남은 첫 탭)로 돌아왔습니다 — 다시 관찰하세요. "
                   "browser_tab_control(command=\"list\") 로 탭을 확인할 수 있습니다.")
#: 대상 탭이 닫힌 것을 입력의 효과로 인정하는 액션(기대 상태값이 없는 요소 클릭).
_CLOSE_EFFECT_ACTIONS = frozenset({ActionType.CLICK})
#: WS-83(B6): opener 관계 탭의 이동을 효과로 실은 신호 접두.
TAB_NAVIGATED_SIGNAL = "tab_navigated"


#: WS-69 B4: extract·shadow_root_selector 의 표준 CSS(document.querySelector[All]) 문법 오류 안내.
SELECTOR_SYNTAX_HINT = ("선택자 문법 오류 — 이 경로는 표준 CSS 만 받습니다(:has-text·text= 등 Playwright 전용 문법 불가). "
                        "observe_page 의 element_id 나 표준 CSS 선택자를 쓰세요.")


def _is_selector_syntax_error(exc: BaseException) -> bool:
    """document.querySelector[All] 가 던진 '유효하지 않은 선택자' DOMException 인가(WS-69 B4).

    SyntaxError·Unexpected token 일반 매칭은 하지 않는다 — evaluate 안 JS 버그를 '못 찾음'으로 숨기지 않게.
    """
    text = str(exc)
    return "Failed to execute 'querySelector" in text and "is not a valid selector" in text

#: WS-25 — 페이지를 옮길 수 있는 액션 뒤 메인 프레임 문서 요청이 시작되는지 보는 창.
#: 실측(로컬 Chromium, 액션 반환 → 요청 시작, 각 30회): 유휴 Enter p95 21ms·max 23,
#: 링크 max 52, select onchange max 12, JS setTimeout(0) max 70, setTimeout(100) max 155.
#: CPU 12코어 부하에서 폼·링크·select·setTimeout(0) max 82ms, setTimeout(100) max 166ms.
#: 150ms 는 여유 0, 100ms 는 setTimeout(100) 을 5/30 만 감지했다. 200ms 는 부하 최악
#: 대비 ~34ms 여유. 창 안에 요청이 없으면 기다리지 않는다 — 이동 없는 액션의 추가
#: 지연은 이 값 이하다(모든 이동 없는 click/press_key 가 이만큼 느려진다).
#: 링크·리다이렉트 클릭은 Playwright click() 이 커밋까지 기다려 반환하므로 nav_wait_ms 가
#: 0 에 가깝게 찍힌다 — 대기가 없었다는 뜻이 아니라 click() 안에서 기다린 것이다.
NAV_DETECT_MS = 200
#: 이동이 시작됐을 때 새 문서의 domcontentloaded 까지 기다리는 상한
#: (루프의 SETTLE_TIMEOUT_MS 와 같은 값). 넘기면 더 기다리지 않고 진행한다.
NAV_SETTLE_TIMEOUT_MS = 8000
#: 다운로드·빈 응답은 문서를 바꾸지 않는다 — 곧바로 진행한다.
_NO_DOCUMENT_STATUS = frozenset({204, 205})


class _NavWatch:
    """액션이 유발한 메인 프레임 문서 내비게이션을 감지하고 새 문서를 기다린다 (WS-25).

    액션을 보내기 **전에** 붙인다. 오래된 문서의 load state 는 이미 충족돼 있어
    `wait_for_load_state` 가 즉시 반환되는 함정이 있으므로, 요청 시작 → 메인 프레임
    framenavigated(커밋) → 그 이후의 domcontentloaded 이벤트 순서를 직접 본다.

    한계: SPA(pushState, 문서 요청 없음)와 감지 창 밖(예: 1초 뒤 JS)에서 시작되는
    이동은 잡지 않는다 — 기존 사후조건·루프 `_settle` 이 맡는다.
    """

    def __init__(self, page: Any, frame: Any = None) -> None:
        self.page = page
        #: WS-30 R1 BLOCKING-5: switch_frame 안이면 그 프레임의 문서 이동도 본다(메인 프레임과 함께).
        self._frame = frame
        self._nav_frame: Any = None
        self.active = False
        self.started = False
        self.committed = False
        self.dcl = False
        self.aborted = ""
        #: WS-97 R2 (검증 B3): 지켜보는 문서 요청의 응답 status(늦은 효과 창은 >= 400 이면 근거로 치지 않는다).
        self.resp_code: Optional[int] = None
        self._current: Any = None
        self._changed = asyncio.Event()
        self._handlers: List[Tuple[str, Any]] = []
        try:
            self._main = page.main_frame
            self._watched = [self._main] + ([frame] if frame is not None else [])
            for name, fn in (
                ("request", self._on_request),
                ("response", self._on_response),
                ("requestfailed", self._on_failed),
                ("framenavigated", self._on_nav),
                ("domcontentloaded", self._on_dcl),
                ("download", self._on_download),
            ):
                page.on(name, fn)
                self._handlers.append((name, fn))
            self.active = True
        except Exception:  # noqa: BLE001 — 프레임(switch_frame)·가짜 페이지
            self.close()

    def _is_main_nav(self, request: Any) -> bool:
        try:
            return bool(request.is_navigation_request()) and any(
                request.frame == f for f in self._watched
            )
        except Exception:  # noqa: BLE001 — 서비스 워커 요청 등은 frame 이 없다
            return False

    def _on_request(self, request: Any) -> None:
        if self._is_main_nav(request):
            # 리다이렉트·연속 이동은 새 요청이 이전 것을 대체한다.
            self._current = request
            self.started = True
            self.aborted = ""
            self.resp_code = None
            self._changed.set()

    def _on_response(self, response: Any) -> None:
        try:
            if response.request is not self._current:
                return
            status = response.status
            disposition = (response.headers or {}).get("content-disposition", "")
        except Exception:  # noqa: BLE001
            # 의도된 fail-safe(WS-48 점검): 응답 객체를 읽지 못하면(닫힌 요청 등) 이 응답은 무시한다 — 이동 감시는 다른 신호·상한으로 끝난다.
            return
        self.resp_code = status
        if status in _NO_DOCUMENT_STATUS:
            self.aborted = f"status_{status}"
        elif "attachment" in disposition.lower():
            self.aborted = "download"
        self._changed.set()

    def _on_failed(self, request: Any) -> None:
        if request is self._current and not self.committed:
            self.aborted = "request_failed"
            self._changed.set()

    def _on_download(self, _download: Any) -> None:
        if not self.committed:
            self.aborted = "download"
            self._changed.set()

    def _on_nav(self, frame: Any) -> None:
        if self.started and any(frame == f for f in self._watched):
            self._nav_frame = frame
            self.committed = True
            self.dcl = False
            self.aborted = ""
            self._changed.set()

    def _on_dcl(self, _page: Any) -> None:
        # 커밋 이후의 domcontentloaded 만 새 문서의 것이다. Page 의 이 이벤트는 메인 프레임 것뿐이다.
        if self.committed and self._nav_frame == self._main:
            self.dcl = True
            self._changed.set()

    async def _wait_change(self, deadline: float) -> bool:
        remaining = deadline - time.perf_counter()
        if remaining <= 0:
            return False
        self._changed.clear()
        try:
            await asyncio.wait_for(self._changed.wait(), timeout=remaining)
        except asyncio.TimeoutError:
            return False
        return True

    async def settle(self, limit_ms: Optional[float] = None) -> Dict[str, Any]:
        """감지 창 안에 이동이 시작됐으면 새 문서를 기다린다. 기다린 정보를 돌려준다.

        이동이 없었으면 빈 dict(추가 지연 ≤ NAV_DETECT_MS). limit_ms(WS-97 늦은 효과 창)를 주면 새 문서 대기 상한을
        NAV_SETTLE_TIMEOUT_MS 대신 그 값으로(창 남은 시간만) 쓴다.
        """
        if not self.active:
            return {}
        t0 = time.perf_counter()
        try:
            detect_deadline = t0 + NAV_DETECT_MS / 1000
            while not self.started and await self._wait_change(detect_deadline):
                pass
            if not self.started:
                return {}
            deadline = t0 + (NAV_SETTLE_TIMEOUT_MS if limit_ms is None else max(0.0, limit_ms)) / 1000
            while not self.aborted and not (self.committed and self.dcl):
                if self.committed and self._nav_frame is not None and self._nav_frame != self._main:
                    # 하위 프레임 문서: 커밋 뒤에는 그 프레임의 load state 가 새 문서 기준이다.
                    remaining = max(0.0, deadline - time.perf_counter())
                    try:
                        await self._nav_frame.wait_for_load_state(
                            "domcontentloaded", timeout=remaining * 1000
                        )
                        self.dcl = True
                    except Exception:  # noqa: BLE001 — 상한 초과·프레임 분리
                        pass
                    break
                if not await self._wait_change(deadline):
                    break
            info: Dict[str, Any] = {
                "nav_wait_ms": round((time.perf_counter() - t0) * 1000, 1),
                "nav_committed": self.committed,
            }
            if self.committed and self._nav_frame is not None and self._nav_frame != self._main:
                info["nav_frame"] = "current_frame"
            if self.aborted:
                info["nav_aborted"] = self.aborted
            elif not (self.committed and self.dcl):
                info["nav_timed_out"] = True
            return info
        finally:
            self.close()

    def close(self) -> None:
        for name, fn in self._handlers:
            try:
                self.page.remove_listener(name, fn)
            except Exception:  # noqa: BLE001
                # 의도된 fail-safe(WS-48 점검): 이미 닫힌 페이지에서 리스너 떼기 실패는 무해하다.
                pass
        self._handlers = []
        self.active = False


class _EnterWatch(_NavWatch):
    """WS-91 F2·B3 (#253): nav_settle=False Enter 뒤 메인 프레임 문서 요청을 듣는다 — 관문 뒤 동기 구간에 붙인다(왕복 0).

    기다리지 않는다: 요청 시작(started)·요청 실패(failed, 커밋 뒤여도 남김)·커밋(committed)을 동기로 적고, 판독은 공유
    마감(deadline = Enter 뒤 _KEY_FIELD_TIMEOUT_S) 안에서만 그 기록을 본다. 응답 상태 숫자는 판정에 쓰지 않는다(R1 B1 —
    404·500 결과 문서에 같은 칸·값이 있으면 기준처럼 성공): 마감 안에 커밋된 문서는 그 문서를 읽어 기준과 같은 판정을
    한다. 리스너는 call_tool 반환 직전까지 남아(R1 B2) 서버 꼬리 중 오류 이동도 반환 직전 동기 확인(final_failed)이 본다."""

    def __init__(self, page: Any) -> None:
        self.failed = False
        self.deadline: Optional[float] = None
        #: WS-98: 호출 소유(서버 CALL_OWNER) — 다음 dispatch 입구 초기화가 떼지 않고 소유 호출의 finally 가 뗀다.
        self.owned = False
        #: WS-98: 실패한 메인 프레임 문서 요청의 net 오류(원인 kind 분류용, navigate 의 failed_navs 와 같은 쓰임).
        self.errors: List[str] = []
        super().__init__(page)

    def final_failed(self) -> bool:
        """R1 B2: 반환 직전 동기 확인 — 그 Enter 뒤 메인 프레임 문서 요청의 실패(ERR_ABORTED 제외)를 봤거나, 문서 요청을
        본 뒤 지금 주 프레임이 브라우저 오류 문서(chrome-error)인가. 왕복 0(기록·Page.url 만)."""
        if self.failed:
            return True
        try:
            return self.started and _is_error_document(self.page.url)
        except Exception:  # noqa: BLE001 — 닫힌 페이지·가짜 페이지: 보지 못함(지금 판정 그대로)
            return False

    def _on_failed(self, request: Any) -> None:
        # 메인 프레임 문서 요청이면 그것이 지금 요청이 아니어도(오류 문서 이동이 요청을 대체) 실패로 남긴다 — 다음 이동이
        # 앞 요청을 끊은 ERR_ABORTED 만 뺀다(차단 route.abort('blockedbyclient') 는 실패).
        if request is self._current or self._is_main_nav(request):
            try:
                text = str(request.failure or "")
            except Exception:  # noqa: BLE001
                text = ""
            if "ERR_ABORTED" not in text:
                self.failed = True
                self.errors.append(text)
                self._changed.set()
        super()._on_failed(request)

    def remaining(self) -> float:
        return 0.0 if self.deadline is None else max(0.0, self.deadline - time.monotonic())

    def leaving(self) -> bool:
        """WS-111: 그 Enter 로 시작된 문서 요청이 아직 미결인가(동기)."""
        return self.started and not (self.failed or self.committed or self.aborted)

    def document(self) -> str:
        return "navigated" if self.committed else ("navigating" if self.started else "same")

    async def outcome(self) -> None:
        """요청 실패·새 문서 커밋·문서 없음(204·다운로드·중단)을 마감 안에서만 기다린다(이미 있으면 바로)."""
        while not (self.failed or self.committed or self.aborted):
            left = self.remaining()
            if left <= 0:
                return
            self._changed.clear()
            try:
                await asyncio.wait_for(self._changed.wait(), timeout=left)
            except asyncio.TimeoutError:
                return


#: WS-111 (#258): 개행 입력 뒤 칸·문서 판독 상한(초) — 칸이 떠난 문서에 있었으면 Locator 기본 대기(30초)를 쓰지 않는다.
_NEWLINE_READ_S = 1.0


def _has_newline(params: Dict[str, Any]) -> bool:
    text = params.get("text")
    return isinstance(text, str) and ("\n" in text or "\r" in text)


def _newline_body(params: Dict[str, Any]) -> Optional[str]:
    """WS-111 (#258): 본문 뒤 마지막에 줄바꿈(LF·CR)이 정확히 1개인 입력의 본문. 그 밖(중간·반복·CRLF·press_enter 병용·
    줄바꿈만)은 None — 기존 판정."""
    text = params.get("text")
    if not isinstance(text, str) or params.get("press_enter") or len(text) < 2 or text[-1] not in "\r\n":
        return None
    body = text[:-1]
    return None if "\n" in body or "\r" in body else body


class _NewlineWatch(_EnterWatch):
    """WS-111 (#258): 한 줄 칸에 친 본문 끝 줄바꿈(Enter) — 그 키 직전에 붙여 그 칸의 프레임·최상위의 문서 이동을 적는다.

    _EnterWatch 의 기록(기존 판정용)은 그대로 두고, 프레임별 미결 요청(open)·도착한 문서(landings: 응답을 받은 뒤의
    커밋)·마지막 이동이 문서를 만들지 못함(bad: 204·다운로드·중단·실패)을 따로 적는다. 해시·pushState 는 요청·응답이 없어
    도착이 아니다. claim: 이 기록으로 낸 새 성공의 근거("moved"·"kept") — 반환 직전 동기로 다시 본다."""

    def __init__(self, page: Any, frame: Any, ident: Any, body: str, adopted: bool) -> None:
        main = getattr(page, "main_frame", None)
        self.frames: List[Any] = [main] + ([frame] if frame is not None and frame is not main else [])
        self.ident = ident
        self.body = body
        #: 기존 경로도 이 Enter 를 _EnterWatch 로 들었는가(아니면 새 판정이 없을 때 기존처럼 듣지 않은 것으로 되돌린다).
        self.adopted = adopted
        self.sent_at: Optional[float] = None
        self.seen = 0
        self.turn = 0
        self.open: Dict[int, Any] = {}
        self.codes: Dict[int, Optional[int]] = {}
        self.landings: List[int] = []
        self.http: Optional[int] = None
        self.bad = False
        self.ready = False
        self.claim = ""
        self.expect: Tuple[Any, bool] = (None, False)
        super().__init__(page)

    def _place(self, frame: Any) -> Optional[int]:
        return next((i for i, f in enumerate(self.frames) if f is not None and f == frame), None)

    def _bump(self) -> None:
        self.turn += 1
        self._changed.set()

    def _holder(self, request: Any) -> Optional[int]:
        return next((i for i, r in self.open.items() if r is request), None)

    def _on_request(self, request: Any) -> None:
        try:
            place = self._place(request.frame) if request.is_navigation_request() else None
        except Exception:  # noqa: BLE001 — 서비스 워커 요청 등은 frame 이 없다
            place = None
        if place is not None:
            self.seen += 1
            self.open[place] = request
            self.codes[place] = None
            self._bump()
        super()._on_request(request)

    def _on_response(self, response: Any) -> None:
        try:
            place = self._holder(response.request)
            status = int(response.status)
            attached = "attachment" in str((response.headers or {}).get("content-disposition", "")).lower()
        except Exception:  # noqa: BLE001 — 읽지 못한 응답: 도착으로 치지 않는다
            place, status, attached = None, 0, False
        if place is not None:
            self.codes[place] = status
            if status in _NO_DOCUMENT_STATUS or attached:
                self._end(place)
            self._bump()
        super()._on_response(response)

    def _end(self, place: int) -> None:
        self.open.pop(place, None)
        self.bad = True

    def _on_failed(self, request: Any) -> None:
        place = self._holder(request)
        if place is not None:
            self._end(place)
            self._bump()
        super()._on_failed(request)

    def _on_download(self, download: Any) -> None:
        self.open.clear()
        self.bad = True
        self._bump()
        super()._on_download(download)

    def _on_nav(self, frame: Any) -> None:
        place = self._place(frame)
        if place is not None and place in self.open and self.codes.get(place):
            self.http = self.codes[place]
            self.open.pop(place)
            if place == 0:
                self.open.clear()  # 최상위가 바뀌었다 — 옛 하위 프레임의 요청은 없다
            self.landings.append(place)
            self.bad = self.ready = False
            self._bump()
        super()._on_nav(frame)

    def _on_dcl(self, page: Any) -> None:
        if self.landings and self.landings[-1] == 0:
            self.ready = True
            self._bump()
        super()._on_dcl(page)

    def leaving(self) -> bool:
        return bool(self.open)

    def landed_ok(self) -> bool:
        """동기: 마지막으로 도착한 문서가 정상이고(HTTP < 400, http(s) 주소) 미결·실패한 이동이 없다. 그 뒤의 204·
        다운로드·중단은 문서를 바꾸지 않는다."""
        if not self.landings or self.open or self.failed or self.http is None or self.http >= 400:
            return False
        try:
            return all(str(self.frames[i].url or "").startswith(("http://", "https://"))
                       for i in {0, self.landings[-1]})
        except Exception:  # noqa: BLE001 — 닫힌 페이지
            return False

    def holds(self) -> bool:
        """동기: 이 기록으로 낸 성공(claim)이 지금도 맞는가."""
        return self.landed_ok() if self.claim == "moved" else (self.seen == 0 and not self.failed)

    async def next_event(self, deadline: float) -> bool:
        """deadline(time.monotonic)까지 다음 기록을 기다린다. 없으면 False."""
        left = deadline - time.monotonic()
        if left <= 0:
            return False
        self._changed.clear()
        try:
            await asyncio.wait_for(self._changed.wait(), timeout=left)
        except asyncio.TimeoutError:
            return False
        return True


#: 페이지를 옮길 수 있는 요소 액션(WS-25). type_text 는 press_enter 일 때만 —
#: 입력만으로 문서가 바뀌는 경우는 드물고, 매 입력에 감지 창 지연을 물리지 않는다.
_NAV_ELEMENT_ACTIONS = frozenset(
    {ActionType.CLICK, ActionType.SELECT_OPTION, ActionType.CHECK_BOX}
)


def _has_expected_state(action: ActionType, params: Dict[str, Any]) -> bool:
    """기대 상태값(입력값·checked)이 있는 액션 — 값이 판정 기준이라 다른 변화로 성공하지 않는다."""
    return (action is ActionType.TYPE_TEXT and params.get("text") is not None) or (
        action is ActionType.CHECK_BOX and params.get("checked") is not None
    )


#: 최상위 변화 기록기를 다시 시작하지 않는 읽기 전용 액션(R1 BLOCKING-4 기준선 유지).
_TOP_RECORDER_KEEP_ACTIONS = frozenset({
    ActionType.OBSERVE_PAGE, ActionType.TAKE_SCREENSHOT, ActionType.EXTRACT, ActionType.WAIT_FOR,
})

#: 최상위 문서 전후 비교에서 자발 변화와 섞이지 않는 강한 효과 신호(R1 BLOCKING-4).
_TOP_STRONG_SIGNALS = ("url_changed", "new_tab")


def _may_navigate(action: ActionType, params: Dict[str, Any]) -> bool:
    if action in _NAV_ELEMENT_ACTIONS:
        return True
    return action is ActionType.TYPE_TEXT and bool(params.get("press_enter"))


#: WS-30: 계약 입력 키 → 디스패처가 읽는 키. 계약(동결)은 그대로 두고 경계에서 맞춘다.
#: 실측 — download_file 은 계약·MCP 스키마가 `trigger_element_id` 인데 디스패처는
#: `element_id` 만 읽어 사전 승인을 해도 항상 "element_id가 필요합니다" 로 실패했다.
_PARAM_ALIASES: Dict[ActionType, Dict[str, str]] = {
    ActionType.DOWNLOAD_FILE: {"trigger_element_id": "element_id"},
}


def normalize_action_params(action: ActionType, params: Dict[str, Any]) -> Dict[str, Any]:
    """계약 키를 디스패처 키로 옮긴 사본을 돌려준다(없으면 원본 그대로).

    MCP 서버는 HITL 게이트 **전에** 이것을 불러 게이트와 디스패처가 같은 키를 본다.
    """
    aliases = _PARAM_ALIASES.get(action)
    if not aliases or not any(src in params for src in aliases):
        return params
    out = dict(params)
    for src, dst in aliases.items():
        if src in out:
            value = out.pop(src)
            out.setdefault(dst, value)
    return out


def key_kind(key: str) -> str:
    """press_key 의 키가 폼 제출·버튼 활성화를 일으킬 수 있는지 (WS-30 항목 6).

    'enter' — Enter / NumpadEnter (조합 키의 마지막 키 기준, 대소문자·별칭 무시)
    'space' — Space (포커스된 버튼·체크박스를 누른다)
    ''      — 그 밖
    """
    last = _normalize_key(str(key or "")).split("+")[-1].strip().lower()
    if last in ("enter", "numpadenter"):
        return "enter"
    if last in ("space", " "):
        return "space"
    return ""


#: 대상 요소의 이름 — **관찰 엔진과 같은 규칙**(perception.sanitizer.ACCESSIBLE_NAME_JS 를 그대로 끼워
#: 넣는다). 게이트가 selector 문자열 대신 페이지에서 읽은 이름으로 판정하게 한다(WS-30 추가 A).
#: WS-30 R1 BLOCKING-1: 예전에는 staleness 순서(aria > 텍스트 > placeholder > title)를 따로 적어
#: `<input type=submit value=결제>`·img alt·aria-labelledby 이름을 못 읽었다 — element_id 로는 차단,
#: selector 클릭·포커스 Space/Enter 로는 통과였다.
#: WS-31: 이름 밖 문맥 신호 — 게이트(security.hitl.assess_risk)가 원천별 규칙으로 키워드를 찾는다.
#: 이름 원천 전부(보이는 텍스트·aria-label 둘 다·title·자손 img alt·svg <title>·자손 aria-label·
#: 버튼 value), 목적지(a[href]·formaction·소속 폼 action — **속성 원문**만: href="#" 가 현재 페이지
#: 경로로 풀려 과차단되지 않게), 식별자(id·class·name·data-testid, 자손 class — 아이콘 <i>),
#: CSS ::before/::after content. 원천 하나만 쓰면 aria '확인' + 보이는 글자 '결제' 같은 불일치를 놓친다.
_GATE_SIGNALS_JS = """
function gateSignals(el) {
  const out = [];
  const push = (src, v) => {
    if (v === null || v === undefined) return;
    const s = String(v).trim();
    if (s) out.push([src, s.slice(0, 300)]);
  };
  const tag = el.tagName;
  const type = (el.type || '').toLowerCase();
  push('text', el.innerText || el.textContent || '');
  push('aria', el.getAttribute('aria-label'));
  push('title', el.getAttribute('title'));
  push('alt', el.getAttribute('alt'));
  if (tag === 'BUTTON' || (tag === 'INPUT' && ['submit', 'button', 'reset', 'image'].indexOf(type) !== -1)) {
    push('value', el.value);
  }
  push('id', el.id);
  push('class', el.getAttribute('class'));
  push('name_attr', el.getAttribute('name'));
  push('testid', el.getAttribute('data-testid') || el.getAttribute('data-test-id') || el.getAttribute('data-test'));
  // WS-31 R1 NB-1: 자손은 **신호를 가진 요소만** 고른다(수집 원천과 같은 셀렉터). 예전에는
  // querySelectorAll('*') 앞 40개만 봐서 빈 <i> 40개를 앞에 끼우면 뒤의 아이콘·alt·svg title 을 못 봤다.
  // 값은 원천별로 모아(중복 제거) 한 신호로 보낸다 — 상한을 올려도 결과 크기가 커지지 않게.
  const agg = {};
  const collect = (src, v) => {
    if (v === null || v === undefined) return;
    const s = String(v).trim().slice(0, 300);
    if (!s) return;
    (agg[src] = agg[src] || new Set()).add(s);
  };
  const SIGNAL_DESC = 'img[alt], area[alt], input[alt], svg title, [aria-label], [title], [class]';
  let desc = [];
  try { desc = Array.prototype.slice.call(el.querySelectorAll(SIGNAL_DESC), 0, 400); } catch (e) { desc = []; }
  for (const d of desc) {
    const dt = d.tagName.toUpperCase();
    if (dt === 'IMG' || dt === 'AREA' || dt === 'INPUT') collect('alt', d.getAttribute('alt'));
    if (dt === 'TITLE' && d.closest && d.closest('svg')) collect('svg_title', d.textContent);
    collect('child_aria', d.getAttribute('aria-label'));
    collect('child_title', d.getAttribute('title'));
    collect('class', d.getAttribute('class'));
  }
  for (const src of Object.keys(agg)) {
    // ' ¦ ' 로 잇는다 — 공백으로 이으면 '결'+'제' 나 'cancel'+'account' 가 붙어 보일 수 있다.
    out.push([src, Array.from(agg[src]).join(' \\u00a6 ')]);
  }
  // ::before/::after 글자: 빈 요소에도 붙으므로 셀렉터로 거를 수 없다. 대신 **문서 스타일시트에서
  // 글자(문자·숫자)가 든 content 를 가진 ::before/::after 규칙**을 찾아 그 셀렉터에 맞는 자손만 본다
  // (아이콘 폰트의 PUA 글리프 규칙은 글자가 아니라 건너뛴다). 읽을 수 없는 시트(다른 출처)·해석
  // 못 한 셀렉터가 있어도 앞 자손 20개는 예전처럼 항상 본다. 읽을 수 없는 시트(다른 출처 CSS)가
  // 하나라도 있으면 규칙을 다 모르는 것이므로 자손 400개까지 본다(판정 불가 쪽으로 넓힌다).
  const view = (el.ownerDocument && el.ownerDocument.defaultView) || window;
  const pseudoNodes = [el];
  const seen = new Set(pseudoNodes);
  const addNode = (n) => { if (pseudoNodes.length < 400 && !seen.has(n)) { seen.add(n); pseudoNodes.push(n); } };
  try { Array.prototype.slice.call(el.querySelectorAll('*'), 0, 20).forEach(addNode); } catch (e) { /* 없음 */ }
  const PSEUDO_RE = /::?(before|after)\\b/i;
  const LETTER_RE = /[\\p{L}\\p{N}]/u;
  const walkRules = (rules, depth) => {
    if (!rules || depth > 8) return;
    for (const r of Array.prototype.slice.call(rules)) {
      const st = r.selectorText;
      if (st && PSEUDO_RE.test(st)) {
        const c = (r.style && r.style.getPropertyValue('content')) || '';
        if (c && c !== 'none' && c !== 'normal' && LETTER_RE.test(c)) {
          for (const part of st.split(',')) {
            if (!PSEUDO_RE.test(part)) continue;
            const base = part.replace(/::?(before|after)\\b/gi, '').trim() || '*';
            try { el.querySelectorAll(base).forEach(addNode); } catch (e) { /* 해석 못 한 셀렉터 */ }
          }
        }
      }
      if (r.cssRules) walkRules(r.cssRules, depth + 1);
    }
  };
  const root = el.getRootNode ? el.getRootNode() : el.ownerDocument;
  const sheets = [];
  for (const holder of [root, el.ownerDocument]) {
    if (!holder) continue;
    try { Array.prototype.forEach.call(holder.styleSheets || [], (s) => sheets.push(s)); } catch (e) { /* 없음 */ }
    try { Array.prototype.forEach.call(holder.adoptedStyleSheets || [], (s) => sheets.push(s)); } catch (e) { /* 없음 */ }
  }
  let unreadable = false;
  for (const sh of new Set(sheets)) {
    let rules = null;
    try { rules = sh.cssRules; } catch (e) { rules = null; unreadable = true; }
    walkRules(rules, 0);
  }
  if (unreadable) {
    try { Array.prototype.slice.call(el.querySelectorAll('*'), 0, 400).forEach(addNode); } catch (e) { /* 없음 */ }
  }
  for (const node of pseudoNodes) {
    for (const p of ['::before', '::after']) {
      let c = '';
      try { c = view.getComputedStyle(node, p).content || ''; } catch (e) { c = ''; }
      if (c && c !== 'none' && c !== 'normal') push('pseudo', c.replace(/^["']|["']$/g, ''));
    }
  }
  // WS-31 R1 NB-6: 같은 출처로 **이동**하는 링크(a[href], download 아님, http(s), 같은 문서 안
  // 앵커·'#' 아님) 표시 — 게이트는 이런 링크에 마크업 신호(class·아이콘·id·testid)와 title 을
  // 적용하지 않는다(링크는 이동이지 부작용이 아니다). 이름·aria·href 신호는 그대로 본다.
  try {
    if (el.matches && el.matches('a[href]') && !el.hasAttribute('download')) {
      const d = el.ownerDocument;
      const u = new URL(el.getAttribute('href'), d.baseURI);
      const loc = new URL(d.URL);
      if ((u.protocol === 'http:' || u.protocol === 'https:') && u.origin === loc.origin
          && !(u.pathname === loc.pathname && u.search === loc.search)) {
        out.push(['nav_link', '1']);
      }
    }
  } catch (e) { /* 판정 못 하면 링크 완화 없음 */ }
  const link = el.closest ? el.closest('a[href]') : null;
  if (link) push('href', link.getAttribute('href'));
  // WS-76 R1: 판정 보조 사실(META — 키워드 매칭 안 함). role = 명시 role 첫 토큰 또는 암묵 역할(button·link).
  // WS-85 (#211, WS-86 리뷰 B1·NB2·D1): 탐색·편집 문맥 예외는 **보이는 배치**로만 — tab_context = 대상(또는 가장 가까운
  // role=tab)이 실제 role=tablist 안이고, 그 목록에 보이는 탭이 2개 이상이며, 탭이 목록 상자 안에 있고 탭들이 가로 또는
  // 세로 한 줄로 놓임. edit_context = 같은 label·이웃 형제 2칸·aria-controls 대상 중 보이고(checkVisibility·opacity·문서 밖
  // 아님) 비활성이 아니며, 화면 안이면 중심 hit-test 가 그 칸(또는 자손)인 텍스트 입력칸(가림·clip-path 제외). 리뷰 후보의
  // '24px 인접' 조건은 넣지 않았다 — 막는 우회가 없고(14 변형 모두 보임·hit-test·탭 규칙으로 막힘) 상태 문구를 사이에 둔
  // 정상 지우기 버튼(test_ws76_r1_paths batch)을 막는다. 게이트는 이 사실을 **격리 world 판독에서만** 쓴다(server_hitl).
  // 못 읽으면 내보내지 않는다(= 예외 없음).
  try {
    const explicitRole = ((el.getAttribute('role') || '').trim().toLowerCase().split(/\\s+/)[0]) || '';
    let implicitRole = '';
    if (tag === 'BUTTON' || (tag === 'INPUT' && ['submit', 'button', 'reset', 'image'].indexOf(type) !== -1)) implicitRole = 'button';
    else if (tag === 'A' && el.hasAttribute('href')) implicitRole = 'link';
    push('role', explicitRole || implicitRole);
    const cview = (el.ownerDocument && el.ownerDocument.defaultView) || window;
    const vis = (n) => {
      if (!n || n.nodeType !== 1) return false;
      try {
        if (n.checkVisibility && !n.checkVisibility({checkOpacity: true, checkVisibilityCSS: true})) return false;
      } catch (e) { /* 없음 */ }
      const cs = cview.getComputedStyle(n);
      if (cs.display === 'none' || cs.visibility !== 'visible' || parseFloat(cs.opacity) === 0) return false;
      const r = n.getBoundingClientRect();
      if (r.width < 4 || r.height < 4) return false;
      if (r.right + cview.scrollX <= 0 || r.bottom + cview.scrollY <= 0) return false;  // 문서 밖(left:-9999px)
      return true;
    };
    const roleOf = (n) => ((n.getAttribute('role') || '').trim().toLowerCase().split(/\\s+/)[0]) || '';
    const tabNode = explicitRole === 'tab' ? el : (el.closest ? el.closest('[role="tab"]') : null);
    const list = tabNode && tabNode.parentElement ? tabNode.parentElement.closest('[role="tablist"]') : null;
    if (tabNode && list && roleOf(list) === 'tablist' && vis(tabNode) && vis(list)) {
      const tabs = Array.prototype.filter.call(list.querySelectorAll('[role="tab"]'),
        (t) => roleOf(t) === 'tab' && t.parentElement && t.parentElement.closest('[role="tablist"]') === list && vis(t));
      const r = tabNode.getBoundingClientRect(), L = list.getBoundingClientRect();
      const inside = r.left >= L.left - 2 && r.right <= L.right + 2 && r.top >= L.top - 2 && r.bottom <= L.bottom + 2;
      const cy = r.top + r.height / 2, cx = r.left + r.width / 2;
      const row = tabs.every((t) => { const q = t.getBoundingClientRect(); return Math.abs(q.top + q.height / 2 - cy) <= Math.max(q.height, r.height) / 2; });
      const col = tabs.every((t) => { const q = t.getBoundingClientRect(); return Math.abs(q.left + q.width / 2 - cx) <= Math.max(q.width, r.width) / 2; });
      if (inside && tabs.length >= 2 && tabs.indexOf(tabNode) !== -1 && (row || col)) push('tab_context', '1');
    }
    const TEXT_TYPES = ['', 'text', 'search', 'email', 'url', 'tel'];
    const isText = (n) => !!n && n.nodeType === 1 && ((n.tagName === 'INPUT'
        && TEXT_TYPES.indexOf((n.getAttribute('type') || '').trim().toLowerCase()) !== -1)
      || n.tagName === 'TEXTAREA' || n.isContentEditable);
    const inputsOf = (n) => (!n || n.nodeType !== 1 || n === el || n.contains(el)) ? []
      : (isText(n) ? [n] : Array.prototype.filter.call(n.querySelectorAll('input, textarea, [contenteditable]'), isText));
    const cands = [];
    const lab = el.closest ? el.closest('label') : null;
    if (lab) Array.prototype.forEach.call(lab.querySelectorAll('input, textarea, [contenteditable]'), (n) => { if (isText(n)) cands.push(n); });
    let sib = el.previousElementSibling;
    for (let k = 0; sib && k < 2; k++, sib = sib.previousElementSibling) cands.push(...inputsOf(sib));
    sib = el.nextElementSibling;
    for (let k = 0; sib && k < 2; k++, sib = sib.nextElementSibling) cands.push(...inputsOf(sib));
    const ctl = el.getAttribute('aria-controls');
    if (ctl) {
      for (const id of ctl.trim().split(/\\s+/)) { const n = el.ownerDocument.getElementById(id); if (isText(n)) cands.push(n); }
    }
    const hitOk = (n) => {
      const q = n.getBoundingClientRect();
      const x = q.left + q.width / 2, y = q.top + q.height / 2;
      if (x < 0 || y < 0 || x >= cview.innerWidth || y >= cview.innerHeight) return true;  // 화면 밖: 기하 검사만
      const root = n.getRootNode ? n.getRootNode() : el.ownerDocument;
      const hit = (root && root.elementFromPoint) ? root.elementFromPoint(x, y) : el.ownerDocument.elementFromPoint(x, y);
      return !!hit && (hit === n || n.contains(hit));
    };
    if (cands.length && vis(el) && cands.some((n) => vis(n) && !n.disabled && hitOk(n))) push('edit_context', '1');
  } catch (e) { /* 판정 보조 사실 없음 = 예외 없음(fail-closed) */ }
  const submitter = (tag === 'BUTTON' && (type === '' || type === 'submit'))
    || (tag === 'INPUT' && (type === 'submit' || type === 'image'));
  if (submitter && el.form) {
    if (el.hasAttribute('formaction')) push('formaction', el.getAttribute('formaction'));
    else push('form_action', el.form.getAttribute('action'));
    // WS-31 R1 NB-6: 실제 제출 메서드(formmethod > form method, 기본 get). GET 제출은 목적지
    // 쿼리를 보지 않는다(검색 폼 `/search?type=order`) — POST 는 쿼리도 본다.
    const m = (el.getAttribute('formmethod') || el.form.getAttribute('method') || 'get').trim().toLowerCase();
    push('form_method', m);
  }
  return out;
}
"""

_TARGET_INFO_JS = (
    """
(el) => {
  __ACCESSIBLE_NAME__
  __GATE_SIGNALS__
  const text = (el.innerText || el.textContent || '').trim();
  const name = String(accessibleName(el) || '').slice(0, 200);
  const value = (el.value !== undefined && el.value !== null) ? String(el.value).slice(0, 200) : '';
  return {
    tag: el.tagName, type: (el.type || '').toLowerCase(), name: name,
    text: text.slice(0, 200), value: (el.type || '').toLowerCase() === 'password' ? '' : value,
    title: (el.getAttribute('title') || '').slice(0, 200),
    in_form: !!el.form, editable: !!el.isContentEditable,
    // 폼 연계 요소가 아니어도(사용자 정의 요소 등) 폼 조상 안에 있는가 — 판정 불가 대상의 fail-closed 용.
    inside_form: !!(el.form || (el.closest && el.closest('form'))),
    // 브라우저가 모르는 태그(사용자 정의 요소 포함) — 키 동작을 실측으로 확정할 수 없다.
    unknown_tag: el.tagName.indexOf('-') !== -1
      || Object.prototype.toString.call(el) === '[object HTMLUnknownElement]',
    signals: gateSignals(el),
  };
}
""".replace("__ACCESSIBLE_NAME__", ACCESSIBLE_NAME_JS.strip())
    .replace("__GATE_SIGNALS__", _GATE_SIGNALS_JS.strip())
)

#: WS-39: 여러 요소에 맞는 selector 의 후보 전부 — 게이트 판정 정보(_TARGET_INFO_JS) + role·가시성.
#: role 추론은 관찰 수집기(perception.sanitizer.COLLECT_SCRIPT 의 inferRole)와 같은 규칙.
_CANDIDATES_INFO_JS = (
    """
(els) => {
  const info = __INFO__;
  function inferRole(el) {
    const explicit = el.getAttribute('role');
    if (explicit) return explicit.toLowerCase();
    const tag = el.tagName.toLowerCase();
    if (tag === 'a') return el.hasAttribute('href') ? 'link' : 'generic';
    if (tag === 'button' || tag === 'summary') return 'button';
    if (tag === 'select') return 'combobox';
    if (tag === 'textarea') return 'textbox';
    if (tag === 'option') return 'option';
    if (tag === 'input') {
      const t = (el.type || 'text').toLowerCase();
      if (t === 'checkbox') return 'checkbox';
      if (t === 'radio') return 'radio';
      if (t === 'submit' || t === 'button' || t === 'reset' || t === 'image') return 'button';
      if (t === 'hidden') return 'none';
      return 'textbox';
    }
    return 'generic';
  }
  function visible(el) {
    const cs = window.getComputedStyle(el);
    if (cs.display === 'none' || cs.visibility === 'hidden' || cs.visibility === 'collapse') return false;
    const r = el.getBoundingClientRect();
    return r.width > 0 && r.height > 0;
  }
  return els.map((el) => {
    const out = info(el);
    out.role = inferRole(el);
    out.visible = visible(el);
    return out;
  });
}
""".replace("__INFO__", _TARGET_INFO_JS.strip())
)

#: WS-39: 모호한 selector 의 후보를 몇 개까지 읽어 판정하는가. 넘으면 후보 전부를 볼 수 없으니
#: 기존 판정 불가(fail-closed, 승인 경로)로 둔다 — 고위험 후보가 섞였는지 확인하지 못한다.
AMBIGUOUS_SCAN_CAP = 50
#: 결과에 싣는 후보 수 상한.
AMBIGUOUS_REPORT_CAP = 5


def ambiguous_message(count: int) -> str:
    """모호한 selector 의 오류 문구(서버 문구 — 페이지 유래 문자열을 섞지 않는다)."""
    return (f"selector 가 {int(count)}개 요소에 맞습니다 — browser_observe_page 로 관찰한 뒤 "
            "element_id 로 다시 고르세요")


#: WS-111 (#338): 누를 대상이 없을 때·선택자를 해석하지 못할 때의 고정 문구(선택자·예외 원문·페이지 글자 없음).
SELECTOR_NONE_MESSAGE = "누를 대상을 찾지 못해 누르지 않았습니다. browser_observe_page로 다시 관찰하세요."
SELECTOR_SYNTAX_MESSAGE = "선택자 문법 오류로 누르지 않았습니다. browser_observe_page로 다시 관찰하세요."
SELECTOR_UNREAD_MESSAGE = "선택자로 대상을 확인하지 못해 누르지 않았습니다. browser_observe_page로 다시 관찰하세요."
#: Playwright 의 locator.count() 가 선택자 자체를 거부한 진단 — 머리부터 맞춘다(선택자 글자가 진단을 흉내 내도 맞지 않음).
#: 모르는 엔진·실행 문맥 파괴·일반 SyntaxError(정규식 등)는 넣지 않는다.
_SELECTOR_PARSE_RE = re.compile(
    r"Locator\.count: (?:"
    r"(?:Unexpected|Unsupported) token \".*\" while parsing css selector \".*\"\. Did you mean to CSS\.escape it\?"
    r"|SyntaxError: Failed to execute '(?:querySelector(?:All)?|matches)' on '\w+': '.*' is not a valid selector\."
    r"|SyntaxError: Failed to execute 'evaluate' on 'Document': The string '.*' is not a valid XPath expression\."
    r"|InvalidSelectorError: (?:Unexpected (?:end of selector|symbol \"[^\n]*\") while parsing selector `.*`[^\n]*"
    r"|Error while parsing selector `.*`[^\n]*)"
    r")(?:\n    at .*)?", re.DOTALL)


def _selector_parse_error(exc: BaseException) -> bool:
    """WS-111 (#338): locator.count() 가 던진 이 예외가 '선택자 문법이 틀림'인가(Playwright 오류 + 진단 전체 형식)."""
    from playwright.async_api import Error as PlaywrightError

    return isinstance(exc, PlaywrightError) and _SELECTOR_PARSE_RE.fullmatch(str(exc)) is not None


def ambiguous_target_view(count: int, infos: Sequence[Dict[str, Any]]) -> Dict[str, Any]:
    """결과 data.ambiguous_target — {count, candidates:[{role, name, visible}] 최대 5개}.

    이름은 페이지가 정한 문자열이라 공백을 하나로 접고 `safe_page_text` 로 제어문자를 보이는 표기로
    바꿔 자른다(WS-37 규칙). IPI 신호는 서버 call_tool 의 결과 검사가 이 칸까지 본다(WS-36).
    """
    candidates = []
    for info in list(infos)[:AMBIGUOUS_REPORT_CAP]:
        name = " ".join(str(info.get("name") or "").split())
        candidates.append({
            "role": safe_page_text(info.get("role") or "", 40),
            "name": safe_page_text(name),
            "visible": bool(info.get("visible")),
        })
    return {"count": int(count), "candidates": candidates}

#: WS-31: 좌표 클릭이 실제로 누르는 요소 — 최상위 뷰포트 좌표에서 elementFromPoint 로 찾고
#: 같은 출처 iframe(테두리·패딩만큼 좌표를 옮겨)·open shadow 를 따라 내려간다. 반환은 요소
#: 자체(CDP 원격 객체) 또는 판정 불가 사유 문자열('opaque' 다른 출처 iframe, 'none' 요소 없음).
_POINT_TARGET_JS = """
(x, y) => {
  let doc = document;
  let el = doc.elementFromPoint(x, y);
  for (let i = 0; el && i < 16; i++) {
    if (el.tagName === 'IFRAME' || el.tagName === 'FRAME') {
      let d = null;
      try { d = el.contentDocument; } catch (e) { d = null; }
      if (!d) return 'opaque';
      const r = el.getBoundingClientRect();
      const cs = el.ownerDocument.defaultView.getComputedStyle(el);
      x -= r.left + el.clientLeft + (parseFloat(cs.paddingLeft) || 0);
      y -= r.top + el.clientTop + (parseFloat(cs.paddingTop) || 0);
      doc = d;
      el = d.elementFromPoint(x, y);
      continue;
    }
    if (el.shadowRoot) {
      const inner = el.shadowRoot.elementFromPoint(x, y);
      if (inner && inner !== el) { el = inner; continue; }
    }
    break;
  }
  return el || 'none';
}
"""

#: 클릭을 실제로 받는 상호작용 조상(자신 포함). 입력칸·select·contenteditable 도 넣는다 — 그
#: 자리를 누르는 것은 입력 포커스일 뿐이고, 빼면 폼 안 입력칸 클릭이 '폼 안 비상호작용'으로
#: 판정 불가(차단)가 된다. tabindex=-1 은 뺀다(건너뛰기 링크 대상 <main tabindex=-1> 등 영역 전체).
_POINT_INFO_JS = (
    """
function () {
  const INTERACTIVE = 'button, a[href], input, textarea, select, [contenteditable=""], '
    + '[contenteditable="true"], [role=button], [role=link], [role=menuitem], [role=tab], '
    + '[role=checkbox], [role=switch], label, summary, [onclick], [tabindex]:not([tabindex="-1"])';
  const info = __INFO__;
  const hit = this;
  let cur = hit, target = null;
  for (let i = 0; cur && i < 60; i++) {
    if (cur.nodeType === 1 && cur.matches && cur.matches(INTERACTIVE)) { target = cur; break; }
    const root = cur.getRootNode ? cur.getRootNode() : null;
    cur = cur.parentElement || (root && root.host) || null;
  }
  const out = info(target || hit);
  out.interactive = !!target;
  out.hit_tag = hit.tagName;
  out.inside_form = !!(out.inside_form || (hit.closest && hit.closest('form')));
  return out;
}
""".replace("__INFO__", _TARGET_INFO_JS.strip())
)

#: 키 입력을 실제로 받는 요소(document.activeElement) — iframe(같은 출처)·open shadow 를
#: 따라 내려간다. 다른 출처 iframe 이면 opaque(판정 불가 → 게이트는 fail-closed).
_FOCUS_INFO_TEMPLATE = """
() => {
  const info = __INFO__;
  let el = document.activeElement;
  for (let i = 0; el && i < 12; i++) {
    if (el.tagName === 'IFRAME' || el.tagName === 'FRAME') {
      let d = null;
      try { d = el.contentDocument; } catch (e) { d = null; }
      if (!d) return { opaque: true, tag: el.tagName };
      el = d.activeElement;
      continue;
    }
    if (el.shadowRoot && el.shadowRoot.activeElement) { el = el.shadowRoot.activeElement; continue; }
    break;
  }
  if (!el) return { tag: '' };
  return info(el);
}
"""
_FOCUS_INFO_JS = _FOCUS_INFO_TEMPLATE.replace("__INFO__", _TARGET_INFO_JS.strip())

#: WS-67 (#141): 게이트 판정을 다시 하는 CDP 격리 world 이름. 격리 world 는 DOM 은 공유하고 JS
#: 전역·prototype 은 원본이라, 페이지가 `HTMLInputElement.prototype.form`·`Element.prototype.closest`
#: 등을 지우거나 바꿔도(인스턴스 expando 포함) 그 판정에는 보이지 않는다.
_GATE_WORLD_NAME = "__agent_browser_gate__"

#: 격리 world 의 포커스 판정 — `_FOCUS_INFO_JS` 그대로(같은 출처 iframe 은 원본
#: contentDocument.activeElement, open shadow 는 원본 shadowRoot.activeElement 로 내려간다).
_ISOLATED_FOCUS_EXPR = f"({_FOCUS_INFO_JS.strip()})()"

#: 격리 world 의 좌표 판정 — `DOM.getNodeForLocation` 이 맞힌 노드(this)에서 `_POINT_INFO_JS` 처럼
#: 클릭을 받는 상호작용 조상으로 올라가 판정한다. 맞힌 노드가 IFRAME/FRAME 이면(다른 프로세스
#: iframe 의 소유자) iframe 자체를 판정하지 않고 {frame: true} — 호출부가 격리 판정을 생략한다.
_ISOLATED_POINT_JS = (
    """
function () {
  const el = this.nodeType === 1 ? this : this.parentElement;
  if (!el) return null;
  if (el.tagName === 'IFRAME' || el.tagName === 'FRAME') return { frame: true };
  return (__POINT__).call(el);
}
""".replace("__POINT__", _POINT_INFO_JS.strip())
)

#: WS-85 (#163): 격리 world 에서 결속한 노드(this)의 게이트 판정 정보 — 페이지 world 와 같은 _TARGET_INFO_JS.
_ISOLATED_TARGET_FN = "function () { return (" + _TARGET_INFO_JS.strip() + ")(this); }"
#: WS-88 (#248): 입력칸에서 Enter 가 무엇을 하는가를 판정할 사실(게이트 server_hitl._enter_field_verdict 가 읽는다).
#: 칸의 autocomplete, aria-activedescendant 항목(NN2 — combobox Enter 는 그 항목을 고른다), 소속 폼(el.form — form= 속성
#: 연결 포함, NN6)의 **명시** method 속성(B1 — 속성 없음은 null), 기본 제출 버튼의 formmethod·formaction·이름·신호, 폼 안
#: 모든 컨트롤(hidden 포함)의 type·autocomplete·name·id·고정 value, 폼 안 iframe·frame·object·embed 수, 제출 목적지 출처와
#: 문서 출처(NN8). 컨트롤은 200개까지 — 넘으면 게이트가 GET 예외를 주지 않는다.
#: R1 (검증 B1): 기본 제출자는 HTML 규칙대로 — 폼 소유 제출 버튼(button[type=submit]·input submit·**input image**, form= 로
#: 바깥에서 연결된 것 포함) 중 문서(트리) 순서 첫째. form.elements 는 image 를 빼므로 그것으로 찾지 않는다(_MEANING_JS 의
#: defaultSubmitter 와 같은 규칙). 해석이 실패하면 submitter_undetermined=true — 게이트가 GET 예외를 주지 않는다(HIGH).
#: concealed(R1 검증 B3): 이 칸이 격리 world 의 가림 표식 집합(_CONCEALED_SET — SecretStore 값·민감 입력을 친 칸)에 있는가.
_ENTER_FACTS_JS = """
function enterFacts(el) {
  const low = (v) => (v === null || v === undefined) ? null : String(v).trim().toLowerCase();
  const attr = (n, a) => { try { return n.getAttribute(a); } catch (e) { return null; } };
  const STATIC_VALUE = ['hidden', 'submit', 'button', 'reset', 'image', 'checkbox', 'radio'];
  const out = { autocomplete: low(attr(el, 'autocomplete')) || '', active_option: null, form: null };
  const ad = attr(el, 'aria-activedescendant');
  if (ad) {
    let opt = null;
    try { const root = el.getRootNode ? el.getRootNode() : null; opt = (root && root.getElementById) ? root.getElementById(ad) : null; } catch (e) { opt = null; }
    if (!opt) { try { opt = el.ownerDocument.getElementById(ad); } catch (e) { opt = null; } }
    if (opt) out.active_option = { name: String(accessibleName(opt) || '').slice(0, 200), signals: gateSignals(opt) };
  }
  try { const cs = globalThis.__CONCEALED_SET__; out.concealed = !!(cs && typeof cs.has === 'function' && cs.has(el)); }
  catch (e) { out.concealed = false; }
  const form = el.form || null;
  if (!form) return out;
  let els = [];
  try { els = Array.prototype.slice.call(form.elements || []); } catch (e) { els = []; }
  const isSub = (c) => {
    const t = (c.type || '').toLowerCase();
    return (c.tagName === 'BUTTON' && t === 'submit') || (c.tagName === 'INPUT' && (t === 'submit' || t === 'image'));
  };
  let submitter = null;
  let undetermined = false;
  try {
    const root = form.getRootNode();
    const owned = [];
    const add = (list) => { for (const n of list) if (owned.indexOf(n) === -1 && isSub(n) && n.form === form) owned.push(n); };
    add(form.querySelectorAll('button, input'));
    add(root.querySelectorAll('button[form], input[form]'));
    // 문서(트리) 순서 — 4 = DOCUMENT_POSITION_FOLLOWING.
    owned.sort((a, b) => (a === b ? 0 : (a.compareDocumentPosition(b) & 4 ? -1 : 1)));
    submitter = owned.length ? owned[0] : null;
    // form.elements 에 없는 소유 제출자(input image)도 컨트롤로 판정한다(name·value 신호).
    for (const n of owned) if (els.indexOf(n) === -1) els.push(n);
  } catch (e) { undetermined = true; submitter = null; }
  const controls = [];
  for (const c of els) {
    const t = (c.type || '').toLowerCase();
    if (controls.length < 200) {
      const item = { tag: c.tagName, type: t, name_attr: attr(c, 'name') || '', id: c.id || '', autocomplete: low(attr(c, 'autocomplete')) || '' };
      if (c.tagName === 'BUTTON' || STATIC_VALUE.indexOf(t) !== -1) item.value = String(c.value || '').slice(0, 300);
      controls.push(item);
    }
  }
  let frames = -1;
  try { frames = form.querySelectorAll('iframe, frame, object, embed').length; } catch (e) { frames = -1; }
  const f = { method_attr: form.hasAttribute('method') ? low(attr(form, 'method')) : null, action_attr: attr(form, 'action'),
              controls: controls, controls_total: els.length, frames: frames, submitter: null,
              submitter_undetermined: undetermined, action_origin: '', doc_origin: '' };
  if (submitter) {
    f.submitter = { tag: submitter.tagName, type: (submitter.type || '').toLowerCase(),
                    formmethod: submitter.hasAttribute('formmethod') ? low(attr(submitter, 'formmethod')) : null,
                    formaction: submitter.hasAttribute('formaction') ? attr(submitter, 'formaction') : null,
                    name: String(accessibleName(submitter) || '').slice(0, 200), signals: gateSignals(submitter) };
  }
  try {
    const d = el.ownerDocument;
    const dest = (f.submitter && f.submitter.formaction !== null) ? f.submitter.formaction : (f.action_attr || '');
    f.action_origin = new URL(dest, d.baseURI).origin;
    f.doc_origin = new URL(d.URL).origin;
  } catch (e) { /* 출처를 못 읽음: 표시 없음 */ }
  out.form = f;
  return out;
}
"""

#: R1 (검증 B3): 격리 world 전역의 가림 표식 집합 이름(WeakSet — 페이지 main world 에서는 보이지 않는다). 페이지 world 판독에서
#: 같은 이름을 페이지가 만들어도 표식을 **더할** 뿐(높은 쪽 판정) 지울 수는 없다.
_CONCEALED_SET = "__agentBrowserConcealed"
_ENTER_FACTS_JS = _ENTER_FACTS_JS.replace("__CONCEALED_SET__", _CONCEALED_SET)

#: WS-88: 게이트 판정 정보(_TARGET_INFO_JS) + Enter 사실(info.enter).
_ENTER_INFO_JS = (
    """
(el) => {
  __ACCESSIBLE_NAME__
  __GATE_SIGNALS__
  __ENTER_FACTS__
  const info = (__TARGET_INFO__)(el);
  info.enter = enterFacts(el);
  return info;
}
""".replace("__ACCESSIBLE_NAME__", ACCESSIBLE_NAME_JS.strip())
    .replace("__GATE_SIGNALS__", _GATE_SIGNALS_JS.strip())
    .replace("__ENTER_FACTS__", _ENTER_FACTS_JS.strip())
    .replace("__TARGET_INFO__", _TARGET_INFO_JS.strip())
)
#: WS-88: 키를 받는 요소(_FOCUS_INFO_JS 와 같은 탐색)의 Enter 판정 정보 — 페이지 world·격리 world 식.
_ENTER_FOCUS_INFO_JS = _FOCUS_INFO_TEMPLATE.replace("__INFO__", _ENTER_INFO_JS.strip())
_ISOLATED_ENTER_FOCUS_EXPR = f"({_ENTER_FOCUS_INFO_JS.strip()})()"
#: WS-88: 격리 world 에서 결속한 노드(this)의 Enter 판정 정보.
_ISOLATED_ENTER_FN = "function () { return (" + _ENTER_INFO_JS.strip() + ")(this); }"

#: WS-85 (#163 B3): 상자 일치로 고를 후보 상한·shadow root 탐색 상한(넘으면 결속 불가 — 판정 불가 규칙으로).
_ISO_BOX_CANDIDATES = 8
_ISO_COUNT_CAP = 50
_ISO_ROOTS = 500
#: 격리 world 판독이 만든 원격 객체 묶음 이름(판독 끝에 묶음째 놓는다 — 한 디스패처 안에서 판독은 겹치지 않는다).
_ISO_GROUP_GATE = "ws85-gate"
#: WS-90 (#245 B1·B2·B4): 효과 없는 click 의 목적 판정 — 격리 world 에서 클릭한 노드(this)에 결속해 부른다.
#: focus: 지금 포커스(open shadow 를 따라감)가 this 자신, 또는 this 가 role combobox·textbox·searchbox 일 때 그 자손이고
#: 편집 가능(text 류 input·textarea·contenteditable, disabled·readonly·aria-readonly·aria-disabled·inert(조상 포함) 아님).
#: 포커스 '변화'는 보지 않는다(자동 포커스 칸). aria-controls·aria-activedescendant 연결은 보지 않는다.
#: selected: this 가 role tab·option 이고 aria-selected="true"(aria-current 는 보지 않는다).
_CLICK_PURPOSE_FN = """function () {
  const TEXT = ['text', 'search', 'email', 'url', 'tel', 'number', 'password'];
  const blocked = (el) => {
    for (let n = el; n && n.nodeType === 1;) {
      if (n.inert || n.getAttribute('aria-disabled') === 'true' || n.getAttribute('aria-readonly') === 'true') return true;
      const p = n.parentNode;
      n = p && p.nodeType === 11 ? p.host : n.parentElement;
    }
    return false;
  };
  const editable = (el) => {
    if (!el || el.nodeType !== 1 || blocked(el)) return false;
    if (el.tagName === 'INPUT') return TEXT.includes(el.type) && !el.disabled && !el.readOnly;
    if (el.tagName === 'TEXTAREA') return !el.disabled && !el.readOnly;
    return el.isContentEditable === true;
  };
  const role = (this.getAttribute('role') || '').trim().toLowerCase();
  if (!this.isConnected || blocked(this)) return {focus: false, selected: false};
  let a = document.activeElement;
  while (a && a.shadowRoot && a.shadowRoot.activeElement) a = a.shadowRoot.activeElement;
  const mine = a === this || (['combobox', 'textbox', 'searchbox'].includes(role) && !!a && this.contains(a));
  return {focus: mine && editable(a),
          selected: ['tab', 'option'].includes(role) && this.getAttribute('aria-selected') === 'true'};
}"""
#: WS-90: 목적 판정을 시도할 관찰 role — 편집 칸(contenteditable 은 generic)·tab·option, selector 대상('' — role 모름).
#: 그 밖(button·link …)은 판독 없이 기준 실패 그대로(실패 경로 비용 0 — 이동 직전 클릭의 옛 문서 판정 시간 유지).
_CLICK_PURPOSE_ROLES = frozenset({"", "combobox", "textbox", "searchbox", "spinbutton", "generic", "tab", "option"})
#: WS-102 (#315): 선택 확인을 시도할 관찰 role — ARIA option, selector 대상('' — role 모름, 격리 판독이 role 을 본다).
_OPTION_CHECK_ROLES = frozenset({"", "option"})
#: R2: 결속 판독(DOM.describeNode)이 이미 돌려준 노드 속성으로 본 '선택 확인 적용 여부' 기록 상한(최근 것만).
_OPTION_SEEN_CAP = 32
#: 격리 world 보관 자리(그 문서의 게이트 world 전역 — 페이지 main world 에서 보이지 않는다).
_OPTION_SLOT = "__abOptionPre"
#: 이 신호가 있으면 기존 이동·새 탭·대화상자 판정이 우선이다(선택 확인을 하지 않는다).
#: 기존 사후조건 '효과 없음' 판정 설명(verify_post_condition 이 내는 그 문구 — 새 문구를 만들지 않는다).
_NO_EFFECT_DETAIL = verify_post_condition(
    PageStateSnapshot(url="", dom_node_count=0), PageStateSnapshot(url="", dom_node_count=0)).detail
_OPTION_NAV_SIGNALS = ("url_changed", "new_tab", "navigated", "navigation_started", "top:url_changed",
                       "top:new_tab", "dialog_opened", TAB_NAVIGATED_SIGNAL)
#: 소유 combobox 의 표시 글자(입력 칸은 value, 그 밖은 글자 — 소유 listbox 안 글자는 뺀다). 빈 값은 null(판독 근거 없음:
#: 검색용 빈 input 을 '선택 표시가 빈 값'으로 보지 않는다). 공백은 하나로 접는다.
_OPTION_DISPLAY_JS = """
  const norm = (s) => String(s == null ? '' : s).replace(/\\s+/g, ' ').trim();
  const shown = (c, list) => {
    if (!c) return null;
    let v;
    if (c.tagName === 'INPUT' || c.tagName === 'TEXTAREA') v = c.value;
    else {
      v = '';
      const w = document.createTreeWalker(c, NodeFilter.SHOW_TEXT);
      for (let t = w.nextNode(); t; t = w.nextNode()) if (!(list && list.contains(t))) v += t.data;
    }
    v = norm(v);
    return v ? v : null;
  };
  const sel = (o) => {
    const a = o.getAttribute('aria-selected');
    return a === null ? null : a.trim().toLowerCase();
  };
"""
#: 클릭 **직전** 그 노드(클릭할 원본)에서: role=option 이고 소유 listbox 가 확정될 때만 상태를 읽고 원본 option·listbox·
#: combobox 를 격리 world 에 보관한다(이후 css·id 재조회 없음). 소유 listbox 는 조상 role=listbox, 또는 aria-owns 로 이
#: option 을 가진 listbox 가 정확히 하나. combobox 는 aria-controls/aria-owns 로 그 listbox 를 가리키는 것이 정확히 하나일 때만.
_OPTION_PRE_FN = """function (nonce) {
""" + _OPTION_DISPLAY_JS + """
  const el = this;
  if (!el || el.nodeType !== 1 || el.tagName === 'OPTION') return null;
  if ((el.getAttribute('role') || '').trim().toLowerCase() !== 'option') return null;
  const tokens = (n, a) => (n.getAttribute(a) || '').split(/\\s+/).filter(Boolean);
  const root = el.getRootNode();
  const isList = (n) => (n.getAttribute('role') || '').trim().toLowerCase() === 'listbox';
  let list = null;
  for (let n = el.parentElement; n; n = n.parentElement) if (isList(n)) { list = n; break; }
  if (!list && el.id) {
    const owners = Array.from(root.querySelectorAll('[aria-owns]')).filter((n) => isList(n) && tokens(n, 'aria-owns').includes(el.id));
    if (owners.length === 1) list = owners[0];
  }
  if (!list) return null;
  let combo = null;
  if (list.id) {
    const cs = Array.from(root.querySelectorAll('[role]')).filter((n) =>
      (n.getAttribute('role') || '').trim().toLowerCase() === 'combobox'
      && tokens(n, 'aria-controls').concat(tokens(n, 'aria-owns')).includes(list.id));
    if (cs.length === 1) combo = cs[0];
  }
  globalThis[SLOT] = {n: nonce, o: el, l: list, c: combo};
  return {sel: sel(el), multi: list.getAttribute('aria-multiselectable') === 'true',
          name: norm(el.getAttribute('aria-label') || el.textContent), display: shown(combo, list), combo: !!combo};
}""".replace("SLOT", json.dumps(_OPTION_SLOT))
#: 클릭 **뒤** 같은 world 에서 보관한 원본으로만 읽는다(제거된 option 도 그 노드). 보관이 없거나 다른 클릭의 것이면 null.
_OPTION_POST_EXPR = """((nonce) => {
""" + _OPTION_DISPLAY_JS + """
  const s = globalThis[SLOT];
  if (!s || s.n !== nonce) return null;
  delete globalThis[SLOT];
  const live = !!(s.c && s.c.isConnected);
  return {sel: sel(s.o), o_live: s.o.isConnected, c_live: live, display: live ? shown(s.c, s.l) : null};
})(NONCE)""".replace("SLOT", json.dumps(_OPTION_SLOT))
_ISO_GROUP_PIN = "ws85-pin"
_ISO_GROUP_CHECK = "ws85-check"


def _iso_candidates_expr(css: str, size: Any) -> str:
    """격리 world 식: css 에 맞는 노드 배열(문서 + 열린 shadow root). size=[w, h] 면 그 크기(1px 안)인 노드만, 해석 못 하는
    css(Playwright 확장 selector)면 모든 요소 중 그 크기인 것. 상한(_ISO_COUNT_CAP·크기 지정 시 _ISO_BOX_CANDIDATES)을
    넘거나 해석 실패면 null."""
    cap = _ISO_BOX_CANDIDATES if size else _ISO_COUNT_CAP
    return (
        "(() => { const css = " + json.dumps(css) + "; const size = " + json.dumps(size) + "; let sel = css; "
        "try { document.querySelectorAll(sel); } catch (e) { if (!size) return null; sel = '*'; } "
        "const fits = (h) => { if (!size) return true; const r = h.getBoundingClientRect(); "
        "return Math.abs(r.width - size[0]) <= 1 && Math.abs(r.height - size[1]) <= 1; }; "
        "const hits = []; const stack = [document]; let n = 0; "
        "while (stack.length) { if (++n > " + str(_ISO_ROOTS) + ") return null; const root = stack.pop(); let list; "
        "try { list = root.querySelectorAll(sel); } catch (e) { return null; } "
        "for (const h of list) { if (fits(h)) { hits.push(h); if (hits.length > " + str(cap) + ") return null; } } "
        "for (const x of root.querySelectorAll('*')) { if (x.shadowRoot) stack.push(x.shadowRoot); } } "
        "return hits; })()"
    )


#: iframe 요소를 다시 가리킬 수 있는 짧은 셀렉터 (switch_frame 안내용).
_FRAME_HINT_JS = """
(el) => {
  const tag = el.tagName.toLowerCase();
  if (el.id) return '#' + CSS.escape(el.id);
  const name = el.getAttribute('name');
  if (name) return tag + '[name=' + JSON.stringify(name) + ']';
  const src = el.getAttribute('src');
  if (src) return tag + '[src=' + JSON.stringify(src) + ']';
  const all = Array.from(document.querySelectorAll('iframe, frame'));
  return 'iframe >> nth=' + all.indexOf(el);
}
"""

#: 한 dispatch 동안 기록할 다이얼로그 최대 수(무한 alert 루프 방지).
_DIALOG_LOG_MAX = 20

#: WS-30 R1 BLOCKING-4: 프레임 안 액션 뒤 최상위 문서의 텍스트·노드 변화(text_changed/dom_delta)가
#: **액션 때문인지** 가리는 사후 관찰 창. 최상위가 스스로 바뀌는(시계·광고 로테이션) 페이지에서
#: 프레임 안 무효과 클릭이 성공으로 판정됐다. 액션 창에서 바뀐 노드가 이 창에서 **다시** 바뀌면
#: 자발 변화로 본다. 200ms 주기 시계를 확실히 잡으려면 주기보다 길어야 한다(여유 100ms).
#: 비용: 프레임 안 액션이고 최상위에 약한 신호(text/dom)만 있을 때만 이만큼 기다린다.
TOP_SPONTANEOUS_WINDOW_MS = 300

#: 최상위 문서의 변화 기록기(MutationObserver). 노드마다 변화 시각을 모은다.
#: 기록은 switch_frame 직후·액션 판정 직후 다시 시작한다 — 그래서 **액션 사이 대기 시간**(에이전트가
#: 생각하는 동안)에 바뀐 노드는 추가 비용 없이 자발 변화의 기준선이 된다.
_TOP_RECORDER_ARM_JS = """
() => {
  const prev = window.__abTopRec;
  if (prev && prev.obs) prev.obs.disconnect();
  const ids = new WeakMap();
  let seq = 0;
  const key = (n) => {
    if (n && n.nodeType !== 1) n = n.parentNode;
    if (!n) return 0;
    let k = ids.get(n);
    if (!k) { k = ++seq; ids.set(n, k); }
    return k;
  };
  const rec = { times: new Map(), overflow: false, armed: performance.now() };
  const push = (list) => {
    const t = performance.now();
    for (const m of list) {
      const k = key(m.target);
      let arr = rec.times.get(k);
      if (!arr) {
        if (rec.times.size >= 5000) { rec.overflow = true; continue; }
        arr = []; rec.times.set(k, arr);
      }
      if (arr.length < 32) arr.push(t); else arr[31] = t;
    }
  };
  rec.push = push;
  rec.obs = new MutationObserver(push);
  rec.obs.observe(document, { subtree: true, childList: true, characterData: true });
  window.__abTopRec = rec;
  return true;
}
"""

#: 액션 시작 시각. 기록기가 없으면(새 문서) None — 기준선 없이 사후 창만으로 판정한다.
_TOP_RECORDER_START_JS = """
() => {
  const r = window.__abTopRec;
  if (!r) return null;
  r.push(r.obs.takeRecords());
  return performance.now();
}
"""

#: 사후 창이 끝난 뒤 판정: 액션 창(start, end] 에서 바뀐 노드 중 기준선(≤ start)·사후 창(> end)에서
#: 바뀌지 않은 노드 수.
_TOP_RECORDER_READ_JS = """
(args) => {
  const r = window.__abTopRec;
  if (!r) return null;
  r.push(r.obs.takeRecords());
  const start = args.start === null ? r.armed : args.start;
  let act = 0, spont = 0, effect = 0;
  for (const arr of r.times.values()) {
    let inAct = false, outside = false;
    for (const t of arr) {
      if (t > start && t <= args.end) inAct = true; else outside = true;
    }
    if (!inAct) continue;
    act++;
    if (outside) spont++; else effect++;
  }
  return { act: act, spontaneous: spont, effect: effect, overflow: r.overflow,
           baseline_ms: Math.round(start - r.armed), post_ms: Math.round(performance.now() - args.end) };
}
"""


@dataclass
class DispatchContext:
    """액션 실행에 필요한 런타임 핸들."""

    page: Any
    engine: PerceptionEngine
    cdp: Any = None
    tab_id: str = "tab-1"
    #: BrowserCore 인스턴스. tab_control에 필요하며 미주입 시 해당 액션만 제한된다.
    core: Any = None
    #: switch_frame으로 프레임에 진입했을 때의 원래 메인 페이지.
    #: 프레임 안에서도 메인 기준으로 다른 프레임을 찾거나 복귀할 수 있어야 한다.
    root_page: Any = None
    #: 자격증명 플레이스홀더 해석기 (PRD 5.3). 미주입 시 치환하지 않는다.
    #: 주입되면 type_text의 text가 등록된 키일 때만 실제 값으로 바꾼다.
    secrets: Any = None
    #: Tier-2 SoM 게이트 (PRD §8-2). 기본 OFF — 레거시 클라이언트는
    #: `annotate_som=True`에 여전히 E_FEATURE_NOT_IMPLEMENTED를 받는다.
    #: MCP 서버가 `capabilities.experimental.som_vision` 협상 후 켠다.
    som_enabled: bool = False
    #: 이동 대기 스위치 (WS-28). True(기본)면 페이지를 옮길 수 있는 액션 뒤 새 문서를
    #: 기다린다(WS-25 `_NavWatch`). False 면 감시자를 붙이지 않는다 — 이동 없는
    #: click/press_key 가 감지 창(NAV_DETECT_MS)만큼 빨라지는 대신, 이동 뒤 새 문서를
    #: 확인할 책임(wait_for/observe)이 호출자에게 있다. `serve --nav-settle off`.
    nav_settle: bool = True
    #: WS-64 직접 조작할 사이트(security.manual_sites 의 ManualSites·ManualSiteStore). 목록 사이트의 부작용 액션은
    #: dispatch 입구에서 거부만 한다(서버 관문과 같은 판정·같은 오류 모양). 기본 None = 빈 목록 — harness·시험은
    #: 홈 파일을 읽지 않는다. `agent-browser run` 은 cli.main 이 넣는 프로세스 기본값(process_default)을 쓴다.
    manual_sites: Any = field(default_factory=lambda: _manual_process_default())
    #: WS-64 R2-3: 이 페이지의 네이티브 대화상자를 자동으로 닫지 않고 사람에게 둘지(서버가 headed + 목록 출처 탭에서만
    #: True). None 이면 지금처럼 처리(handle_dialog 예약 또는 거절).
    dialog_hold: Any = None


def _manual_process_default() -> Any:
    from security.manual_sites import process_default

    return process_default()


#: 자격증명으로 치환된 입력임을 사후조건 검증에 알리는 내부 표시.
#: 치환된 params 사본에만 붙는다 — 결과에 실제 값을 싣지 않게 한다.
_CONCEAL_KEY = "_conceal_value"
#: WS-103 (#317): 출처에 묶인 비밀값으로 치환한 type_text — 입력 직전 실제 입력 노드 문서의 출처를 결속해 확인한다(사본에만).
_SECRET_ORIGIN_KEY = "_secret_origin_bound"
#: WS-103: 격리 world 에서 입력 노드의 연결·판독 문서 소속·소유 문서 실효 출처(srcdoc·blank 는 상속, data·sandbox 는 null).
_SECRET_NODE_ORIGIN_FN = ("function () { var d = this.ownerDocument; var w = d && d.defaultView; "
                          "return {c: this.isConnected === true, same: d === document, "
                          "o: w ? String(w.origin) : null}; }")
#: WS-103: 활성 문서의 실효 출처(격리 world).
_SECRET_DOC_ORIGIN_EXPR = "String(self.origin)"
_SECRET_ORIGIN_GROUP = "ab-secret-origin"
#: WS-103: 출처 결속 거부(입력 전) — 고정 문구. 도메인·출처·값 원문을 싣지 않는다.
SECRET_ORIGIN_REFUSAL_MESSAGE = ("자격증명은 허용된 도메인(출처)의 문서에서만 입력합니다. 이 입력 칸의 문서는 허용된 "
                                 "출처가 아니거나 확인할 수 없어 입력하지 않았습니다.")
#: WS-103: 입력 도중 중단 — 미입력으로 단정하지 않는다(재관찰, 자동 재전송 없음).
SECRET_ORIGIN_ABORT_MESSAGE = ("자격증명 입력 도중 입력 칸이나 그 문서가 바뀌거나 허용된 도메인(출처)이 아니게 되어 "
                               "중단했습니다. 일부가 입력됐을 수 있으니 다시 관찰하십시오(자동으로 다시 보내지 않습니다).")


#: Playwright 키 이름 별칭.
#: Playwright는 'Enter'만 받고 'enter'/'Return'은 Unknown key로 거부한다.
#: LLM은 소문자나 별칭('return', 'esc')을 자주 쓰므로 정규화한다.
#: 실측 — TodoMVC에서 LLM이 Enter 입력에 실패해 항목 추가가 무산됐다.
_KEY_ALIASES: Dict[str, str] = {
    "enter": "Enter",
    "return": "Enter",
    "cr": "Enter",
    "esc": "Escape",
    "escape": "Escape",
    "tab": "Tab",
    "space": "Space",
    "spacebar": "Space",
    "backspace": "Backspace",
    "delete": "Delete",
    "del": "Delete",
    "up": "ArrowUp",
    "down": "ArrowDown",
    "left": "ArrowLeft",
    "right": "ArrowRight",
    "arrowup": "ArrowUp",
    "arrowdown": "ArrowDown",
    "arrowleft": "ArrowLeft",
    "arrowright": "ArrowRight",
    "pageup": "PageUp",
    "pagedown": "PageDown",
    "home": "Home",
    "end": "End",
}


def _normalize_key(key: str) -> str:
    """키 이름을 Playwright가 받는 형태로 정규화한다.

    조합 키('Control+A')는 각 파트를 개별 정규화한다.
    알 수 없는 이름은 그대로 두어 Playwright가 판단하게 한다
    (단일 문자 'a' 등은 유효한 입력이다).
    """
    raw = (key or "").strip()
    if not raw:
        return raw
    if "+" in raw:
        return "+".join(_normalize_key(part) for part in raw.split("+"))
    return _KEY_ALIASES.get(raw.lower(), raw)


@dataclass
class PinnedTarget:
    """사람 승인(elicitation·승인 증표)을 요청한 그 시점의 대상 **노드 정체** (WS-56 R1 B1).

    이름·role·css 일치는 노드 정체가 아니다 — 페이지가 같은 id·이름·자리의 새 노드로 바꾸면 모두 맞는다.
    그래서 승인 요청 때 실제 노드의 JS 핸들(Playwright ElementHandle)을 잡아 두고, 실행 직전 지금 대상이 그
    노드(=== · 연결됨 · 같은 프레임 · 같은 문서)인지 본다. 문서가 바뀌면 핸들의 실행 문맥이 사라져 확인이
    예외 → 불일치(fail-closed). 실행도 이 핸들로만 한다(로케이터 재해석 금지).
    """

    #: Playwright ElementHandle — 승인 요청 때 그 노드.
    node: Any
    #: 잡을 때의 활성 문맥(Page 또는 switch_frame 한 Frame) — 다른 프레임이면 불일치.
    frame: Any
    #: 무엇으로 지목했나("element_id:@e3" / "selector:#pay" / "point:70,100" / "focus:Enter") — 다른 대상 호출에
    #: 쓰지 않는다.
    key: str
    #: WS-56 R2 B3: 승인 시점 실행 의미(a[href]·form action/formaction·method·target 절대값). 실행 직전 같아야 한다.
    meaning: Optional[Dict[str, str]] = None
    #: WS-85 (#163 B2·B3): 같은 노드를 **격리 world** 에서 읽은 실행 의미와 그 노드 정체 (CDP 세션, frameId, backendNodeId,
    #: 의미, 다른 출처 iframe 세션인가). 페이지가 HTMLFormElement.prototype.action getter 로 옛 값을 돌려줘도 실행 직전 원본 의미로 비교한다.
    iso: Optional[Tuple[Any, str, int, Dict[str, str], bool]] = None


#: 지금 대상이 잡아 둔 그 노드인가(같은 문맥에서 === , 연결됨, 같은 문서).
_PIN_SAME_JS = "(el, pinned) => el === pinned && el.isConnected && el.ownerDocument === document"

#: WS-56 R2 B3: 노드의 실행 의미 — 링크 목적지(a/area href, 절대), 폼 제출 목적지(form action 또는 제출 버튼의
#: formaction, 절대)·method·target. 프로토타입 getter 로 읽는다(폼 안 name=action 입력칸이 form.action 을 가리는
#: 이름 덮어쓰기 회피). 다른 realm(같은 출처 iframe)의 노드도 같은 getter 로 읽힌다.
_MEANING_JS = """
(el) => {
  const out = {href: '', action: '', method: '', target: ''};
  if (!el || el.nodeType !== 1 || !el.closest) return out;
  const get = (proto, name, obj) => {
    try { const d = Object.getOwnPropertyDescriptor(proto, name); return d && d.get ? d.get.call(obj) : null; }
    catch (e) { return null; }
  };
  const str = (v) => (v === null || v === undefined) ? '' : String(v);
  const a = el.closest('a[href], area[href]');
  if (a) {
    out.href = str(get(a.tagName === 'AREA' ? HTMLAreaElement.prototype : HTMLAnchorElement.prototype, 'href', a));
    out.target = str(a.getAttribute('target'));
  }
  const ctl = el.closest('button, input, select, textarea');
  const protoOf = (n) => n.tagName === 'BUTTON' ? HTMLButtonElement.prototype
    : n.tagName === 'INPUT' ? HTMLInputElement.prototype
    : n.tagName === 'SELECT' ? HTMLSelectElement.prototype : HTMLTextAreaElement.prototype;
  const form = (ctl && get(protoOf(ctl), 'form', ctl)) || el.closest('form');
  if (form) {
    const F = HTMLFormElement.prototype;
    out.action = str(get(F, 'action', form));
    out.method = str(get(F, 'method', form));
    out.target = str(get(F, 'target', form)) || out.target;
    const isSubmitter = (n) => {
      if (!n || !n.tagName) return false;
      if (n.tagName === 'BUTTON') return str(get(HTMLButtonElement.prototype, 'type', n)) === 'submit';
      if (n.tagName === 'INPUT') {
        const t = str(get(HTMLInputElement.prototype, 'type', n));
        return t === 'submit' || t === 'image';
      }
      return false;
    };
    // R3 B2 → R5: 제출 버튼 자신이 아니면(입력칸에서 Enter = 암묵 제출) 폼의 기본 제출 버튼 — 폼 소유 요소 트리 순서의
    // 첫 submit(button·input submit·**input image**; form 속성으로 폼 밖에 연결된 것 포함) — 이 실제 제출자다. form.elements
    // 는 image 를 빼므로 쓰지 않는다. 소유 폼은 네이티브 getter 로 확인하고, 확인할 수 없으면 예외(호출자: 결속 불가).
    const strictForm = (n) => {
      const d = Object.getOwnPropertyDescriptor(protoOf(n), 'form');
      if (!d || !d.get) throw new Error('default-submitter-undetermined');
      return d.get.call(n);
    };
    const defaultSubmitter = () => {
      const root = form.getRootNode();
      if (!root || typeof root.querySelectorAll !== 'function') throw new Error('default-submitter-undetermined');
      const owned = [];
      const add = (list) => {
        for (const n of list) if (!owned.includes(n) && isSubmitter(n) && strictForm(n) === form) owned.push(n);
      };
      add(form.querySelectorAll('button, input'));
      add(root.querySelectorAll('button[form], input[form]'));
      // 문서(트리) 순서 — 4 = DOCUMENT_POSITION_FOLLOWING.
      owned.sort((a, b) => (a === b ? 0 : (a.compareDocumentPosition(b) & 4 ? -1 : 1)));
      return owned.length ? owned[0] : null;
    };
    let submitter = isSubmitter(ctl) ? ctl : null;
    if (!submitter) {
      submitter = defaultSubmitter();
      if (submitter && submitter.matches(':disabled')) {
        // 기본 제출자가 비활성이면 암묵 제출이 없다(뒤 버튼으로 넘어가지 않음) — 목적지 없음. 대기 중 켜지면 의미가 바뀜.
        out.action = ''; out.method = ''; out.target = '';
        return out;
      }
    }
    if (submitter) {
      const P = protoOf(submitter);
      if (submitter.hasAttribute('formaction')) out.action = str(get(P, 'formAction', submitter));
      if (submitter.hasAttribute('formmethod')) out.method = str(get(P, 'formMethod', submitter));
      if (submitter.hasAttribute('formtarget')) out.target = str(submitter.getAttribute('formtarget'));
    }
  }
  return out;
}
"""

#: WS-85 (#163): 격리 world 노드(this)의 실행 의미 — _MEANING_JS 그대로(원본 prototype getter).
_ISOLATED_MEANING_FN = "function () { return (" + _MEANING_JS.strip() + ")(this); }"

#: R3 B2: 포커스 노드가 사용자 정의 요소(폼 연계 요소·closed shadow host)면 Enter 의 실제 제출 의미를 판별할 수 없다.
_FOCUS_OPAQUE_JS = "(el) => !!(el && el.tagName && el.tagName.includes('-'))"

#: R3 B1: 좌표 승인 실행 — 이동(hover 적용) 뒤 실제 눌림 이벤트가 승인 노드(또는 그 자손)로 가는지 감시한다. 승인 노드
#: 문서의 창과 최상위 창의 capture 단계에서 보고, 다른 대상으로 가는 눌림 계열 이벤트는 막는다(전파 중지·기본 동작 취소).
#: 상태는 클로저에만(페이지 전역에 두지 않음) — 핸들로 돌려받아 읽는다.
_POINT_GUARD_ARM_JS = """
(pinned) => {
  const wins = [];
  const add = (w) => { if (w && !wins.includes(w)) wins.push(w); };
  try { add(pinned.ownerDocument.defaultView); } catch (e) {}
  try { add(window.top); } catch (e) {}
  const rec = {ok: [], bad: []};
  const types = ['pointerdown', 'mousedown', 'pointerup', 'mouseup', 'click', 'auxclick', 'dblclick', 'contextmenu'];
  const h = (e) => {
    let path = [];
    try { path = e.composedPath(); } catch (x) { path = []; }
    if (path.includes(pinned)) { rec.ok.push(e.type); return; }
    rec.bad.push(e.type + ':' + String((e.target && e.target.tagName) || '').toLowerCase());
    e.stopImmediatePropagation();
    e.preventDefault();
  };
  for (const w of wins) for (const t of types) w.addEventListener(t, h, true);
  const off = () => { for (const w of wins) for (const t of types) w.removeEventListener(t, h, true); };
  return {rec, off};
}
"""
_POINT_GUARD_READ_JS = "(g) => { g.off(); return {ok: g.rec.ok.slice(0, 20), bad: g.rec.bad.slice(0, 20)}; }"
#: 이동 뒤 hover·레이아웃이 반영될 때까지(두 프레임, 백그라운드 탭이면 상한 150ms).
_SETTLE_FRAMES_JS = ("() => new Promise((r) => { const t = setTimeout(() => r(true), 150); "
                     "requestAnimationFrame(() => requestAnimationFrame(() => { clearTimeout(t); r(true); })); })")

#: WS-56 R2 B2: 키 입력을 받을 노드 자체(document.activeElement 를 같은 출처 iframe·open shadow 따라 내려감).
#: 다른 출처 iframe 이면 'opaque', 없으면 'none' — 결속 불가(fail-closed).
_FOCUS_NODE_JS = """
() => {
  let el = document.activeElement;
  for (let i = 0; el && i < 12; i++) {
    if (el.tagName === 'IFRAME' || el.tagName === 'FRAME') {
      let d = null;
      try { d = el.contentDocument; } catch (e) { d = null; }
      if (!d) return 'opaque';
      el = d.activeElement;
      continue;
    }
    if (el.shadowRoot && el.shadowRoot.activeElement) { el = el.shadowRoot.activeElement; continue; }
    break;
  }
  return el || 'none';
}
"""

#: WS-78 T1(#142): 포커스 노드(_FOCUS_NODE_JS 의 결과)가 민감 칸인가와 그 칸의 현재 값. 노드가 아니면 null.
#: 판정은 type_text 의 is_sensitive_field 와 같은 기준(input[type=password]).
_KEY_FIELD_JS = (
    "n => (n && typeof n === 'object' && n.tagName) ? "
    "{s: n.tagName === 'INPUT' && (n.type || '').toLowerCase() === 'password', "
    "v: typeof n.value === 'string' ? n.value : ''} : null"
)
#: WS-78 R1 R3: 노드 식별 열쇠(같은 문서 안 자식 위치 경로 — open shadow·같은 출처 iframe 경계는 표지) — 핸들 없이
#: 키 전·키 뒤 포커스가 같은 노드인가를 본다(일반 칸은 핸들·해제 왕복을 쓰지 않는다).
_NODE_KEY_JS = """
(n) => {
  const p = [];
  let c = n;
  for (let d = 0; c && d < 256; d++) {
    const par = c.parentNode;
    if (par) { p.push(Array.prototype.indexOf.call(par.childNodes, c)); c = par; continue; }
    if (c.host) { p.push('s'); c = c.host; continue; }
    const fe = c.defaultView && c.defaultView.frameElement;
    if (fe) { p.push('f'); c = fe; continue; }
    break;
  }
  return p.join('.');
}
"""
#: WS-85 (#218): 격리 world 에서 평가하는 포커스 노드 민감 판정 — _KEY_FIELD_JS 와 같은 기준(원본 type·value getter).
#: R1 (검증 B1): 그 노드의 식별 열쇠(k, _NODE_KEY_JS — 격리 world 원본 DOM 함수)도 — 입력한 그 노드일 때만 OR 에 더한다.
#: WS-91 R1 B4: 그 노드가 격리 world 가림 표식 집합(_CONCEALED_SET — SecretStore 값·민감 입력을 친 칸)에 있는가(cm).
_ISOLATED_KEY_FIELD_EXPR = (
    "((n) => { const r = (" + _KEY_FIELD_JS + ")(n); if (r) { r.k = (" + _NODE_KEY_JS.strip() + ")(n); "
    "const cs = globalThis." + _CONCEALED_SET + "; r.cm = !!(cs && typeof cs.has === 'function' && cs.has(n)); } "
    "return r; })((" + _FOCUS_NODE_JS.strip() + ")())"
)
#: WS-91 (#246): Enter 뒤 그 칸의 연결 목록 상태 판독(노드 n) — {c 연결됨, v 값, ex aria-expanded, linked 연결 대상 수,
#: shown 연결 대상이 보임, opts 연결 대상 안 보이는 role=option 수(≤50)}. 연결은 aria-controls·aria-owns 의 id 대상만 —
#: 연결 없는 문서의 listbox 는 다른 칸 것일 수 있어 세지 않는다.
_ENTER_STATE_JS = (
    "(n) => { const ids = ((n.getAttribute('aria-controls') || '') + ' ' + (n.getAttribute('aria-owns') || ''))"
    ".split(/\\s+/).filter(Boolean); const doc = n.ownerDocument; const linked = []; "
    "for (const id of ids) { const e = doc && doc.getElementById(id); if (e && linked.indexOf(e) < 0) linked.push(e); } "
    "const vis = (e) => { try { if (!e.getClientRects().length) return false; const st = getComputedStyle(e); "
    "return st.visibility !== 'hidden' && st.display !== 'none'; } catch (x) { return false; } }; "
    "let shown = false, opts = 0; "
    "for (const e of linked) { if (vis(e)) shown = true; const os = e.matches('[role=option]') ? [e] : []; "
    "for (const o of e.querySelectorAll('[role=option]')) os.push(o); for (const o of os) { if (opts < 50 && vis(o)) opts++; } } "
    "return {c: n.isConnected === true, v: typeof n.value === 'string' ? n.value : null, "
    "ex: n.getAttribute('aria-expanded'), linked: linked.length, shown: shown, opts: opts}; }"
)
#: WS-78 R1 R3: 키 **전** 판정을 평가 한 번으로 — 포커스 노드(_FOCUS_NODE_JS)가 민감 칸인가(s)·앞 키의 sticky 노드인가
#: (same)·식별 열쇠(k)·값(v, 민감일 때만). 노드가 아니면(opaque·none) null.
_KEY_FOCUS_JS = (
    "(sticky) => { const n = (" + _FOCUS_NODE_JS.strip() + ")(); "
    "if (!(n && typeof n === 'object' && n.tagName)) return null; "
    "const s = n.tagName === 'INPUT' && (n.type || '').toLowerCase() === 'password'; "
    "const same = !!sticky && n === sticky; "
    "return {s: s, same: same, k: (" + _NODE_KEY_JS.strip() + ")(n), "
    "v: (s || same) && typeof n.value === 'string' ? n.value : '', "
    "pv: !(s || same) && typeof n.value === 'string' ? n.value : null}; }"
)
#: WS-78 R1 R3: 일반 칸 키 **뒤** 확인 — 지금 포커스 노드가 키 전 그 노드(식별 열쇠 k)일 때만 {s, v}, 아니면 null.
_KEY_FOCUS_AFTER_JS = (
    "(k) => { const n = (" + _FOCUS_NODE_JS.strip() + ")(); "
    "if (!(n && typeof n === 'object' && n.tagName) || (" + _NODE_KEY_JS.strip() + ")(n) !== k) return null; "
    "const r = (" + _ENTER_STATE_JS + ")(n); "
    "return {s: n.tagName === 'INPUT' && (n.type || '').toLowerCase() === 'password', "
    "v: typeof n.value === 'string' ? n.value : '', c: r.c, ex: r.ex, linked: r.linked, shown: r.shown, opts: r.opts}; }"
)
#: WS-78 T1: 포커스 노드 판정·키 뒤 값 읽기의 상한(초) — 문서 이동 중이면 평가가 이동 끝까지 멈출 수 있다(실측).
_KEY_FIELD_TIMEOUT_S = 0.3


def _key_read_budget(deadline: Optional[float]) -> float:
    """WS-89(#244): 키 뒤 판독의 남은 대기(초) — 공유 마감(time.monotonic)까지, 없으면 상한 그대로. 지났으면 0."""
    if deadline is None:
        return _KEY_FIELD_TIMEOUT_S
    return max(0.0, deadline - time.monotonic())


#: WS-91: 격리 world 에서 고정 노드(this)에 — 민감 칸(password·가림 표식)이면 {s: true} 만(값을 읽지 않는다).
_ENTER_READ_FN = (
    "function () { const n = this; const cs = globalThis." + _CONCEALED_SET + "; "
    "if ((n.tagName === 'INPUT' && (n.type || '').toLowerCase() === 'password') || "
    "(cs && typeof cs.has === 'function' && cs.has(n))) return {s: true}; "
    "const r = (" + _ENTER_STATE_JS + ")(n); r.s = false; return r; }"
)
#: WS-111 (#258): 그 칸이 아직 같은 문서에 붙어 있고 본문이 그대로인가(값은 밖으로 내지 않는다).
_NEWLINE_KEPT_FN = ("function (body) { return this.isConnected && this.tagName === 'INPUT' && this.value === body"
                    " ? (this.type === 'password' ? 'secret' : 'kept') : ''; }")
_PASSWORD_FIELD_JS = ("el => el.tagName === 'INPUT' "
                      "&& (el.type || '').toLowerCase() === 'password'")
#: WS-91 (#246): data.after_enter 의 항목 수 상한.
_AFTER_ENTER_OPTIONS_MAX = 50


def after_enter_view(before: Optional[str], read: Any, document: str,
                     css_found: Optional[bool] = None) -> Optional[Dict[str, Any]]:
    """WS-91 (#246): Enter 뒤 그 칸 상태 — 고정 어휘·숫자만(값 원문 없음, 'changed' 도 바뀐 값을 싣지 않는다).

    before = Enter 직전 그 칸 값(내부 비교용), read = Enter 뒤 그 고정 노드 판독(_ENTER_STATE_JS 모양, 못 읽음 None),
    document = same|navigating|navigated, css_found = 고정 노드가 끊겼을 때 같은 css 로 다른 노드가 보이는가(replaced 와
    gone 구분용 — 칸 판정 자체는 고정 노드 isConnected 로만). 민감 칸(read.s)이면 None(통째 생략).
    listbox: 연결(aria-controls·owns) 대상이 있으면 보이고 aria-expanded≠false 면 open(options = 그 안 보이는 option 수),
    아니면 closed. 연결이 없으면 aria-expanded 만으로 true=open(항목 수는 세지 않아 0)·false=closed, 그 속성도 없으면 none.
    """
    if isinstance(read, dict) and read.get("s") is True:
        return None
    view: Dict[str, Any] = {"value": "unknown", "field": "unknown", "listbox": "none", "options": 0,
                            "document": document if document in ("same", "navigating", "navigated") else "same"}
    if view["document"] == "navigated":
        view["field"] = "gone"
        return view
    if view["document"] != "same" or not isinstance(read, dict):
        return view
    if read.get("c") is not True:
        view["field"] = "replaced" if css_found else ("gone" if css_found is False else "unknown")
        return view
    view["field"] = "same_node"
    value = read.get("v")
    if isinstance(value, str) and isinstance(before, str):
        view["value"] = "kept" if value == before else ("cleared" if value == "" else "changed")
    expanded = read.get("ex")
    linked = read.get("linked")
    opts = read.get("opts")
    count = opts if isinstance(opts, int) and not isinstance(opts, bool) else 0
    count = max(0, min(_AFTER_ENTER_OPTIONS_MAX, count))
    if isinstance(linked, int) and not isinstance(linked, bool) and linked > 0:
        if read.get("shown") is True and expanded != "false":
            view["listbox"], view["options"] = "open", count
        else:
            view["listbox"] = "closed"
    elif expanded == "true":
        view["listbox"] = "open"
    elif expanded == "false":
        view["listbox"] = "closed"
    return view


class _EnterNavigated(Exception):
    """WS-91 F2: nav_settle=False Enter 뒤 메인 프레임 문서 요청을 봤고 실패는 보이지 않음 — 기존 navigation_started 결과로."""


def _done_value(fut: Any) -> Any:
    """끝난 판독의 값(못 끝냄·취소·실패 = None). 예외는 거둔다(미회수 경고 방지)."""
    if fut is None or not fut.done() or fut.cancelled():
        return None
    if fut.exception() is not None:
        return None
    return fut.result()


#: WS-78 R1 R3: 서버가 미리 시작한 키 전 판정을 쓰는 최대 경과(초) — 그보다 오래면(승인 대기 등) 버리고 다시 판정한다.
_KEY_PREFETCH_MAX_AGE_S = 0.25
#: WS-78 R1 R3: 서버가 일반 칸의 키 뒤 확인을 기존 차단 판정(detect_challenge)과 겹쳐 돌릴 때 주는 자리(목록) —
#: 디스패처는 확인 작업(Task)을 여기에 넣고 기다리지 않는다. 자리가 없으면(디스패처 직접 사용) 그 자리에서 기다린다.
KEY_AFTER_DEFER: ContextVar[Optional[List[Any]]] = ContextVar("press_key_after_defer", default=None)
#: WS-98: 서버가 한 도구 호출(call_tool)마다 주는 소유 자리(dict) — 그 호출이 건 Enter 리스너(watch·watches)·navigate 대상
#: (nav)·create 되돌림 정보(create)를 디스패처 인스턴스가 아니라 **호출**이 갖는다. 다음 호출의 dispatch 입구 초기화가 이
#: 호출의 리스너를 떼지 않고, 서버는 public return 직전 최종 판정 뒤 finally 에서 뗀다. 자리가 없으면(디스패처 직접 사용 —
#: run CLI) 디스패처 끝에서 판정하고 다음 dispatch 입구에서 뗀다(기존).
CALL_OWNER: ContextVar[Optional[Dict[str, Any]]] = ContextVar("ws98_call_owner", default=None)


def _owner_put(key: str, value: Any) -> None:
    owner = CALL_OWNER.get()
    if owner is not None:
        owner[key] = value


def release_call_owner(owner: Optional[Dict[str, Any]]) -> None:
    """WS-98: 호출이 소유한 Enter 리스너를 모두 뗀다(모든 출구 — 서버 _route_tool_call 의 finally)."""
    if not owner:
        return
    for watch in owner.pop("watches", []):
        try:
            watch.close()
        except Exception:  # noqa: BLE001 — 닫힌 페이지: 무해
            pass
    owner.pop("watch", None)
    receipt = owner.pop("receipt", None)  # WS-110 A
    if receipt is not None:
        receipt.close()
#: WS-78 R1(#200): 미지원 키 오류 문구 상한 — 키 원문(에이전트 유래)을 가린 뒤 고정 길이로 자른다(WS-75 순서).
KEY_ERROR_MAX_CHARS = 600
_KEY_ERROR_TEXT_CHARS = 300
_KEY_ERROR_ECHO_CHARS = 120
#: WS-78 T1 B4: 민감 칸으로 간 키 뒤 그 칸 값을 읽지 못했다(문서 이동 등) — 키 전 값만 등록했다는 고정 신호(값 없음).
SENSITIVE_VALUE_UNREAD = "민감 칸 키 입력 뒤 칸 값을 읽지 못해 키 전 값까지만 가림 대상으로 등록했습니다."


@dataclass(frozen=True)
class _PlainKey:
    """WS-78 R1 R3: 키 전 일반 칸 — 핸들 대신 식별 열쇠만(키 뒤 같은 노드인가를 열쇠로 본다)."""

    k: str
    #: WS-91 (#246): 키 전 그 칸 값(Enter 뒤 kept/cleared/changed 비교용, 결과에 싣지 않는다). 못 읽음 None.
    v: Optional[str] = None


class _NoNode:
    """WS-78 R1 R3: 민감인데 노드 핸들을 못 잡은 경우 — 키 뒤 읽기가 실패해 fail-closed 신호로 간다."""

    async def evaluate(self, *args: Any, **kwargs: Any) -> Any:
        raise RuntimeError("포커스 노드 핸들 없음")

    async def dispose(self) -> None:
        return None


def _bounded_echo(text: str, limit: int) -> str:
    """WS-78 R1: 오류 문구에 싣는 글자 — 가린 뒤(WS-75 순서) limit 글자로 자른다."""
    from security.public_url import public_text

    masked = public_text(text)
    return masked if len(masked) <= limit else masked[:limit] + "…"

_MEANING_KEYS = ("href", "action", "method", "target")

#: WS-56 R2 B1: 보호 폴더(프로필·서버 상태) 저장 거부 문구.
_PROTECTED_SAVE_MESSAGE = (
    "save_dir(또는 최종 저장 경로)가 agent-browser 프로필·상태 폴더 안이라 저장하지 않습니다 — "
    "승인 정책·승인 상태 파일을 바꿀 수 있는 위치입니다. 다른 폴더를 지정하세요."
)


class _ProtectedSaveRefused(Exception):
    """다운로드 최종 경로가 보호 폴더 안이라 저장을 거부함(WS-56 R2 B1)."""


class _ManualSiteRefused(Exception):
    """WS-64 R1 B1: 실제 입력 직전 재판정에서 목록 사이트 — 입력을 보내지 않음(result 는 거부 응답)."""

    def __init__(self, result: ActionResult) -> None:
        super().__init__("manual_site")
        self.result = result


class _FixedNodeGone(Exception):
    """WS-64 R3 B1: 관문을 통과한 문서에 고정한 노드가 입력 중 떨어짐(문서 교체 등) — 새 문서 노드로 넘어가지 않았다."""


#: R3 B1: 고정 노드 실패 응답(기존 '대상 바뀜' 계열 — E_TOCTOU_MISMATCH + 재관찰).
_FIXED_NODE_GONE_MESSAGE = "대상 요소가 사라졌거나 바뀌어(문서가 바뀜) 그 요소에 입력하지 않았습니다. 다시 관찰하세요."


class _NodeDetached(Exception):
    """WS-64 R4: 입력 전 노드가 떨어짐(같은 문서 재렌더 등) — 아직 입력을 보내지 않았으면 다시 해석한다."""


#: WS-82(#158): 페이지 안 모달 열림 신호를 붙이는 액션(포인터·키 — 레이어를 여는 입력).
_OVERLAY_SIGNAL_ACTIONS = frozenset({ActionType.CLICK, ActionType.PRESS_KEY})
#: 그 판독의 상한(초) — 넘으면 신호 없음(액션 결과는 그대로).
_OVERLAY_SIGNAL_TIMEOUT_S = 0.25

#: WS-105: 외부 공개 관찰의 후보 핀(발행 때만 확정) — 관찰마다 새로 쓰는 디스패처 쪽 문서 핀 묶음.
_OBSERVE_PIN_KEYS = ("_panel_heads", "_layer_extra", "_layer_handles", "_layer_ids", "_hidden_labels", "_hc_nonce",
                     "_overlay_nonce")
#: WS-94(#272): extract_all 격리 판독(항목·렌더 여부·오버레이 소속 한 번) 상한(초) — 넘으면 기준 호출 그대로.
_EXTRACT_VIEW_TIMEOUT_S = 1.0
#: WS-87(#222, 리뷰 B1): 실행 직전 '열린 모달 밖 대상' 신호(data.outside_modal)를 보는 요소 액션 — 신호만, 누름은 그대로.
_OUTSIDE_MODAL_ACTIONS = frozenset({ActionType.CLICK, ActionType.HOVER, ActionType.CHECK_BOX, ActionType.SELECT_OPTION})


class _TargetRefused(Exception):
    """WS-64 R4: 같은 문서 재해석에서 기존 신원 검사(role·이름 등)가 거부 — result 는 거부 응답(입력 없음)."""

    def __init__(self, result: ActionResult) -> None:
        super().__init__("target_changed")
        self.result = result


class _CoveredRefused(Exception):
    """WS-79: 대상의 누를 자리가 모두 덮임(기존 대기 예산 뒤 재판정에서도) — 입력을 보내지 않았다. covered_by 는 고정 모양."""

    def __init__(self, covered_by: Dict[str, Any]) -> None:
        super().__init__("covered")
        self.covered_by = covered_by


class _GateFence:
    """WS-85 R1 (검증 B2·B3): 이 호출의 게이트가 판정한 문서·노드 — 실제 입력이 그 문서·그 노드에 가는가를 묶는다.

    loaders: 게이트 시작 때 (최상위, 대상 프레임) loaderId. tripped: 그 뒤 최상위·대상 프레임의 문서 이동 요청을 봤으면 사유.
    nodes: 게이트가 격리 world 로 판정한 노드 ((frameId, backendNodeId), 판정 못 했으면 None) — 키는 ('element_id', id)
    또는 ('selector', css). recheck: 대상이 바뀌었을 때 새 대상을 다시 판정하는 서버 콜백(허용이면 True).
    armed: 첫 입력 동작이 끝나면 꺼진다(그 뒤 재시도·사후 확인은 이 묶음 밖).
    """

    def __init__(self, top: Any, frames: Tuple[Any, ...], loaders: Any, recheck: Any) -> None:
        self.top = top
        self.frames = frames
        self.loaders = loaders
        self.recheck = recheck
        self.tripped: Optional[str] = None
        self.nodes: Dict[Tuple[str, str], Optional[Tuple[str, int]]] = {}
        self.armed = True
        #: WS-88 (#248 B4): Enter 직전 같은 칸을 다시 판정하는 서버 콜백(action, params) → 위험이 게이트 판정 이하면 True.
        self.enter_check: Any = None

    def on_request(self, request: Any) -> None:
        if self.tripped is not None:
            return
        try:
            if request.is_navigation_request() and any(request.frame is f for f in self.frames):
                self.tripped = "문서 이동이 시작됨"
        except Exception:  # noqa: BLE001 — 서비스 워커 요청 등(프레임 없음): 문서 이동 아님
            pass


#: WS-85 R1: 게이트·실행 묶음을 거는 액션(검증 B2 경로 — 요소·selector·좌표 클릭, 개행 입력, 키).
GATE_FENCED_ACTIONS = frozenset({ActionType.CLICK, ActionType.TYPE_TEXT, ActionType.PRESS_KEY})


#: WS-79 NB2: 이 호출에서 가운데 대신 덮이지 않은 대상 점을 썼다면 data.click_point(성공 때만 싣는다).
_CLICK_POINT: ContextVar[Optional[Dict[str, Any]]] = ContextVar("agent_browser_click_point", default=None)


class _SelectRefused(_TargetRefused):
    """WS-80: select_option 해석·사후 확인 거부(선택지 없음·모호·비활성·범위 밖·대리 위젯·선택지 바뀜) — result 는 거부 응답.

    _TargetRefused 와 같은 경로(목록 결속 재시도에서도 그대로 올림·발송 단계·재시도 단계가 result 를 돌려줌)를 탄다."""


#: WS-80: 사후 확인이 '고른 option == 해석한 option' 을 확인했다(params 내부 키 — 기대 상태 충족, 이미 고른 값 재선택 포함).
_SELECT_CONFIRMED_KEY = "_select_confirmed"
#: WS-111 (#283): 이미 선택돼 있던 활성 선택지를 순번으로 다시 골랐다(params 내부 키 — 해석 결과, 끝난 뒤 확인할 근거).
_SELECT_AGAIN_KEY = "_select_again"


class _HiddenRefused(_TargetRefused):
    """WS-81: 숨긴 체크박스 짝 라벨의 check_box 거부(operable:false·짝 미확정) — 입력 없음, result 는 거부 응답."""


#: WS-81: check_box(짝 라벨) 사후 격리 world 확인 결과(params 내부 키 — True 기대 상태, False 다름, 없음 = 못 읽음).
_HIDDEN_CONFIRMED_KEY = "_hidden_confirmed"
#: WS-81: click(짝 라벨) 전후 격리 world 값이 바뀌었다(params 내부 키 — {checked_before, checked_after}).
_HIDDEN_CLICK_KEY = "_hidden_click"


def _with_click_point(data: Dict[str, Any]) -> Dict[str, Any]:
    """성공 data 에 이 호출의 click_point(WS-79 — 다른 점을 썼을 때만)를 붙인다. 가운데 경로면 키를 더하지 않는다."""
    point = _CLICK_POINT.get()
    if point is not None:
        data["click_point"] = point
    return data


def _actionable_point(why: Any) -> Optional[Dict[str, float]]:
    """_ACTIONABLE_JS 의 'point:x:y'(WS-79) → Playwright position. 다른 값이면 None."""
    if not isinstance(why, str) or not why.startswith("point:"):
        return None
    parts = why.split(":")
    try:
        px, py = float(parts[1]), float(parts[2])
        checked = int(parts[3]) if len(parts) == 4 else 0
    except (ValueError, IndexError):
        return None
    if len(parts) > 4 or not (abs(px) < 1e6 and abs(py) < 1e6):
        return None
    return {"x": px, "y": py, "checked": float(max(0, min(checked, 1000)))}


@dataclass
class _FrameCtx:
    """R4 B2: 관문을 입력 노드의 실제 소유 프레임으로 돌리는 판정 문맥(manual_site_hit 가 읽는 page·root_page 만)."""

    page: Any
    root_page: Any


#: R4: 목록이 있을 때 효과 없는 대기(trial·상태 확인) 한 조각 — 조각 사이마다 노드의 소유 문서 결속을 다시 본다.
_WAIT_SLICE_MS = 250
#: R4: 대기 + 입력 전체 기한(기존 액션 timeout 과 같은 5초).
_BOUND_DEADLINE_S = 5.0
#: R4: 노드의 문서 결속 — 0 떨어짐 · 1 관문 통과 문서에 붙어 있음 · 2 다른 문서(adoptNode 등)에 붙어 있음.
_BIND_JS = "(n, d) => !n.isConnected ? 0 : (n.ownerDocument === d ? 1 : 2)"
#: R4: 지금 _bound_input 이 입력 중인 노드(이 호출 문맥만) — 민감 칸 판정이 Locator 대신 그 노드를 본다.
_BOUND_NODE: ContextVar[Any] = ContextVar("agent_browser_bound_node", default=None)
#: R4: 액션별 actionability 종류(_ACTIONABLE_JS). 업로드는 없음(결속만).
_ACTIONABLE_KIND: Dict[ActionType, str] = {
    ActionType.CLICK: "pointer", ActionType.CHECK_BOX: "pointer", ActionType.DOWNLOAD_FILE: "pointer",
    ActionType.HOVER: "hover", ActionType.TYPE_TEXT: "edit", ActionType.SELECT_OPTION: "select",
}
#: R4: 효과 없는 actionability 확인(페이지 안에서 조각 시간만큼 프레임마다 다시 봄). Playwright 의 trial=True 는 쓰지 않는다 —
#: 이 버전의 trial 은 실제 마우스 이동·누름을 보내고 페이지 안 가로채기로만 막아 mouseover 등이 페이지에 닿는다(실측).
#: 인자 [관문 통과 문서, 종류, ms]. 반환 'ok' | 'detached' | 'moved'(다른 문서 소유 — adoptNode) | 기다리는 사유.
#: 종류: pointer(click·check·download — 보임·활성·안정·hit target) · hover(보임·안정·hit target) · edit(보임·편집 가능) ·
#: select(보임·활성). 보이는 영역 밖이면 그 문서(결속 확인 직후, 같은 평가 안)에서 즉시 스크롤한다.
_ACTIONABLE_JS = r"""
async (n, [d, kind, ms]) => {
  __COVER__
  const end = performance.now() + ms;
  const frame = () => new Promise(r => { let done = false; const f = () => { if (!done) { done = true; r(); } };
    requestAnimationFrame(f); setTimeout(f, 50); });
  let last = null;
  for (;;) {
    if (!n.isConnected) return 'detached';
    if (n.ownerDocument !== d) return 'moved';
    const el = n.nodeType === 1 ? n : n.parentElement;
    let why = 'ok';
    if (!el) return 'detached';
    const st = getComputedStyle(el);
    let r = el.getBoundingClientRect();
    const disabled = (el.matches && el.matches(':disabled')) || !!el.closest('[aria-disabled="true"]');
    if (!(r.width > 0 && r.height > 0) || st.visibility === 'hidden') why = 'not visible';
    else if (kind !== 'hover' && disabled) why = 'not enabled';
    else if (kind === 'edit' && (el.readOnly || el.getAttribute('aria-readonly') === 'true')) why = 'not editable';
    else if (kind === 'pointer' || kind === 'hover') {
      const key = [r.x, r.y, r.width, r.height].join(',');
      if (key !== last) { last = key; why = 'not stable'; }
      else {
        const vw = d.defaultView.innerWidth, vh = d.defaultView.innerHeight;
        let cx = r.x + r.width / 2, cy = r.y + r.height / 2;
        if (cx < 0 || cy < 0 || cx >= vw || cy >= vh) {
          el.scrollIntoView({block: 'center', inline: 'center', behavior: 'instant'});
          r = el.getBoundingClientRect(); cx = r.x + r.width / 2; cy = r.y + r.height / 2; last = null;
        }
        const target = el.closest('button,a,[role=button],[role=link]') || el;
        // shadow 안(열림·닫힘) 노드는 문서 elementFromPoint 가 host 로 바뀌어 나오므로 노드의 가장 안쪽 루트에서 본다.
        const root = el.getRootNode();
        const scope = (root && typeof root.elementFromPoint === 'function') ? root : d;
        let hit = scope.elementFromPoint(cx, cy), ok = false;
        for (let e = hit; e; e = e.parentNode || e.host) {
          if (e === target || e === el || (e.tagName === 'LABEL' && e.control === el)) { ok = true; break; }
        }
        if (!ok) {
          // WS-79: 가운데가 덮였으면 같은 평가 안에서 덮이지 않은 대상 점을 고른다(B3·B4 — 모달·중첩 조작부 제외).
          // 그 점은 비 force 로 보낸다(Playwright hit 검사 — 덮개 클릭 0). 없으면 기다림 그대로.
          const j = __ws79Judge(el);
          if (j && j.s === 'point') return 'point:' + j.x + ':' + j.y + ':' + j.checked;
          why = 'not hit target';
        }
      }
    }
    if (why === 'ok') return 'ok';
    if (performance.now() >= end) return why;
    await frame();
  }
}
""".replace("__COVER__", COVER_CORE_JS)

#: R2 B2: 좌표 hit-test 노드(_POINT_TARGET_JS 와 같은 판정)와 그 노드가 잡아 둔 노드인가.
_POINT_NODE_JS = "([x, y]) => (" + _POINT_TARGET_JS.strip() + ")(x, y)"
_POINT_SAME_JS = ("([x, y, pinned]) => { const el = (" + _POINT_TARGET_JS.strip()
                  + ")(x, y); return !!pinned && el === pinned && pinned.isConnected; }")
#: R2 B2: 지금 포커스 노드가 잡아 둔 노드인가.
_FOCUS_SAME_JS = ("(pinned) => { const el = (" + _FOCUS_NODE_JS.strip()
                  + ")(); return !!pinned && el === pinned && pinned.isConnected; }")


class ActionDispatcher:
    """19종 액션 실행기."""

    def __init__(self, context: DispatchContext) -> None:
        self.ctx = context
        if getattr(context, "manual_sites", None) is not None:
            # WS-64 R2 B3: 탭·팝업 생성 이력(불투명 문서 판정) 기록을 가능한 한 일찍 켠다(서버는 첫 탭 전에 이미 켬).
            from security.manual_origin import watch_lineage

            watch_lineage(getattr(getattr(context, "page", None), "context", None))
        self._healing_attempts = 0
        self._healing_successes = 0
        #: 이번 dispatch 에서 문서 이동을 기다린 기록(WS-25). dispatch 마다 비운다.
        self._nav_info: Dict[str, Any] = {}
        #: WS-89(#244): press_key 키 뒤 판독(페이지·격리·오버레이)이 함께 쓰는 마감(time.monotonic) — 이동 대기 뒤에 잡고
        #: 오버레이 감지가 쓰면 비운다. dispatch 마다 비운다(앞 액션의 마감이 뒤 액션 예산을 줄이지 않게).
        self._post_key_deadline: Optional[float] = None
        #: WS-91 (#253 F2·F3): nav_settle=False Enter 뒤 판독(디스패처 사후 판독·서버 차단 판정)이 함께 쓰는 마감
        #: (time.monotonic, Enter 뒤 _KEY_FIELD_TIMEOUT_S). dispatch 마다 비운다 — nav_settle=True 에서는 만들지 않는다.
        self.last_input_deadline: Optional[float] = None
        #: WS-91: 그 Enter 뒤 메인 프레임 문서 요청 리스너(_EnterWatch) — R1 B2: call_tool 반환 직전 확인(enter_tail_final)·다음
        #: dispatch 입구가 뗀다.
        self._enter_watch: Optional[_EnterWatch] = None
        #: WS-98 (#259): 이 dispatch 의 navigate (요청 주소, 대상 page) — 디스패처 끝 최종 blank 판정(직접 호출 경로).
        self._ws98_nav: Optional[Tuple[Any, Any]] = None
        #: R1 B2: 그 type_text 의 (기대값, 가림 여부) — 반환 직전 확인이 기준 실패 문구를 만든다.
        self._enter_expect: Optional[Tuple[Any, bool]] = None
        #: WS-91 (#246): Enter 를 보낸 그 고정 노드의 정체·Enter 직전 값(내부 비교용)·params — after_enter 판독용.
        self._enter_node: Optional[Dict[str, Any]] = None
        #: WS-91 (#246): 이 액션의 data.after_enter(고정 어휘) — press_key 를 서버가 미뤄 확인하면 서버가 붙인다.
        self.last_after_enter: Optional[Dict[str, Any]] = None
        #: WS-78 T1(#142): 마지막 press_key 가 민감 칸(키 전·키 뒤 password)으로 갔는가 — 레시피 기록이 그 단계를
        #: 비밀로 끊는 데 쓴다(press_key 마다 다시 정한다).
        self.last_key_sensitive: bool = False
        #: WS-78 T1 sticky: 앞 press_key 에서 민감으로 판정한 포커스 노드(JSHandle) — 같은 노드면 type 이 바뀌어도 민감.
        self._sticky_key_node: Any = None
        #: WS-88 R2 (재검증 C1): 가림 표식(_CONCEALED_SET)을 한 번이라도 넣었는가 — 평범한 대체 입력의 해제 확인 왕복은 그때만.
        self._concealed_marked: bool = False
        #: WS-26b: 이번 액션이 연 팝업 Page 들(click 경로가 채운다).
        self._opened_pages: List[Any] = []
        #: WS-83(B2·B3): 직전 dispatch 가 연 팝업 Page 들 — 서버가 egress 차단 귀속 후보(이 호출이 연 팝업)로 읽는다.
        self.last_opened_pages: List[Any] = []
        #: WS-83(B6): 이번 액션 중 opener 관계 탭(이 탭이 연 팝업·이 탭의 opener)에서 일어난 문서 이동의 탭 id.
        self._related_navs: List[str] = []
        self._related_watch: List[Tuple[Any, str, Any]] = []
        #: WS-83 R2(R1-B1): 관계 탭별 마지막 주 프레임 문서 요청의 결과(진행 중이면 done=False) — 액션 동안만.
        self._related_nav_state: Dict[str, RelatedNav] = {}
        #: WS-83 R2: 직전 dispatch 의 관계 탭 문서 이동 결과 {tab_id: RelatedNav} — 서버가 오류 문서 판정에 읽는다.
        self.last_related_nav: Dict[str, RelatedNav] = {}
        #: WS-83 R2: 직전 dispatch 성공이 관계 탭 이동 신호만으로 났으면 그 신호를 빼기 전 사후조건 detail(아니면 None).
        self.last_relation_only: Optional[str] = None
        #: WS-83(B4): 이번 dispatch 에서 요소 입력을 실제로 보냈는가(보낸 뒤 대상 탭이 닫히면 그 닫힘이 효과다).
        self._input_sent = False
        #: WS-90 R1: 이번 발송이 누른 노드 (CDP 세션, frameId, backendNodeId, loaderId) / 게이트 묶음이 대조한 (노드, 정체).
        self._clicked_node: Optional[Tuple[Any, str, int, str]] = None
        self._fence_bound: Optional[Tuple[Any, Tuple[str, int]]] = None
        #: WS-87: 이번 dispatch 에서 입력 직전 판정한 '열린 모달 밖 대상'(data.outside_modal) — 없으면 None.
        self._outside_modal_info: Optional[Dict[str, List[str]]] = None
        #: WS-30 4(c): 이번 dispatch 중 뜬 네이티브 다이얼로그 기록(dispatch 마다 비운다).
        self._dialogs: List[Dict[str, Any]] = []
        #: handle_dialog 가 예약한 다음 다이얼로그 처리(1회용). None 이면 기본값(거절).
        self._dialog_arm: Optional[Dict[str, Any]] = None
        #: 다이얼로그 리스너를 단 페이지들(중복 등록 방지).
        self._dialog_pages: List[Any] = []
        #: WS-30 R1 BLOCKING-4: 프레임 안 액션 직전 최상위 기록기 시각(performance.now), 판정 기록.
        self._top_start: Optional[float] = None
        self._top_attribution: Optional[Dict[str, Any]] = None
        #: WS-29 R1 NB-1: 사람 승인 증표로 실행하는 호출은 자가 치유(유사 이름 대체)를 끈다 —
        #: 승인한 그 요소가 아니면 실행하지 않는다. MCP 서버가 그 호출 동안만 켠다.
        #: WS-57 R1(R2)·WS-56 R1 B2: 호출 단위 상태 — 인스턴스 boolean 이면 같은 디스패처를 쓰는 동시 호출 하나가
        #: 끝나며 다른 호출의 금지를 풀었다. 호출(태스크) 문맥마다 따로 두고, 켜고 끄기는 heal_disabled_scope().
        self._heal_off: ContextVar[bool] = ContextVar(f"heal_disabled@{id(self):x}", default=False)
        #: WS-56 R1 B1: 사람 승인 때 잡아 둔 대상 노드(PinnedTarget) — 이 호출 문맥에서만. pinned_scope().
        self._pinned: ContextVar[Optional["PinnedTarget"]] = ContextVar("agent_browser_approved_node", default=None)

    @property
    def heal_disabled(self) -> bool:
        """이 호출(태스크 문맥)에서 자가 치유가 꺼져 있는가."""
        return self._heal_off.get()

    @heal_disabled.setter
    def heal_disabled(self, value: bool) -> None:
        # 이 호출 문맥에만 적용된다(다른 동시 호출에는 보이지 않는다).
        self._heal_off.set(bool(value))

    @contextlib.contextmanager
    def heal_disabled_scope(self) -> Any:
        """이 블록(과 그 안에서 만든 하위 태스크) 동안 자가 치유를 끈다. 끝나면 들어오기 전 값으로 —
        중첩(레시피 재생 안의 승인 호출)에서도 바깥 금지를 풀지 않는다."""
        token = self._heal_off.set(True)
        try:
            yield
        finally:
            self._heal_off.reset(token)

    def _current_pin(self) -> Optional["PinnedTarget"]:
        """이 호출 문맥에서 잡아 둔 승인 대상 노드(없으면 None). __init__ 없이 만든 가짜 디스패처도 None."""
        cv = self.__dict__.get("_pinned")
        return cv.get() if cv is not None else None

    @contextlib.contextmanager
    def pinned_scope(self, pin: Optional["PinnedTarget"]) -> Any:
        """이 블록 동안 요소 액션은 잡아 둔 그 노드에만(WS-56 R1 B1) — 호출 문맥 단위."""
        token = self._pinned.set(pin)
        try:
            yield
        finally:
            self._pinned.reset(token)

    # -- 통계 (하네스가 성공률 측정에 사용) ----------------------------------

    @property
    def healing_attempts(self) -> int:
        return self._healing_attempts

    @property
    def healing_successes(self) -> int:
        return self._healing_successes

    @property
    def healing_rate(self) -> float:
        if not self._healing_attempts:
            return 0.0
        return self._healing_successes / self._healing_attempts

    # -- 계약 필수 필드 채우기 -----------------------------------------------

    async def _capture_state(self, page: Any, handle: Optional[ElementHandle] = None) -> Any:
        """capture_state + 탭 수는 이 호출의 작업 공간 몫만(WS-57 R1 R4) — 같은 컨텍스트를 쓰는 다른 작업 공간이
        그 사이 연 탭을 이 액션의 '새 탭' 효과로 세지 않는다. 작업 공간을 모르는 코어·탭 수를 못 읽은 경우는 그대로."""
        state = await (capture_state(page, handle) if handle is not None else capture_state(page))
        if not state.page_count:
            return state
        counter = getattr(getattr(self.ctx, "core", None), "workspace_page_count", None)
        if callable(counter):
            try:
                n = counter(list(page.context.pages))
            except Exception:  # noqa: BLE001 — 가짜 페이지/컨텍스트 없음: 예전 값
                n = None
            if isinstance(n, int) and not isinstance(n, bool) and n > 0:
                state.page_count = n
        return state

    def _set_active_page(self, page: Any, tab_id: str) -> None:
        """탭 전환·생성·종료로 활성 페이지를 바꾼다 (WS-26b, 검증 NB-4).

        root_page 는 switch_frame 으로 들어가기 전 **그 탭의** 최상위 페이지다. 탭이
        바뀌면 옛 탭의 root_page 가 남아 차단 판정·프레임 복귀가 옛 탭을 보므로 비운다.
        """
        self.ctx.page = page
        self.ctx.tab_id = tab_id
        self.ctx.root_page = None

    def _attach_opened_tabs(self, result: ActionResult) -> None:
        """이 액션이 연 팝업의 코어 탭 id 를 data["opened_tab_ids"] 로 알린다.

        코어에 등록되지 않은 팝업(탭 상한 초과·코어 미주입)은 빠진다. 기존 키는
        덮어쓰지 않는다.
        """
        pages, self._opened_pages = self._opened_pages, []
        self.last_opened_pages = list(pages)
        core = self.ctx.core
        finder = getattr(core, "tab_for_page", None)
        if not callable(finder):
            return
        ids = []
        opened = []
        for page in pages:
            tab = finder(page)
            if tab is not None and tab.tab_id not in ids:
                ids.append(tab.tab_id)
                # WS-83(D1·B5): 신호만 — 활성 탭은 바꾸지 않는다(전환은 tab_control). 주소는 응답 봉투의 주소 칸 가림 규칙.
                opened.append({"tab_id": tab.tab_id, "opener_tab_id": getattr(tab, "opener_tab_id", None) or self.ctx.tab_id,
                               "url": str(getattr(page, "url", "") or "")})
        if ids:
            result.data.setdefault("opened_tab_ids", ids)
            result.data.setdefault("popup_opened", opened)

    def _open_watch_for(self, page: Any, create: bool = True) -> Optional[_OpenWatch]:
        """WS-97 B/01: 최상위 탭의 팝업 생성 기록(자발 popup 규칙). 처음 보는 탭이면 지금 popup 리스너를 단다(왕복 0 —
        Playwright 'popup' 은 구독 메시지가 없다). 닫힌 탭의 기록은 버린다. 가짜 페이지는 None. create=False 면 이미 단
        기록만(dispatch 입구가 단다 — 요소 액션 안에서는 리스너 순서를 바꾸지 않는다, WS-48 순서 고정)."""
        watches = self.__dict__.setdefault("_open_watches", {})
        for key in [k for k, w in watches.items() if _page_closed(w.page)]:
            watches.pop(key, None)
        if page is None or not hasattr(page, "on"):
            return None
        w = watches.get(id(page))
        if w is not None and w.page is page:
            return w
        if not create:
            return None
        w = _OpenWatch(page)
        try:
            page.on("popup", w.on_popup)
        except Exception:  # noqa: BLE001 — 가짜 페이지
            return None
        watches[id(page)] = w
        return w

    async def _ensure_open_session(self, w: _OpenWatch) -> None:
        """그 탭의 Page.windowOpen 감시 세션(한 번만, 상한 안). 실패 = windowOpen 없음(popup 이벤트만)."""
        if w.session is not None or getattr(w, "tried", False):
            return
        w.tried = True
        session = None
        try:
            session = await asyncio.wait_for(w.page.context.new_cdp_session(w.page), 1.0)
            session.on("Page.windowOpen", w.on_window_open)
            await asyncio.wait_for(session.send("Page.enable"), 1.0)
            w.session = session
        except Exception:  # noqa: BLE001 — 가짜 페이지·닫힌 탭·시간 초과: windowOpen 근거 없음
            if session is not None:
                try:
                    await asyncio.wait_for(session.detach(), 0.5)
                except Exception:  # noqa: BLE001
                    pass

    def _off_popup(self, listener: Any) -> None:
        # 붙인 곳(최상위 Page)에서 뗀다 — 프레임 안에서는 ctx.page 가 Frame 이라 떼지 못하고
        # 리스너가 액션마다 쌓였다(WS-30 R1 NB-8).
        self._unwatch_related()
        ow = self.__dict__.get("_late_open_watch")
        if ow is not None and self.__dict__.get("_late_open_armed"):
            ow.in_action -= 1
            self._late_open_armed = False
        try:
            self._top_page().remove_listener("popup", listener)
        except Exception:  # noqa: BLE001 — 가짜 페이지
            pass

    # -- 탭 관계 (WS-83) ------------------------------------------------------

    def _watch_related(self) -> None:
        """B6: 이 탭과 opener 관계인 탭(이 탭이 연 팝업·이 탭의 opener)의 주 프레임 문서 이동을 액션 동안 듣는다.

        같은 작업 공간의 다른 탭(자발 이동)은 듣지 않는다 — 진짜 Silent Failure 를 거짓 성공으로 바꾸지 않게.
        코어 관계 기록(core.related_tabs)만 쓴다(왕복 없음). 서버 제어 창은 코어가 뺀다.
        """
        self._unwatch_related()
        related = getattr(getattr(self.ctx, "core", None), "related_tabs", None)
        if not callable(related):
            return
        try:
            tabs = list(related(self.ctx.tab_id))
        except Exception:  # noqa: BLE001 — 가짜 코어
            return
        for tab in tabs:
            page = tab.page
            frame = getattr(page, "main_frame", None)
            tab_id = tab.tab_id

            def _nav(fr: Any, _f: Any = frame, _id: str = tab_id) -> None:
                if fr is _f and _id not in self._related_navs:
                    self._related_navs.append(_id)

            def _req(req: Any, _f: Any = frame, _id: str = tab_id) -> None:
                try:
                    if req.is_navigation_request() and req.frame is _f:
                        if _id not in self._related_navs:
                            self._related_navs.append(_id)
                        # R2: 마지막 문서 요청(리다이렉트 홉이면 새 요청이 앞 것을 대신한다)의 결과를 따라간다.
                        self._related_nav_state[_id] = RelatedNav(req, req.url)
                except Exception:  # noqa: BLE001
                    pass

            def _resp(resp: Any, _id: str = tab_id) -> None:
                state = self._related_nav_state.get(_id)
                if state is not None and getattr(resp, "request", None) is state.req:
                    code = resp.status
                    state.status = code if isinstance(code, int) else None
                    state.done = not (isinstance(code, int) and 300 <= code < 400)  # 3xx 는 다음 홉이 온다

            def _failed(req: Any, _id: str = tab_id) -> None:
                state = self._related_nav_state.get(_id)
                if state is not None and req is state.req:
                    state.failure = str(req.failure or "")
                    state.done = True

            for event, handler in (("framenavigated", _nav), ("request", _req), ("response", _resp),
                                   ("requestfailed", _failed)):
                try:
                    page.on(event, handler)
                    self._related_watch.append((page, event, handler))
                except Exception:  # noqa: BLE001 — 가짜·닫힌 페이지
                    pass

    def _unwatch_related(self) -> None:
        watch = self.__dict__.get("_related_watch") or []
        self.__dict__["_related_watch"] = []
        for page, event, handler in watch:
            try:
                page.remove_listener(event, handler)
            except Exception:  # noqa: BLE001
                pass

    async def _settle_related(self) -> None:
        """WS-83 R2(R1-B1): 관계 탭의 마지막 문서 요청이 아직 끝나지 않았거나(응답·실패 전) 실패했는데 오류 문서가 아직
        커밋되지 않았으면 그것만 짧게 기다린다(상한 300ms) — 서버가 그 탭 최종 문서가 오류인지 판정한다. 관계 탭 이동이
        없으면 기다리지 않는다. 끝나면 결과(url·status·failure)를 last_related_nav 에 남긴다."""
        states = self.__dict__.get("_related_nav_state") or {}
        if not states:
            return
        core = getattr(self.ctx, "core", None)

        def _pending() -> bool:
            for tid, st in states.items():
                if not st.done:
                    return True
                failure = st.failure or ""
                if failure and "ERR_ABORTED" not in failure:
                    try:
                        tab = core.get_tab(tid) if core is not None else None
                    except Exception:  # noqa: BLE001 — 가짜 코어
                        tab = None
                    page = getattr(tab, "page", None)
                    if page is not None and not _page_closed(page) and not _is_error_document(page.url):
                        return True
            return False

        for _ in range(12):
            if not _pending():
                break
            await asyncio.sleep(0.025)
        self.last_related_nav = dict(states)

    def _related_signals(self) -> List[str]:
        return [f"{TAB_NAVIGATED_SIGNAL}: {tid}" for tid in self.__dict__.get("_related_navs") or []]

    def _is_popup_tab(self) -> bool:
        """이 호출의 탭이 코어가 opener 를 기록한 팝업인가(B4 — 스크립트가 스스로 닫을 수 있는 창)."""
        core = getattr(self.ctx, "core", None)
        try:
            tab = core.get_tab(self.ctx.tab_id) if core is not None else None
        except Exception:  # noqa: BLE001 — 가짜 코어
            return False
        return isinstance(getattr(tab, "opener_tab_id", None), str)

    def _return_tab(self) -> Any:
        """B4: 이 호출의 탭이 닫힌 뒤 돌아갈 같은 작업 공간의 살아 있는 탭(코어 활성 — opener 우선). 없으면 None."""
        core = getattr(self.ctx, "core", None)
        try:
            tab = core.get_tab(core.active_tab_id) if core is not None else None
        except Exception:  # noqa: BLE001 — 가짜 코어
            return None
        if tab is None or tab.tab_id == self.ctx.tab_id or _page_closed(tab.page):
            return None
        return tab

    @staticmethod
    async def _closed_soon(page: Any) -> bool:
        """page 가 곧(상한 1초) 닫힘 사건까지 왔는가 — TargetClosedError 가 'close' 사건보다 먼저 올 수 있다(이 경로만)."""
        for _ in range(40):
            if _page_closed(page):
                return True
            await asyncio.sleep(0.025)
        return _page_closed(page)

    @staticmethod
    async def _closing(page: Any) -> bool:
        """page 문서가 닫히는 중인가(window.closed — window.close() 를 부르면 탭이 실제로 닫히기 전에 참). 이미 닫혔으면 참."""
        try:
            return (await asyncio.wait_for(page.evaluate("window.closed"), 1.0)) is True
        except Exception as exc:  # noqa: BLE001 — 시간 초과·가짜 페이지는 닫히는 중이 아님
            return _is_target_closed(exc)

    async def _after_tab_closed(self, action: ActionType, params: Dict[str, Any], result: ActionResult,
                                top: Any, closed_by_exc: bool) -> ActionResult:
        """B4: 이번 액션 중 이 호출의 탭(top)이 닫혔으면 코어가 정한 같은 작업 공간 활성 탭(살아 있는 opener, 없으면 남은
        첫 탭)으로 옮기고 data.tab_closed={closed_tab_id, active_tab_id} 를 싣는다. 입력을 보낸 뒤 닫힌 클릭은 그 닫힘이
        효과라 성공이다(retry_safe=True 인 거짓 PAGE_CRASHED 없음). 돌아갈 탭이 없으면(브라우저째 닫힘) 기존 결과 그대로."""
        core = getattr(self.ctx, "core", None)
        if core is None:
            return result
        if not _page_closed(top) and closed_by_exc:
            # TargetClosedError 가 페이지 'close' 사건보다 먼저 올 수 있다 — 닫힘 사건만 짧게 기다린다(이 경로만).
            for _ in range(40):  # 상한 1초(이 경로만)
                await asyncio.sleep(0.025)
                if _page_closed(top):
                    break
        if not _page_closed(top):
            return result
        closed_id = self.ctx.tab_id
        tab = self._return_tab()
        if tab is None:
            return result
        self._set_active_page(tab.page, tab.tab_id)
        try:
            self.ctx.cdp = await core.new_cdp_session(tab.tab_id)
        except Exception:  # noqa: BLE001 — 관찰이 새 세션을 다시 만든다
            logger.debug("닫힌 탭 복귀 뒤 CDP 세션 실패", exc_info=True)
        self.ctx.engine.bump_epoch("tab_closed")
        data = dict(result.data or {})
        data["tab_closed"] = {"closed_tab_id": closed_id, "active_tab_id": tab.tab_id}
        hint = str(data.get("hint") or "")
        data["hint"] = (hint + " " + TAB_CLOSED_HINT).strip() if TAB_CLOSED_HINT not in hint else hint
        effect = (result.success or (action in _CLOSE_EFFECT_ACTIONS and self._input_sent
                                     and not _has_expected_state(action, params)))
        if effect:
            signals = list(data.get("signals") or [])
            if "tab_closed" not in signals:
                signals.append("tab_closed")
            data["signals"] = signals
            return self._result(success=True, action=action,
                                retry_safe=is_retry_safe(action, FailurePhase.POST_DISPATCH),
                                healed=result.healed, reobserve_required=True, data=data)
        retry_safe = result.retry_safe and not self._input_sent
        return self._result(success=False, action=action, retry_safe=retry_safe,
                            error_code=result.error_code, error_message=result.error_message,
                            healed=result.healed, reobserve_required=True, data=data)

    # -- 프레임·다이얼로그 (WS-30) --------------------------------------------

    def _top_page(self) -> Any:
        """프레임 안이어도 그 탭의 최상위 Page (팝업·다이얼로그·스크린샷·문서 이동 기준)."""
        return self.ctx.root_page or self.ctx.page

    def _install_dialog_listener(self) -> None:
        """활성 탭에 다이얼로그 기록·처리 리스너를 한 번만 단다.

        리스너가 하나라도 있으면 Playwright 는 다이얼로그를 자동으로 닫지 않는다 — 그래서
        이 리스너가 직접 처리한다: handle_dialog 가 예약했으면 그대로(수락/거절), 아니면
        Playwright 기본 동작과 같게(beforeunload 는 수락, 나머지는 거절).
        """
        page = self._top_page()
        if page is None or not hasattr(page, "on"):
            return
        if any(p is page for p in self._dialog_pages):
            return
        try:
            page.on("dialog", self._on_dialog)
        except Exception:  # noqa: BLE001 — 가짜 페이지
            return
        self._dialog_pages.append(page)

    def _manual_dialog_listed(self, page: Any) -> bool:
        store = getattr(self.ctx, "manual_sites", None)
        if store is None:
            return False
        from security.manual_sites import manual_hit_sync

        try:
            return manual_hit_sync(store, page) is not None
        except Exception:  # noqa: BLE001 — 판정 불가: 예약을 쓰지 않는다
            return True

    def _on_dialog(self, dialog: Any) -> None:
        hold = getattr(self.ctx, "dialog_hold", None)
        if callable(hold):
            try:
                held = bool(hold(getattr(dialog, "page", None)))
            except Exception:  # noqa: BLE001 — 판정 실패: 지금처럼 처리
                held = False
            if held:
                # WS-64 R2-3: 사람이 보는 창의 목록 사이트 탭 — 닫지 않고 사람에게 둔다(예약도 쓰지 않는다).
                return
        arm, self._dialog_arm = self._dialog_arm, None
        if arm is not None and self._manual_dialog_listed(getattr(dialog, "page", None)):
            # WS-64 R1 B1: 예약은 목록 밖에서 했지만 대화상자는 목록 사이트 탭에서 떴다 — 예약을 쓰지 않는다(기본 처리).
            arm = None
        try:
            kind = str(dialog.type)
            message = str(dialog.message)[:300]
        except Exception:  # noqa: BLE001
            kind, message = "unknown", ""
        if arm is not None:
            accept = bool(arm.get("accept", True))
            prompt_text = arm.get("prompt_text") or ""
        else:
            accept = kind == "beforeunload"
            prompt_text = ""
        if len(self._dialogs) < _DIALOG_LOG_MAX:
            self._dialogs.append(
                {"type": kind, "message": message,
                 "handled": "accepted" if accept else "dismissed"}
            )

        async def _settle() -> None:
            try:
                if accept:
                    await dialog.accept(prompt_text) if kind == "prompt" else await dialog.accept()
                else:
                    await dialog.dismiss()
            except Exception:  # noqa: BLE001 — 이미 닫힌 다이얼로그 등
                pass

        asyncio.ensure_future(_settle())

    def _dialog_signals(self) -> List[str]:
        return [f"dialog_opened:{d['type']}" for d in self._dialogs]

    async def _frame_depth_path(self, frame: Any) -> Tuple[int, List[str]]:
        """프레임 깊이(최상위=0)와 최상위 아래부터의 프레임 URL 경로."""
        path: List[str] = []
        cur = frame
        try:
            while cur is not None and getattr(cur, "parent_frame", None) is not None:
                path.append(cur.url)
                cur = cur.parent_frame
        except Exception:  # noqa: BLE001
            # 의도된 fail-safe(WS-48 점검): 분리된 프레임이면 지금까지 모은 경로만 보고한다(진단 정보).
            pass
        path.reverse()
        return len(path), path

    async def _child_frames(self, context: Any) -> List[Dict[str, str]]:
        """현재 컨텍스트(Page 또는 Frame) 바로 아래 iframe 목록 — 다시 고를 셀렉터 힌트와 URL."""
        frame = getattr(context, "main_frame", None) or context
        out: List[Dict[str, str]] = []
        try:
            children = list(frame.child_frames)
        except Exception:  # noqa: BLE001
            return out
        for child in children[:20]:
            hint = ""
            try:
                element = await child.frame_element()
                hint = await element.evaluate(_FRAME_HINT_JS)
            except Exception:  # noqa: BLE001
                # 의도된 fail-safe(WS-48 점검): 선택자 힌트는 보조 정보 — 못 읽으면 빈 힌트로 둔다.
                pass
            out.append({"selector_hint": hint, "url": child.url})
        return out

    async def _frame_data(self, frame: Any) -> Dict[str, Any]:
        depth, path = await self._frame_depth_path(frame)
        return {
            "frame_url": frame.url,
            "frame_depth": depth,
            "frame_path": path,
            "child_frames": await self._child_frames(frame),
        }

    # -- HITL 판정 보조 (WS-30 추가 A, 항목 6) -------------------------------

    # WS-111 (#338): click(selector) 의 개수 조회 지점은 모두 아래 둘을 거친다. 실제 정수 0 과 선택자 문법 오류만 '끝낼
    # 판독'이다 — {"unresolved", "absent": 결과}면 그 호출은 그 자리에서 끝나고 대상을 다시 찾지 않는다(다시 찾으면 그사이
    # 나타난, 고위험일 수 있는 노드를 판정 없이 누른다). 그 밖의 해석 실패는 각 지점의 기존 규칙 그대로다.

    def _selector_syntax_end(self, exc: BaseException) -> Optional[Dict[str, Any]]:
        """locator 생성·count() 예외가 선택자 문법 오류면 끝낼 판독, 아니면 None."""
        if not _selector_parse_error(exc):
            return None
        return {"unresolved": "selector 문법 오류", "absent": self._selector_absent(SELECTOR_SYNTAX_MESSAGE)}

    async def _selector_zero_end(self, count: Any) -> Optional[Dict[str, Any]]:
        """count() 가 정수 0 이면 끝낼 판독, 아니면 None(추가 왕복 없음). 문서가 바뀌는 중에 본 0 은 "absent" 대신
        "moved"(문서 거부): 기존 판정(승인·문서 거부)에 두되 이 호출에서는 누르지 않는다."""
        if type(count) is not int or count != 0:
            return None
        moved = await self._zero_read_moved()
        out: Dict[str, Any] = {"unresolved": "selector 가 0개 요소에 맞음"}
        if moved is None:
            out["absent"] = self._selector_absent(SELECTOR_NONE_MESSAGE)
        else:
            out["moved"] = self._fence_result(ActionType.CLICK, moved)
        return out

    async def _zero_read_moved(self) -> Optional[str]:
        """0개를 본 문서가 이 호출의 게이트가 잡은 문서 그대로면 None, 바뀌었거나 바뀌는 중이거나 알 수 없으면 사유."""
        fence = self.__dict__.get("_fence")
        if fence is None:
            return "문서를 확인할 수 없음"
        if fence.tripped is None:
            try:
                now: Any = await self._fence_loaders()
            except Exception:  # noqa: BLE001 — 지금 문서를 못 읽음
                now = ()
            if fence.tripped is None and now == fence.loaders and all(now):
                return None
        return fence.tripped or "문서가 바뀜"

    def _selector_absent(self, message: str) -> ActionResult:
        """누를 대상이 없음(0개·문법 오류) — 입력 전 실패."""
        return self._result(
            success=False, action=ActionType.CLICK, retry_safe=True,
            error_code=ErrorCode.ELEMENT_NOT_FOUND,
            error_message=message,
            reobserve_required=True,
            data={"match_count": 0} if message is SELECTOR_NONE_MESSAGE else None,
        )

    async def describe_selector_target(self, selector: str) -> Dict[str, Any]:
        """selector 가 가리키는 요소를 현재 활성 컨텍스트에서 해석해 이름을 읽는다.

        정확히 1개일 때만 {"name": …}. 여러 개·읽기 실패면 {"unresolved": 사유} —
        게이트는 이를 고위험으로 본다(fail-closed). 0개·문법 오류는 끝낼 판독(_selector_zero_end).

        WS-39: 2개 이상(상한 `AMBIGUOUS_SCAN_CAP` 이하)이면 후보 전부의 판정 정보를 함께 싣는다 —
        {"unresolved", "ambiguous": {"count", "infos": [...]}}. 게이트가 후보를 하나씩 기존 판정으로
        보고, 모두 저위험일 때만 승인 대신 '모호함' 오류로 돌려준다(어느 쪽이든 누르지 않는다).
        """
        try:
            locator = self.ctx.page.locator(selector)
            count = await locator.count()
        except Exception as exc:  # noqa: BLE001
            return self._selector_syntax_end(exc) or {"unresolved": f"selector 해석 실패: {type(exc).__name__}"}
        ended = await self._selector_zero_end(count)
        if ended is not None:
            return ended
        if count != 1:
            out: Dict[str, Any] = {"unresolved": f"selector 가 {count}개 요소에 맞음"}
            if 2 <= count <= AMBIGUOUS_SCAN_CAP:
                try:
                    infos = await locator.evaluate_all(_CANDIDATES_INFO_JS)
                except Exception:  # noqa: BLE001 — 못 읽으면 기존 판정 불가 그대로
                    infos = None
                # 읽는 사이 수가 바뀌었으면(동적 페이지) 후보를 다 봤다고 할 수 없다.
                if isinstance(infos, list) and len(infos) == count:
                    out["ambiguous"] = {"count": count, "infos": infos}
            return out
        try:
            info = await locator.first.evaluate(_TARGET_INFO_JS)
        except Exception as exc:  # noqa: BLE001
            return {"unresolved": f"대상 이름 읽기 실패: {type(exc).__name__}"}
        return {"name": str(info.get("name") or ""), "info": info}

    async def describe_element(self, element_id: str) -> Optional[Dict[str, Any]]:
        """관찰로 받은 요소의 실제 DOM 정보(태그·폼 소속 등 — WS-88: Enter 판정 사실 info.enter 포함). 못 읽으면 None."""
        handle = self.ctx.engine.get_handle(element_id)
        if handle is None:
            return None
        # WS-111 (#258): 개행 Enter 직전 재판정 — 앞 키로 칸이 사라졌으면 다시 나타나기를 30초 기다리지 않는다(같은 거부). 판독
        # 방식은 그대로 둔다: 즉시 판독으로 바꾸면 떠나기 직전의 옛 문서를 읽어 다음 Enter 가 더 나간다.
        locator = self._locator_for(handle)
        try:
            if self.__dict__.get("_newline_recheck"):
                try:
                    return await locator.evaluate(_ENTER_INFO_JS, timeout=_NEWLINE_READ_S * 1000)
                except Exception:  # noqa: BLE001 — 칸이 없으면 끝, 있는데 느렸으면 기존처럼 읽는다
                    if await self._unless_leaving(locator.count()) == 0:
                        return None
            return await locator.evaluate(_ENTER_INFO_JS)
        except Exception:  # noqa: BLE001
            # 의도된 fail-safe(WS-48 점검): 읽기 실패 = 대상 판정 불가(None) — 게이트가 판정 불가로 막는다(fail-closed).
            return None

    async def approval_target_check(self, params: Dict[str, Any]) -> Dict[str, Any]:
        """승인 증표 실행 직전: element_id 대상이 관찰 때 그 요소(연결·role·이름·epoch)인가 (WS-29 R1).

        {"fresh": bool, "detail": str}. 확인 실패는 fresh=False(fail-closed). element_id 가 없는
        액션(selector·좌표·키)은 게이트가 지금 DOM 에서 대상을 다시 읽어 digest 로 비교하므로 True.
        """
        element_id = params.get("element_id")
        if not element_id:
            return {"fresh": True, "detail": ""}
        handle = self.ctx.engine.get_handle(element_id)
        if handle is None:
            return {"fresh": False, "detail": "요소 핸들 없음"}
        try:
            st = await verify_staleness(self.ctx.page, handle, self.ctx.engine.epoch)
        except Exception as exc:  # noqa: BLE001
            return {"fresh": False, "detail": f"대상 확인 실패: {type(exc).__name__}"}
        out = {"fresh": bool(st.fresh), "detail": str(st.detail or "")}
        if st.reason is StalenessReason.GROUP_CHANGED:
            out["group_changed"] = True  # WS-62 NB1: 승인 경로도 재관찰 요구(reobserve_required)
        elif st.fresh and await self._panel_heading_changed(handle):
            # WS-82(#157): 승인 신선도에도 같은 더하기 확인(패널 표제 첫 조각 — 원문은 detail 에 싣지 않는다)
            out = {"fresh": False, "detail": "묶음 표제 바뀜", "group_changed": True}
        return out

    # -- WS-56 R1 B1: 승인 대상 노드 결속 ---------------------------------------

    @staticmethod
    def pin_key(params: Dict[str, Any]) -> Optional[str]:
        """노드를 잡을 대상의 키. element_id·selector(요소), x·y(좌표 hit-test 노드, R2 B2), key(포커스 노드, R2 B2).
        그 밖(요소·좌표·키 없음)은 None."""
        if params.get("element_id"):
            return f"element_id:{params['element_id']}"
        if params.get("selector"):
            return f"selector:{params['selector']}"
        if params.get("x") is not None and params.get("y") is not None:
            try:
                return f"point:{int(params['x'])},{int(params['y'])}"
            except (TypeError, ValueError):
                return "point:?"
        if params.get("key"):
            return f"focus:{params['key']}"
        return None

    async def _pin_locator(self, params: Dict[str, Any]) -> Tuple[Any, Any]:
        """디스패처가 실행 때 지목할 바로 그 로케이터(element_id → _locator_for, selector → 정확히 1개). 못 정하면 (None, 사유
        — 0개·문법 오류면 끝낼 판독 dict)."""
        element_id = params.get("element_id")
        if element_id:
            handle = self.ctx.engine.get_handle(element_id)
            if handle is None:
                return None, "요소 핸들 없음"
            return self._locator_for(handle), ""
        selector = params.get("selector")
        if selector:
            locator = self.ctx.page.locator(selector)
            try:
                count = await locator.count()
            except Exception as exc:  # noqa: BLE001
                ended = self._selector_syntax_end(exc)
                if ended is None:
                    raise
                return None, ended
            ended = await self._selector_zero_end(count)
            if ended is not None:
                return None, ended  # WS-111: 0개 — 결속하지 않는다
            if count != 1:
                return None, f"selector 가 {count}개 요소에 맞음"
            return locator.first, ""
        return None, "요소 대상 아님"

    async def pin_target(self, params: Dict[str, Any]) -> Dict[str, Any]:
        """사람 승인을 요청하는 지금, 대상의 실제 노드를 잡는다. {"pin": PinnedTarget} 또는 {"unresolved": 사유}.

        R2 B2: 좌표는 그 지점의 hit-test 노드(같은 출처 iframe·open shadow 따라), 키는 지금 포커스 노드. R2 B3: 그
        노드의 실행 의미(목적지·method·target)도 함께 잡는다. 어느 하나라도 못 하면 결속 불가(fail-closed).
        """
        key = self.pin_key(params)
        if key is None:
            return {"unresolved": "요소 대상 아님"}
        try:
            if key.startswith(("point:", "focus:")):
                node, why = await (self._point_node(params) if key.startswith("point:") else self._focus_node())
                frame = self._top_page()
            else:
                locator, why = await self._pin_locator(params)
                if locator is None:
                    return why if isinstance(why, dict) else {"unresolved": why}
                node = await locator.element_handle(timeout=2000)
                why = "대상 노드 없음"
                frame = self.ctx.page
            if node is None:
                return {"unresolved": why}
            if key.startswith("focus:") and await node.evaluate(_FOCUS_OPAQUE_JS):
                # R3 B2: 판별 불가 포커스 — 결속하지 않는다(버튼 승인·정책 제외, 증표는 사용 때 거부).
                return {"unresolved": "포커스가 사용자 정의 요소 위(키 입력의 실제 동작 판별 불가)"}
            meaning = await node.evaluate(_MEANING_JS)
            # WS-85 (#163 B2·B3): 같은 노드의 실행 의미를 격리 world 에서도 — 못 읽으면 결속 불가(지금 규칙과 같다).
            iso = await self._iso_pin_meaning(key, params, node)
        except Exception as exc:  # noqa: BLE001 — 못 잡으면 결속할 수 없다(fail-closed)
            return {"unresolved": f"대상 노드 확인 실패: {type(exc).__name__}"}
        if not isinstance(meaning, dict):
            return {"unresolved": "대상 실행 의미를 읽을 수 없음"}
        return {"pin": PinnedTarget(node=node, frame=frame, key=key,
                                    meaning={k: str(meaning.get(k) or "") for k in _MEANING_KEYS}, iso=iso)}

    async def _iso_pin_meaning(self, key: str, params: Dict[str, Any],
                               node: Any) -> Tuple[Any, str, int, Dict[str, str], bool]:
        """WS-85 (#163 B3): 승인 노드(node)와 같은 노드를 격리 world 에서 잡아 (세션, frameId, backendNodeId, 실행 의미).

        요소 대상은 클릭 판정과 같은 결속(css + 네이티브 상자), 좌표는 DOM.getNodeForLocation 노드, 포커스는 격리 world 의
        activeElement — 좌표·포커스는 그 노드 상자가 승인 노드 상자와 같아야 한다. 못 하면 RuntimeError(결속 불가)."""
        if key.startswith("element_id:") or key.startswith("selector:"):
            if key.startswith("element_id:"):
                handle = self.ctx.engine.get_handle(params.get("element_id"))
                css = getattr(handle, "css_path", "") or ""
                if handle is None or not css:
                    raise RuntimeError("격리 결속 대상 없음")
                need_box = bool(getattr(handle, "is_shadow", False) and handle.name) \
                    or await self.ctx.page.locator(css).count() != 1
            else:
                css, need_box = str(params.get("selector") or ""), False
            value, ident = await self._iso_on_target(css, node, need_box, _ISOLATED_MEANING_FN, want_backend=True)
        else:
            value, ident = await self._iso_pin_top_node(key, params, node)
        if not isinstance(value, dict):
            raise RuntimeError("격리 world 실행 의미를 읽을 수 없음")
        cdp, frame_id, backend, oopif = ident
        return cdp, frame_id, backend, {k: str(value.get(k) or "") for k in _MEANING_KEYS}, oopif

    async def _iso_pin_top_node(self, key: str, params: Dict[str, Any],
                                node: Any) -> Tuple[Any, Tuple[Any, str, int, bool]]:
        """좌표·포커스 승인 노드의 격리 world 짝 — (실행 의미, (세션, frameId, backendNodeId)). 상자가 다르면 RuntimeError."""
        top = self._top_page()
        cdp = await self._gate_cdp_for(top)
        if key.startswith("point:"):
            metrics = await cdp.send("Page.getLayoutMetrics")
            vp = metrics.get("cssLayoutViewport") or metrics.get("layoutViewport") or {}
            hit = await cdp.send("DOM.getNodeForLocation", {
                "x": int(params["x"]) + int(vp.get("pageX") or 0), "y": int(params["y"]) + int(vp.get("pageY") or 0),
                "includeUserAgentShadowDOM": False})
            backend, frame_id = hit.get("backendNodeId"), str(hit.get("frameId") or "")
        else:
            backend, frame_id = None, ""
        group = _ISO_GROUP_PIN

        async def run(context_id: int) -> Any:
            try:
                if backend:
                    found = await cdp.send("DOM.resolveNode", {"backendNodeId": backend, "executionContextId": context_id,
                                                                "objectGroup": group})
                    object_id = (found.get("object") or {}).get("objectId")
                else:
                    found = await cdp.send("Runtime.evaluate", {
                        "expression": f"({_FOCUS_NODE_JS.strip()})()", "contextId": context_id, "returnByValue": False,
                        "objectGroup": group})
                    obj = found.get("result") or {}
                    object_id = obj.get("objectId") if obj.get("subtype") == "node" else None
                if not object_id or not await self._select_same_box(cdp, object_id, node, True, False):
                    raise RuntimeError("격리 world 노드가 승인 노드와 같은 자리가 아님")
                called = await cdp.send("Runtime.callFunctionOn", {
                    "objectId": object_id, "functionDeclaration": _ISOLATED_MEANING_FN, "returnByValue": True})
                if called.get("exceptionDetails"):
                    raise RuntimeError("격리 world 의미 판독 예외")
                desc = await cdp.send("DOM.describeNode", {"objectId": object_id, "depth": 0})
                self._note_option_kind(frame_id, desc.get("node"))
                ident = int((desc.get("node") or {}).get("backendNodeId") or 0)
                if not ident:
                    raise RuntimeError("격리 world 노드 식별 실패")
                return (called.get("result") or {}).get("value"), ident
            finally:
                try:
                    await cdp.send("Runtime.releaseObjectGroup", {"objectGroup": group})
                except Exception:  # noqa: BLE001
                    pass

        out = await self._in_gate_world(cdp, frame_id, run)
        if out is None:
            raise RuntimeError("격리 world 를 만들지 못함")
        value, ident = out
        return value, (cdp, frame_id, ident, False)

    async def _iso_meaning_now(self, pin: "PinnedTarget") -> Optional[str]:
        """WS-85 (#163 B3): 실행 직전 — 고정 때의 격리 노드(backendNodeId)를 DOM.resolveNode 로 다시 잡아, 지금 승인 노드
        상자와 같은지 보고 격리 world 실행 의미를 비교한다. 다르거나 못 하면 사유(결속 불가 = TOCTOU), 같으면 None."""
        if pin.iso is None:
            return None
        cdp, frame_id, backend, before, oopif = pin.iso
        group = _ISO_GROUP_CHECK

        async def run(context_id: int) -> Any:
            try:
                found = await cdp.send("DOM.resolveNode", {"backendNodeId": backend, "executionContextId": context_id,
                                                            "objectGroup": group})
                object_id = (found.get("object") or {}).get("objectId")
                if not object_id or not await self._select_same_box(cdp, object_id, pin.node, True, oopif):
                    raise RuntimeError("격리 world 노드가 승인 노드와 같은 자리가 아님")
                called = await cdp.send("Runtime.callFunctionOn", {
                    "objectId": object_id, "functionDeclaration": _ISOLATED_MEANING_FN, "returnByValue": True})
                if called.get("exceptionDetails"):
                    raise RuntimeError("격리 world 의미 판독 예외")
                return (called.get("result") or {}).get("value")
            finally:
                try:
                    await cdp.send("Runtime.releaseObjectGroup", {"objectGroup": group})
                except Exception:  # noqa: BLE001
                    pass

        try:
            now = await self._in_gate_world(cdp, frame_id, run)
        except Exception as exc:  # noqa: BLE001
            return f"승인한 노드의 목적지 확인 실패(격리 world): {type(exc).__name__}"
        if not isinstance(now, dict):
            return "승인한 노드의 목적지를 읽을 수 없음(격리 world)"
        changed = [k for k in _MEANING_KEYS if str(now.get(k) or "") != before.get(k, "")]
        if changed:
            return "승인 때와 목적지·동작이 바뀜(" + ", ".join(changed) + ")"
        return None

    async def _point_node(self, params: Dict[str, Any]) -> Tuple[Any, str]:
        """좌표의 hit-test 노드(ElementHandle, 최상위 문맥). 판정 불가 지점(다른 출처 iframe·closed shadow·요소
        없음)이면 (None, 사유) — describe_point 와 같은 판정."""
        x, y = int(params["x"]), int(params["y"])
        seen = await self.describe_point(x, y)
        if seen.get("unresolved"):
            return None, str(seen["unresolved"])
        handle = await self._top_page().evaluate_handle(_POINT_NODE_JS, [x, y])
        node = handle.as_element()
        if node is None:
            await handle.dispose()
            return None, "좌표에 요소 없음"
        return node, ""

    async def _focus_node(self) -> Tuple[Any, str]:
        """지금 키를 받을 노드(ElementHandle, 최상위 문맥). 다른 출처 iframe 안·없음이면 (None, 사유)."""
        handle = await self._top_page().evaluate_handle(_FOCUS_NODE_JS)
        node = handle.as_element()
        if node is None:
            await handle.dispose()
            return None, "포커스 노드를 결속할 수 없음(다른 출처 프레임 안이거나 없음)"
        return node, ""

    async def _meaning_mismatch(self, pin: PinnedTarget) -> Optional[str]:
        """R2 B3: 같은 노드라도 실행 의미(목적지·method·target)가 승인 때와 다르면 사유."""
        if pin.meaning is None:
            return None
        try:
            now = await pin.node.evaluate(_MEANING_JS)
        except Exception as exc:  # noqa: BLE001
            return f"승인한 노드의 목적지 확인 실패: {type(exc).__name__}"
        if not isinstance(now, dict):
            return "승인한 노드의 목적지를 읽을 수 없음"
        changed = [k for k in _MEANING_KEYS if str(now.get(k) or "") != pin.meaning.get(k, "")]
        if changed:
            return "승인 때와 목적지·동작이 바뀜(" + ", ".join(changed) + ")"
        # WS-85 (#163 B2): 페이지 world 의미가 같아도 격리 world 의미가 바뀌었거나 못 읽으면 불일치(OR).
        return await self._iso_meaning_now(pin)

    async def _pin_mismatch(self, pin: PinnedTarget, locator: Any) -> Optional[str]:
        """지금 locator 가 가리키는 노드가 잡아 둔 그 노드가 아니면 사유, 같으면 None."""
        if self.ctx.page is not pin.frame:
            return "승인 때와 다른 프레임"
        try:
            same = await locator.evaluate(_PIN_SAME_JS, pin.node, timeout=2000)
        except Exception as exc:  # noqa: BLE001 — 문서 교체(핸들 문맥 사라짐)·노드 없음 = 같은 노드 아님
            return f"승인한 노드 확인 실패: {type(exc).__name__}"
        if same is not True:
            return "승인한 노드가 아님(같은 이름·css 의 다른 노드로 바뀜)"
        return await self._meaning_mismatch(pin)

    async def _pin_mismatch_for(self, pin: Any, params: Dict[str, Any]) -> Optional[str]:
        """이 호출 대상(params)이 잡아 둔 그 노드·그 의미인가 — 요소·좌표·포커스 공통. 같으면 None."""
        if not isinstance(pin, PinnedTarget) or pin.key != self.pin_key(params):
            return "승인 때 잡은 대상 노드 없음"
        if pin.key.startswith(("point:", "focus:")):
            top = self._top_page()
            if top is not pin.frame:
                return "승인 때와 다른 페이지"
            try:
                if pin.key.startswith("point:"):
                    same = await top.evaluate(_POINT_SAME_JS, [int(params["x"]), int(params["y"]), pin.node])
                else:
                    same = await top.evaluate(_FOCUS_SAME_JS, pin.node)
            except Exception as exc:  # noqa: BLE001 — 문서 교체 등 = 같은 노드 아님
                return f"승인한 노드 확인 실패: {type(exc).__name__}"
            if same is not True:
                what = "좌표 위" if pin.key.startswith("point:") else "포커스된"
                return f"승인한 노드가 아님({what} 노드가 바뀜)"
            return await self._meaning_mismatch(pin)
        try:
            locator, why = await self._pin_locator(params)
        except Exception as exc:  # noqa: BLE001
            return f"대상 확인 실패: {type(exc).__name__}"
        if locator is None:
            return str(why["unresolved"]) if isinstance(why, dict) else why
        return await self._pin_mismatch(pin, locator)

    async def pinned_target_check(self, pin: Any, params: Dict[str, Any]) -> Dict[str, Any]:
        """실행 직전: 지금 대상이 승인 요청 때 잡은 그 노드(그 의미)인가. {"fresh": bool, "detail": str}."""
        mismatch = await self._pin_mismatch_for(pin, params)
        return {"fresh": mismatch is None, "detail": mismatch or ""}

    def _elementless_pin_refusal(self, action: ActionType, pin: Any, mismatch: Optional[str]) -> Optional[ActionResult]:
        if pin is None or mismatch is None:
            return None
        return self._result(
            success=False,
            action=action,
            retry_safe=True,  # 발송 전
            error_code=ErrorCode.TOCTOU_MISMATCH,
            error_message=f"승인한 대상이 바뀌어 실행하지 않았습니다({mismatch}). 다시 관찰하세요.",
            reobserve_required=True,
        )

    @staticmethod
    async def release_pin(pin: Any) -> None:
        """잡아 둔 노드 핸들을 놓는다(브라우저 쪽 참조 해제). 실패는 무해(문서·세션이 이미 바뀜)."""
        node = getattr(pin, "node", None)
        dispose = getattr(node, "dispose", None)
        if dispose is None:
            return
        try:
            await dispose()
        except Exception:  # noqa: BLE001
            # 의도된 fail-safe(WS-48 점검): 핸들 해제 실패는 무해하다(문서·세션이 이미 바뀜).
            pass

    async def describe_element_for_gate(self, element_id: str) -> Dict[str, Any]:
        """element_id 클릭의 게이트 판정용 DOM 정보 (WS-31 문맥 신호).

        반환: {"info": …} 읽음 / {"missing": True} 지금 DOM 에 없음(디스패처가 staleness·TOCTOU
        로 거부하거나 치유한다 — 이름 판정만) / {"unresolved": 사유} 있는데 못 읽음(fail-closed).
        """
        handle = self.ctx.engine.get_handle(element_id)
        if handle is None:
            return {"missing": True}
        try:
            locator = self._locator_for(handle)
            if await locator.count() == 0:
                return {"missing": True}
            info = await locator.evaluate(_TARGET_INFO_JS, timeout=2000)
        except Exception as exc:  # noqa: BLE001
            return {"unresolved": f"대상 문맥 읽기 실패: {type(exc).__name__}"}
        return {"info": info}

    def coordinates_dispatchable(self, params: Dict[str, Any]) -> bool:
        """좌표 클릭이 디스패처의 사전 검사(epoch 일치·뷰포트 안)를 통과하는가.

        통과 못 하면 디스패처가 클릭 없이 TOCTOU/ELEMENT_NOT_FOUND 로 거부하므로 게이트가
        좌표를 해석할 필요가 없다(그 오류를 그대로 받게 한다). `_click_coordinates` 와 같은 검사.
        """
        try:
            x, y = int(params["x"]), int(params["y"])
            claimed = params.get("epoch")
            if claimed is None or int(claimed) != self.ctx.engine.epoch:
                return False
        except (KeyError, TypeError, ValueError):
            return False
        viewport = getattr(self._top_page(), "viewport_size", None) or {}
        vw, vh = viewport.get("width", 0), viewport.get("height", 0)
        if vw and vh and (x >= vw or y >= vh):
            return False
        return True

    async def _gate_cdp_for(self, page: Any) -> Any:
        """게이트 판독용 CDP 세션 (최상위 Page 마다 하나, 재사용)."""
        cache = self.__dict__.setdefault("_gate_cdp_sessions", {})
        key = id(page)
        entry = cache.get(key)
        if entry is not None and entry[0] is page:
            return entry[1]
        session = await page.context.new_cdp_session(page)
        cache[key] = (page, session)
        return session

    async def describe_point(self, x: int, y: int) -> Dict[str, Any]:
        """좌표 클릭이 누를 요소를 해석한다 (WS-31). 최상위 Page 뷰포트 좌표 기준.

        반환: {"name", "info"} 해석됨 / {"unresolved": 사유} 판정 불가(게이트는 fail-closed) —
        요소 없음, 다른 출처 iframe 위, closed shadow host 위(안을 읽을 수 없음), 해석 중 예외.
        closed shadow 는 JS 로 알 수 없어(host 로 retarget) CDP DOM.describeNode 로 확인한다.
        """
        top = self._top_page()
        try:
            cdp = await self._gate_cdp_for(top)
            res = await cdp.send(
                "Runtime.evaluate",
                {"expression": f"({_POINT_TARGET_JS.strip()})({float(x)}, {float(y)})",
                 "returnByValue": False},
            )
            if res.get("exceptionDetails"):
                return {"unresolved": "좌표 해석 스크립트 예외"}
            obj = res.get("result") or {}
            if obj.get("type") == "string":
                reason = obj.get("value")
                if reason == "opaque":
                    return {"unresolved": "좌표가 다른 출처 iframe 위(내부를 읽을 수 없음)"}
                return {"unresolved": "좌표에 요소 없음"}
            object_id = obj.get("objectId")
            if obj.get("subtype") != "node" or not object_id:
                return {"unresolved": "좌표에 요소 없음"}
            try:
                node = await cdp.send("DOM.describeNode", {"objectId": object_id, "depth": 0})
                roots = (node.get("node") or {}).get("shadowRoots") or []
                if any(r.get("shadowRootType") == "closed" for r in roots):
                    return {"unresolved": "좌표가 closed shadow host 위(내부를 읽을 수 없음)"}
                called = await cdp.send(
                    "Runtime.callFunctionOn",
                    {"objectId": object_id, "functionDeclaration": _POINT_INFO_JS.strip(),
                     "returnByValue": True},
                )
            finally:
                try:
                    await cdp.send("Runtime.releaseObject", {"objectId": object_id})
                except Exception:  # noqa: BLE001
                    # 의도된 fail-safe(WS-48 점검): CDP 객체 해제 실패는 무해하다(세션·문서가 이미 바뀜).
                    pass
            if called.get("exceptionDetails"):
                return {"unresolved": "좌표 대상 읽기 예외"}
            info = (called.get("result") or {}).get("value")
            if not isinstance(info, dict):
                return {"unresolved": "좌표 대상 읽기 실패"}
        except Exception as exc:  # noqa: BLE001
            return {"unresolved": f"좌표 해석 실패: {type(exc).__name__}"}
        return {"name": str(info.get("name") or ""), "info": info}

    async def focused_target(self) -> Optional[Dict[str, Any]]:
        """키 입력을 받을 요소(activeElement). 못 읽으면 None.

        WS-30 R1 BLOCKING-3: press_key 는 **최상위 Page 의 키보드**로 보내므로(프레임에는 .keyboard
        가 없다) 판정도 최상위 문서에서 시작해 실제 포커스를 따라 내려간다. 예전에는 switch_frame
        뒤 현재 프레임의 activeElement 를 봐, 포커스가 최상위 폼 입력칸이면 판정은 '프레임 body',
        키는 최상위 폼으로 가서 제출이 통과했다.

        같은 출처 iframe·open shadow 는 JS 가 따라 내려간다. 다른 출처 iframe 에서 막히면(opaque)
        Playwright 로 그 프레임 안에서 이어서 읽는다 — 포커스를 가진 문서 사슬(document.hasFocus)이
        한 줄로 확정될 때만. 확정 못 하면 opaque 를 그대로 돌려준다(게이트는 fail-closed).
        """
        # WS-88 (#248): Enter 판정 사실(info.enter — 폼 method·기본 버튼·컨트롤·activedescendant)도 함께 읽는다.
        expr = _ENTER_FOCUS_INFO_JS
        top = self._top_page()
        try:
            info = await top.evaluate(expr)
        except Exception:  # noqa: BLE001
            # 의도된 fail-safe(WS-48 점검): 포커스를 읽지 못하면 None — press_key 게이트가 판정 불가로 막는다(fail-closed).
            return None
        if isinstance(info, dict) and info.get("opaque"):
            deeper = await self._focus_in_focused_frame(top, expr)
            if deeper is not None:
                return deeper
        return info

    async def _focus_in_focused_frame(self, top: Any, expr: str) -> Optional[Dict[str, Any]]:
        """포커스를 가진 가장 깊은 프레임에서 activeElement 를 읽는다. 확정 못 하면 None."""
        try:
            frames = [f for f in top.frames if f is not top.main_frame]
        except Exception:  # noqa: BLE001 — 가짜 페이지
            return None
        focused: List[Any] = []
        for frame in frames:
            try:
                if await frame.evaluate("document.hasFocus()"):
                    focused.append(frame)
            except Exception:  # noqa: BLE001 — 분리된 프레임 등: 판정 불가
                return None
        if not focused:
            return None
        depth = {f: (await self._frame_depth_path(f))[0] for f in focused}
        deepest = max(focused, key=lambda f: depth[f])
        # 포커스 사슬은 한 줄이어야 한다 — 같은 깊이에 둘 이상이거나 조상 관계가 아니면 판정 불가.
        chain = []
        cur = deepest
        while cur is not None and cur is not top.main_frame:
            chain.append(cur)
            cur = cur.parent_frame
        if any(f not in chain for f in focused):
            return None
        try:
            info = await deepest.evaluate(expr)
        except Exception:  # noqa: BLE001
            # 의도된 fail-safe(WS-48 점검): 포커스를 읽지 못하면 None — press_key 게이트가 판정 불가로 막는다(fail-closed).
            return None
        if not isinstance(info, dict) or info.get("opaque"):
            return None
        return info

    # -- WS-67 (#141): 격리 world 판정 -------------------------------------------------

    @staticmethod
    async def _frame_loader(cdp: Any, frame_id: str) -> Tuple[str, Optional[str]]:
        """(frameId, 그 프레임의 지금 loaderId). frame_id 가 빈 값이면 최상위 프레임. 못 찾으면 loaderId None."""
        tree = (await cdp.send("Page.getFrameTree")).get("frameTree") or {}
        if not frame_id:  # 빈 값 = 최상위 프레임
            frame_id = str((tree.get("frame") or {}).get("id") or "")
        stack = [tree]
        while stack:
            node = stack.pop()
            frame = node.get("frame") or {}
            if frame_id and frame.get("id") == frame_id:
                return frame_id, frame.get("loaderId")
            stack.extend(node.get("childFrames") or [])
        return frame_id, None

    async def _gate_world(self, cdp: Any, frame_id: str, fresh: bool = False,
                          expect_loader: Optional[str] = None) -> Optional[int]:
        """그 프레임의 게이트 격리 world 실행 컨텍스트 id. 프레임을 못 찾으면 None.

        (세션, frameId, loaderId) 로 캐시한다 — 이동하면 loaderId 가 바뀌어 새로 만든다. 같은 문서에서
        컨텍스트가 사라진 경우(document.open 등)는 `Runtime.executionContextDestroyed`(세션에 Runtime
        이벤트가 올 때) 또는 호출부의 'context 없음' 재시도(fresh=True)로 버린다. 게이트 세션에서
        Runtime.enable 은 켜지 않는다 — 켜면 페이지 console 인자가 이 세션의 원격 객체로 쌓인다.
        expect_loader(WS-68 R2 엄격 모드): 지금 문서가 그 loaderId 가 아니면 만들지 않고 RuntimeError.
        """
        frame_id, loader = await self._frame_loader(cdp, frame_id)
        if not loader:
            return None
        if expect_loader is not None and loader != expect_loader:
            raise RuntimeError("결속 문서가 바뀜 — 판정 불가")
        worlds = self.__dict__.setdefault("_gate_worlds", {})
        hooked = self.__dict__.setdefault("_gate_world_hooked", set())
        if id(cdp) not in hooked:
            hooked.add(id(cdp))

            def destroyed(event: Dict[str, Any]) -> None:
                gone = event.get("executionContextId")
                for k in [k for k, v in worlds.items() if v == gone]:
                    worlds.pop(k, None)

            try:
                cdp.on("Runtime.executionContextDestroyed", destroyed)
            except Exception:  # noqa: BLE001 — 가짜 세션: 재시도 경로만 남는다
                pass
        key = (id(cdp), frame_id, loader)
        if not fresh and key in worlds:
            return worlds[key]
        for k in [k for k in worlds if k[0] == id(cdp) and k[1] == frame_id]:
            worlds.pop(k, None)  # 같은 프레임의 이전 문서 것
        world = await cdp.send("Page.createIsolatedWorld",
                               {"frameId": frame_id, "worldName": _GATE_WORLD_NAME})
        worlds[key] = int(world["executionContextId"])
        return worlds[key]

    async def _in_gate_world(self, cdp: Any, frame_id: str, run: Any,
                             expect_loader: Optional[str] = None) -> Any:
        """격리 world 컨텍스트로 run(context_id) 을 실행한다. 컨텍스트가 사라졌으면 한 번 새로 만든다.

        expect_loader(WS-68 R2 엄격 모드 — 기억해 저장 판정만): 첫 시도·재시도 모두 그 loaderId 문서에서만
        만들고, 결과를 받은 뒤 지금도 그 문서인지 다시 본다 — 다르면(재시도가 새 문서를 판정함 등) RuntimeError
        (판정 불가). 없으면(WS-67 포커스·좌표 판정) 지금 동작 그대로.
        """
        for fresh in (False, True):
            context_id = await self._gate_world(cdp, frame_id, fresh=fresh, expect_loader=expect_loader)
            if context_id is None:
                return None
            try:
                out = await run(context_id)
            except Exception as exc:  # noqa: BLE001
                if fresh or "context" not in str(exc).lower():
                    raise
                continue
            if expect_loader is not None and (await self._frame_loader(cdp, frame_id))[1] != expect_loader:
                raise RuntimeError("판정 도중 결속 문서가 바뀜 — 판정 불가")
            return out
        return None

    def late_dialogs(self) -> int:
        """마지막 dispatch 뒤에 기록된 다이얼로그 수(다음 dispatch 입구에서 비워진다) — WS-73 묶음의 늦은 dialog 판정."""
        return len(self._dialogs)

    async def isolated_eval(self, expression: str) -> Any:
        """최상위 문서의 **격리 world** 에서 식을 평가해 값을 돌려준다 (WS-73 묶음 실행의 표제·포커스 판정).

        페이지 main world 의 prototype 바꿔치기(textContent getter 위조 등)가 닿지 않는다. 격리 world 를 못 만들거나
        식이 예외를 내면 RuntimeError — 부르는 쪽(browser_batch)이 판정 불가로 멈춘다(fail-closed).
        """
        top = self._top_page()
        cdp = await self._gate_cdp_for(top)

        async def run(context_id: int) -> Any:
            return await cdp.send("Runtime.evaluate", {
                "expression": expression, "contextId": context_id, "returnByValue": True})

        res = await self._in_gate_world(cdp, "", run)
        if not isinstance(res, dict) or res.get("exceptionDetails"):
            raise RuntimeError("격리 world 평가 실패")
        return (res.get("result") or {}).get("value")

    async def isolated_focus_target(self) -> Optional[Dict[str, Any]]:
        """키 입력을 받을 요소를 **격리 world** 에서 읽는다 (WS-67). 못 읽으면 None.

        None(격리 world 생성 실패·다른 출처 iframe(OOPIF) 안 포커스·예외)이면 게이트는 기존(페이지
        world) 판정만 쓴다 — 지금 동작 그대로. 페이지 world 판정과 각각 위험 분류해 높은 쪽을 쓴다.
        """
        expr = _ISOLATED_ENTER_FOCUS_EXPR  # WS-88 (#248): Enter 판정 사실(info.enter)도 — focused_target 과 같은 식
        top = self._top_page()
        try:
            cdp = await self._gate_cdp_for(top)

            async def run(context_id: int) -> Any:
                return await cdp.send("Runtime.evaluate", {
                    "expression": expr, "contextId": context_id, "returnByValue": True})

            res = await self._in_gate_world(cdp, "", run)
        except Exception:  # noqa: BLE001
            # 의도된 fail-safe: 격리 판정을 못 하면 기존 판정만(과잉 거부 0, 지금 동작).
            return None
        if not isinstance(res, dict) or res.get("exceptionDetails"):
            return None
        info = (res.get("result") or {}).get("value")
        if not isinstance(info, dict) or info.get("opaque") or not info.get("tag"):
            return None
        return info

    async def _isolated_focus_field(self) -> Optional[Dict[str, Any]]:
        """WS-85 (#218): 지금 키를 받는 노드(_FOCUS_NODE_JS)가 비밀번호 칸인가와 그 값 — **격리 world** 판독({s, v}).

        페이지 main world 의 type·value getter 위조가 닿지 않는다. 못 읽으면(격리 world 없음·다른 출처 iframe·예외) None —
        부르는 쪽은 지금 판정(페이지 world)만 쓴다(민감 처리로 넘기지 않는다, 리뷰 B4)."""
        try:
            top = self._top_page()
            cdp = await self._gate_cdp_for(top)

            async def run(context_id: int) -> Any:
                return await cdp.send("Runtime.evaluate", {
                    "expression": _ISOLATED_KEY_FIELD_EXPR, "contextId": context_id, "returnByValue": True})

            res = await self._in_gate_world(cdp, "", run)
        except Exception:  # noqa: BLE001 — 의도된 fail-safe: 격리 판독 실패 = 지금 판정 그대로
            return None
        if not isinstance(res, dict) or res.get("exceptionDetails"):
            return None
        info = (res.get("result") or {}).get("value")
        return info if isinstance(info, dict) and isinstance(info.get("s"), bool) else None

    # -- WS-85 (#163): 클릭·selector·개행 대상의 격리 world 판독(노드 결속 B3) ---------------------------------

    async def _iso_bind(self, cdp: Any, context_id: int, css: str, target: Any, need_box: bool,
                        oopif: bool, group: str) -> Optional[str]:
        """격리 world 에서 Playwright 대상(target)과 같은 노드의 objectId (WS-85 리뷰 B3). 못 정하면 None.

        css 에 맞는 노드(문서 + 열린 shadow root)가 정확히 1개이고 need_box 가 아니면(=Playwright 도 같은 css 로 1개) 그 노드.
        여러 개·shadow role+name 대상·Playwright 확장 selector 면, Playwright 대상의 네이티브 상자(bounding_box)와 CDP
        DOM.getBoxModel 상자가 1px 안에서 같은 후보가 **정확히 1개**일 때만 그 노드. 두 상자 모두 페이지 JS 가 바꿀 수 없다."""
        async def candidates(size: Any) -> Tuple[Optional[str], int]:
            found = await cdp.send("Runtime.evaluate", {
                "expression": _iso_candidates_expr(css, size), "contextId": context_id, "returnByValue": False,
                "objectGroup": group})
            object_id = (found.get("result") or {}).get("objectId")
            if found.get("exceptionDetails") or not object_id or (found.get("result") or {}).get("subtype") != "array":
                return None, -1
            props = await cdp.send("Runtime.getProperties", {"objectId": object_id, "ownProperties": True})
            ids = [str((p.get("value") or {}).get("objectId") or "") for p in props.get("result") or []
                   if str(p.get("name") or "").isdigit()]
            return (ids[0] if len(ids) == 1 else None), len(ids)

        if not need_box:
            only, count = await candidates(None)
            if count == 1 and only:
                return only
            if count == 0:
                return None
        # 잡아 둔 노드(ElementHandle — 승인 결속)는 timeout 인자가 없다.
        box = await (target.bounding_box() if hasattr(target, "as_element") else target.bounding_box(timeout=2000))
        if not box:
            return None
        found = await cdp.send("Runtime.evaluate", {
            "expression": _iso_candidates_expr(css, [box["width"], box["height"]]), "contextId": context_id,
            "returnByValue": False, "objectGroup": group})
        object_id = (found.get("result") or {}).get("objectId")
        if found.get("exceptionDetails") or not object_id or (found.get("result") or {}).get("subtype") != "array":
            return None
        props = await cdp.send("Runtime.getProperties", {"objectId": object_id, "ownProperties": True})
        ids = [str((p.get("value") or {}).get("objectId") or "") for p in props.get("result") or []
               if str(p.get("name") or "").isdigit()]
        offset = (0.0, 0.0)
        if oopif:  # Playwright 는 다른 출처 iframe 의 상자에 프레임 요소 상자를 더한다 — 같은 기준으로 맞춘다
            owner = await self.ctx.page.frame_element()
            off = await owner.bounding_box()
            if not off:
                return None
            offset = (off["x"], off["y"])
        theirs = [box["x"], box["y"], box["width"], box["height"]]
        same = []
        for oid in ids[:_ISO_BOX_CANDIDATES]:
            model = (await cdp.send("DOM.getBoxModel", {"objectId": oid})).get("model") or {}
            quad = model.get("border") or []
            if len(quad) != 8:
                continue
            xs, ys = quad[0::2], quad[1::2]
            mine = [min(xs) + offset[0], min(ys) + offset[1], max(xs) - min(xs), max(ys) - min(ys)]
            if all(abs(a - b) <= 1.0 for a, b in zip(mine, theirs)):
                same.append(oid)
        return same[0] if len(ids) <= _ISO_BOX_CANDIDATES and len(same) == 1 else None

    async def _iso_on_target(self, css: str, target: Any, need_box: bool, function: str,
                             want_backend: bool = False) -> Any:
        """Playwright 대상과 결속한 격리 world 노드에 function(this) 을 적용한 값 — 실패는 RuntimeError(부르는 쪽이 판정 불가).

        want_backend 면 (값, (cdp, frameId, backendNodeId, oopif)) — 승인 결속 의미(WS-85 #163 B3)가 실행 직전 같은 노드를 다시 잡는 데 쓴다."""
        world = await self._select_frame_world()
        if world is None:
            raise RuntimeError("격리 world 프레임을 정하지 못함")
        cdp, frame_id, oopif = world
        group = _ISO_GROUP_GATE

        async def run(context_id: int) -> Any:
            try:
                object_id = await self._iso_bind(cdp, context_id, css, target, need_box, oopif, group)
                if not object_id:
                    raise RuntimeError("격리 world 노드를 결속하지 못함")
                called = await cdp.send("Runtime.callFunctionOn", {
                    "objectId": object_id, "functionDeclaration": function, "returnByValue": True})
                if called.get("exceptionDetails"):
                    raise RuntimeError("격리 world 판독 예외")
                value = (called.get("result") or {}).get("value")
                if not want_backend:
                    return value
                node = await cdp.send("DOM.describeNode", {"objectId": object_id, "depth": 0})
                backend = (node.get("node") or {}).get("backendNodeId")
                if not backend:
                    raise RuntimeError("격리 world 노드 식별 실패")
                self._note_option_kind(frame_id, node.get("node"))
                return value, (cdp, frame_id, int(backend), oopif)
            finally:
                try:
                    await cdp.send("Runtime.releaseObjectGroup", {"objectGroup": group})
                except Exception:  # noqa: BLE001 — 문서가 이미 바뀜: 무해
                    pass

        out = await self._in_gate_world(cdp, frame_id, run)
        if out is None:
            raise RuntimeError("격리 world 를 만들지 못함")
        return out

    async def isolated_element_info_for_gate(self, element_id: Any, enter: bool = False) -> Dict[str, Any]:
        """WS-85 (#163): element_id 대상의 게이트 판정 정보(_TARGET_INFO_JS)를 **격리 world** 에서 읽는다.

        반환 {"info": …} 또는 {"unresolved": 사유}. 판독할 수 있어야 하는 대상(페이지 world 로는 읽힘)인데 실패하면 게이트가
        페이지 판정 < HIGH 일 때 승인 경로로 보낸다(리뷰 B2 — 페이지 world 로 내려가지 않는다)."""
        function = _ISOLATED_ENTER_FN if enter else _ISOLATED_TARGET_FN  # WS-88: Enter-on-field 판정은 info.enter 도
        handle = self.ctx.engine.get_handle(element_id) if element_id else None
        css = getattr(handle, "css_path", "") or ""
        if handle is None or not css:
            return {"unresolved": "격리 판독 대상 없음"}
        locator = self._locator_for(handle)
        try:
            # 지금 DOM 에 없으면(관찰 뒤 바뀜 — 디스패처가 치유·거부) 판독하지 않는다: 상자를 기다리면(최대 2초) 페이지
            # 판독과 병렬인 게이트가 그동안 멈춰, 대기 중 바뀐 **새 문서**로 치유·입력이 넘어간다(test_ws64_r3_server heal).
            if await locator.count() == 0:
                return {"missing": True}
            if getattr(handle, "is_shadow", False) and handle.name:
                need_box = True  # role+name 로케이터 — css 로 지목하지 않는다
            else:
                need_box = await self.ctx.page.locator(css).count() != 1
            info, ident = await self._iso_on_target(css, locator, need_box, function, want_backend=True)
        except Exception as exc:  # noqa: BLE001 — 판정 불가(부르는 쪽 규칙 B2)
            return {"unresolved": f"격리 판독 실패: {type(exc).__name__}"}
        # R1 (검증 B3): 판정한 그 노드 (frameId, backendNodeId) — 실행 직전 입력 노드와 대조한다(_fence_bind_node).
        return {"info": info, "node": (ident[1], ident[2])} if isinstance(info, dict) else {"unresolved": "격리 판독 실패"}

    async def isolated_selector_info_for_gate(self, selector: str) -> Dict[str, Any]:
        """WS-85 (#163): selector 클릭 대상(정확히 1개)의 판정 정보를 격리 world 에서 — {"info", "node"} 또는 {"unresolved"}."""
        try:
            locator = self.ctx.page.locator(selector)
            count = await locator.count()
            ended = await self._selector_zero_end(count)
            if ended is not None:
                return ended
            if count != 1:
                return {"unresolved": "selector 대상이 1개가 아님"}
            info, ident = await self._iso_on_target(selector, locator.first, False, _ISOLATED_TARGET_FN,
                                                    want_backend=True)
        except Exception as exc:  # noqa: BLE001
            return self._selector_syntax_end(exc) or {"unresolved": f"격리 판독 실패: {type(exc).__name__}"}
        return {"info": info, "node": (ident[1], ident[2])} if isinstance(info, dict) else {"unresolved": "격리 판독 실패"}

    async def isolated_point_target(self, x: int, y: int) -> Optional[Dict[str, Any]]:
        """좌표 클릭이 누를 요소를 **격리 world** 에서 판정한다 (WS-67). 반환: {"name", "info"} 또는 None.

        CDP `DOM.getNodeForLocation`(includeUserAgentShadowDOM=false — input type=image·submit 의 UA
        shadow 가 아니라 그 요소로) → 응답 frameId 의 격리 world 에 `DOM.resolveNode` → 클릭을 받는
        상호작용 조상까지 올라가 판정. getNodeForLocation 은 문서 좌표라 레이아웃 뷰포트 스크롤만큼
        더한다. 맞힌 노드가 IFRAME/FRAME(OOPIF)·노드 없음·실패면 None(기존 판정만).
        """
        top = self._top_page()
        try:
            cdp = await self._gate_cdp_for(top)
            metrics = await cdp.send("Page.getLayoutMetrics")
            vp = metrics.get("cssLayoutViewport") or metrics.get("layoutViewport") or {}
            hit = await cdp.send("DOM.getNodeForLocation", {
                "x": int(x) + int(vp.get("pageX") or 0), "y": int(y) + int(vp.get("pageY") or 0),
                "includeUserAgentShadowDOM": False})
            backend = hit.get("backendNodeId")
            frame_id = str(hit.get("frameId") or "")
            if not backend or not frame_id:
                return None

            async def run(context_id: int) -> Any:
                node = await cdp.send("DOM.resolveNode",
                                      {"backendNodeId": backend, "executionContextId": context_id})
                object_id = (node.get("object") or {}).get("objectId")
                if not object_id:
                    return None
                try:
                    return await cdp.send("Runtime.callFunctionOn", {
                        "objectId": object_id, "functionDeclaration": _ISOLATED_POINT_JS.strip(),
                        "returnByValue": True})
                finally:
                    try:
                        await cdp.send("Runtime.releaseObject", {"objectId": object_id})
                    except Exception:  # noqa: BLE001 — 문서가 이미 바뀜: 무해
                        pass

            called = await self._in_gate_world(cdp, frame_id, run)
        except Exception:  # noqa: BLE001
            # 의도된 fail-safe: 격리 판정을 못 하면 기존 판정만(과잉 거부 0, 지금 동작).
            return None
        if not isinstance(called, dict) or called.get("exceptionDetails"):
            return None
        info = (called.get("result") or {}).get("value")
        if not isinstance(info, dict) or info.get("frame") or not info.get("tag"):
            return None
        return {"name": str(info.get("name") or ""), "info": info}

    # -- WS-68 R1 (#140): 기억해 저장의 문서 결속·격리 world 판독 ------------------------

    async def top_document_binding(self) -> Optional[Tuple[str, str, int, str]]:
        """최상위 문서의 결속값 (frameId, loaderId, 방문 기록 현재 항목 id, 그 항목 주소). 못 읽으면 None.

        CDP Page.getFrameTree(주 프레임 id·loaderId — 새 문서면 바뀜) + Page.getNavigationHistory 현재 항목
        (pushState 는 새 항목 id, replaceState 는 같은 항목의 주소가 바뀜). 페이지 JS 가 위조할 수 없는 값이다.
        예외는 그대로 올린다 — 부르는 쪽(saved_pages)이 판정 불가로 거부한다.
        R3: 두 값은 따로 await 하므로 그 사이 reload 되면 이전 loader + 현재 history 가 섞인다 — frame → history →
        frame 으로 읽어 앞뒤 (frameId, loaderId) 가 같을 때만 인정, 다르면 1회 다시 읽고 그래도 다르면 None.
        """
        cdp = await self._gate_cdp_for(self._top_page())

        async def frame_now() -> Dict[str, Any]:
            return ((await cdp.send("Page.getFrameTree")).get("frameTree") or {}).get("frame") or {}

        for _ in range(2):
            frame = await frame_now()
            history = await cdp.send("Page.getNavigationHistory")
            again = await frame_now()
            if (frame.get("id"), frame.get("loaderId")) == (again.get("id"), again.get("loaderId")):
                break
        else:
            return None  # 읽는 동안 문서가 계속 바뀜 — 혼합 스냅샷을 결속값으로 내지 않는다
        entries = history.get("entries") or []
        index = history.get("currentIndex")
        if not isinstance(index, int) or isinstance(index, bool) or not 0 <= index < len(entries):
            return None
        entry = entries[index] or {}
        frame_id, loader, entry_id, url = frame.get("id"), frame.get("loaderId"), entry.get("id"), entry.get("url")
        if not frame_id or not loader or not isinstance(entry_id, int) or not isinstance(url, str):
            return None
        return str(frame_id), str(loader), int(entry_id), url

    def watch_top_document_commits(self) -> Any:
        """최상위 문서 주 프레임의 새 문서 커밋 계수기(WS-68 R4) — browser.document_commits. 걸 수 없으면 None."""
        from browser.document_commits import watch_document_commits

        return watch_document_commits(self._top_page())

    async def top_document_unreachable(self) -> bool:
        """WS-85 (#171): 최상위 문서가 브라우저 오류 문서(이동 실패 — CDP frame.unreachableUrl)인가. 못 읽으면 True(보수: 격리
        판정을 더하지 않는다 — 오류 문서의 빈 본문을 차단 화면으로 새로 판정하지 않게)."""
        try:
            cdp = await self._gate_cdp_for(self._top_page())
            frame = ((await cdp.send("Page.getFrameTree")).get("frameTree") or {}).get("frame") or {}
        except Exception:  # noqa: BLE001
            return True
        return bool(frame.get("unreachableUrl"))

    async def isolated_top_evaluate(self, expression: str, expect_loader: Optional[str] = None) -> Any:
        """최상위 문서의 **격리 world** 에서 expression 을 평가해 값을 돌려준다 (WS-68 R1, B1).

        WS-67 의 게이트 CDP 세션·(frameId, loaderId) 캐시를 그대로 쓴다. 격리 world 는 DOM 은 공유하고 JS
        전역·prototype 은 원본이라 페이지가 바꾼 querySelectorAll·innerText 등이 보이지 않는다. 생성·평가
        실패와 스크립트 예외는 RuntimeError 로 올린다(부르는 쪽이 판정 불가로 거부 — fail-closed).
        R2: expect_loader(시작 결속값의 loaderId)를 주면 엄격 모드 — 그 문서가 아닌 곳의 판정(재시도 포함)은
        RuntimeError(_in_gate_world).
        """
        cdp = await self._gate_cdp_for(self._top_page())

        async def run(context_id: int) -> Any:
            return await cdp.send("Runtime.evaluate", {
                "expression": expression, "contextId": context_id, "returnByValue": True})

        res = await self._in_gate_world(cdp, "", run, expect_loader=expect_loader)
        if not isinstance(res, dict) or res.get("exceptionDetails"):
            raise RuntimeError("격리 world 평가 실패")
        return (res.get("result") or {}).get("value")

    # -- WS-85 R1 (검증 B2·B3): 게이트가 판정한 문서·노드와 실제 입력을 묶는다 ---------------------------------

    async def begin_gate_fence(self, recheck: Any) -> None:
        """이 호출의 게이트 판정 시작 — 대상 문서(최상위·대상 프레임 loaderId)를 잡고 그 뒤 문서 이동 요청을 듣는다.

        recheck(action, params) → 허용이면 True: 실행 직전 입력 노드가 게이트가 판정한 노드가 아니면(판정 때 없음·치유·
        재해석) 그 새 대상을 다시 판정하는 서버 콜백. 못 걸면 예외(부르는 쪽은 묶음 없이 — 지금 동작).
        """
        self.end_gate_fence()
        top = self._top_page()
        frames = [top.main_frame]
        if self.ctx.root_page is not None and self.ctx.page is not top.main_frame:
            frames.append(self.ctx.page)
        loaders = await self._fence_loaders()
        fence = _GateFence(top, tuple(frames), loaders, recheck)
        top.on("request", fence.on_request)
        self._fence = fence

    def arm_enter_check(self, check: Any) -> None:
        """WS-88 (#248 B4): 이 호출의 묶음에 Enter 직전 재판정 콜백을 건다(묶음이 없으면 아무것도 하지 않음)."""
        fence = self.__dict__.get("_fence")
        if fence is not None:
            fence.enter_check = check

    async def _enter_recheck(self, action: ActionType, handle: ElementHandle, params: Dict[str, Any], node: Any) -> None:
        """WS-88 (#248 B4·B5): 입력 뒤 Enter 직전 — 같은 고정 노드를 게이트가 다시 판정한다(페이지·격리 world). 위험이 입력 전
        판정보다 올라갔거나, 다시 판정한 노드가 이 노드가 아니면 Enter 를 보내지 않는다(입력은 이미 됨 — typed_without_enter).
        묶음이 없거나(가짜 페이지·승인 노드 호출) 콜백이 없으면 지금 동작 그대로."""
        fence = self._live_fence()
        if fence is None or fence.enter_check is None:
            return
        self._newline_recheck = _has_newline(params)
        try:
            ok = await fence.enter_check(action, params) is True
        except Exception:  # noqa: BLE001 — 다시 판정하지 못함: Enter 를 보내지 않는다
            ok = False
        finally:
            self._newline_recheck = False
        if not ok:
            raise _TargetRefused(self._typed_without_enter(
                action, ErrorCode.HITL_UNATTENDED_BLOCKED,
                "입력 중 칸·폼이 바뀌어 Enter 직전 다시 판정한 위험이 입력 전보다 높습니다"))
        key = ("element_id", str(handle.element_id)) if params.get("element_id") else \
            ("selector", str(params.get("selector") or ""))
        ident = await self._fence_ident(handle, params, node)
        if ident is None or fence.nodes.get(key) != ident:
            raise _TargetRefused(self._typed_without_enter(
                action, ErrorCode.TOCTOU_MISMATCH, "Enter 직전 다시 판정한 칸이 입력한 칸이 아닙니다"))

    def _typed_without_enter(self, action: ActionType, code: ErrorCode, why: str) -> ActionResult:
        result = self._result(
            success=False,
            action=action,
            retry_safe=True,
            error_code=code,
            error_message=(f"입력은 했지만 Enter 는 보내지 않았습니다({why}). 다시 관찰하세요 — 다시 Enter 하면 새 판정"
                           "(필요하면 사람 승인)을 거칩니다."),
            reobserve_required=True,
        )
        result.data["typed_without_enter"] = True
        return result

    def end_gate_fence(self) -> None:
        fence, self._fence = self.__dict__.get("_fence"), None
        if fence is not None:
            try:
                fence.top.remove_listener("request", fence.on_request)
            except Exception:  # noqa: BLE001 — 닫힌 탭: 무해
                pass

    def note_gate_node(self, key: Tuple[str, str], node: Any) -> None:
        """게이트가 그 대상(key)을 격리 world 로 판정한 노드 (frameId, backendNodeId) — 판정 못 했으면 None."""
        fence = self.__dict__.get("_fence")
        if fence is not None:
            ok = isinstance(node, (tuple, list)) and len(node) == 2 and node[1]
            fence.nodes[key] = (str(node[0]), int(node[1])) if ok else None

    def _live_fence(self) -> Optional[_GateFence]:
        """입력 전 묶음 확인을 할 호출인가 — 승인 노드(pin) 호출은 그 결속(_pin_mismatch_for)이 맡는다."""
        fence = self.__dict__.get("_fence")
        if fence is None or not fence.armed or self._current_pin() is not None:
            return None
        return fence

    def _fence_disarm(self) -> None:
        fence = self.__dict__.get("_fence")
        if fence is not None:
            fence.armed = False

    async def _fence_loaders(self) -> Tuple[Any, ...]:
        top = self._top_page()
        out: List[Any] = [(await self._frame_loader(await self._gate_cdp_for(top), ""))[1]]
        if self.ctx.root_page is not None and self.ctx.page is not getattr(top, "main_frame", None):
            world = await self._select_frame_world()
            out.append(None if world is None else (await self._frame_loader(world[0], world[1]))[1])
        return tuple(out)

    def _fence_result(self, action: ActionType, why: str) -> ActionResult:
        return self._result(
            success=False,
            action=action,
            retry_safe=True,
            error_code=ErrorCode.TOCTOU_MISMATCH,
            error_message=f"게이트가 판정한 대상과 실제 입력 대상이 달라 실행하지 않았습니다({why}). 다시 관찰하세요.",
            reobserve_required=True,
        )

    async def _fence_refusal(self, action: ActionType) -> Optional[ActionResult]:
        """게이트 판정 뒤 대상 문서가 바뀌었거나(loaderId) 이동이 시작됐으면 거부 결과, 아니면 None."""
        fence = self._live_fence()
        if fence is None:
            return None
        why = fence.tripped
        if why is None:
            try:
                now: Any = await self._fence_loaders()
            except Exception:  # noqa: BLE001 — 지금 문서를 못 읽음: 같은 문서라고 보지 않는다
                now = None
            if now != fence.loaders:
                why = "문서가 바뀜"
        return None if why is None else self._fence_result(action, why)

    @staticmethod
    def _fence_binds(action: ActionType, params: Dict[str, Any]) -> bool:
        """게이트가 격리 world 로 노드를 판정하는 경로(요소·selector 클릭, 개행·press_enter 입력) — 실행 노드를 그 노드에 묶는다."""
        if action is ActionType.CLICK:
            return bool(params.get("element_id") or params.get("selector"))
        if action is ActionType.TYPE_TEXT:
            text = str(params.get("text") or "")
            # WS-88 (#248 B5): press_enter 도 — 게이트가 그 칸을 격리 world 로 판정한다(Enter-on-field).
            return "\n" in text or "\r" in text or bool(params.get("press_enter"))
        return False

    async def _fenced_input(self, action: ActionType, handle: ElementHandle, params: Dict[str, Any]) -> None:
        """묶음 입력: 해석한 노드(고정 핸들)가 게이트가 판정한 그 노드·그 문서일 때만 그 노드로 보낸다.

        다른 노드(판정 때 없음·같은 css 복제·치유)면 그 노드를 다시 판정(recheck — 페이지·격리)해 허용이고 그 판정 노드가
        이 노드일 때만. 문서가 바뀌었으면 거부(TOCTOU, 재관찰). 입력 전 노드가 떨어지면 다시 해석한다(_bound_input 과 같은
        기한) — 다시 해석한 노드도 같은 확인을 거친다. Locator 는 대기 중 새 문서의 같은 css 노드로 넘어가므로 쓰지 않는다.
        """
        loop = asyncio.get_running_loop()
        deadline = loop.time() + _BOUND_DEADLINE_S
        progress: Dict[str, bool] = {"sent": False}
        last: Optional[BaseException] = None
        while True:
            remaining_ms = (deadline - loop.time()) * 1000
            if remaining_ms <= 0:
                raise TimeoutError(f"{int(_BOUND_DEADLINE_S * 1000)}ms 안에 입력 가능한 대상을 찾지 못했습니다: {last}")
            node = await self._locator_for(handle).element_handle(timeout=max(1, int(remaining_ms)))
            try:
                refused = await self._fence_refusal(action)
                if refused is not None:
                    raise _TargetRefused(refused)
                await self._fence_bind_node(action, handle, params, node)
                await self._send_to_target(action, handle, params, node, fixed=True, progress=progress)
                return
            except (_ManualSiteRefused, _ProtectedSaveRefused, _FixedNodeGone, _TargetRefused, _CoveredRefused):
                raise
            except Exception as exc:  # noqa: BLE001 — 입력 전 노드가 떨어졌으면 다시 해석, 아니면 원래 실패 그대로
                if progress["sent"] or await self._node_connected(node):
                    raise
                last = exc
            finally:
                self._dispose_later(node)

    async def _fence_bind_node(self, action: ActionType, handle: ElementHandle, params: Dict[str, Any],
                               node: Any) -> None:
        """입력할 노드가 게이트가 판정한 노드인가. 아니면 그 대상을 다시 판정 — 허용 + 판정 노드가 이 노드면 통과,
        아니면 _TargetRefused(TOCTOU, 재관찰)."""
        fence = self._live_fence()
        if fence is None:
            return
        element = bool(params.get("element_id"))
        key = ("element_id", str(handle.element_id)) if element else ("selector", str(params.get("selector") or ""))
        ident = await self._fence_ident(handle, params, node)
        if ident is not None and fence.nodes.get(key) == ident:
            self._fence_bound = (node, ident)  # WS-90 R1: 입력할 그 노드의 정체 — 클릭 목적 판정이 재사용
            return
        again = {k: params[k] for k in ("element_id", "selector", "text", "press_enter") if k in params}
        if element:
            again["element_id"] = handle.element_id
        try:
            allowed = await fence.recheck(action, again) is True
        except Exception:  # noqa: BLE001 — 다시 판정하지 못함: 실행하지 않는다
            allowed = False
        if allowed:
            if ident is None:
                ident = await self._fence_ident(handle, params, node)
            if ident is not None and fence.nodes.get(key) == ident:
                self._fence_bound = (node, ident)
                return
        raise _TargetRefused(self._fence_result(
            action, "바뀐 대상을 다시 판정한 결과 실행할 수 없음" if not allowed else "다시 판정한 노드가 입력할 노드가 아님"))

    async def _fence_ident(self, handle: ElementHandle, params: Dict[str, Any], node: Any) -> Optional[Tuple[str, int]]:
        """고정 노드(Playwright 핸들)와 같은 격리 world 노드의 (frameId, backendNodeId) — 게이트 판독과 같은 결속(css + 상자,
        isolated_element_info_for_gate). css 가 하나뿐이어도 상자가 있으면 그 노드 상자와 같아야 한다. 못 정하면 None."""
        element = bool(params.get("element_id"))
        css = (getattr(handle, "css_path", "") or "") if element else str(params.get("selector") or "")
        if not css:
            return None
        try:
            world = await self._select_frame_world()
            if world is None:
                return None
            cdp, frame_id, oopif = world
            if element:
                need_box = bool(getattr(handle, "is_shadow", False) and handle.name) \
                    or await self.ctx.page.locator(css).count() != 1
            else:
                need_box = False
            group = _ISO_GROUP_GATE

            async def run(context_id: int) -> Optional[int]:
                try:
                    oid = await self._iso_bind(cdp, context_id, css, node, need_box, oopif, group)
                    if not oid:
                        return None
                    if not need_box:
                        try:
                            same: Any = await self._select_same_box(cdp, oid, node, True, oopif)
                        except Exception:  # noqa: BLE001 — 그 노드 상자 없음(렌더 안 됨): css 하나뿐 결속 그대로
                            same = None
                        if same is not True and await node.bounding_box() is not None:
                            return None
                    desc = await cdp.send("DOM.describeNode", {"objectId": oid, "depth": 0})
                    self._note_option_kind(frame_id, desc.get("node"))
                    backend = (desc.get("node") or {}).get("backendNodeId")
                    return int(backend) if backend else None
                finally:
                    try:
                        await cdp.send("Runtime.releaseObjectGroup", {"objectGroup": group})
                    except Exception:  # noqa: BLE001
                        pass

            backend = await self._in_gate_world(cdp, frame_id, run)
        except Exception:  # noqa: BLE001 — 결속 불가
            return None
        return (str(frame_id), int(backend)) if backend else None

    @staticmethod
    async def _scroll_once(page: Any, delta: int) -> Tuple[bool, Optional[int]]:
        """한 번 스크롤하고 (문서 높이가 바뀌었는지(동적 로드), 실제 세로 이동 px) 를 돌려준다.

        WS-30b: 높이만 보면 스크롤이 전혀 안 되는 페이지(본문이 창보다 짧음)도 성공으로만 보였다 —
        scrollY 전후 차이를 함께 돌려준다(부호 있음, 위로는 음수). 위치를 읽지 못하면 None
        (이동 없음이라고 주장하지 않는다).
        """

        def _state(v: Any) -> Tuple[Any, Optional[int]]:
            if isinstance(v, (list, tuple)) and len(v) == 2:
                try:
                    return v[0], int(v[1])
                except (TypeError, ValueError):
                    return v[0], None
            return v, None

        before_height, before_y = _state(await page.evaluate(_SCROLL_STATE_JS))
        await page.evaluate(f"window.scrollBy(0, {delta})")
        # WS-102 (#314): 기존 150ms 유예 **안에서** 약 50·100ms 보조 위치 판독을 겹친다(일반 경로 반환을 늦추지 않음).
        # 보조 판독의 예외·취소는 회수만 한다 — 주 판독(아래)의 예외·재시도 규칙과 실패 모양은 그대로.
        samples: List[Tuple[Optional[int], Any]] = []
        sampler = asyncio.ensure_future(ActionDispatcher._scroll_grace_samples(page, samples))
        try:
            await page.wait_for_timeout(150)
            after_height, after_y = _state(await page.evaluate(_SCROLL_STATE_JS))
        finally:
            if not sampler.done():
                sampler.cancel()
            await asyncio.gather(sampler, return_exceptions=True)
        settled = True
        if after_y is not None and any(y is not None and y != after_y for y, _ in samples):
            # 유예 안에서 실제 움직임을 봤다 — 이때만 정착(100ms 안정 구간)을 더 확인한다. 상한이면 미정착.
            origin = next((o for _, o in reversed(samples) if o is not None), None)
            after_height, after_y, settled = await ActionDispatcher._scroll_settle(
                page, after_height, after_y, origin)
        moved = None if before_y is None or after_y is None else after_y - before_y
        # 정착을 확인하지 못한 위치는 완료 위치라고 보증하지 않는다 — 기존 reobserve_required 로만 알린다(새 키 없음).
        return after_height != before_height or not settled, moved

    @staticmethod
    async def _scroll_grace_samples(page: Any, out: List[Tuple[Optional[int], Any]]) -> None:
        """WS-102: 기존 150ms 유예 안의 보조 판독(약 50·100ms). (세로 위치, 문서 표지) 를 out 에 쌓는다 — 실패는 조용히 멈춘다."""
        for _ in range(2):
            await asyncio.sleep(_SCROLL_SAMPLE_S)
            try:
                _, y, origin = _scroll_doc_state(await page.evaluate(_SCROLL_DOC_STATE_JS))
            except Exception:  # noqa: BLE001 — 보조 판독 실패(문맥 소멸 등): 움직임 근거 없음(주 판독이 판정)
                return
            out.append((y, origin))

    @staticmethod
    async def _scroll_settle(page: Any, height: Any, y: int, origin: Any) -> Tuple[Any, int, bool]:
        """WS-102: 움직이는 스크롤의 정착 확인 — 50ms 폴링, 같은 위치가 100ms 이상 이어져야 정착.

        두 판독이 같다는 것만으로는 정착이 아니다(타이머·화면 갱신 사이 빈 구간). 상한은 기존 최종 판독 직후부터 단조
        deadline 1500ms — sleep 과 판독 모두 남은 예산만 쓴다. 상한·보조 판독 실패·다른 문서(유예 판독과 문서 표지가
        다름)면 그 앞 마지막 유효 위치와 미정착(False). 반환 (높이, 위치, 정착 확인)."""
        deadline = time.monotonic() + _SCROLL_SETTLE_CAP_S
        stable_since = time.monotonic()
        while True:
            left = deadline - time.monotonic()
            if left <= 0:
                return height, y, False
            await asyncio.sleep(min(_SCROLL_SETTLE_POLL_S, left))
            left = deadline - time.monotonic()
            if left <= 0:
                return height, y, False
            try:
                h2, y2, o2 = _scroll_doc_state(await asyncio.wait_for(page.evaluate(_SCROLL_DOC_STATE_JS), left))
            except Exception:  # noqa: BLE001 — 상한 도달·문맥 소멸: 마지막 유효 위치, 정착 미확인(기존 성공은 그대로)
                return height, y, False
            now = time.monotonic()
            if y2 is None or (origin is not None and o2 != origin):
                return height, y, False
            height = h2
            if y2 != y:
                y, stable_since = y2, now
            elif now - stable_since >= _SCROLL_SETTLE_STABLE_S:
                return height, y, True

    def _current_url(self) -> str:
        try:
            return self.ctx.page.url or ""
        except Exception:  # noqa: BLE001
            # 의도된 fail-safe(WS-48 점검): 닫힌·가짜 페이지는 빈 URL 로 본다.
            return ""

    def _result(
        self,
        *,
        success: bool,
        action: ActionType,
        retry_safe: bool,
        error_code: Optional[ErrorCode] = None,
        error_message: Optional[str] = None,
        data: Optional[Dict[str, Any]] = None,
        healed: bool = False,
        reobserve_required: bool = False,
        downloaded_path: Optional[str] = None,
        popup_tab_id: Optional[str] = None,
    ) -> ActionResult:
        """동결된 계약 형태로 결과를 구성한다."""
        return ActionResult(
            success=success,
            action=action,
            current_url=self._current_url(),
            snapshot_epoch=self.ctx.engine.epoch,
            tab_id=self.ctx.tab_id,
            healed=healed,
            reobserve_required=reobserve_required,
            retry_safe=retry_safe,
            downloaded_path=downloaded_path,
            popup_tab_id=popup_tab_id,
            error_code=error_code,
            error_message=error_message,
            data=data or {},
        )

    # -- 메인 진입점 ---------------------------------------------------------

    async def dispatch(
        self, action: ActionType, params: Dict[str, Any]
    ) -> ActionResult:
        """액션을 실행하고 `ActionResult`를 반환한다."""
        try:
            return await self._dispatch_action(action, params)
        finally:
            watch = self.__dict__.get("_enter_watch")
            if isinstance(watch, _NewlineWatch) and not watch.owned:
                self._enter_close()  # WS-111: 서버 없이 부른 끝 줄바꿈 입력 — 취소를 포함해 리스너를 남기지 않는다

    async def _dispatch_action(self, action: ActionType, params: Dict[str, Any]) -> ActionResult:
        started = time.perf_counter()
        self._secret_origin_refused = False  # WS-103: 이 dispatch 의 출처 결속 거부 여부(secret_resolved=false)
        # WS-30: 계약 키(trigger_element_id 등)를 디스패처 키로 맞춘다.
        params = normalize_action_params(action, params)
        refused = await self._manual_site_refusal(action, params)
        if refused is not None:
            return refused
        params, secret_resolved = self._resolve_secret(action, params)
        if action is ActionType.TYPE_TEXT and secret_resolved is not True:
            # WS-55 R2: 입력 중 민감 판정 표시(_CONCEAL_KEY)를 사본에만 붙인다 — 호출자 params(트레이스)엔 남기지 않는다.
            params = dict(params)
        if secret_resolved is True and not await self._secret_allowed_here():
            # 출처에 묶인 자격증명(BoundSecrets·origins= 저장소)을 허용되지 않은 출처의 문서에서 쓰려 함 — 값도 키 이름도
            # 입력하지 않고 실패한다(WS-103: 고정 문구 — 도메인·출처 원문을 싣지 않는다). 실제 입력 노드의 문서 출처는
            # 입력 직전에 다시 결속해 확인한다(_secret_origin_bind).
            return self._secret_origin_refusal(action, partial=False)
        self._nav_info = {}
        self._post_key_deadline = None
        self._enter_reset()
        self._opened_pages = []
        self.last_opened_pages = []
        self._related_navs = []
        self._related_nav_state = {}
        self.last_related_nav = {}
        self.last_relation_only = None
        self._input_sent = False
        self._scroll_doc_changed = False  # WS-100: 이번 scroll 이 본 주 프레임 문서 바뀜(예외 합류에서도 flag 유지)
        self._outside_modal_info = None
        self._dialogs = []
        self._install_dialog_listener()
        self.last_late_deadline = None
        # WS-97 R4: 창 결과도 호출마다 비운다 — 앞 click 의 "none" 이 이번 호출 문구(창 진입 여부)로 새지 않게.
        self._late_outcome = None
        self._late_t0 = time.monotonic()  # WS-97 B/02: 늦은 효과 창이 효과 없이 끝나면 서버 꼬리 상한의 기준(이 호출 시작)
        top_at_start = self._top_page()
        # WS-97 B/01: 액션 밖 팝업(타이머 광고 등)을 자발로 적도록 이 탭에 생성 기록을 단다(왕복 0).
        self._open_watch_for(top_at_start)
        open_at_start = not _page_closed(top_at_start)
        closed_by_exc = False
        try:
            result = await self._dispatch_inner(action, params)
        except Exception as exc:  # noqa: BLE001 - 어떤 실패도 계약 형태로 반환
            logger.exception("액션 실행 중 예외: %s", action.value)
            closed_by_exc = _is_target_closed(exc)
            result = self._result(
                success=False,
                action=action,
                retry_safe=is_retry_safe(action, FailurePhase.PRE_DISPATCH),
                error_code=ErrorCode.PAGE_CRASHED,
                error_message=f"{type(exc).__name__}: {public_error_text(exc)}",  # WS-79 B8: 호출 기록 제외
            )
        if self._scroll_doc_changed:
            # WS-100 (#282): 스크롤 중 주 프레임 문서가 바뀌었다 — 성공·실패·오류 모양은 그대로, 재관찰만 요구.
            result.reobserve_required = True
        if open_at_start and self._top_page() is top_at_start and action is not ActionType.TAB_CONTROL:
            if (not result.success and not closed_by_exc and action in _CLOSE_EFFECT_ACTIONS and self._input_sent
                    and not _page_closed(top_at_start) and self._is_popup_tab()):
                # 효과 없음으로 끝난 팝업 탭 클릭: 그 문서가 스스로 닫히는 중(window.close() 뒤 탭 닫힘은 비동기)인지 한 번
                # 본다 — 실패한 팝업 클릭에서만(성공 경로·일반 탭 왕복 0).
                closed_by_exc = await self._closing(top_at_start)
            # WS-83(B4): 이번 액션 중 이 호출의 탭이 닫혔다(팝업이 스스로 닫음 등) — 닫힌 탭에 남지 않는다.
            result = await self._after_tab_closed(action, params, result, top_at_start, closed_by_exc)
        if self.ctx.root_page is not None and action not in _TOP_RECORDER_KEEP_ACTIONS:
            # R1 BLOCKING-4: 다음 액션까지의 대기 시간을 최상위 자발 변화 기준선으로 쓴다.
            # 읽기 전용 액션(관찰·추출·스크린샷·대기)은 기준선을 끊지 않는다 — 에이전트는 보통
            # observe → click 순서라, 관찰마다 다시 시작하면 기준선이 그 사이 몇 ms 로 줄어든다.
            await self._arm_top_recorder()
        if self._top_attribution is not None:
            result.data.setdefault("top_change_attribution", self._top_attribution)
            self._top_attribution = None
        if self._nav_info:
            # WS-25: 문서 이동을 기다렸다 — 기다린 사실을 남기고, 새 문서가 떴으면
            # 이전 관찰(요소 id)은 무효이므로 재관찰을 요구한다.
            result.data.update(self._nav_info)
            if self._nav_info.get("nav_committed"):
                # current_url 은 _result() 가 settle 뒤에 이미 계산했다.
                result.reobserve_required = True
            self._nav_info = {}
        if self._opened_pages:
            self._attach_opened_tabs(result)
        if self._related_navs:
            await self._settle_related()
        self._unwatch_related()
        if self._related_navs:
            # WS-83(B6): opener 관계 탭의 문서 이동 — 탭 id 와 고정 어휘만(주소·제목 없음).
            result.data.setdefault("tabs_changed", [{"tab_id": t, "change": "navigated"} for t in self._related_navs])
        if self._dialogs:
            # WS-30 4(c): 이 액션 중 뜬 다이얼로그(종류·문구·처리 결과)를 알린다.
            result.data.setdefault("dialogs", list(self._dialogs))
        outside, self._outside_modal_info = self._outside_modal_info, None
        if outside is not None and self._input_sent:
            # WS-87(#222, 리뷰 B1): 입력을 보낸 대상이 열린 모달 밖이었다 — 거부 없이 종류 어휘 + 고정 hint 만(기존 hint 우선).
            from perception.overlay import OUTSIDE_MODAL_HINT

            result.data.setdefault("outside_modal", outside)
            result.data.setdefault("hint", OUTSIDE_MODAL_HINT)
        if (action in _OVERLAY_SIGNAL_ACTIONS and result.success
                and not any(k in result.data for k in ("nav_wait_ms", "nav_committed", "nav_timed_out", "nav_aborted"))):
            # WS-82(#158): 같은 감지기(격리 world)로 이 액션 뒤 페이지 안 모달·레이어가 새로 열렸는지 — JS 대화상자
            # (dialog_opened·data.dialogs)와 다른 키. 종류 어휘만(페이지 글자 0). 못 읽거나 새로 열린 것이 없으면 키 없음.
            # 문서 이동이 보였으면(대기 중·커밋·중단) 보지 않고, 판독은 짧은 상한 안에서만(이동 대기를 늘리지 않게).
            # WS-89(#244): press_key 면 키 뒤 판독과 같은 마감 안에서만(남은 시간이 없으면 보지 않는다).
            deadline, self._post_key_deadline = self._post_key_deadline, None
            budget = (_OVERLAY_SIGNAL_TIMEOUT_S if deadline is None
                      else min(_OVERLAY_SIGNAL_TIMEOUT_S, deadline - time.monotonic()))
            try:
                det = await asyncio.wait_for(self._overlay_detect(), budget) if budget > 0 else None
            except asyncio.TimeoutError:
                det = None
            if det is not None and det["opened"]:
                result.data.setdefault("overlay_opened", {"kinds": list(det["kinds"])})
        # R1 B2: Enter 리스너는 여기서 떼지 않는다 — call_tool 반환 직전 동기 확인(enter_tail_final)이 서버 꼬리 중의
        # 오류 이동까지 보고 뗀다(서버 없이 부르면 다음 dispatch 입구 _enter_reset 이 뗀다).
        after_enter = self.take_after_enter()
        if after_enter is not None and not result.data.get("typed_without_enter"):
            # WS-91 (#246): Enter 뒤 그 칸 상태(고정 어휘·숫자만) — 성공·실패 결과 모두. 민감 칸이면 만들지 않았다.
            result.data.setdefault("after_enter", dict(after_enter))
        result.data.setdefault(
            "latency_ms", round((time.perf_counter() - started) * 1000, 2)
        )
        if secret_resolved is not None:
            # 호출자가 치환 성공 여부를 알 수 있어야 한다. 조용히 실패하면
            # 사용자는 키 이름이 그대로 입력된 것을 눈치채지 못한다. WS-103: 입력 직전 출처 결속에서 거부·중단했으면 False.
            result.data["secret_resolved"] = (False if self.__dict__.get("_secret_origin_refused")
                                              else secret_resolved)
        if CALL_OWNER.get() is None:
            # WS-98 (#257·#259): 서버 없이 디스패처를 직접 부르는 경로(run CLI) — 디스패처 끝 동기 최종 판정. 서버 호출은
            # public return 직전에 같은 판정을 한다(서버 꼬리 중의 이동까지 — 여기서 하면 기존 서버 판정 순서가 바뀐다).
            result = self.enter_error_final(result)
            nav = self.__dict__.get("_ws98_nav")
            if nav is not None:
                result = self.unrequested_blank_final(result, nav[0], nav[1])
        return result

    async def _manual_site_refusal(self, action: ActionType, params: Dict[str, Any],
                                   frame: Any = None) -> Optional[ActionResult]:
        """WS-64 백스톱: 목록 사이트의 부작용 액션은 실행하지 않는다(서버 관문과 같은 판정·같은 오류 모양).

        서버(MCP)는 _call_tool 관문이 먼저 막고 표시·인계를 한다 — 여기는 `agent-browser run` 처럼 디스패처를 직접
        부르는 경로의 거부 전용(창·인계 없음 → available=false). frame 을 주면(R4 B2) 대상 문맥 대신 그 프레임(입력
        노드의 실제 소유 프레임)과 그 부모 사슬·최상위로 판정한다.
        """
        store = getattr(self.ctx, "manual_sites", None)
        if store is None:
            return None
        from security.manual_sites import handoff_data, manual_site_hit, refusal_message

        ctx = self.ctx if frame is None else _FrameCtx(frame, self._top_page())
        if await manual_site_hit(ctx, action, params, store) is None:
            return None
        return self._result(success=False, action=action, retry_safe=False,
                            error_code=ErrorCode.HITL_UNATTENDED_BLOCKED,
                            error_message=refusal_message(store.current()),
                            data=handoff_data(action, available=False, target=self.manual_target(params)))

    async def _manual_guard(self, action: ActionType, params: Dict[str, Any]) -> None:
        """WS-64 R1 B1: 실제 입력(포인터·키·값·파일·대화상자) **직전** 공통 관문 — dispatch 입구와 같은 판정 함수.

        입구 판정 뒤의 치유(재관찰·새 핸들 채택)·대기·이동 감지 사이에 페이지가 목록 사이트로 바뀌었을 수 있다. 목록이면
        _ManualSiteRefused(입력을 보내지 않음). 빈 목록이면 비용 없음.
        """
        refused = await self._manual_site_refusal(action, params)
        if refused is not None:
            raise _ManualSiteRefused(refused)

    def _manual_active(self) -> bool:
        """WS-64 R2 B1: 목록(또는 판정 불가 목록)이 있어 다단계 입력을 단계별로 재판정해야 하는가. 빈 목록이면 기존 경로."""
        store = getattr(self.ctx, "manual_sites", None)
        if store is None:
            return False
        try:
            return not store.current().empty
        except Exception:  # noqa: BLE001 — 목록을 못 읽음: 단계별로(관문이 판정 불가로 막는다)
            return True

    def manual_target(self, params: Dict[str, Any]) -> Optional[Dict[str, str]]:
        """인계 대상의 role·이름(관찰 핸들 — element_id 대상만). 없으면 None."""
        element_id = params.get("element_id")
        engine = getattr(self.ctx, "engine", None)
        getter = getattr(engine, "get_handle", None)
        handle = getter(element_id) if element_id and callable(getter) else None
        if handle is None:
            return None
        return {"role": str(handle.role or ""), "name": str(handle.name or "")}

    def _secret_origin_required(self) -> bool:
        """WS-103 (#317): 치환 값의 입력 출처를 확인해야 하는 해석기인가 — BoundSecrets·origins 를 가진 SecretStore.

        any_origin(명시 opt-in) 저장소는 False(예전 동작 그대로)."""
        return getattr(self.ctx.secrets, "origin_bound", False) is True

    async def _secret_allowed_here(self) -> bool:
        """지금 대상 문서(활성 frame)에서 치환된 값을 입력해도 되는가 — 입구 판정(부작용 전).

        WS-103: 주소 문자열이 아니라 그 문서의 실효 출처(격리 world ``self.origin`` — srcdoc·about:blank 는 상속,
        data:·sandbox 는 null)로 판정한다. 못 읽으면 허용하지 않는다(fail-closed). 실제 입력 노드의 소유 문서는
        입력 직전 _secret_origin_bind 가 다시 본다. origin_bound 가 없고 allowed_for 만 있는 해석기는 예전처럼 주소로.
        """
        store = self.ctx.secrets
        if self._secret_origin_required():
            try:
                origin = await self._active_doc_origin()
            except Exception:  # noqa: BLE001 — 의도된 fail-safe: 출처를 못 읽음 = 입력하지 않는다
                return False
            return bool(store.allowed_origin(origin)) if origin is not None else False
        if getattr(store, "origin_bound", None) is not None:
            return True  # any_origin(명시 opt-in) — 예전 동작
        check = getattr(store, "allowed_for", None)
        if check is None:
            return True
        try:
            url = self.ctx.page.url
        except Exception:  # noqa: BLE001
            # 의도된 fail-safe(WS-48 점검): URL 을 못 읽으면 비밀 치환을 허용하지 않는다(fail-closed).
            return False
        return bool(check(url))

    async def _active_doc_origin(self) -> Optional[str]:
        """지금 대상 문서(최상위 또는 switch_frame 한 프레임)의 실효 출처 직렬화 — 격리 world 판독. 못 정하면 None."""
        world = await self._select_frame_world()
        if world is None:
            return None
        cdp, frame_id, _ = world

        async def run(context_id: int) -> Any:
            return await cdp.send("Runtime.evaluate", {
                "expression": _SECRET_DOC_ORIGIN_EXPR, "contextId": context_id, "returnByValue": True})

        res = await self._in_gate_world(cdp, frame_id, run)
        if not isinstance(res, dict) or res.get("exceptionDetails"):
            return None
        value = (res.get("result") or {}).get("value")
        return value if isinstance(value, str) else None

    def _secret_origin_refusal(self, action: ActionType, *, partial: bool) -> ActionResult:
        """WS-103: 출처 결속 거부 결과 — 고정 문구(도메인·출처·값 원문 없음), retry_safe=false, secret_resolved=false.

        partial(이미 이 칸에 입력 호출을 하나라도 보낸 뒤의 중단): 미입력으로 단정하지 않고 재관찰을 요구한다(자동 재전송
        없음)."""
        self._secret_origin_refused = True
        result = self._result(
            success=False,
            action=action,
            retry_safe=False,
            error_code=ErrorCode.ELEMENT_NOT_INTERACTABLE,
            error_message=SECRET_ORIGIN_ABORT_MESSAGE if partial else SECRET_ORIGIN_REFUSAL_MESSAGE,
            reobserve_required=partial,
        )
        result.data["secret_resolved"] = False
        return result

    def _secret_origin_ok(self, state: Any) -> bool:
        """격리 world 판독(_SECRET_NODE_ORIGIN_FN) — 연결됨·판독 문서 소속·허용 출처일 때만 True."""
        if not isinstance(state, dict) or state.get("c") is not True or state.get("same") is not True:
            return False
        origin = state.get("o")
        return isinstance(origin, str) and bool(self.ctx.secrets.allowed_origin(origin))

    async def _secret_origin_bind(self, action: ActionType, handle: ElementHandle, target: Any,
                                  fixed: bool) -> Tuple[Any, Tuple[Any, str, int, str]]:
        """WS-103 (#317): 첫 부작용 전 — 실제 입력할 노드를 고정하고, 그 노드의 소유 문서 실효 출처를 격리 world 에서 읽어
        판정한다. 반환 (고정 노드, (CDP 세션, frameId, backendNodeId, loaderId)) — 뒤의 모든 입력 호출은 이 노드로만 보내고
        호출마다 _secret_origin_recheck 로 같은 노드·같은 문서·허용 출처인지 다시 본다.

        판정 노드는 css 후보 중 Playwright 고정 노드와 상자가 같은 격리 world 노드(_iso_on_target, need_box) — 두 상자 모두
        페이지 JS 가 바꿀 수 없다. 결속·판독 불가·불투명·불허면 _TargetRefused(입력 없음)."""
        node = target if fixed else await target.element_handle(timeout=5000)
        # 판정 노드를 상자로 결속하려면 보여야 한다(입력 호출도 기다리는 조건 — 효과 없는 대기).
        await node.wait_for_element_state("visible", timeout=5000)
        css = getattr(handle, "css_path", "") or ""
        try:
            if not css:
                raise RuntimeError("css 경로 없음")
            state, ident = await self._iso_on_target(css, node, True, _SECRET_NODE_ORIGIN_FN, want_backend=True)
            cdp, frame_id, backend, _ = ident
            _, loader = await self._frame_loader(cdp, frame_id)
        except Exception:  # noqa: BLE001 — 의도된 fail-safe: 결속·판독 불가 = 입력하지 않는다
            raise _TargetRefused(self._secret_origin_refusal(action, partial=False)) from None
        if not loader or not self._secret_origin_ok(state):
            raise _TargetRefused(self._secret_origin_refusal(action, partial=False))
        return node, (cdp, frame_id, int(backend), str(loader))

    async def _secret_origin_recheck(self, ident: Tuple[Any, str, int, str]) -> bool:
        """결속한 노드(backendNodeId)를 같은 문서(loaderId)의 격리 world 에서 다시 잡아 연결·소속·출처를 본다."""
        cdp, frame_id, backend, loader = ident
        group = _SECRET_ORIGIN_GROUP

        async def run(context_id: int) -> Any:
            try:
                found = await cdp.send("DOM.resolveNode", {"backendNodeId": backend, "executionContextId": context_id,
                                                           "objectGroup": group})
                object_id = (found.get("object") or {}).get("objectId")
                if not object_id:
                    return None
                called = await cdp.send("Runtime.callFunctionOn", {
                    "objectId": object_id, "functionDeclaration": _SECRET_NODE_ORIGIN_FN, "returnByValue": True})
                if called.get("exceptionDetails"):
                    return None
                return (called.get("result") or {}).get("value")
            finally:
                try:
                    await cdp.send("Runtime.releaseObjectGroup", {"objectGroup": group})
                except Exception:  # noqa: BLE001 — 문서가 이미 바뀜: 무해
                    pass

        try:
            state = await self._in_gate_world(cdp, frame_id, run, expect_loader=loader)
        except Exception:  # noqa: BLE001 — 의도된 fail-safe: 문서 교체·판독 불가 = 보내지 않는다
            return False
        return self._secret_origin_ok(state)

    def _resolve_secret(
        self, action: ActionType, params: Dict[str, Any]
    ) -> Tuple[Dict[str, Any], Optional[bool]]:
        """자격증명 플레이스홀더를 실제 값으로 바꾼다 (PRD 5.3).

        LLM은 키 이름만 보고, 실제 값은 여기서만 존재한다. 원본 params를
        변형하지 않고 사본을 만들어 호출자의 기록(트레이스)에는 키 이름이
        남도록 한다.

        반환값의 두 번째 요소:
            None   치환 대상 액션이 아니거나 해석기 미주입
            False  키 형식이지만 등록되지 않음 (원본 그대로 전달)
            True   치환됨
        """
        store = self.ctx.secrets
        if store is None or action is not ActionType.TYPE_TEXT:
            return params, None

        text = params.get("text")
        if not isinstance(text, str) or not text:
            return params, None

        resolution = store.resolve(text)
        if not resolution.resolved:
            # 등록되지 않은 키는 그대로 전달한다(조용한 실패 금지).
            # 다만 키 형식이었다면 호출자가 오타를 알아챌 수 있도록
            # False를 보고한다.
            looks_like_key = bool(SECRET_KEY_PATTERN.match(text))
            return params, (False if looks_like_key else None)

        # WS-55 R1 B1: 해석한 실제 값은 도구가 비밀로 아는 값이다 — 페이지가 그 값을 주소(허용 목록 키 `?sortKey=` 포함)·
        # 제목에 반사해도 응답에서 가려지게 입력 전에 레지스트리에 등록한다(값은 메모리에만, 예외 없음).
        from security.secret_registry import register_secret_values

        register_secret_values([resolution.value])
        resolved_params = dict(params)
        resolved_params["text"] = resolution.value
        # 사후조건 검증이 값을 결과에 싣지 않도록 표시한다. 사본에만 붙으므로
        # 호출자의 params(트레이스)에는 나타나지 않는다.
        resolved_params[_CONCEAL_KEY] = True
        if self._secret_origin_required():
            # WS-103: 입력 직전 실제 입력 노드 문서의 출처 결속이 필요하다(_send_to_target). 사본에만.
            resolved_params[_SECRET_ORIGIN_KEY] = True
        return resolved_params, True

    async def _dispatch_inner(
        self, action: ActionType, params: Dict[str, Any]
    ) -> ActionResult:
        # 요소를 다루지 않는 액션은 곧바로 실행한다.
        if action in _ELEMENTLESS_ACTIONS:
            return await self._execute_elementless(action, params)

        if action is ActionType.DOWNLOAD_FILE:
            checked = self._download_params(action, params)
            if isinstance(checked, ActionResult):
                return checked
            params = checked

        element_id = params.get("element_id")
        if not element_id:
            return await self._dispatch_without_element_id(action, params)

        handle = self.ctx.engine.get_handle(element_id)
        if handle is None:
            return self._result(
                success=False,
                action=action,
                retry_safe=True,
                error_code=ErrorCode.TOCTOU_MISMATCH,
                error_message=f"{element_id}는 현재 에포크에서 유효하지 않습니다.",
                reobserve_required=True,
            )

        epoch_error = self._claimed_epoch_error(action, params)
        if epoch_error is not None:
            return epoch_error
        resolved = await self._fresh_or_healed_handle(action, handle, params)
        if isinstance(resolved, ActionResult):
            return resolved
        handle, healed_flag = resolved
        return await self._run_element_action(action, handle, params, healed_flag)

    def _download_params(self, action: ActionType, params: Dict[str, Any]) -> Any:
        """download_file 의 save_dir 검사(WS-48 분해). 반환: 정규화한 params 또는 실패 결과."""
        # R1 NB-5: 상대 경로는 서버 프로세스 cwd 기준이라 호출자가 모르는 곳에 조용히 썼다
        # (검증: `reldir` → 저장소 루트, `sub/../../escape` → 정규화 없이 저장). 누르기 전에
        # 거부하고, 절대 경로는 정규화(`..`·심볼릭 링크 해소)한 경로에 저장한다.
        save_dir = str(params.get("save_dir") or "")
        if not os.path.isabs(save_dir):
            return self._result(
                success=False,
                action=action,
                retry_safe=True,  # 발송 전
                error_code=ErrorCode.DOWNLOAD_FAILED,
                error_message=(
                    f"save_dir 는 절대 경로여야 합니다: {save_dir!r} "
                    "(상대 경로는 서버 작업 폴더 기준이 되어 저장 위치를 알 수 없습니다)."
                ),
            )
        real_dir = os.path.realpath(save_dir)
        from security.approve_policy import is_protected_path

        if is_protected_path(real_dir):
            # WS-56 R2 B1: agent-browser 프로필(승인 정책 파일)·서버 상태(승인 증표) 폴더에는 쓰지 않는다 — 사이트가
            # 내려준 파일로 정책·승인을 바꾸는 통로(검증 BLOCKING-1). canonical 경로(symlink 해석 후)로 판정.
            return self._result(
                success=False,
                action=action,
                retry_safe=True,  # 발송 전
                error_code=ErrorCode.DOWNLOAD_FAILED,
                error_message=_PROTECTED_SAVE_MESSAGE,
            )
        return dict(params, save_dir=real_dir)

    async def _dispatch_without_element_id(
        self, action: ActionType, params: Dict[str, Any]
    ) -> ActionResult:
        """element_id 없는 요소 액션(WS-48 분해): 좌표 클릭·selector 클릭, 그 밖은 element_id 필요."""
        if action is ActionType.CLICK and params.get("x") is not None:
            return await self._click_coordinates(action, params)
        if action is ActionType.CLICK and params.get("selector"):
            # WS-30 추가 A: 계약이 허용하는 selector 클릭. 정확히 1개에 맞을 때만 실행한다.
            handle_or_error = await self._handle_for_selector(action, params["selector"])
            if isinstance(handle_or_error, ActionResult):
                return handle_or_error
            return await self._run_element_action(action, handle_or_error, params, False)
        return self._result(
            success=False,
            action=action,
            retry_safe=True,  # 발송 전이므로 안전
            error_code=ErrorCode.ELEMENT_NOT_FOUND,
            error_message="element_id가 필요합니다.",
        )

    def _claimed_epoch_error(self, action: ActionType, params: Dict[str, Any]) -> Optional[ActionResult]:
        """[0] 호출자가 명시한 epoch 검증(WS-48 분해). 어긋나면 실패 결과, 맞거나 없으면 None."""
        # --- [0] 호출자가 명시한 epoch 검증 --------------------------------
        # 계약상 필수 입력인데 검증하지 않으면, 클라이언트가 임의의 값을
        # 보내도 통과한다. element_id 무효화만으로 보호되므로 실제 사고로는
        # 이어지지 않지만, "필수 입력"이라는 계약이 지켜지지 않는 상태다.
        # 실측 — epoch=999, -1, 생략 모두 클릭이 성공했다.
        #
        # 관찰 시점의 epoch과 다르면 클라이언트가 오래된 스냅샷을 근거로
        # 판단하고 있다는 뜻이므로 재관찰을 요구한다.
        claimed_epoch = params.get("epoch")
        if claimed_epoch is not None:
            try:
                claimed = int(claimed_epoch)
            except (TypeError, ValueError):
                return self._result(
                    success=False,
                    action=action,
                    retry_safe=True,
                    error_code=ErrorCode.TOCTOU_MISMATCH,
                    error_message=f"epoch 값이 정수가 아닙니다: {claimed_epoch!r}",
                    reobserve_required=True,
                )
            current = self.ctx.engine.epoch
            if claimed != current:
                return self._result(
                    success=False,
                    action=action,
                    retry_safe=True,
                    error_code=ErrorCode.TOCTOU_MISMATCH,
                    error_message=(
                        f"epoch 불일치: 요청 {claimed}, 현재 {current}. "
                        "페이지가 변경되었으므로 재관찰이 필요합니다."
                    ),
                    reobserve_required=True,
                )
        return None

    async def _fresh_or_healed_handle(
        self, action: ActionType, handle: ElementHandle, params: Dict[str, Any]
    ) -> Any:
        """[1] Staleness 검증과 자가 치유(WS-48 분해). 반환: (핸들, 치유 여부) 또는 실패 결과."""
        # --- [1] dispatch 이전 Staleness 검증 -------------------------------
        staleness = await verify_staleness(
            self.ctx.page,
            handle,
            self.ctx.engine.epoch,
            expected_role=params.get("expected_role"),
            expected_name=params.get("expected_name"),
        )

        healed_flag = False
        if not staleness.fresh and self.heal_disabled:
            # 승인 증표 호출: 다른(비슷한) 요소로 바꿔 누르지 않는다.
            return self._result(
                success=False,
                action=action,
                retry_safe=True,
                error_code=staleness.error_code or ErrorCode.ELEMENT_NOT_FOUND,
                error_message=f"승인한 대상이 바뀜({staleness.detail}) — 자가 치유하지 않음",
                reobserve_required=True,
                data={"heal_disabled": True},
            )
        if not staleness.fresh and self._is_hidden_label(handle):
            # WS-81 NB4: 숨긴 체크박스 짝 라벨 — 이름 없는 라벨이 여러 행에 같은 모양이라 치유가 다른 행 라벨로 바꿔 누를 수
            # 있다. 치유하지 않고 재관찰을 요구한다.
            return self._result(
                success=False,
                action=action,
                retry_safe=True,
                error_code=staleness.error_code or ErrorCode.ELEMENT_NOT_FOUND,
                error_message=f"숨긴 체크박스의 라벨이 바뀜({staleness.detail}) — 자가 치유하지 않음. 다시 관찰하세요.",
                reobserve_required=True,
                data={"heal_disabled": True},
            )
        if not staleness.fresh and staleness.reason is StalenessReason.GROUP_CHANGED:
            # WS-62: 관찰 때 고른 묶음(달·행)이 아니다 — 같은 노드라도 다른 달을 뜻한다. 치유로 다른 묶음의 같은 이름
            # 대상을 고르지 않고 재관찰을 요구한다(액션 종류와 무관 — 읽기 액션도 다른 대상을 읽게 된다).
            # WS-62 R12(결정 B): 판정은 v1.16.0 그대로. 안내만 — '다시 관찰 → 같은 버튼을 새 id 로'. 새 id 를 싣지 않고
            # 재관찰도 하지 않는다. R17(사용자 결정 A, #136·#158): changed 는 바뀐 종류(고정 어휘)만, before/after 는 고정
            # 표식 — 페이지 글자는 data·hint·error_message 어디에도 싣지 않는다.
            from actions.group_changed import refusal_data

            group_changed, hint = refusal_data(handle.group_heading, staleness.observed_group)
            return self._result(
                success=False,
                action=action,
                retry_safe=True,
                error_code=ErrorCode.TOCTOU_MISMATCH,
                error_message=f"Staleness 검증 실패(묶음 바뀜) — 치유하지 않음: {hint}",
                reobserve_required=True,
                data={"group_changed": group_changed, "hint": hint},
            )
        if not staleness.fresh and identity_change_refused(staleness.reason, action):
            # WS-37 R1(사용자 결정 A): 부작용 액션인데 관찰한 그 자리 요소의 role/name 이
            # 바뀌었다(제자리 교체). 치유 사다리의 어느 단계로 골라도(testid 유지·비슷한
            # 이름·같은 경로) 다른 요소를 누를 수 있으므로 사다리를 돌리지 않고 재관찰을 요구한다.
            before_role = params.get("expected_role") or handle.role
            before_name = (
                params.get("expected_name")
                if params.get("expected_name") is not None
                else handle.name
            )
            return self._identity_changed_result(
                action,
                staleness.error_code or ErrorCode.TOCTOU_MISMATCH,
                f"Staleness 검증 실패({staleness.reason.value}) — 치유하지 않음",
                (before_role, before_name),
                (staleness.observed_role, staleness.observed_name),
                {},
            )
        if not staleness.fresh:
            # 부작용이 없는 시점이므로 치유가 안전하다.
            healing = await self._attempt_heal(handle, action)
            if not healing.healed or healing.candidate is None:
                fail_data: Dict[str, Any] = {"healing_attempts": healing.attempts}
                swapped = healing.identity_refused
                if swapped is not None:
                    # WS-37 R2: 앞단 가드를 지나온 사유(요소가 사라진 NODE_DETACHED)에서 사다리의
                    # 어느 단계가 role/name 이 다른 요소를 골랐다 — heal() 채택 지점이 부작용
                    # 액션이라 거부했고 누르지 않았다. (디스패처에서 EPOCH_MISMATCH 는 핸들 조회가
                    # 먼저 막아 여기 오지 않는다.) 요소를 '못 찾은' 것이 아니라 관찰과 다른 요소를
                    # 찾은 것이므로 앞단 가드와 같은 E_TOCTOU_MISMATCH 로 보고한다.
                    return self._identity_changed_result(
                        action,
                        ErrorCode.TOCTOU_MISMATCH,
                        f"Staleness 검증 실패({staleness.reason.value}) 및 자가 치유 거부",
                        (handle.role, handle.name),
                        (swapped.role, swapped.name),
                        fail_data,
                    )
                return self._result(
                    success=False,
                    action=action,
                    retry_safe=True,
                    error_code=staleness.error_code or ErrorCode.ELEMENT_NOT_FOUND,
                    error_message=f"Staleness 검증 실패({staleness.detail}) 및 자가 치유 실패",
                    reobserve_required=True,
                    data=fail_data,
                )
            new_handle = self.ctx.engine.get_handle(healing.candidate.element_id)
            if new_handle is None:
                return self._result(
                    success=False,
                    action=action,
                    retry_safe=True,
                    error_code=ErrorCode.ELEMENT_NOT_FOUND,
                    error_message="치유된 요소의 핸들을 찾을 수 없습니다.",
                    reobserve_required=True,
                )
            if getattr(handle, "group_path", None):
                # WS-62 R1 R2: 채택한 핸들은 원래 선택 근거(구분 조상·지문)를 잇는다 — 치유 후보 거르기가 이 근거로
                # 골랐으므로 같은 값이며, 반환한 id 를 다시 써도 달이 바뀌면 거부된다.
                new_handle.group_path, new_handle.group_heading = handle.group_path, handle.group_heading
            self._inherit_panel_entry(handle, new_handle)  # WS-82: 패널 표제 확인도 잇는다
            handle = new_handle
            healed_flag = True
        if await self._panel_heading_changed(handle):
            # WS-82(#157, 사용자 결정 D2=A): 기준 확인(v1.16.0 원문)은 통과했지만 관찰 때 이 날짜가 든 패널의 표제 첫 조각이
            # 바뀌었다(표제만 바뀐 같은 배치의 달) — 기준에 거부를 더하기만 한다.
            return self._panel_heading_refusal(action)
        return handle, healed_flag

    async def _handle_for_selector(self, action: ActionType, selector: str) -> Any:
        """selector 로 대상 요소 핸들을 만든다. 0개·여러 개면 실패 결과를 돌려준다."""
        try:
            count = await self.ctx.page.locator(selector).count()
        except Exception as exc:  # noqa: BLE001 — 원문은 싣지 않는다
            return self._selector_absent(
                SELECTOR_SYNTAX_MESSAGE if _selector_parse_error(exc) else SELECTOR_UNREAD_MESSAGE)
        if count == 0:
            return self._selector_absent(SELECTOR_NONE_MESSAGE)
        if count > 1:
            # WS-39: 게이트(사전 승인 click:* 등)를 지나와도 모호하면 누르지 않는다 — 게이트의 모호함
            # 오류와 같은 모양(ambiguous_target·재관찰)으로 알린다.
            target = await self.describe_selector_target(selector)
            amb = target.get("ambiguous") or {}
            data: Dict[str, Any] = {"match_count": count}
            if amb.get("infos"):
                data["ambiguous_target"] = ambiguous_target_view(count, amb["infos"])
            return self._result(
                success=False, action=action, retry_safe=True,
                error_code=ErrorCode.ELEMENT_NOT_FOUND,
                error_message=ambiguous_message(count),
                reobserve_required=True,
                data=data,
            )
        target = await self.describe_selector_target(selector)
        if "absent" in target or "moved" in target:
            return target.get("absent") or self._selector_absent(SELECTOR_NONE_MESSAGE)
        return ElementHandle(
            element_id=f"selector:{selector}",
            epoch=self.ctx.engine.epoch,
            role="",
            name=str(target.get("name") or ""),
            css_path=selector,
            is_shadow=False,
        )

    async def _capture_root(self, *, mark_start: bool = False) -> Any:
        """프레임 안이면 최상위 문서 상태도 캡처한다(WS-30 4(b)). 최상위면 None.

        mark_start=True(액션 직전)면 최상위 변화 기록기의 액션 시작 시각도 찍는다(R1 BLOCKING-4).
        """
        root = self.ctx.root_page
        if root is None:
            return None
        try:
            state = await self._capture_state(root)
        except Exception as exc:  # noqa: BLE001 — 문서 교체 중 등
            logger.debug("최상위 상태 캡처 실패 — 최상위 효과 판정 없이 진행 (%s)", type(exc).__name__)  # WS-48: 흐름 불변, 진단용
            return None
        if mark_start:
            self._top_start = None
            self._top_attribution = None
            try:
                started = await root.evaluate(_TOP_RECORDER_START_JS)
                if started is None:
                    # 기록기가 없다(새 문서 등) — 지금 붙인다. 기준선 없이 사후 창만으로 판정한다.
                    await root.evaluate(_TOP_RECORDER_ARM_JS)
                self._top_start = started
            except Exception:  # noqa: BLE001
                # 의도된 fail-safe(WS-48 점검): 기록기 장착 실패 = 기준선 없이 사후 창만으로 판정한다(위 주석과 같은 경로).
                pass
        return state

    async def _arm_top_recorder(self) -> None:
        """프레임 컨텍스트면 최상위 변화 기록을 새로 시작한다(액션 사이 대기 = 자발 변화 기준선)."""
        root = self.ctx.root_page
        if root is None:
            return
        try:
            await root.evaluate(_TOP_RECORDER_ARM_JS)
        except Exception:  # noqa: BLE001 — 문서 교체 중·가짜 페이지
            pass

    @staticmethod
    def _top_effect_signals(root_before: Any, root_after: Any, weak_ok: bool) -> List[str]:
        """최상위 문서 전후 비교의 효과 신호(top:…).

        강한 신호(url_changed·new_tab)는 그대로 인정한다. 약한 신호(text_changed·dom_delta)는
        weak_ok 일 때만 — 최상위가 스스로 바뀌는 문서(시계·광고 로테이션)에서는 액션 효과라는
        근거가 있어야 한다(R1 BLOCKING-4, `_top_change_attributable`). focus_moved 는 도달
        신호라 싣지 않는다.
        """
        if root_before is None or root_after is None:
            return []
        top = verify_post_condition(root_before, root_after)
        if not top.satisfied:
            return []
        effect = [s for s in top.signals if not s.startswith("focus_moved")]
        if any(s.startswith(_TOP_STRONG_SIGNALS) for s in effect) or weak_ok:
            return [f"top:{s}" for s in effect]
        return []

    def _effect_beyond_target(
        self, root_before: Any, root_after: Any, weak_ok: bool = False
    ) -> List[str]:
        """대상 문서 밖의 효과 신호: 최상위 문서 변화(프레임 안 액션)·다이얼로그."""
        extra = self._top_effect_signals(root_before, root_after, weak_ok)
        extra.extend(self._dialog_signals())
        return extra

    async def _top_change_attributable(self, root_before: Any, root_after: Any) -> bool:
        """최상위의 약한 변화(text/dom)가 이 액션의 효과인가 (R1 BLOCKING-4).

        기록기(MutationObserver)로 노드별 변화 시각을 본다. 액션 창(시작~지금)에 바뀐 노드 중
        기준선(직전 액션 뒤 대기 시간)이나 사후 창(TOP_SPONTANEOUS_WINDOW_MS)에서도 바뀐 노드는
        자발 변화다. 액션 창에서만 바뀐 노드가 하나라도 있어야 효과로 인정한다. 사후 창은
        기준선이 창보다 짧을 때만 기다린다. 기록을 못 읽거나 넘치면 인정하지 않는다(판정 불가 →
        효과 없음).
        """
        effect = self._top_effect_signals(root_before, root_after, weak_ok=True)
        if not effect:
            return False
        root = self.ctx.root_page
        try:
            end = await root.evaluate("performance.now()")
            args = {"start": self._top_start, "end": end}
            read = await root.evaluate(_TOP_RECORDER_READ_JS, args)
            if (
                isinstance(read, dict)
                and int(read.get("effect") or 0) > 0
                and int(read.get("baseline_ms") or 0) < TOP_SPONTANEOUS_WINDOW_MS
            ):
                # 기준선(액션 사이 대기)이 관찰 창보다 짧다 — 그 주기보다 느린 자발 변화를 기준선이
                # 못 봤을 수 있으니 사후 창만큼 더 본다. 기준선이 충분히 길면(에이전트가 생각한
                # 시간) 그 안에 한 번도 안 바뀐 노드는 주기 ≤ 창인 자발 변화가 아니다 — 대기 없음.
                await root.wait_for_timeout(TOP_SPONTANEOUS_WINDOW_MS)
                read = await root.evaluate(_TOP_RECORDER_READ_JS, args)
        except Exception as exc:  # noqa: BLE001
            logger.debug("최상위 변화 귀속 판정 실패 — 귀속 안 됨(False)으로 진행 (%s)", type(exc).__name__)  # WS-48: 흐름 불변, 진단용
            return False
        self._top_attribution = read if isinstance(read, dict) else None
        if not isinstance(read, dict) or read.get("overflow"):
            return False
        return int(read.get("effect") or 0) > 0

    def _with_outside_effects(
        self,
        action: ActionType,
        params: Dict[str, Any],
        post: PostConditionResult,
        root_before: Any,
        root_after: Any,
        top_weak_ok: bool = False,
    ) -> PostConditionResult:
        """대상 문서 스냅샷 밖에서 일어난 효과를 반영한다 (WS-30 항목 4).

        판정을 느슨하게 하는 게 아니라 놓치던 신호를 보는 것이다:
        * 새 메인 문서가 커밋됨(nav_committed) — 4(a): press_enter 로 폼이 새 문서로 가면
          입력값 비교는 **새 문서의** 같은 경로 요소를 읽어 항상 틀렸다.
        * 프레임 안 액션이 최상위 문서를 바꿈 — 4(b): capture_state 가 프레임 문서만 봤다.
        * 네이티브 다이얼로그가 뜸 — 4(c): 다이얼로그는 DOM 을 바꾸지 않는다.
        기대 상태값(입력값·checked)이 있는 액션은 문서 이동만 효과로 인정한다 — 값이 안
        들어갔는데 다른 변화로 성공이라 하지 않게.
        """
        dialog_signals = self._dialog_signals()
        if post.satisfied:
            if dialog_signals:
                post.signals = post.signals + dialog_signals
            return post
        extra: List[str] = []
        if self._nav_info.get("nav_committed"):
            extra.append(f"navigated: {self._current_url()}")
        if not _has_expected_state(action, params):
            extra.extend(self._effect_beyond_target(root_before, root_after, top_weak_ok))
            # WS-83(B6·D3): opener 관계 탭(이 탭이 연 팝업·이 탭의 opener)의 문서 이동 — 같은 작업 공간의 다른 탭은 아님.
            related = self._related_signals()
            if related and not extra:
                # R2: 성공 근거가 관계 탭 이동뿐 — 그 탭이 오류 문서로 끝나면 서버가 이 detail 로 기준 판정을 되살린다.
                self.last_relation_only = post.detail
            extra.extend(related)
        elif dialog_signals and extra:
            extra.extend(dialog_signals)
        if not extra:
            return post
        return PostConditionResult(satisfied=True, signals=list(post.signals) + extra)

    async def _run_element_action(
        self,
        action: ActionType,
        handle: ElementHandle,
        params: Dict[str, Any],
        healed_flag: bool,
    ) -> ActionResult:
        """[2] 이벤트 발송 → [3] 사후조건 검증."""
        pin = self._current_pin()
        if pin is not None:
            # WS-56 R1 B1: 사람이 승인한 그 노드가 아니면(같은 이름·id·css 의 새 노드 포함) 누르지 않는다.
            mismatch = await self._pin_mismatch(pin, self._locator_for(handle))
            if mismatch is not None:
                return self._result(
                    success=False,
                    action=action,
                    retry_safe=True,  # 발송 전
                    error_code=ErrorCode.TOCTOU_MISMATCH,
                    error_message=f"승인한 대상이 바뀌어 실행하지 않았습니다({mismatch}). 다시 관찰하세요.",
                    reobserve_required=True,
                )
        sent = await self._send_element_event(action, handle, params, healed_flag)
        if isinstance(sent, ActionResult):
            return sent
        before, root_before, popups, _on_popup = sent
        typed = await self._newline_verdict(action, handle, params, healed_flag)
        if typed is not None:
            self._off_popup(_on_popup)
            self._opened_pages = list(popups)
            return typed
        observed = await self._observe_element_effect(
            action, handle, healed_flag, before, root_before, popups, _on_popup
        )
        if isinstance(observed, ActionResult):
            return observed
        after, root_after = observed

        # 다운로드는 파일 저장 자체가 효과다 — 페이지는 바뀌지 않는다.
        downloaded = params.pop("_downloaded_path", None)
        if downloaded:
            return self._result(
                success=True,
                action=action,
                retry_safe=is_retry_safe(action, FailurePhase.POST_DISPATCH),
                healed=healed_flag,
                downloaded_path=downloaded,
                data=_with_click_point({
                    "signals": [f"file_saved: {downloaded}"],
                    "element_id": handle.element_id,
                }),
            )

        post = await self._element_post_condition(
            action, handle, params, before, after, root_before, root_after
        )
        # WS-80: select_option 의 사후 확인(고른 option == 해석한 option)은 기대 상태 충족이다 — 이미 고른 값을 다시 골라
        # 페이지가 바뀌지 않아도 성공(재시도하지 않는다).
        confirmed = bool(params.pop(_SELECT_CONFIRMED_KEY, False))
        again = params.pop(_SELECT_AGAIN_KEY, None)
        if again is not None:
            kept = await self._select_again_kept(handle, again, post.satisfied)
            if kept is False:
                return self._select_mismatch(action, healed_flag)
            confirmed = confirmed or kept is True
        # WS-81: 짝 라벨 check_box 의 격리 world 확인(기대값이면 성공 — 이미 그 상태 포함, 다르면 재시도 없이 실패)과
        # click 의 전후 변화(토글 효과 — 성공 + data.hidden_control).
        hidden_ok = params.pop(_HIDDEN_CONFIRMED_KEY, None)
        toggled = params.pop(_HIDDEN_CLICK_KEY, None)
        if hidden_ok is False:
            from perception.hidden_controls import MISMATCH_MESSAGE

            return self._result(
                success=False,
                action=action,
                retry_safe=is_retry_safe(action, FailurePhase.POST_DISPATCH),
                error_code=ErrorCode.TIMEOUT,
                error_message=MISMATCH_MESSAGE,
                reobserve_required=True,
                healed=healed_flag,
            )

        if action is ActionType.CLICK and post.satisfied and not (confirmed or hidden_ok or toggled) \
                and await self._option_unchanged(post):
            # WS-102 (#315): 누른 ARIA option 의 선택이 확실히 그대로(목록만 닫힘) — 재클릭 없이 기존 즉시 no-effect 모양.
            # 판독 불가·대응 불명(unknown)·이동은 여기 오지 않는다(기존 판정 그대로).
            return self._result(
                success=False,
                action=action,
                retry_safe=is_retry_safe(action, FailurePhase.POST_DISPATCH),
                error_code=ErrorCode.TIMEOUT,
                error_message=click_unsatisfied_message(_NO_EFFECT_DETAIL, window_entered=False),
                reobserve_required=True,
                healed=healed_flag,
            )
        if post.satisfied or confirmed or hidden_ok or toggled:
            signals = post.signals
            if hidden_ok and not signals:
                # R1 NB: 격리 world 로 확인한 기대 상태를 기존 check_box 신호 어휘로 남긴다(레시피 기록 — 이미 그 상태인
                # 무입력 성공도 기존 check_box 규칙처럼 checked_applied).
                expected_checked = bool(params.get("checked", True))
                signals = [f"checked_applied: {expected_checked}"]
            out = {"signals": signals, "element_id": handle.element_id}
            if toggled:
                from perception.hidden_controls import CLICK_KEY

                out[CLICK_KEY] = toggled
            return self._result(
                success=True,
                action=action,
                retry_safe=is_retry_safe(action, FailurePhase.POST_DISPATCH),
                healed=healed_flag,
                data=_with_click_point(out),
            )

        return await self._retry_unsatisfied(action, handle, params, healed_flag, before, post)

    async def _select_again_kept(self, handle: ElementHandle, again: Dict[str, Any], changed: bool) -> Optional[bool]:
        """WS-111 (#283): 이미 선택된 순번을 다시 고른 뒤(정착 뒤 한 번) 그 선택이 그대로인가 — True 그대로, False 다른
        선택으로 바뀜(다시 보내지 않는다), None 모름(문서·대상 바뀜·판독 실패 — 기존 사후조건 판정).

        changed(기존 신호로 이미 성공)면 그 순번이 계속 선택돼 있는 한(값·라벨만 바뀜) 기존 판정에 맡긴다."""
        from perception.select_options import CONFIRM_FN

        check = await self._select_eval(CONFIRM_FN, again, handle, self._locator_for(handle), False)
        if not isinstance(check, dict):
            return None
        if check.get("verdict") == "match":
            return True
        return None if changed and check.get("kept") else False

    def _select_mismatch(self, action: ActionType, healed: bool = False) -> ActionResult:
        """고른 선택지가 해석한 선택지가 아님(WS-80) — 재관찰."""
        from perception.select_options import MISMATCH_MESSAGE

        return self._result(
            success=False, action=action, retry_safe=True, error_code=ErrorCode.TOCTOU_MISMATCH,
            error_message=MISMATCH_MESSAGE, reobserve_required=True, healed=healed)

    async def _send_element_event(
        self, action: ActionType, handle: ElementHandle, params: Dict[str, Any], healed_flag: bool
    ) -> Any:
        """[2] 이벤트 발송(WS-48 분해). 반환: (전 상태, 최상위 전 상태, 팝업 목록, 팝업 리스너) 또는 실패 결과."""
        # --- [2] 이벤트 발송 -------------------------------------------------
        _CLICK_POINT.set(None)
        self._clicked_node = None  # WS-90 R1: 이 발송이 실제로 누른 노드의 정체(클릭 직전에 잡는다)
        self._option_pre = None  # WS-102: 이 발송이 누른 ARIA option 의 클릭 전 상태(격리 world 보관 표지)
        self._fence_bound = None
        before = await self._capture_state(self.ctx.page, handle)
        root_before = await self._capture_root(mark_start=True)
        self._late_outcome = None
        # 새 탭은 클릭이 반환된 뒤 20~50ms 늦게 생긴다(실측, s11_popup). 전후 탭 수를
        # 스냅샷으로 비교하면 타이밍에 따라 놓치므로 popup 이벤트를 직접 듣는다.
        popups: List[Any] = []

        def _on_popup(p: Any) -> None:
            popups.append(p)

        # 프레임 안이어도 팝업·문서 이동은 최상위 Page 의 이벤트다(Frame 에는 .on 이 없어
        # 조용히 빠졌다 — WS-30 4(b) 원인의 하나).
        top_page = self._top_page()
        try:
            top_page.on("popup", _on_popup)
        except Exception:  # noqa: BLE001 — 가짜 페이지
            pass
        # WS-97 B/01·B/04: 이 액션 동안의 팝업 생성은 액션 몫(자발 아님). click 은 opener 세션 Page.windowOpen 도 듣는다
        # (첫 응답이 늦은 새 탭 — popup 이벤트는 그 응답 뒤에 온다). 세션은 탭마다 한 번 만든다(그 뒤 왕복 0).
        ow = self._open_watch_for(top_page, create=False)
        self._late_open_watch = ow
        if ow is not None:
            ow.in_action += 1
            ow.action_opens = 0
            self._late_open_armed = True
            if action is ActionType.CLICK:
                await self._ensure_open_session(ow)
        # WS-83(B6): opener 관계 탭의 문서 이동(이름 있는 창 재사용·팝업이 opener 를 바꿈)도 액션 전에 듣는다.
        self._watch_related()
        # WS-25: 문서 요청 감지는 액션 **전에** 붙여야 즉시 시작되는 요청도 잡는다.
        frame_ctx = self.ctx.page if self.ctx.root_page is not None else None
        watch = (
            (_NavWatch(top_page, frame=frame_ctx) if frame_ctx is not None else _NavWatch(top_page))
            if self.ctx.nav_settle and _may_navigate(action, params)
            else None
        )
        if action in _OUTSIDE_MODAL_ACTIONS:
            self._outside_modal_info = await self._outside_modal(handle)
        try:
            await self._execute_element_action(action, handle, params)
        except _ManualSiteRefused as exc:
            # WS-64 R1 B1: 입력 직전 재판정에서 목록 사이트 — 아무 입력도 보내지 않았다.
            self._off_popup(_on_popup)
            if watch is not None:
                watch.close()
            return exc.result
        except _TargetRefused as exc:
            # WS-64 R4 B1: 같은 문서 재해석 대상이 관찰한 요소가 아님(기존 신원 검사) — 아무 입력도 보내지 않았다.
            self._off_popup(_on_popup)
            if watch is not None:
                watch.close()
            return exc.result
        except _FixedNodeGone:
            # WS-64 R3 B1: 관문을 통과한 문서의 고정 노드가 입력 중 떨어졌다 — 새 문서 노드에는 보내지 않았다.
            self._off_popup(_on_popup)
            if watch is not None:
                watch.close()
            return self._fixed_node_gone(action, healed_flag)
        except _CoveredRefused as exc:
            # WS-79: 누를 자리가 모두 덮임 — 입력을 보내지 않았다(고정 문구, Playwright 원문 없음).
            self._off_popup(_on_popup)
            if watch is not None:
                watch.close()
            return self._covered_result(action, exc, healed_flag)
        except _ProtectedSaveRefused as exc:
            # WS-56 R2 B1: 다운로드는 시작됐지만 보호 폴더라 저장하지 않았다(파일 쓰기 없음).
            self._off_popup(_on_popup)
            if watch is not None:
                watch.close()
            return self._result(
                success=False,
                action=action,
                retry_safe=False,  # 다운로드 요청은 이미 나갔다
                error_code=ErrorCode.DOWNLOAD_FAILED,
                error_message=str(exc),
                healed=healed_flag,
            )
        except Exception as exc:  # noqa: BLE001
            # 발송 자체가 실패했으므로 부작용이 없다 -> 재시도 안전
            self._off_popup(_on_popup)
            if watch is not None:
                watch.close()
            if _is_target_closed(exc) and await self._closed_soon(top_page) and self._return_tab() is not None:
                # WS-83(B4): 클릭 처리 중에 그 탭이 닫혔다(onclick 의 window.close() 가 입력 응답보다 먼저 탭을 닫음 — 부하 시
                # 실측). 입력이 처리되는 중 닫힌 것이라 '보내지 않음'이 아니다 — dispatch 가 닫힘 복귀·효과로 정리한다.
                self._input_sent = True
                raise
            return self._result(
                success=False,
                action=action,
                retry_safe=True,
                error_code=ErrorCode.ELEMENT_NOT_INTERACTABLE,
                error_message=f"이벤트 발송 실패: {public_error_text(exc)}",
                healed=healed_flag,
            )
        self._input_sent = True
        self._fence_disarm()  # WS-85 R1: 게이트 묶음은 첫 입력 동작까지(그 뒤 사후 재시도는 이 묶음 밖)
        if watch is not None:
            self._nav_info = await watch.settle()
        return before, root_before, popups, _on_popup

    def _covered_result(self, action: ActionType, exc: "_CoveredRefused", healed_flag: bool) -> ActionResult:
        """WS-79: 누를 자리가 모두 덮임 — 기존 코드(E_ELEMENT_NOT_INTERACTABLE), 입력 없음(retry_safe), 고정 문구 + covered_by."""
        return self._result(
            success=False,
            action=action,
            retry_safe=True,
            error_code=ErrorCode.ELEMENT_NOT_INTERACTABLE,
            error_message=COVERED_MESSAGE,
            healed=healed_flag,
            data={"covered_by": exc.covered_by},
        )

    def _fixed_node_gone(self, action: ActionType, healed_flag: bool) -> ActionResult:
        """R3 B1: 고정 노드가 떨어짐 — 기존 '대상 바뀜' 계열(E_TOCTOU_MISMATCH·재관찰), 새 오류 코드 없음."""
        return self._result(
            success=False,
            action=action,
            retry_safe=True,  # 새 문서에는 아무것도 보내지 않았다
            error_code=ErrorCode.TOCTOU_MISMATCH,
            error_message=_FIXED_NODE_GONE_MESSAGE,
            reobserve_required=True,
            healed=healed_flag,
        )

    async def _observe_element_effect(
        self,
        action: ActionType,
        handle: ElementHandle,
        healed_flag: bool,
        before: Any,
        root_before: Any,
        popups: List[Any],
        _on_popup: Any,
    ) -> Any:
        """[3] 사후 상태 읽기·늦은 효과 유예·팝업 반영(WS-48 분해). 반환: (후 상태, 최상위 후 상태) 또는 결과."""
        # --- [3] 사후조건 검증 ------------------------------------------------
        try:
            after = await self._post_capture(action, handle)
        except Exception as exc:  # noqa: BLE001
            if not (isinstance(exc, _EnterNavigated) or self._nav_info):
                raise
            # 상한을 넘겨 진행했는데 그 사이 문서가 바뀌는 중 — 이동 자체가 효과다(WS-91 F2: Enter 뒤 문서 요청을 봄).
            self._off_popup(_on_popup)
            return self._result(
                success=True,
                action=action,
                retry_safe=is_retry_safe(action, FailurePhase.POST_DISPATCH),
                healed=healed_flag,
                reobserve_required=True,
                data=_with_click_point({"signals": ["navigation_started"], "element_id": handle.element_id}),
            )
        root_after = await self._capture_root() if root_before is not None else None
        if not popups and action is ActionType.CLICK and not self._nav_info.get("nav_committed") \
                and not self.__dict__.get("_related_navs"):
            # 효과가 전혀 없을 때만 짧게 더 기다렸다가 **다시 본다**. 실제 사이트는
            # 클릭 → 요청 → 렌더링으로 효과가 늦게 뜨고, 새 탭도 20~50ms 늦게
            # 생긴다. 기다리기만 하고 다시 보지 않으면 늦은 효과를 놓친다.
            # 효과가 이미 있으면 기다리지 않는다(정상 경로 지연 0).
            # 최상위의 약한 변화(text/dom)도 여기서는 "무언가 있음"으로 본다 — 그 경우 아래의
            # 자발 변화 관찰 창(TOP_SPONTANEOUS_WINDOW_MS)이 이 유예 대기를 겸한다(이중 대기 방지).
            if not verify_post_condition(before, after).satisfied and not (
                self._effect_beyond_target(root_before, root_after, weak_ok=True)
            ):
                # WS-97 (#280): 한 번(150ms)이 아니라 LATE_EFFECT_WINDOW_MS 동안 150ms 주기로 다시 본다 — 효과 0 일 때만.
                after, root_after = await self._late_effect_window(
                    handle, before, after, root_before, root_after, popups
                )
        self._off_popup(_on_popup)
        # WS-26b: 이 액션이 연 새 탭 — dispatch() 가 코어 탭 id 로 바꿔 data 에 싣는다.
        self._opened_pages = list(popups)
        if popups:
            # 팝업 이벤트가 곧 증거다. 스냅샷 탭 수가 아직 안 늘었어도 반영한다.
            before.page_count = before.page_count or 1
            after.page_count = max(after.page_count, before.page_count + len(popups))
        return after, root_after

    # -- WS-97 R2 (검증 B1): 창 안 판독은 페이지가 위조할 수 없는 브라우저 쪽 정보만 -----------------------------------------

    @staticmethod
    async def _late_frame(cdp: Any, frame_id: str) -> Optional[Dict[str, Any]]:
        """그 프레임의 지금 문서(CDP Page.getFrameTree): 주소(조각 포함)·loaderId·오류 문서(unreachableUrl) 여부.

        frame_id 가 빈 값이면 그 세션의 최상위 프레임. 못 찾음·loaderId 없음은 None. 주 world 의 location·
        performance.timeOrigin 을 읽지 않는다 — 문서 교체는 loaderId 변화로만 본다."""
        tree = (await cdp.send("Page.getFrameTree")).get("frameTree") or {}
        stack = [tree]
        while stack:
            node = stack.pop()
            frame = node.get("frame") or {}
            if (not frame_id and node is tree) or (frame_id and frame.get("id") == frame_id):
                loader = frame.get("loaderId")
                if not loader:
                    return None
                return {"url": str(frame.get("url") or "") + str(frame.get("urlFragment") or ""),
                        "loader": str(loader), "error": bool(frame.get("unreachableUrl"))}
            stack.extend(node.get("childFrames") or [])
        return None

    @staticmethod
    async def _late_history(cdp: Any) -> Optional[Tuple[int, int, str]]:
        """탭의 세션 이력(CDP Page.getNavigationHistory): (항목 수, 지금 위치, 지금 항목 주소). 못 읽으면 None.
        history.length(주 world getter)를 읽지 않는다 — replaceState 는 항목·위치가 늘지 않는다."""
        h = await cdp.send("Page.getNavigationHistory")
        entries = h.get("entries") or []
        try:
            idx = int(h.get("currentIndex", -1))
        except (TypeError, ValueError):
            return None
        if not entries or not 0 <= idx < len(entries):
            return None
        return len(entries), idx, str((entries[idx] or {}).get("url") or "")

    async def _late_doc_evidence(self, cdp: Any, frame_id: str, base: Dict[str, Any], ref: str, frame_obj: Any,
                                 statuses: "_LateDocStatus", nav_status: Optional[int], top_cdp: Any,
                                 hist0: Optional[Tuple[int, int, str]], top_level: bool, within: Any) -> str:
        """창 안 문서 근거(v3 ①·④) — 신호 문자열(기존 어휘) 또는 "". 판독은 모두 CDP(브라우저 쪽).

        ① 새 문서(loaderId 가 창 시작과 다름)가 정상 문서(오류 문서·about: 아님)이고 클릭 전 주소와 다르며, 그 프레임의 마지막
           문서 응답 status 를 봤고 < 400(R2 B3 — 404·500 오류 결과 문서 제외, 응답을 못 봤으면 근거 아님).
        ④ 같은 문서(loaderId 같음)에서 주소가 바뀌고(조각만 다른 것 제외) 세션 이력의 지금 위치가 창 시작보다 늘었을 때
           (pushState — replaceState·해시 제외). 최상위면 지금 이력 항목 주소도 그 주소여야 한다."""
        doc = await within(self._late_frame(cdp, frame_id))
        if doc is None:
            return ""
        url = doc["url"]
        if doc["error"] or not _late_normal_doc(url) or _normalize_url(url) == _normalize_url(ref):
            return ""
        if doc["loader"] != base["loader"]:
            if not statuses.ok(frame_obj) or (nav_status is not None and nav_status >= 400):
                return ""
            return f"url_changed: {ref} -> {url}"
        if _late_same_but_fragment(url, ref) or _normalize_url(url) == _normalize_url(base["url"]) \
                or hist0 is None or top_cdp is None:
            return ""
        hist = await within(self._late_history(top_cdp))
        if hist is None or hist[1] <= hist0[1]:
            return ""
        if top_level and not _late_same_but_fragment(hist[2], url):
            return ""
        return f"url_changed: {ref} -> {url}"

    async def _late_effect_window(
        self,
        handle: ElementHandle,
        before: Any,
        after: Any,
        root_before: Any,
        root_after: Any,
        popups: List[Any],
    ) -> Tuple[Any, Any]:
        """WS-97 v3 (#280): 효과가 전혀 없는 click 뒤 LATE_EFFECT_WINDOW_MS 동안 POPUP_GRACE_MS 주기로 다시 본다.

        이 클릭이 일으켰다고 확실한 강한 근거만 성공으로 인정한다(모두 대상 탭 기준, fail-closed). R2(검증 B1): 판독은 모두
        페이지가 위조할 수 없는 브라우저 쪽 정보 — CDP Page.getFrameTree(loaderId·주소·unreachableUrl)·Page.getNavigationHistory,
        문서 응답 status 는 response 이벤트. R3(사용자 결정 A): 대상 요소 상태는 창 안에서 읽지 않는다(근거·신호·스냅샷 모두).
          ① 대상 문서(프레임 안이면 최상위도)가 정상 문서로 커밋됨 — loaderId 바뀜, 오류 문서·about:·같은 주소 재요청 제외,
             그 문서 응답 status < 400(R2 B3). nav_settle 이면 _NavWatch 가 남은 창 시간만 기다린다(창 + settle ≤ 창).
          ② 이 클릭이 연 새 탭 — 대상 탭의 popup 이벤트 또는 opener 세션 Page.windowOpen(첫 응답이 늦은 탭, B/04). 그 탭이
             액션 밖에서 popup 을 연 적이 있으면(자발 popup, B/01) 창 안 popup 은 근거가 아니다.
          ③ 같은 문서 주소 변화 + 세션 이력 위치 증가(pushState) — replaceState·해시 갱신 제외(B/05).
        비근거: 글자·노드 변화, 대상 요소 상태(aria-expanded·aria-pressed·checked·value·class — R3), 다이얼로그, 관계 탭, 다른 탭,
        포커스. 다른 출처 iframe 등 판독 불가 = 근거 없음.
        관계 탭 감시는 창 시작에 뗀다. 첫 주기(기존 유예와 같은 150ms 뒤)에 WS-90 목적 신호(클릭한 그 노드의 포커스·선택)가
        있으면 창을 끝내고 기존 판정으로 넘긴다(근거가 아니라 기다림만 끝냄). 판독 예외는 다음 주기로 계속(B2), 대상 탭이 닫히면
        기존 닫힘 경로(WS-83 B4). 결과 self._late_outcome: "effect"·"none"·"closed"·"purpose". "none" 이면 창 안에서 새로
        붙은 다이얼로그·popup 을 떼고(실패 봉투를 기준과 같게) 서버 꼬리 상한(last_late_deadline, B/02)을 건다 — 최종 결과는
        실패로 고정(R2 B2: _retry_unsatisfied 의 목적 신호 재판독도 성공으로 올리지 않는다).
        """
        page = self.ctx.page
        top = self._top_page()
        frame_ctx = page if self.ctx.root_page is not None else None
        start = time.perf_counter()
        deadline = start + LATE_EFFECT_WINDOW_MS / 1000
        # 서버 꼬리 상한(B/02)은 이 click 호출 시작(dispatch 입구)부터 창 + 여유 — 응답 전체가 약 3.5초 안(창이 입력 뒤 이동
        # 대기로 늦게 시작했으면 창 끝에서 곧바로 자른다).
        sent = self.__dict__.get("_late_t0")
        tail_deadline = (sent if isinstance(sent, float) else time.monotonic()) \
            + (LATE_EFFECT_WINDOW_MS + LATE_EFFECT_TAIL_MS) / 1000
        ow = self.__dict__.get("_late_open_watch")
        dialogs0 = len(self.__dict__.get("_dialogs") or [])
        popups0 = len(popups)
        self._late_signal = ""
        # 관계 탭(opener·이 탭이 연 팝업)의 이동은 창 안 근거가 아니다 — 듣기를 끝낸다(기준의 유예 이후와 같음).
        self._unwatch_related()

        def _left() -> float:
            return deadline - time.perf_counter()

        async def _within(coro: Any) -> Any:
            left = _left()
            if left <= 0:
                coro.close()
                raise asyncio.TimeoutError()
            return await asyncio.wait_for(coro, left)

        def _new_watch() -> Optional[_NavWatch]:
            if not self.ctx.nav_settle:
                return None
            w = _NavWatch(top, frame=frame_ctx) if frame_ctx is not None else _NavWatch(top)
            return w if w.active else None

        top_frame = getattr(top, "main_frame", None)
        target_frame = frame_ctx if frame_ctx is not None else top_frame
        statuses = _LateDocStatus(top)
        watch = _new_watch()
        st: Dict[str, Any] = {"world": None, "top_cdp": None, "base": None, "top_base": None, "hist0": None}

        async def _setup() -> None:
            # 기준(창 시작): 대상 문서·최상위 문서·이력(대상 요소 상태는 읽지 않는다 — R3). 못 읽은 부분은 다음 주기에
            # 다시(그 사이 효과는 놓침 — fail-closed). 다른 출처 iframe 등 프레임을 정하지 못하면 판독 없음(근거 없음).
            if st["top_cdp"] is None:
                st["top_cdp"] = await _within(self._gate_cdp_for(top))
            if st["world"] is None:
                w = await _within(self._select_frame_world())
                if w is None:
                    return
                st["world"] = (w[0], w[1])
            if st["base"] is None:
                st["base"] = await _within(self._late_frame(*st["world"]))
                if st["base"] is None:
                    return
                st["hist0"] = await _within(self._late_history(st["top_cdp"]))
            if frame_ctx is not None and st["top_base"] is None:
                st["top_base"] = await _within(self._late_frame(st["top_cdp"], ""))

        async def _doc_sig(on_top: bool, nav_status: Optional[int] = None) -> str:
            if on_top and frame_ctx is not None:
                if st["top_cdp"] is None or st["top_base"] is None or root_before is None:
                    return ""
                sig = await self._late_doc_evidence(st["top_cdp"], "", st["top_base"], root_before.url, top_frame,
                                                    statuses, nav_status, st["top_cdp"], st["hist0"], True, _within)
                return ("top:" + sig) if sig else ""
            if st["world"] is None or st["base"] is None:
                return ""
            return await self._late_doc_evidence(st["world"][0], st["world"][1], st["base"], before.url, target_frame,
                                                 statuses, nav_status, st["top_cdp"], st["hist0"], frame_ctx is None,
                                                 _within)

        outcome = "none"
        try:
            try:
                await _setup()
            except Exception:  # noqa: BLE001 — 문서 교체 중·시간 초과: 다음 주기에 다시(B2)
                pass
            first = True
            while True:
                left = _left()
                if left <= 0:
                    break
                await asyncio.sleep(min(POPUP_GRACE_MS / 1000, left))
                if _page_closed(top):
                    outcome = "closed"
                    break
                if first:
                    first = False
                    try:
                        purpose = await asyncio.wait_for(self._click_purpose_signals(handle), max(0.0, _left()))
                    except Exception:  # noqa: BLE001 — 판독 불가·시간 초과: 목적 없음
                        purpose = []
                    if purpose:
                        outcome = "purpose"
                        break
                if (len(popups) > popups0 or (ow is not None and ow.action_opens > 0)) \
                        and not (ow is not None and ow.spontaneous):
                    outcome = "effect"
                    self._late_signal = "new_tab"
                    # windowOpen 이 popup 이벤트보다 먼저 온다 — 첫 응답이 빠른 탭이면 탭 id(opened_tab_ids)를 싣도록 잠깐만
                    # 기다린다(남은 창 시간 안, 최대 0.5초). 늦은 탭은 탭 id 없이 new_tab 신호만.
                    wait_until = time.perf_counter() + min(0.5, max(0.0, _left()))
                    while ow is not None and len(popups) < ow.action_opens and time.perf_counter() < wait_until:
                        await asyncio.sleep(0.05)
                    break
                if watch is not None and watch.started:
                    info = await watch.settle(limit_ms=max(0.0, _left() * 1000))
                    nav_frame = watch._nav_frame
                    nav_status = watch.resp_code
                    watch.close()
                    watch = None
                    if info:
                        self._nav_info = info
                    if info.get("nav_committed"):
                        try:
                            sig = await _doc_sig(frame_ctx is None or nav_frame is top_frame, nav_status)
                        except Exception:  # noqa: BLE001 — 판독 불가: 근거 아님
                            sig = ""
                        if sig:
                            outcome = "effect"
                            self._late_signal = sig
                            break
                    watch = _new_watch()  # 중단·시간 초과·오류 문서·새로고침: 근거 아님 — 다음 요청을 본다
                    continue
                try:
                    await _setup()
                except Exception:  # noqa: BLE001 — 문서 교체 중·시간 초과: 다음 주기에 다시(B2)
                    pass
                sig = ""
                for read in (lambda: _doc_sig(False), lambda: _doc_sig(True)):
                    try:
                        sig = await read()
                    except Exception:  # noqa: BLE001 — 문서 교체 중(B2)·옛 문서 노드·시간 초과: 이번 판독은 근거 없음
                        sig = ""
                    if sig:
                        break
                if sig:
                    outcome = "effect"
                    self._late_signal = sig
                    break
        finally:
            if watch is not None:
                watch.close()
            statuses.close()
        if outcome == "effect":
            try:
                # R3: 창 뒤 스냅샷은 대상 요소 없이 찍고 대상 요소 칸은 창 진입 전 스냅샷 그대로 둔다 — 창 안에서 바뀐 대상
                # 요소 값·속성(비밀번호 칸 값 포함)이 신호(element_*_changed)·결과에 실리지 않는다.
                fresh = await self._capture_state(page)
                for k in ("element_signature", "element_checked", "element_value", "element_is_secret"):
                    setattr(fresh, k, getattr(after, k))
                after = fresh
                if root_before is not None:
                    root_after = await self._capture_root()
            except Exception:  # noqa: BLE001 — 문서 교체 중: 근거 신호(_late_signal)로 판정한다
                pass
            if self._late_signal == "new_tab" and ow is not None:
                extra = max(0, ow.action_opens - len(popups))
                after.page_count = max(after.page_count, (before.page_count or 1) + len(popups) + extra)
                self._late_signal = f"new_tab: {before.page_count or 1} -> {after.page_count}"
        elif outcome == "none":
            # 창에서 새로 붙은 다이얼로그·popup 은 근거가 아니다 — 실패 봉투를 창 진입 전(기준)과 같게 둔다.
            dialogs = self.__dict__.get("_dialogs")
            if isinstance(dialogs, list):
                del dialogs[dialogs0:]
            del popups[popups0:]
            self.last_late_deadline = tail_deadline
        self._late_outcome = outcome
        return after, root_after

    async def _element_post_condition(
        self,
        action: ActionType,
        handle: ElementHandle,
        params: Dict[str, Any],
        before: Any,
        after: Any,
        root_before: Any,
        root_after: Any,
    ) -> PostConditionResult:
        """[3] 사후조건 판정 — 대상 문서·최상위 귀속·바깥 효과(WS-48 분해)."""
        post = verify_post_condition(
            before,
            after,
            expected_value=params.get("text") if action is ActionType.TYPE_TEXT else None,
            expected_checked=(
                params.get("checked") if action is ActionType.CHECK_BOX else None
            ),
            conceal_value=bool(params.get(_CONCEAL_KEY)),
        )
        late = self.__dict__.get("_late_outcome")
        if late == "none":
            # WS-97 v3: 늦은 효과 창이 강한 근거 없이 끝났다 — 마지막 스냅샷의 글자·노드 변화, 바깥 효과(다이얼로그·관계 탭·
            # 최상위 약한 변화)로도 성공하지 않는다(창 진입 전 즉시 판정은 기준 그대로 — #294).
            return PostConditionResult(
                satisfied=False,
                signals=[s for s in post.signals if s.startswith("focus_moved")],
                detail="클릭 뒤 확인 가능한 효과(이동·새 탭) 없음",
            )
        if late == "effect" and not post.satisfied and self.__dict__.get("_late_signal"):
            # 창 안 근거를 잡은 뒤 다시 읽은 스냅샷이 그 변화를 못 담았다(문서 교체 중 등) — 근거 신호 그대로.
            post = PostConditionResult(satisfied=True, signals=list(post.signals) + [self._late_signal])
        top_weak_ok = False
        if (
            not post.satisfied
            and root_before is not None
            and root_after is not None
            and not self._nav_info.get("nav_committed")
            and not _has_expected_state(action, params)
        ):
            # 프레임 안 액션이 최상위에 약한 변화만 남겼다 — 자발 변화인지 가린다(이때만 비용).
            top_weak_ok = await self._top_change_attributable(root_before, root_after)
            if not top_weak_ok and self._top_attribution is not None:
                # 관찰 창이 유예 대기를 겸했다 — 대상 문서의 늦은 효과를 다시 본다.
                try:
                    after = await self._capture_state(self.ctx.page, handle)
                    post = verify_post_condition(
                        before,
                        after,
                        expected_value=None,
                        expected_checked=None,
                        conceal_value=bool(params.get(_CONCEAL_KEY)),
                    )
                except Exception:  # noqa: BLE001 — 컨텍스트 교체 중
                    pass
        post = self._with_outside_effects(
            action, params, post, root_before, root_after, top_weak_ok
        )
        return post

    async def _capture_clicked_node(self, handle: ElementHandle, params: Dict[str, Any], target: Any,
                                    fixed: bool) -> Optional[Tuple[Any, str, int, str]]:
        """WS-90 R1 (검증 B1): 이 click 이 누를 노드의 (CDP 세션, frameId, backendNodeId, loaderId) — 입력 직전에.

        이미 고정한 노드가 있으면 그 정체를 재사용(새 왕복 없음): 게이트 묶음이 대조한 노드(_fence_bound — 누를 그
        ElementHandle 과 같은 객체), 승인 노드(pin.iso). 아니면 누를 대상(Locator 면 지금 css 단일 후보, 고정 핸들이면
        css + 상자 일치)과 결속한 격리 world 노드. 목적 판정 대상 role 이 아니거나·다른 출처 iframe·결속 불가면 None
        (판정 없음 = 기준 실패 그대로)."""
        css = getattr(handle, "css_path", "") or ""
        if not css or str(getattr(handle, "role", "") or "").lower() not in _CLICK_PURPOSE_ROLES:
            return None
        return await self._capture_node_ident(handle, target, fixed)

    async def _capture_node_ident(self, handle: ElementHandle, target: Any,
                                  fixed: bool) -> Optional[Tuple[Any, str, int, str]]:
        """입력할 그 노드의 (CDP 세션, frameId, backendNodeId, loaderId) — _capture_clicked_node 의 결속 부분(WS-91 이 Enter
        뒤 판독에도 재사용). 다른 출처 iframe·결속 불가면 None."""
        css = getattr(handle, "css_path", "") or ""
        if not css:
            return None
        try:
            world = await self._select_frame_world()
            if world is None or world[2]:
                return None
            cdp, frame_id, _ = world
            backend: Optional[int] = None
            bound = self.__dict__.get("_fence_bound")
            pin = self._current_pin()
            if fixed and bound is not None and bound[0] is target and bound[1][0] == frame_id:
                backend = int(bound[1][1])
            elif fixed and pin is not None and pin.node is target and pin.iso is not None \
                    and pin.iso[0] is cdp and pin.iso[1] == frame_id and not pin.iso[4]:
                backend = int(pin.iso[2])
            else:
                if not fixed and await target.count() == 0:
                    return None  # 지금 없음 — 상자 결속이 최대 2초 기다리지 않게
                # 고정 핸들은 css 하나뿐이어도 그 핸들 상자와 같아야 한다(css 후보가 그 노드라는 증거).
                need_box = fixed or bool(getattr(handle, "is_shadow", False) and handle.name) \
                    or await self.ctx.page.locator(css).count() != 1
                _, ident = await self._iso_on_target(css, target, need_box, "function () { return 1; }",
                                                     want_backend=True)
                if ident[0] is not cdp or ident[1] != frame_id or ident[3]:
                    return None
                backend = int(ident[2])
            _, loader = await self._frame_loader(cdp, frame_id)
        except Exception:  # noqa: BLE001 — 의도된 fail-safe: 정체를 못 잡음 = 목적 판정 없음(기준 실패 그대로)
            return None
        return (cdp, frame_id, backend, str(loader)) if backend and loader else None

    # -- WS-91 (#253·#246): Enter 꼬리 ------------------------------------------------

    def _enter_reset(self) -> None:
        """dispatch 입구: 앞 액션의 Enter 마감·리스너·노드·after_enter 를 비운다."""
        self._enter_close()
        owner = CALL_OWNER.get()
        if owner is not None:
            # WS-98: 같은 호출의 다음 dispatch — 지금 판정 대상은 비운다(리스너 떼기는 소유 호출의 finally)
            for key in ("watch", "nav", "create"):
                owner.pop(key, None)
        self._ws98_nav = None
        self.last_input_deadline = None
        self._enter_node = None
        self._newline_next = None
        self._key_enter = None
        self.last_after_enter = None
        self._enter_expect = None

    def enter_tail_final(self, result: ActionResult, force: bool = False) -> ActionResult:
        """R1 B2 (#253): call_tool 반환 직전 **동기** 확인(왕복 0) — nav_settle=False type_text Enter 뒤 그 리스너가 메인 프레임
        문서 요청 실패(ERR_ABORTED 제외)를 봤거나 지금 주 프레임이 오류 문서(chrome-error)면, 성공 결과를 기준 실패 계열
        (E_TIMEOUT·기존 '사후조건 미충족(기대값 … != 실제 None)' 문구·재관찰)로 바꾼다. 서버가 붙인 신호(차단·상태 등)는 그대로
        두고 효과 신호(signals·element_id)만 뺀다. after_enter 가 있었으면 지금 문서 상태로 다시 정한다. 확인 뒤 리스너를 뗀다.
        press_key 는 기준이 성공(키를 보냄)이라 판정을 바꾸지 않는다(after_enter.document 만 지금 기록 — take_after_enter).
        마감·반환 뒤의 실패는 모른다(문서화된 한계). WS-98 R1 (G1): force=True 는 서버가 이 구간 안에서 본 이 Enter 의 귀속 프록시
        실패 — 리스너 기록과 같게 기존 실패 계열로 바꾼다(새 E_NAVIGATE_TIMEOUT 보다 기존 모양 우선)."""
        watch = self.__dict__.get("_enter_watch")
        expect, self._enter_expect = self.__dict__.get("_enter_expect"), None
        try:
            if (watch is None or expect is None or not result.success or result.action is not ActionType.TYPE_TEXT
                    or watch.deadline is None or not (force or watch.final_failed())):
                return result
            text, conceal = expect
            empty = PageStateSnapshot(url="", dom_node_count=0)
            post = verify_post_condition(empty, empty, expected_value=text, conceal_value=conceal)
            data = {k: v for k, v in result.data.items() if k not in ("signals", "element_id")}
            if "after_enter" in data:
                data["after_enter"] = after_enter_view(None, None, watch.document())
            failed = self._result(
                success=False,
                action=result.action,
                retry_safe=False,
                error_code=ErrorCode.TIMEOUT,
                error_message=(
                    f"사후조건 미충족({post.detail}). "
                    f"{result.action.value}는 재시도 시 부작용이 중복될 수 있어 중단합니다."
                ),
                reobserve_required=True,
                healed=result.healed,
            )
            failed.data = data
            return failed
        finally:
            self._enter_close()

    def enter_error_final(self, result: ActionResult, watch: Any = None) -> ActionResult:
        """WS-98 (#257): Enter(type_text press_enter·개행, press_key Enter) 성공 결과의 **동기** 최종 판정(왕복 0).

        그 Enter 뒤 대상 탭 주 프레임 문서 요청이 실패했거나(ERR_ABORTED 제외) 지금 주 프레임이 브라우저 오류 문서면, 기존
        navigate 의 이동 실패 모양(E_NAVIGATE_TIMEOUT + nav_failure + hint)으로 바꾼다 — retry_safe=false(입력은 이미 보냄)·
        재관찰, 효과 신호(signals·element_id)는 뺀다. 서버가 붙인 신호는 그대로 둔다. 상태 숫자·하위 프레임·다른 탭은 보지 않는다.
        이미 실패한 결과(기존 E_TIMEOUT 등)는 그대로. watch 를 주지 않으면 이 디스패처의 지금 Enter 리스너."""
        if watch is None:
            watch = self.__dict__.get("_enter_watch")
        if isinstance(watch, _NewlineWatch) and watch.claim and result.success:
            return self._newline_final(result, watch)
        if (watch is None or not result.success or result.action not in (ActionType.TYPE_TEXT, ActionType.PRESS_KEY)
                or not watch.final_failed()):
            return result
        try:
            url = str(watch.page.url or "")
        except Exception:  # noqa: BLE001 — 닫힌 페이지
            url = ""
        cause = watch.errors[-1] if watch.errors else "원인 미상"
        if _is_error_document(url):
            exc = RuntimeError(f"이동 후 주 프레임이 브라우저 오류 문서입니다({url}): {cause}")
        else:
            exc = RuntimeError(f"이동 실패(주 프레임 문서 요청 실패): {cause}")
        from actions.nav_failure import attach_nav_failure

        data = {k: v for k, v in result.data.items() if k not in ("signals", "element_id")}
        if "after_enter" in data:
            data["after_enter"] = after_enter_view(None, None, watch.document())
        attach_nav_failure(data, str(exc))
        failed = self._result(
            success=False,
            action=result.action,
            retry_safe=False,
            error_code=ErrorCode.NAVIGATE_TIMEOUT,
            error_message=public_error_text(exc),
            reobserve_required=True,
            healed=result.healed,
        )
        failed.data = data
        return failed

    # -- WS-98 (#172): tab_control create 되돌림 ----------------------------------------

    async def _create_rollback(self, txn: Dict[str, Any]) -> None:
        """이 호출이 만든 새 탭(txn.tab_id)만 닫고 이전 활성 탭·문맥(page·root·tab)으로 — 닫기가 실패해도 복귀(finally)."""
        core = self.ctx.core
        prev_active, page, root, tab_id = txn["prev"]
        try:
            discard = getattr(core, "discard_new_tab", None)
            if callable(discard):
                await discard(txn["tab_id"], prev_active)
        except Exception:  # noqa: BLE001 — 닫기 실패: 아래에서 문맥만이라도 되돌린다
            logger.warning("create 되돌림 중 새 탭 닫기 실패", exc_info=True)
        finally:
            try:
                if prev_active and core.get_tab(prev_active) is not None and core.active_tab_id != prev_active:
                    core.set_active_tab(prev_active)
            except Exception:  # noqa: BLE001
                pass
            self.ctx.page, self.ctx.root_page, self.ctx.tab_id = page, root, tab_id

    def _create_failure(self, failure: ActionResult) -> ActionResult:
        """되돌린 뒤의 create 실패 결과 — 기존 navigate 이동 실패 모양·data 그대로, retry_safe=false·재관찰(이전 탭 기준 봉투)."""
        return self._result(success=False, action=ActionType.TAB_CONTROL, retry_safe=False,
                            error_code=failure.error_code, error_message=failure.error_message,
                            reobserve_required=True, data=dict(failure.data or {}))

    async def rollback_create(self, failure: ActionResult) -> ActionResult:
        """서버가 이 호출의 create 결과(새 탭)에서 귀속 프록시 실패를 판정했을 때 — 판정한 실패(failure)를 유지한 채 되돌린다.
        이 호출이 만든 탭 정보가 없으면 그대로."""
        owner = CALL_OWNER.get()
        txn = owner.pop("create", None) if owner is not None else None
        if txn is None:
            return failure
        await self._create_rollback(txn)
        return self._create_failure(failure)

    def take_after_enter(self) -> Optional[Dict[str, Any]]:
        """#246: 이 액션의 after_enter. press_key 는 판독은 키 뒤 마감 안 그대로, 문서 상태만 지금 리스너 기록으로 다시 본다
        (판독이 문서 요청보다 먼저 끝나도 붙이는 시점까지 본 요청은 반영)."""
        src = self.__dict__.get("_key_enter")
        if src is not None:
            node, info, document, watch = src
            if watch is not None:
                document = watch.document()
            self.last_after_enter = after_enter_view(node.v, info, document)
        return self.__dict__.get("last_after_enter")

    def _enter_close(self) -> None:
        watch, self._enter_watch = self.__dict__.get("_enter_watch"), None
        if watch is not None and not watch.owned:
            watch.close()  # WS-98: 호출 소유 리스너는 그 호출(서버 finally)이 뗀다 — 다른 호출의 초기화가 떼지 않는다

    def _enter_arm(self) -> None:
        """F2: Enter 직전(관문 뒤 동기 구간 — await 없음) 메인 프레임 문서 요청 리스너.

        WS-98 (#257): nav_settle=True 에서도 건다(마감 없음 — 기다리지 않고 기록만, 최종 판정용). 서버 호출 안이면 그 호출이
        소유한다(CALL_OWNER)."""
        if self.__dict__.get("_enter_watch") is None:
            newline, self._newline_next = self.__dict__.get("_newline_next"), None
            frame = self.ctx.page if self.ctx.root_page is not None else None
            watch = (_EnterWatch(self._top_page()) if newline is None
                     else _NewlineWatch(self._top_page(), frame, *newline))
            self._enter_watch = watch if watch.active else None
            owner = CALL_OWNER.get()
            if owner is not None and self._enter_watch is not None:
                watch.owned = True
                owner.setdefault("watches", []).append(watch)
                owner["watch"] = watch

    def _enter_sent(self) -> None:
        """F2: Enter 를 보낸 직후 — 공유 마감(디스패처 사후 판독·서버 차단 판정)을 Enter 뒤부터 잡는다."""
        deadline = time.monotonic() + _KEY_FIELD_TIMEOUT_S
        self.last_input_deadline = deadline
        watch = self.__dict__.get("_enter_watch")
        if watch is not None:
            watch.deadline = deadline

    async def _press_enter(self, target: Any) -> None:
        """type_text 의 Enter(press_enter·개행). F1: nav_settle=False 면 Playwright 의 '이동 시작까지 대기'(noWaitAfter)를
        끈다 — 새 문서 커밋까지 막혀(~415ms) '이동을 기다리지 않음'(WS-28)이 깨졌다. nav_settle=True 는 그대로(바이트 동일).
        관문(guard) 바로 뒤에 부른다 — 리스너는 동기라 관문과 키 사이에 await 가 늘지 않는다(WS-64)."""
        if self.ctx.nav_settle:
            self._enter_arm()  # WS-98 (#257): 기록만(마감 없음·대기 없음) — 최종 판정이 오류 문서·요청 실패를 본다
            self._newline_mark()
            await target.press("Enter", timeout=5000)
            return
        self._enter_arm()
        self._newline_mark()
        await target.press("Enter", timeout=5000, no_wait_after=True)
        self._enter_sent()

    # -- WS-111 (#258): 한 줄 칸에 친 본문 끝 줄바꿈 — press_enter 와 같은 기준의 판정 ----------------------------------

    @staticmethod
    async def _single_line(target: Any) -> bool:
        """입력할 그 노드가 한 줄 입력칸(<input>)인가. 못 읽으면 False(기존 판정)."""
        try:
            return await asyncio.wait_for(target.evaluate("el => el.tagName === 'INPUT'"), _NEWLINE_READ_S) is True
        except Exception:  # noqa: BLE001
            return False

    async def _newline_ident(self, handle: ElementHandle, target: Any, fixed: bool) -> Any:
        """그 칸의 격리 world 정체(값이 남았는지 볼 그 노드). 못 잡으면 None — 값으로는 성공시키지 않는다."""
        try:
            return await asyncio.wait_for(self._capture_node_ident(handle, target, fixed), _KEY_FIELD_TIMEOUT_S)
        except Exception:  # noqa: BLE001
            return None

    def _newline_mark(self) -> None:
        """그 Enter 를 보내는 지금(동기) — 이 시각 뒤에 시작된 이동만 이 입력의 이동이다."""
        watch = self.__dict__.get("_enter_watch")
        if isinstance(watch, _NewlineWatch):
            watch.sent_at = time.monotonic()

    async def _newline_verdict(self, action: ActionType, handle: ElementHandle, params: Dict[str, Any],
                               healed: bool) -> Optional[ActionResult]:
        """그 Enter 로 문서가 정상적으로 바뀌었거나(moved) 본문이 그 칸에 그대로면(kept) 성공 결과, 아니면 None —
        기존 판정이 이어진다. 이동은 사실만 알린다(제출·검색이 됐다고 하지 않는다)."""
        watch = self.__dict__.get("_enter_watch")
        if not isinstance(watch, _NewlineWatch) or watch.sent_at is None:
            return None
        on = bool(self.ctx.nav_settle)
        started = time.monotonic()
        # off: 이동이 끝나기를 기다리지 않는다 — Enter 뒤 공유 예산(_KEY_FIELD_TIMEOUT_S) 안에서 본 것만. 이동이 시작되는지는
        # 어느 쪽이든 감지 창만큼 본다(키 직후에는 제출 요청이 아직 나가지 않아 값이 남은 것처럼 보인다).
        detect = (started if on else watch.sent_at) + NAV_DETECT_MS / 1000
        limit = started + NAV_SETTLE_TIMEOUT_MS / 1000 if on else watch.sent_at + _KEY_FIELD_TIMEOUT_S
        while not watch.seen and await watch.next_event(detect):
            pass
        claim = ""
        left = "" if watch.seen else await self._newline_kept(watch)
        if left and not watch.seen:
            claim = "kept"
        elif watch.seen and await self._newline_moved(watch, on, limit):
            claim = "moved"
        conceal = bool(params.get(_CONCEAL_KEY)) or left == "secret"
        if not claim:
            if not watch.adopted:
                self._newline_drop(watch)
            elif watch.deadline is not None and not watch.open and watch.remaining() < _KEY_FIELD_TIMEOUT_S:
                # 정해진 이동(오류 문서·문서 없음 등)은 기존 판정이 읽을 시간을 돌려준다 — 마감 초과로 '이동 시작' 성공이
                # 되지 않게. 아직 미결이면 마감 그대로(기존 결과와 시간).
                watch.deadline = time.monotonic() + _KEY_FIELD_TIMEOUT_S
            return None
        watch.expect = (params.get("text"), conceal)
        data: Dict[str, Any] = {"element_id": handle.element_id}
        if claim == "kept":
            kept = PageStateSnapshot(url="", dom_node_count=0, element_value=watch.body)
            data["signals"] = verify_post_condition(kept, kept, expected_value=watch.body, conceal_value=conceal).signals
        else:
            data["signals"] = ["navigated"]
            if on:
                self._nav_info = {"nav_wait_ms": round((time.monotonic() - started) * 1000, 1), "nav_committed": True}
        watch.claim = claim
        return self._result(success=True, action=action, healed=healed, data=data, reobserve_required=claim == "moved",
                            retry_safe=is_retry_safe(action, FailurePhase.POST_DISPATCH))

    def _newline_drop(self, watch: _NewlineWatch) -> None:
        """기존 경로가 듣지 않던 입력 — 새 판정이 없으면 들은 것을 모두 되돌린다(기존 판정·서버 꼬리 그대로)."""
        self._enter_watch = None
        self.last_input_deadline = None
        watch.close()
        owner = CALL_OWNER.get()
        if owner is not None and owner.get("watch") is watch:
            owner.pop("watch")

    async def _newline_kept(self, watch: _NewlineWatch) -> str:
        """그 고정 노드가 같은 문서에 있고 값이 본문 그대로인가(격리 world) — "kept"·"secret"(비밀번호 칸), 아니면 ""."""
        if watch.ident is None:
            return ""
        cdp, frame_id, backend, loader = watch.ident
        body = watch.body

        async def run(context_id: int) -> Any:
            found = await cdp.send("DOM.resolveNode", {"backendNodeId": backend, "executionContextId": context_id})
            object_id = (found.get("object") or {}).get("objectId")
            try:
                return await cdp.send("Runtime.callFunctionOn", {
                    "objectId": object_id, "functionDeclaration": _NEWLINE_KEPT_FN,
                    "arguments": [{"value": body}], "returnByValue": True})
            finally:
                try:
                    await cdp.send("Runtime.releaseObject", {"objectId": object_id})
                except Exception:  # noqa: BLE001 — 문서가 이미 바뀜: 무해
                    pass

        try:
            out = await asyncio.wait_for(self._in_gate_world(cdp, frame_id, run, expect_loader=loader),
                                         _KEY_FIELD_TIMEOUT_S)
        except Exception:  # noqa: BLE001 — 못 읽음: 성공 근거 없음
            return ""
        said = (out.get("result") or {}).get("value") if isinstance(out, dict) else None
        return said if said in ("kept", "secret") else ""

    async def _newline_moved(self, watch: _NewlineWatch, on: bool, limit: float) -> bool:
        """그 Enter 뒤에 시작된 문서가 도착했고 지금 그 자리의 문서가 정상인가. 미결·불명은 False.

        처음 도착한 문서가 Enter 뒤에 시작된 것임을 확인한 뒤(그 전에 시작된 이동이면 그 문서가 일으킨 다음 이동도 이
        입력의 것이 아니다), on 이면 DCL 까지(상한 안) 기다려 마지막 문서를 본다."""
        proven = False
        while True:
            turn = watch.turn
            if watch.landings and not proven:
                proven = len(watch.landings) == 1 and await self._newline_fresh(watch, limit)
                if not proven:
                    return False
            late = time.monotonic() >= limit
            if late and not on:
                return False
            if on and proven and not late and not watch.ready and not watch.open and watch.landings[-1] != 0:
                # 하위 프레임 문서: Page 의 DCL 이벤트는 최상위 것뿐이다 — 그 프레임의 상태로 기다린다.
                try:
                    await watch.frames[1].wait_for_load_state("domcontentloaded",
                                                              timeout=max(1.0, (limit - time.monotonic()) * 1000))
                except Exception:  # noqa: BLE001 — 상한 초과·프레임 분리
                    pass
                watch.ready = True
            # bad: 읽는 중에 문서 없는 이동이 끼면 그 문서의 DCL 은 오지 않는다 — 기다리지 않고 지금 문서를 본다.
            if proven and not watch.open and (not on or late or watch.ready or watch.bad):
                if await self._newline_document_ok(watch, limit) and watch.turn == turn:
                    return watch.landed_ok()
                if watch.turn == turn:
                    return False
                if not late:
                    continue
            if late:
                return False
            # 문서 없이 끝났으면 새 이동이 시작되는지 감지 창만큼만 더 본다.
            wait = min(limit, time.monotonic() + NAV_DETECT_MS / 1000) if watch.bad and not watch.open else limit
            if watch.turn == turn and not await watch.next_event(wait) and watch.bad and not watch.open:
                return False

    async def _newline_eval(self, place: int) -> Tuple[Any, str]:
        """도착한 자리(0 최상위, 1 그 칸의 프레임)의 (CDP 세션, frameId)."""
        if place == 0:
            return await self._gate_cdp_for(self._top_page()), ""
        world = await self._select_frame_world()
        if world is None:
            raise RuntimeError("프레임을 찾지 못함")
        return world[0], world[1]

    async def _newline_fresh(self, watch: _NewlineWatch, limit: float) -> bool:
        """지금 그 자리의 문서가 Enter 를 보낸 **뒤에** 시작된 이동의 것인가 — 문서 나이(performance.now, 이동 시작부터 잰
        단조 시간, 격리 world)를 판독 전후 시각과 견준다. 판독 왕복만큼의 불확실은 짧게 다시 읽어 줄이고, 그래도 증명되지
        않으면 False."""
        place = watch.landings[0]
        sent_at = watch.sent_at or 0.0
        # 이미 도착한 문서의 짧은 판독은 마친다. 부하로 왕복이 길면 증명될 때까지 이 시각까지 다시 읽는다.
        until = max(min(limit, time.monotonic() + _NEWLINE_READ_S), time.monotonic() + 0.05)

        async def age() -> Any:
            cdp, frame_id = await self._newline_eval(place)

            async def run(context_id: int) -> Any:
                before = time.monotonic()
                got = await cdp.send("Runtime.evaluate", {
                    "expression": "performance.now()", "contextId": context_id, "returnByValue": True})
                return before, got, time.monotonic()

            return await self._in_gate_world(cdp, frame_id, run)

        while time.monotonic() < until:
            try:
                before, got, after = await asyncio.wait_for(age(), max(0.01, until - time.monotonic()))
                lived = float((got.get("result") or {})["value"]) / 1000
            except Exception:  # noqa: BLE001 — 문서가 또 바뀜·판독 실패
                return False
            if len(watch.landings) != 1:
                return False
            if before - lived >= sent_at:
                return True
            if after - lived < sent_at:
                return False
            await asyncio.sleep(0.002)
        return False

    async def _newline_document_ok(self, watch: _NewlineWatch, limit: float) -> bool:
        """도착한 자리와 최상위가 브라우저 오류 문서가 아닌가."""
        async def read() -> bool:
            for place in {0, watch.landings[-1]}:
                cdp, frame_id = await self._newline_eval(place)
                frame = await self._late_frame(cdp, frame_id)
                if frame is None or frame["error"]:
                    return False
            return True

        try:
            return await asyncio.wait_for(read(), min(_NEWLINE_READ_S, max(0.05, limit - time.monotonic())))
        except Exception:  # noqa: BLE001
            return False

    def _newline_final(self, result: ActionResult, watch: _NewlineWatch) -> ActionResult:
        """반환 직전 **동기** 확인 — 끝 줄바꿈으로 낸 새 성공의 근거가 사라졌거나(미결·실패한 이동, 오류 문서) 서버가 차단을
        봤으면 기존 실패 모양으로 되돌린다."""
        blocked = watch.claim == "moved" and any(result.data.get(k) is not None for k in ("challenge", "egress"))
        if watch.holds() and not blocked:
            return result
        empty = PageStateSnapshot(url="", dom_node_count=0)
        post = verify_post_condition(empty, empty, expected_value=watch.expect[0], conceal_value=watch.expect[1])
        failed = self._result(
            success=False, action=result.action, retry_safe=False, error_code=ErrorCode.TIMEOUT,
            error_message=(f"사후조건 미충족({post.detail}). "
                           f"{result.action.value}는 재시도 시 부작용이 중복될 수 있어 중단합니다."),
            reobserve_required=True, healed=result.healed)
        failed.data = {k: v for k, v in result.data.items()
                       if k not in ("signals", "element_id", "nav_wait_ms", "nav_committed")}
        return failed

    async def _enter_node_note(self, handle: ElementHandle, params: Dict[str, Any], target: Any, fixed: bool) -> None:
        """#246: Enter 직전(관문보다 앞) — 그 고정 노드의 정체와 지금 값(내부 비교용)을 잡는다. 민감 칸이면 잡지 않는다."""
        self._enter_node = None
        if params.get(_CONCEAL_KEY):
            return
        try:
            ident = await asyncio.wait_for(self._capture_node_ident(handle, target, fixed), _KEY_FIELD_TIMEOUT_S)
        except Exception:  # noqa: BLE001 — 결속 불가: 칸 판정 unknown
            ident = None
        read = await self._enter_node_read(ident) if ident is not None else None
        if isinstance(read, dict) and read.get("s") is True:
            return
        before = read.get("v") if isinstance(read, dict) else None
        self._enter_node = {"ident": ident, "before": before, "params": params}

    async def _enter_node_read(self, ident: Any) -> Optional[Dict[str, Any]]:
        """#246: 격리 world 에서 그 고정 노드(backendNodeId, 그 문서 loaderId)만 판독 — css 재조회 없음. 못 읽으면 None."""
        if ident is None:
            return None
        cdp, frame_id, backend, loader = ident
        group = _ISO_GROUP_GATE

        async def run(context_id: int) -> Any:
            try:
                found = await cdp.send("DOM.resolveNode", {"backendNodeId": backend, "executionContextId": context_id,
                                                            "objectGroup": group})
                object_id = (found.get("object") or {}).get("objectId")
                if not object_id:
                    raise RuntimeError("Enter 한 노드를 격리 world 에서 잡지 못함")
                called = await cdp.send("Runtime.callFunctionOn", {
                    "objectId": object_id, "functionDeclaration": _ENTER_READ_FN, "returnByValue": True})
                if called.get("exceptionDetails"):
                    raise RuntimeError("격리 world 판독 예외")
                return (called.get("result") or {}).get("value")
            finally:
                try:
                    await cdp.send("Runtime.releaseObjectGroup", {"objectGroup": group})
                except Exception:  # noqa: BLE001 — 문서가 이미 바뀜: 무해
                    pass

        try:
            info = await self._in_gate_world(cdp, frame_id, run, expect_loader=loader)
        except Exception:  # noqa: BLE001 — 의도된 fail-safe: 판독 불가 = unknown
            return None
        return info if isinstance(info, dict) else None

    def _enter_view(self, read: Any, document: str, after: Any = None) -> None:
        """#246: after_enter 를 정한다(민감 칸·노드 없음이면 만들지 않음). 칸 판정은 고정 노드 isConnected — 끊겼을 때만
        사후 상태(css)로 replaced/gone 을 가른다."""
        enter = self.__dict__.get("_enter_node")
        if enter is None or enter["params"].get(_CONCEAL_KEY):
            return
        css_found = None if after is None else bool(getattr(after, "element_signature", ""))
        self.last_after_enter = after_enter_view(enter["before"], read, document, css_found)

    async def _post_capture(self, action: ActionType, handle: ElementHandle) -> Any:
        """[3] 사후 상태 읽기. type_text Enter 면 #246 판독을 함께(gather) — nav_settle=False 는 공유 마감 안에서만(F2).

        F2: 마감 안에 메인 문서 요청을 봤으면(판독 시작 때 이미 봤으면 판독 생략) 그 요청의 응답·실패를 마감 안에서만
        보고, 실패가 보였거나(B3) 커밋된 최상위가 오류 문서면 빈 상태(기준 실패 계열 E_TIMEOUT 그대로), 아니면 기존
        navigation_started 결과(_EnterNavigated). 요청이 없는데 판독이 마감을 넘기면 기준대로 끝까지 기다린다."""
        enter = self.__dict__.get("_enter_node") if action is ActionType.TYPE_TEXT else None
        watch = self.__dict__.get("_enter_watch") if action is ActionType.TYPE_TEXT else None
        if watch is not None and watch.deadline is None:
            watch = None  # Enter 를 보내지 못함
        if enter is None and watch is None:
            return await self._capture_state(self.ctx.page, handle)
        ident = enter["ident"] if enter is not None else None
        if watch is None:
            # nav_settle=True — 이동 대기는 이미 끝났다(_nav_info). 판독은 같은 문서일 때만, 짧은 상한 안.
            info = self._nav_info
            document = ("navigated" if info.get("nav_committed") else
                        "navigating" if info.get("nav_timed_out") else "same")
            if document != "same" or ident is None:
                after = await self._capture_state(self.ctx.page, handle)
                self._enter_view(None, document, after)
                return after
            rd = asyncio.ensure_future(asyncio.wait_for(self._enter_node_read(ident), _KEY_FIELD_TIMEOUT_S))
            try:
                after = await self._capture_state(self.ctx.page, handle)
            except BaseException:
                rd.cancel()
                raise
            try:
                read = await rd
            except Exception:  # noqa: BLE001 — 판독 상한·실패 = unknown
                read = None
            self._enter_view(read, "same", after)
            return after
        cap = None if watch.started else asyncio.ensure_future(self._capture_state(self.ctx.page, handle))
        rd = None if watch.started or ident is None else asyncio.ensure_future(self._enter_node_read(ident))
        futs = [f for f in (cap, rd) if f is not None]
        if futs:
            await asyncio.wait(futs, timeout=watch.remaining())
        read = _done_value(rd)
        if watch.started:
            return await self._enter_nav_outcome(watch, futs, handle)
        if rd is not None and not rd.done():
            rd.cancel()
        assert cap is not None
        try:
            after = await cap  # 마감 안에 끝났으면 바로 — 이동 요청 없이 늦으면 기준대로 기다린다
        except Exception:
            if watch.started:
                return await self._enter_nav_outcome(watch, [], handle)
            raise
        self._enter_view(read, "same", after)
        return after

    async def _enter_nav_outcome(self, watch: _EnterWatch, futs: List[Any], handle: ElementHandle) -> Any:
        for f in futs:
            if not f.done():
                f.cancel()
            else:
                _done_value(f)  # 결과·예외를 거둔다(미회수 경고 방지)
        await watch.outcome()
        self._enter_view(None, watch.document())
        if watch.final_failed():
            return PageStateSnapshot(url="", dom_node_count=0)  # B3: 요청 실패·오류 문서 — 기준 실패 계열(기대값 != 실제 None)
        if watch.committed:
            try:
                unreachable = await asyncio.wait_for(self.top_document_unreachable(), max(0.001, watch.remaining()))
            except Exception:  # noqa: BLE001 — 못 읽음: 보수(top_document_unreachable 와 같은 결론)
                unreachable = True
            if unreachable:
                return PageStateSnapshot(url="", dom_node_count=0)
        if (watch.committed or watch.aborted) and watch.remaining() > 0:
            # R1 B1: 마감 안에 문서가 정해졌다(새 문서 커밋·문서 없음) — 응답 상태 숫자가 아니라 지금 그 문서를 읽어 기준과
            # 같은 판정(같은 칸·값이 있으면 성공, 없으면 기대값 != 실제). 마감 안에 못 읽으면 이동 결과(알 수 없음)로.
            try:
                return await asyncio.wait_for(self._capture_state(self.ctx.page, handle), watch.remaining())
            except Exception:  # noqa: BLE001 — 마감 초과·문서 교체 중 판독 실패: 이동 결과(navigation_started)
                pass
        raise _EnterNavigated()

    # -- WS-102 (#315): ARIA option 클릭의 선택 확인 -------------------------------------------------------------

    def _note_option_kind(self, frame_id: Any, node: Any) -> None:
        """R2: 결속 판독이 **이미 받은** DOM.describeNode 노드(속성 포함)로 선택 확인 적용 여부를 기록한다 — 새 왕복 없음.

        False(확실히 대상 아님: role 속성 없음·option 아님, 또는 native <option>)·True(role=option)·None(판단 보류 — 속성에
        option 글자가 섞였지만 정확히 option 은 아님: 격리 판독이 정한다). 판정은 _OPTION_PRE_FN 의 첫 두 조건과 같다."""
        if not isinstance(node, dict) or not node.get("backendNodeId"):
            return
        attrs = node.get("attributes") or []
        role: Optional[str] = None
        for i in range(0, len(attrs) - 1, 2):
            if str(attrs[i]).lower() == "role":
                role = str(attrs[i + 1])
                break
        kind: Optional[bool]
        if node.get("nodeType") != 1 or node.get("nodeName") == "OPTION":
            kind = False
        elif role is None:
            kind = False
        else:
            norm = role.strip().lower()
            kind = True if norm == "option" else (None if "option" in norm else False)
        seen = self.__dict__.get("_option_seen")
        if seen is None:
            seen = self._option_seen = {}
        key = (str(frame_id), int(node["backendNodeId"]))
        seen.pop(key, None)
        seen[key] = kind
        while len(seen) > _OPTION_SEEN_CAP:
            seen.pop(next(iter(seen)))

    async def _option_state_before(self, handle: ElementHandle) -> Optional[Dict[str, Any]]:
        """클릭 직전, 누를 그 노드(_clicked_node — 이미 잡은 정체, css 재조회 없음)가 소유 listbox 가 확정된 ARIA option 이면
        그 상태를 읽고 원본 option·소유자를 그 문서의 격리 world 에 보관한다. 아니면·판독 불가면 None(기존 판정 그대로).

        관찰 role 이 option 이거나 selector 대상(role '' — 내부 handle 은 role 을 모른다)일 때만 읽는다 — 그 밖 click 은 왕복 0.
        R2: role '' 이면 그 노드를 결속할 때 이미 받은 속성(_note_option_kind)으로 먼저 거른다 — 확실히 option 이 아니면 왕복 0.
        기록이 없으면(결속이 describeNode 를 거치지 않은 경로) 격리 판독이 정한다."""
        clicked = self.__dict__.get("_clicked_node")
        role = str(getattr(handle, "role", "") or "").lower()
        if clicked is None or role not in _OPTION_CHECK_ROLES:
            return None
        cdp, frame_id, backend, loader = clicked
        if not role and (self.__dict__.get("_option_seen") or {}).get((str(frame_id), int(backend)), None) is False:
            return None
        nonce = int(self.__dict__.get("_option_nonce", 0)) + 1
        self._option_nonce = nonce
        group = _ISO_GROUP_GATE

        async def run(context_id: int) -> Any:
            try:
                found = await cdp.send("DOM.resolveNode", {"backendNodeId": backend, "executionContextId": context_id,
                                                            "objectGroup": group})
                object_id = (found.get("object") or {}).get("objectId")
                if not object_id:
                    return None
                called = await cdp.send("Runtime.callFunctionOn", {
                    "objectId": object_id, "functionDeclaration": _OPTION_PRE_FN,
                    "arguments": [{"value": nonce}], "returnByValue": True})
                if called.get("exceptionDetails"):
                    return None
                return (called.get("result") or {}).get("value")
            finally:
                try:
                    await cdp.send("Runtime.releaseObjectGroup", {"objectGroup": group})
                except Exception:  # noqa: BLE001 — 문서가 이미 바뀜: 무해
                    pass

        try:
            info = await self._in_gate_world(cdp, frame_id, run, expect_loader=loader)
        except Exception:  # noqa: BLE001 — 의도된 fail-safe: 판독 불가 = 선택 확인 없음(기존 판정 그대로)
            return None
        if not isinstance(info, dict):
            return None
        return {**info, "nonce": nonce, "where": (cdp, frame_id, loader)}

    async def _option_state_after(self, pre: Dict[str, Any]) -> Optional[Dict[str, Any]]:
        """클릭 뒤 같은 문서·같은 격리 world 에 보관한 원본 option·combobox 를 읽는다. 못 읽으면 None(unknown)."""
        cdp, frame_id, loader = pre["where"]
        expr = _OPTION_POST_EXPR.replace("NONCE", str(int(pre["nonce"])))

        async def run(context_id: int) -> Any:
            return await cdp.send("Runtime.evaluate", {"expression": expr, "contextId": context_id,
                                                       "returnByValue": True})

        try:
            res = await self._in_gate_world(cdp, frame_id, run, expect_loader=loader)
        except Exception:  # noqa: BLE001 — 문서 바뀜·문맥 소멸: unknown
            return None
        if not isinstance(res, dict) or res.get("exceptionDetails"):
            return None
        out = (res.get("result") or {}).get("value")
        return out if isinstance(out, dict) else None

    @staticmethod
    def _option_verdict(pre: Dict[str, Any], post: Optional[Dict[str, Any]]) -> str:
        """"confirmed"(선택 확인) / "unchanged"(확실한 불변) / "unknown"(판독 불가·대응 불명 — 기존 판정 유지).

        근거는 보관한 원본 option 의 정확한 aria-selected, 또는 확인된 소유 combobox 표시값과 option 이름의 **정확한** 일치뿐
        (부분 문자열·유사도·괄호 삭제 같은 추측 없음). aria-selected 생략은 기본 미선택.

        R1: '확실한 불변'은 (a) 원본 option 이 **아직 연결된 채** 정확한 선택 근거가 그대로이거나, (b) 소유 combobox 의 정확한
        선택 표시가 클릭 전과 같고 그 표시가 누른 option 과 다를 때뿐이다. 분리된 원본의 낡은 속성은 불변 근거가 아니다(가상
        목록이 누른 행을 새 행으로 바꿔 끼우면 옛 행은 갱신되지 않는다) — 표시 대응도 모르면 unknown.

        R2(B2): 원본이 연결된 채 전후 모두 명시적 "false" 이고 표시가 클릭 전과 같으면, 표시가 이름과 같아도(동명 option 이
        이미 선택돼 있음) unchanged 가 먼저다. 생략(None)은 명시적 false 가 아니라 이 규칙 밖이다(B1 — 문서화된 한계)."""
        if not isinstance(post, dict):
            return "unknown"
        valid = (None, "true", "false")
        before, after = pre.get("sel"), post.get("sel")
        o_live = post.get("o_live") is True
        if pre.get("multi"):
            if before not in valid or after not in valid:
                return "unknown"
            if (before == "true") != (after == "true"):
                return "confirmed"  # 생략→true, false→true, true→false(해제) 모두 그 항목의 실효 상태 변화
            return "unchanged" if o_live else "unknown"
        if before == "true" or after == "true":
            return "confirmed"  # 재선택 포함
        name, d0, d1 = pre.get("name") or "", pre.get("display"), post.get("display")
        if o_live and before == "false" and after == "false" and d0 == d1:
            return "unchanged"  # R2(B2): 연결 원본의 명시적 미선택 불변 + 표시 그대로 — 동명 option 의 표시 일치보다 우선
        if name and d1 is not None and d1 == name:
            return "confirmed"
        if pre.get("combo") and d0 != d1:
            return "unknown"  # 표시가 바뀌었지만 정확한 대응 없음(축약·가공 표시 등)
        if after not in valid:
            return "unknown"
        if o_live and after == "false":
            return "unchanged"  # (a) 연결된 원본의 정확한 근거가 미선택 그대로
        if post.get("c_live") is True and d0 is not None and d0 == d1 and d1 != name:
            return "unchanged"  # (b) 소유자의 정확한 선택 표시가 그대로이고 누른 option 이 아님
        return "unknown"

    async def _option_unchanged(self, post: PostConditionResult) -> bool:
        """click 성공 합류 지점: 보관한 option 의 선택이 확실히 그대로인가. 이동·새 탭·관계 탭 이동이 있었으면 기존 판정 우선."""
        pre, self._option_pre = self.__dict__.get("_option_pre"), None
        if not isinstance(pre, dict):
            return False
        if self._nav_info.get("nav_committed") or self.__dict__.get("_opened_pages") \
                or self.__dict__.get("_related_navs") \
                or any(str(s).startswith(_OPTION_NAV_SIGNALS) for s in post.signals):
            return False
        return self._option_verdict(pre, await self._option_state_after(pre)) == "unchanged"

    async def _click_purpose_signals(self, handle: ElementHandle) -> List[str]:
        """WS-90 (#245 B4): 효과 없는 click 의 목적 신호 — 격리 world, **실제로 클릭한 그 노드**에서만(R1 검증 B1).

        클릭 직전에 잡은 노드 정체(_capture_clicked_node: backendNodeId·loaderId)를 DOM.resolveNode 로 격리 world 에 다시
        잡아 판정한다 — css 재조회 후보(클릭 때 교체된 같은 selector 의 새 노드)를 쓰지 않는다. 그 노드가 끊김·문서 바뀜
        (loaderId)·정체 없음·판독 실패·다른 출처 iframe·이 액션 중 문서 이동(커밋) = [] (기준 실패 그대로)."""
        clicked = self.__dict__.get("_clicked_node")
        if clicked is None or self._nav_info.get("nav_committed") \
                or str(getattr(handle, "role", "") or "").lower() not in _CLICK_PURPOSE_ROLES:
            return []
        cdp, frame_id, backend, loader = clicked
        group = _ISO_GROUP_GATE

        async def run(context_id: int) -> Any:
            try:
                found = await cdp.send("DOM.resolveNode", {"backendNodeId": backend, "executionContextId": context_id,
                                                            "objectGroup": group})
                object_id = (found.get("object") or {}).get("objectId")
                if not object_id:
                    raise RuntimeError("클릭한 노드를 격리 world 에서 잡지 못함")
                called = await cdp.send("Runtime.callFunctionOn", {
                    "objectId": object_id, "functionDeclaration": _CLICK_PURPOSE_FN, "returnByValue": True})
                if called.get("exceptionDetails"):
                    raise RuntimeError("격리 world 판독 예외")
                return (called.get("result") or {}).get("value")
            finally:
                try:
                    await cdp.send("Runtime.releaseObjectGroup", {"objectGroup": group})
                except Exception:  # noqa: BLE001 — 문서가 이미 바뀜: 무해
                    pass

        try:
            info = await self._in_gate_world(cdp, frame_id, run, expect_loader=loader)
        except Exception:  # noqa: BLE001 — 의도된 fail-safe: 판독 불가·문서 바뀜 = 기준 실패 그대로
            return []
        if not isinstance(info, dict):
            return []
        if info.get("focus") is True:
            return ["focus_target"]
        if info.get("selected") is True:
            return ["target_selected"]
        return []

    async def _retry_unsatisfied(
        self,
        action: ActionType,
        handle: ElementHandle,
        params: Dict[str, Any],
        healed_flag: bool,
        before: Any,
        post: PostConditionResult,
    ) -> ActionResult:
        """사후조건 미충족(Silent Failure): 부작용 액션은 중단, 멱등 액션만 1회 재시도(WS-48 분해)."""
        # 사후조건 미충족 (Silent Failure)
        post_retry_safe = is_retry_safe(action, FailurePhase.POST_DISPATCH)
        if not post_retry_safe and action is ActionType.CLICK and self.__dict__.get("_late_outcome") != "none":
            # WS-90 (#245): 효과는 없지만 목적(편집 칸 포커스·탭/옵션 선택 상태)이 클릭한 그 노드에서 확인되면 성공.
            # 신호는 효과가 아니다(레시피 기대 신호에서 거른다 — recipes.recorder.signal_kinds).
            # WS-97 R2 (검증 B2): 늦은 효과 창이 근거 없이 끝났으면(none) 창 뒤에 다시 읽은 목적 신호로 성공시키지 않는다 —
            # 창 안 포커스는 근거가 아니다. 창 첫 주기(기준 유예와 같은 150ms)에 본 목적은 "purpose" 로 끝나 여기서 그대로 판정.
            purpose = await self._click_purpose_signals(handle)
            if purpose:
                return self._result(
                    success=True,
                    action=action,
                    retry_safe=False,
                    healed=healed_flag,
                    data=_with_click_point({
                        "signals": list(post.signals) + purpose,
                        "element_id": handle.element_id,
                    }),
                )
        if not post_retry_safe:
            # 이중 제출/결제 방지를 위해 재시도하지 않는다.
            return self._result(
                success=False,
                action=action,
                retry_safe=False,
                error_code=ErrorCode.TIMEOUT,
                error_message=(
                    # WS-97 B4: click 은 server_signals 관계 탭 오류 경로와 같은 함수. R4: 창이 근거 없이 끝났을 때만 3초
                    # 문구, 창 미진입(즉시 판정·창 첫 주기 목적 신호 "purpose")은 기준 문구 그대로.
                    click_unsatisfied_message(
                        post.detail,
                        window_entered=self.__dict__.get("_late_outcome") == "none",
                        document_aborted=bool(self._nav_info.get("nav_aborted")),
                    )
                    if action is ActionType.CLICK else
                    f"사후조건 미충족({post.detail}). "
                    f"{action.value}는 재시도 시 부작용이 중복될 수 있어 중단합니다."
                ),
                reobserve_required=True,
                healed=healed_flag,
            )

        # 멱등 액션만 1회 재시도
        _CLICK_POINT.set(None)
        try:
            await self._execute_element_action(action, handle, params)
        except (_ManualSiteRefused, _TargetRefused) as exc:
            return exc.result
        except _FixedNodeGone:
            return self._fixed_node_gone(action, healed_flag)
        except _CoveredRefused as exc:
            return self._covered_result(action, exc, healed_flag)
        except Exception as exc:  # noqa: BLE001
            return self._result(
                success=False,
                action=action,
                retry_safe=True,
                error_code=ErrorCode.ELEMENT_NOT_INTERACTABLE,
                error_message=f"재시도 실패: {public_error_text(exc)}",
                reobserve_required=True,
                healed=healed_flag,
            )

        retry_after = await self._capture_state(self.ctx.page, handle)
        retry_post = verify_post_condition(
            before,
            retry_after,
            expected_value=params.get("text") if action is ActionType.TYPE_TEXT else None,
            expected_checked=(
                params.get("checked") if action is ActionType.CHECK_BOX else None
            ),
            conceal_value=bool(params.get(_CONCEAL_KEY)),
        )
        return self._result(
            success=retry_post.satisfied,
            action=action,
            retry_safe=True,
            error_code=None if retry_post.satisfied else ErrorCode.TIMEOUT,
            error_message=(
                None if retry_post.satisfied else f"재시도 후에도 미충족({retry_post.detail})"
            ),
            data=_with_click_point({"signals": retry_post.signals, "retried": True}),
            healed=healed_flag,
            reobserve_required=not retry_post.satisfied,
        )

    # -- 치유 ---------------------------------------------------------------

    def _identity_changed_result(
        self,
        action: ActionType,
        error_code: ErrorCode,
        lead: str,
        before: Tuple[Optional[str], Optional[str]],
        after: Tuple[Optional[str], Optional[str]],
        data: Dict[str, Any],
    ) -> ActionResult:
        """제자리 교체 거부 응답: E_TOCTOU_MISMATCH 계열 + 재관찰 + element_changed/hint.

        이름·role 은 페이지가 정한 문자열이라 `safe_page_text` 로 제어문자를 보이는 표기로
        바꾸고 80자로 자른다. error_message 는 안내(hint)를 한 번만 싣는다 — staleness.detail
        에 같은 이름이 또 들어 있으므로 함께 붙이지 않는다(검증 NB-4: 같은 문자열 4중 적재).
        """
        b_role, b_name = (safe_page_text(v) for v in before)
        a_role, a_name = (safe_page_text(v) for v in after)
        hint = (
            f"요소가 바뀜(이전 {b_role} '{b_name}' → 현재 {a_role} '{a_name}') — 다시 관찰하라"
        )
        out = dict(data)
        out["element_changed"] = {
            "before": {"role": b_role, "name": b_name},
            "after": {"role": a_role, "name": a_name},
        }
        out["hint"] = hint
        return self._result(
            success=False,
            action=action,
            retry_safe=True,
            error_code=error_code,
            error_message=f"{lead}: {hint}",
            reobserve_required=True,
            data=out,
        )

    async def _attempt_heal(
        self, handle: ElementHandle, action: Optional[ActionType] = None
    ) -> HealingResult:
        """재관찰 후 자가 치유 사다리를 가동한다.

        ``action`` 이 부작용 액션이면 어느 단계든 role/name 이 바뀐 요소를 채택하지
        않는다(`actions.healing.heal` 채택 지점, `path_heal_allowed`).
        """
        self._healing_attempts += 1

        engine = self.ctx.engine
        before = getattr(engine, "handles", None)
        old_pins = {
            eid: (h.group_path, h.group_heading)
            for eid, h in (dict(before).items() if isinstance(before, dict) else [])
            if getattr(h, "group_path", None)
        }
        result = await engine.observe_page(
            page=self.ctx.page, cdp=self.ctx.cdp
        )
        await self._repin_after_reobserve(result.elements, old_pins)
        candidates: List[HealingCandidate] = []
        for observed in result.elements:
            h = self.ctx.engine.get_handle(observed.element_id)
            candidates.append(
                HealingCandidate(
                    element_id=observed.element_id,
                    role=observed.role,
                    name=observed.name,
                    css_path=h.css_path if h else "",
                    testid=h.testid if h else None,
                    is_shadow=observed.is_shadow,
                )
            )

        healing = heal(handle, await self._same_group_candidates(handle, candidates), action=action)
        if healing.healed:
            self._healing_successes += 1
            logger.debug("치유 성공: %s (%s)", healing.strategy, healing.reason)
        return healing

    async def _repin_after_reobserve(self, elements: Sequence[Any], old_pins: Dict[str, Tuple[str, Any]]) -> None:
        """WS-62 R1 R2: 치유의 재관찰이 핸들을 새로 만들어도 묶음 고정이 사라지지 않게 한다.

        1) 새 관찰에도 반복 묶음 주석(내부 고정)을 적용한다(새 핸들 전부). 2) 에이전트가 이전 관찰에서 받은 id 가
        고정돼 있었다면 그 선택 근거(구분 조상·지문)를 같은 id 의 새 핸들에 이어 준다 — id 는 이전 관찰을 보고 고른
        것이므로, 같은 id 가 다른 묶음의 대상이 됐으면 실행 직전 검증이 거부한다.
        WS-62 R12: 고정은 v1.16.0 원문(perception.repeated_v1160)만 — 승계도 v1.16.0 그대로(같은 id 면 css 와 무관).
        """
        from perception.repeated_v1160 import annotate_repeated

        engine = self.ctx.engine
        try:
            await annotate_repeated(self.ctx.page, engine, elements)
        except Exception as exc:  # noqa: BLE001 — 주석 실패는 아래 승계로만 고정한다
            logger.debug("치유 재관찰 묶음 주석 실패: %s", type(exc).__name__)
        for eid, (path, pin) in old_pins.items():
            h = engine.get_handle(eid)
            if h is not None:
                h.group_path, h.group_heading = path, pin

    async def _same_group_candidates(
        self, handle: ElementHandle, candidates: List[HealingCandidate]
    ) -> List[HealingCandidate]:
        """WS-62 B5: 쌍둥이 묶음에 든 대상이면 같은 구분 조상 안·같은 표제인 후보만 치유에 쓴다.

        role+이름만 보면 다른 달의 '19' 가 정상 치유로 채택된다. 확인을 못 하면 후보 없음(fail-closed).
        """
        if not getattr(handle, "group_path", None) or not candidates:
            return candidates
        from perception.repeated_v1160 import GROUP_FILTER_JS

        try:
            keep = await self.ctx.page.evaluate(GROUP_FILTER_JS, {
                "paths": [c.css_path for c in candidates],
                "groupPath": handle.group_path,
                "groupHeading": handle.group_heading,
            })
        except Exception:  # noqa: BLE001 — 묶음 확인 불가면 치유하지 않는다
            return []
        if not isinstance(keep, list) or len(keep) != len(candidates):
            return []
        return [c for c, ok in zip(candidates, keep) if ok is True]

    # -- 실행 ---------------------------------------------------------------

    async def is_sensitive_field(self, handle: ElementHandle) -> bool:
        """이 요소가 비밀번호 입력 필드인가.

        PRD 5.3은 "비밀번호 인풋 필드 자동 마스킹"을 규정하지만, 마스킹기
        혼자서는 판정할 수 없다:

        - 액션 파라미터의 키는 `text`라는 중립적 이름이라 키 기반 규칙에
          걸리지 않는다.
        - 값은 평범한 문자열이라 정규식으로도 잡히지 않는다.
        - 접근성 role로도 구분되지 않는다. 실측상 `input[type=password]`와
          일반 텍스트 입력이 **모두 role=textbox**다.

        DOM을 직접 아는 디스패처만이 판정할 수 있다. 실패 시 False를
        반환하되, 판정 실패가 곧 '안전함'을 뜻하지는 않는다는 점을
        호출자가 알아야 한다.
        """
        try:
            # R4: 목록이 있을 때의 입력(_bound_input) 중이면 입력할 그 노드로 — Locator 는 노드가 문서를 떠나면(adoptNode
            # 등) 같은 selector 의 새 노드를 기다린다.
            bound = _BOUND_NODE.get()
            locator = bound if bound is not None else self._locator_for(handle)
            return bool(await locator.evaluate(_PASSWORD_FIELD_JS))
        except Exception:  # noqa: BLE001
            return False

    async def _sensitive_field_soon(self, handle: ElementHandle, wait: bool) -> bool:
        """WS-111 (#258): 개행 입력의 부작용 뒤 민감 칸 판독 — is_sensitive_field 와 같은 판독이되 칸이 사라졌으면(문서가
        바뀜·제거) Locator 기본 대기(30초)를 쓰지 않는다. 그때까지의 민감 판정(sticky)은 부르는 쪽이 유지한다.

        wait=False(새 판정 대상)면 지금 있는 칸만 본다. wait=True(그 밖의 개행)면 짧은 상한까지 — Enter 의 공유 마감이 있으면
        그 마감을 막 넘길 때까지 기다려, 마감이 지난 뒤의 기존 판정(nav_settle=False 의 이동 시작)이 그대로 이어지게 한다."""
        if _BOUND_NODE.get() is not None:
            return await self.is_sensitive_field(handle)
        locator = self._locator_for(handle)
        try:
            if wait:
                watch = self.__dict__.get("_enter_watch")
                limit = watch.remaining() + 0.03 if watch is not None and watch.deadline is not None else _NEWLINE_READ_S
                try:
                    return bool(await locator.evaluate(_PASSWORD_FIELD_JS, timeout=limit * 1000))
                except Exception:  # noqa: BLE001 — 칸이 없으면 끝, 있는데 느렸으면 아래에서 마저 읽는다
                    pass
            return await self._unless_leaving(locator.evaluate_all(
                f"els => els.length === 1 && ({_PASSWORD_FIELD_JS})(els[0])")) is True
        except Exception:  # noqa: BLE001 — 못 읽음: 기존 판독 실패와 같다
            return False

    async def _unless_leaving(self, reading: Any) -> Any:
        """WS-111 (#258): 개행 입력 뒤 판독(reading)을 기다린다 — 그 Enter 로 시작된 문서 요청이 미결이면 새 문서가 올
        때까지 막히는 대신 짧은 상한(Enter 의 공유 마감, 없으면 _NEWLINE_READ_S)에서 TimeoutError. 그 밖에는 느린 페이지도
        끝까지 기다린다 — 민감 판독을 시간 때문에 놓치지 않는다."""
        task = asyncio.ensure_future(reading)
        try:
            while True:
                watch = self.__dict__.get("_enter_watch")
                leaving = watch is not None and watch.leaving()
                limit = _NEWLINE_READ_S if leaving and watch.deadline is None else 0.05
                if leaving and watch.deadline is not None:
                    limit = max(limit, watch.remaining())
                done, _ = await asyncio.wait({task}, timeout=limit)
                if done:
                    return task.result()
                if leaving:
                    raise asyncio.TimeoutError()
        finally:
            task.cancel()

    async def _mark_sensitive_input(
        self, handle: ElementHandle, params: Dict[str, Any], text: str, after_input: bool = False,
        target: Any = None, fixed: bool = False, soon: Optional[bool] = None,
    ) -> None:
        """입력 액션의 한 시점에서 민감 칸을 판정하고, 민감이면 친 값을 등록한다(WS-55 R2).

        이미 민감으로 판정됐거나(sticky) SecretStore 해석 값(_CONCEAL_KEY)이면 다시 보지 않는다. 민감이면
        params 에 _CONCEAL_KEY 를 붙여 액션 끝까지(사후조건·재시도 신호) 값을 싣지 않게 한다 — params 는
        dispatch() 가 만든 사본이라 호출자 트레이스에는 나타나지 않는다.
        """
        if params.get(_CONCEAL_KEY):
            return
        if not await (self.is_sensitive_field(handle) if soon is None
                      else self._sensitive_field_soon(handle, soon)):
            # WS-85 (#218, 리뷰 B4): 입력 직후 격리 world 의 activeElement(키가 실제로 간 곳)가 비밀번호 칸이면 OR — 페이지가
            # type getter 를 바꿔도 원본 type 을 본다. 결속이 필요 없는 판독이라 입력 직후에만 보고, 못 읽으면 지금 동작 그대로
            # (일반 입력을 비밀로 등록하는 과잉 가림 금지).
            # R1 (검증 B1): 그 activeElement 가 **입력한 그 노드**(target 의 식별 열쇠와 같음)일 때만 — 입력 완료 이벤트가
            # 포커스를 다른 비밀번호 칸으로 옮겼다고 검색어를 비밀로 등록하지 않는다(다르거나 못 읽으면 기준 동작).
            if not after_input or target is None:
                return
            try:
                focus = await (self._isolated_focus_field() if soon is None
                               else self._unless_leaving(self._isolated_focus_field()))
            except asyncio.TimeoutError:  # WS-111: 떠나는 문서 — 못 읽음(기존과 같다)
                return
            if not (isinstance(focus, dict) and focus.get("s") is True):
                return
            key = await self._target_node_key(target, fixed)  # 격리 판독이 비밀번호 칸일 때만(평범한 입력 왕복 0)
            if not (key and focus.get("k") == key):
                return
        from security.secret_registry import register_secret_values

        register_secret_values([text])
        params[_CONCEAL_KEY] = True

    async def _mark_concealed_field(self) -> None:
        """R1 (검증 B3): 가림 입력(SecretStore 값·민감 칸)을 친 뒤 키를 받는 노드(_FOCUS_NODE_JS)를 **격리 world** 가림 표식
        집합(_CONCEALED_SET, WeakSet)에 넣는다 — 뒤의 press_key Enter 판정(enterFacts.concealed)이 type_text(press_enter)·개행의
        _CONCEAL_KEY 판정과 같은 결론(민감 칸 HIGH)을 낸다. 노드 identity 라 페이지가 칸을 옮겨도 남고, 새 문서면 사라진다.
        가림 입력에서만 부른다(평범한 입력 왕복 0). 못 하면 조용히 — 그때 press_key 는 기존 판정(사용자 결정 대기 #240)."""
        expr = ("(() => { const n = (" + _FOCUS_NODE_JS.strip() + ")(); "
                "if (!(n && typeof n === 'object' && n.tagName)) return false; "
                "const g = globalThis; if (!g." + _CONCEALED_SET + ") g." + _CONCEALED_SET + " = new WeakSet(); "
                "g." + _CONCEALED_SET + ".add(n); return true; })()")
        self._concealed_marked = True  # 평가가 실패해도 — 뒤 대체 입력의 해제 확인은 표식이 없으면 아무것도 하지 않는다
        try:
            top = self._top_page()
            cdp = await self._gate_cdp_for(top)

            async def run(context_id: int) -> Any:
                return await cdp.send("Runtime.evaluate", {
                    "expression": expr, "contextId": context_id, "returnByValue": True})

            await asyncio.wait_for(self._in_gate_world(cdp, "", run), 2.0)  # 문서 이동 중 멈춤 상한
        except Exception:  # noqa: BLE001 — 의도된 fail-safe(표식 없음 = 지금 판정)
            return

    async def _unmark_concealed_field(self, target: Any, fixed: bool, text: str) -> None:
        """WS-88 R2 (재검증 C1): 가림 표식은 '지금 그 칸에 비밀 값이 들어 있다' — 도구가 그 칸의 값을 **통째로 바꾸는** 평범한
        입력(clear 후 입력, 성공)을 마쳤으면 표식을 지운다. 성공한 대체 입력 뒤에만 부르고(덧붙임·입력 실패는 부르지 않음),
        격리 world 에서 키를 받는 노드가 표식된 노드이고, 입력한 그 노드(식별 열쇠)이며, 그 값이 친 글자와 **정확히 같을** 때만
        지운다. 하나라도 아니거나 못 읽으면 유지(fail-closed — press_key Enter 는 민감 칸 HIGH). 페이지가 스스로 값을 지운
        경우는 바꾸지 않는다(유지). 표식을 넣은 적이 없으면 왕복 0."""
        if not self._concealed_marked:
            return
        key = await self._target_node_key(target, fixed)
        if not key:
            return
        expr = ("(() => { const n = (" + _FOCUS_NODE_JS.strip() + ")(); "
                "if (!(n && typeof n === 'object' && n.tagName)) return false; "
                "const cs = globalThis." + _CONCEALED_SET + "; "
                "if (!(cs && typeof cs.has === 'function' && cs.has(n))) return false; "
                "if ((" + _NODE_KEY_JS.strip() + ")(n) !== " + json.dumps(key) + ") return false; "
                "if (typeof n.value !== 'string' || n.value !== " + json.dumps(text) + ") return false; "
                "cs.delete(n); return true; })()")
        try:
            top = self._top_page()
            cdp = await self._gate_cdp_for(top)

            async def run(context_id: int) -> Any:
                return await cdp.send("Runtime.evaluate", {
                    "expression": expr, "contextId": context_id, "returnByValue": True})

            await asyncio.wait_for(self._in_gate_world(cdp, "", run), 2.0)
        except Exception:  # noqa: BLE001 — 의도된 fail-closed(표식 유지 = 민감 칸 판정)
            return

    @staticmethod
    async def _target_node_key(target: Any, fixed: bool) -> Optional[str]:
        """R1 (검증 B1): 입력 대상 노드의 식별 열쇠(_NODE_KEY_JS). 못 읽으면 None(격리 OR 에 더하지 않는다)."""
        try:
            if fixed:
                key = await asyncio.wait_for(target.evaluate(_NODE_KEY_JS), _KEY_FIELD_TIMEOUT_S)
            else:
                key = await target.evaluate(_NODE_KEY_JS, timeout=int(_KEY_FIELD_TIMEOUT_S * 1000))
        except Exception:  # noqa: BLE001
            return None
        return key if isinstance(key, str) and key else None

    async def _register_field_value(self, target: Any, quick: bool = False) -> None:
        """민감 칸의 현재 값 전체를 자격증명 등급으로 등록한다(WS-78 NB1). 못 읽으면 조용히(친 text 는 이미 등록).
        quick(WS-111 #258 개행 입력): 칸이 떠난 문서에 있었으면 다시 나타나기를 기다리지 않는다."""
        script = "el => typeof el.value === 'string' ? el.value : ''"
        try:
            if quick:
                if callable(getattr(target, "evaluate_all", None)):
                    read = target.evaluate_all(f"els => els.length === 1 ? ({script})(els[0]) : ''")
                else:
                    read = target.evaluate(script)
                value = await self._unless_leaving(read)
            else:
                value = await target.evaluate(script)
        except Exception:  # noqa: BLE001
            return
        if isinstance(value, str) and value:
            from security.secret_registry import register_secret_values

            register_secret_values([value])

    def _locator_for(self, handle: ElementHandle) -> Any:
        """요소를 지목하는 Playwright 로케이터를 만든다.

        shadow DOM 요소는 CSS 경로로 안정적으로 지목할 수 없다.
        Playwright의 CSS 엔진이 shadow 경계를 자동 관통하므로, shadow
        내부에서 고유한 경로도 document 전체에서는 여러 요소에 매칭된다.
        실측 — MDN에서 shadow 내부 'button' 경로가 18개 요소에 매칭되어
        항상 첫 번째(display:none) 요소가 잡히고 클릭이 실패했다.

        따라서 shadow 요소는 접근성 role+name으로 지목한다. 이것이
        shadow 경계와 무관하게 동작하는 유일한 안정적 수단이다.
        """
        page = self.ctx.page
        selector = handle.css_path or ""

        if getattr(handle, "is_shadow", False) and handle.name:
            role = (handle.role or "").strip()
            try:
                if role and role not in ("generic", "none"):
                    loc = page.get_by_role(role, name=handle.name, exact=True)
                else:
                    loc = page.get_by_text(handle.name, exact=True)
                return loc.first
            except Exception:  # noqa: BLE001
                # 의도된 fail-safe(WS-48 점검): role/text 로케이터를 못 만들면 아래 CSS 경로로 내려간다.
                pass

        return page.locator(selector).first

    async def _execute_element_action(
        self, action: ActionType, handle: ElementHandle, params: Dict[str, Any]
    ) -> None:
        """요소 대상 액션을 실제로 발송한다."""
        pin = self._current_pin()
        if self._manual_active():
            # WS-64 R4: 목록이 있으면 판정과 실행 사이에 대기를 두지 않는다(_bound_input) — 해석 → 효과 없는 대기 →
            # 소유 프레임 관문·결속 → 대기 없는 즉시 입력. 승인 노드(pin)도 같은 순서(다시 해석하지 않음).
            await self._bound_input(action, handle, params, pin)
            return
        # WS-56 R1 B1: 승인으로 연 호출은 잡아 둔 그 노드 핸들로만 — 로케이터를 다시 풀면(같은 css 의 새 노드)
        # 다른 노드를 누를 수 있다. 그 노드가 떨어졌으면 Playwright 가 예외(발송 실패, 누르지 않음).
        if pin is not None:
            await self._send_to_target(action, handle, params, pin.node, fixed=True)
        elif self._live_fence() is not None and self._fence_binds(action, params):
            # WS-85 R1 (검증 B2·B3): 게이트가 판정한 그 노드·그 문서에만 — 다르면 다시 판정하거나 거부.
            await self._fenced_input(action, handle, params)
        else:
            await self._send_to_target(action, handle, params, self._locator_for(handle), fixed=False)

    async def _bound_input(self, action: ActionType, handle: ElementHandle, params: Dict[str, Any], pin: Any) -> None:
        """WS-64 R4: 목록이 있을 때의 요소 입력 — 판정(관문)과 실행 사이에 actionability 대기를 두지 않는다.

        R3 은 고정 노드로 Playwright 의 대기(비활성·가려짐)를 그대로 썼다: 대기 동안 같은 문서 SPA 재렌더로 노드가 바뀌면
        정상 입력을 거부했고(B1), 노드가 adoptNode 로 목록 iframe 문서에 옮겨져도 연결돼 있으니 그대로 입력했다(B2).
        여기서는 전체 기한(_BOUND_DEADLINE_S) 안에서 반복한다:
          1. 해석: locator → 노드. 처음 해석한 노드의 문서를 관문 통과 문서로 둔다. 다시 해석한 노드가 다른 문서면(최상위·
             대상 프레임 문서 교체) R3 대로 '대상 바뀜'. 같은 문서면 기존 신원 검사(role·이름·묶음)를 다시 적용한다.
          2. 대기(효과 없음): 관문 한 번 뒤 페이지 안 actionability 확인(_ACTIONABLE_JS — 보임·활성·편집 가능·안정·hit
             target; Playwright trial 은 실제 마우스 이벤트를 보내 쓰지 않음)을 짧은 조각으로, 같은 평가 안에서 소유 문서
             결속도 본다(다른 문서면 _bind_or_gate). 노드가 떨어지면 1 로.
          3·4. 입력 호출마다 공통 관문 → 결속(소유 문서가 바뀌었으면 실제 소유 프레임으로 관문: 목록이면 manual_site,
             아니면 '대상 바뀜') → 대기 없는(force) 즉시 입력. 관문과 입력 사이에는 결속 확인 CDP 왕복 하나뿐이다.
        입력을 하나도 보내기 전 노드가 떨어지면 1 로, 일부 보낸 뒤면 '대상 바뀜'(남은 단계를 새 노드로 보내지 않음).
        """
        loop = asyncio.get_running_loop()
        deadline = loop.time() + _BOUND_DEADLINE_S
        first_doc: Any = None
        progress: Dict[str, bool] = {"sent": False}
        last: Optional[BaseException] = None
        while True:
            remaining_ms = (deadline - loop.time()) * 1000
            if remaining_ms <= 0:
                raise TimeoutError(f"{int(_BOUND_DEADLINE_S * 1000)}ms 안에 입력 가능한 대상을 찾지 못했습니다: {last}")
            if pin is not None:
                node = pin.node
            else:
                node = await self._locator_for(handle).element_handle(timeout=max(1, int(remaining_ms)))
            try:
                if first_doc is None:
                    first_doc = await node.evaluate_handle("n => n.ownerDocument")
                elif pin is None:
                    await self._reresolved_check(action, handle, params, node, first_doc)
                # 대기(스크롤 포함) 전에도 관문 — 치유·재해석 사이 목록 문서로 바뀌었으면 그 문서에서 기다리지도 않는다.
                await self._manual_guard(action, params)
                if pin is None and self._live_fence() is not None and self._fence_binds(action, params):
                    # WS-85 R2 (재검증 B3 형제): 목록이 있어도 _fenced_input 과 같은 묶음 — 문서 대조 후 이 노드가 게이트가
                    # 판정한 노드가 아니면 다시 판정(허용 + 판정 노드가 이 노드일 때만). 다시 해석한 노드도 이 자리를 지난다.
                    refused = await self._fence_refusal(action)
                    if refused is not None:
                        raise _TargetRefused(refused)
                    await self._fence_bind_node(action, handle, params, node)
                point = await self._wait_actionable(action, params, node, first_doc, deadline)
                token = _BOUND_NODE.set(node)  # 민감 칸 판정도 입력할 그 노드로(is_sensitive_field)
                try:
                    await self._send_to_target(action, handle, params, node, fixed=True, bind=first_doc,
                                               progress=progress, point=point)
                finally:
                    _BOUND_NODE.reset(token)
                return
            except (_ManualSiteRefused, _ProtectedSaveRefused, _FixedNodeGone, _TargetRefused, _CoveredRefused):
                raise
            except _NodeDetached as exc:
                last = exc
            except Exception as exc:  # noqa: BLE001 — 노드가 떨어졌으면 다시 해석, 아니면 원래 실패 그대로
                if await self._node_connected(node):
                    raise
                last = exc
            if pin is not None or progress["sent"]:
                # 승인 노드는 다시 해석하지 않는다 / 일부 입력 뒤라 새 노드로 이어 보내지 않는다.
                raise _FixedNodeGone(str(last)) from last

    async def _reresolved_check(
        self, action: ActionType, handle: ElementHandle, params: Dict[str, Any], node: Any, first_doc: Any
    ) -> None:
        """R4 B1: 다시 해석한 노드 — 관문 통과 문서가 아니면 '대상 바뀜', 같은 문서면 기존 신원 검사를 다시 적용."""
        try:
            state = await node.evaluate(_BIND_JS, first_doc)
        except Exception as exc:  # noqa: BLE001 — 다른 실행 문맥(문서 교체)·문서 소멸
            raise _FixedNodeGone(str(exc)) from exc
        if state == 0:
            raise _NodeDetached("Element is not attached to the DOM")
        if state != 1:
            raise _FixedNodeGone("document changed")
        st = await verify_staleness(
            self.ctx.page, handle, handle.epoch,
            expected_role=params.get("expected_role"), expected_name=params.get("expected_name"),
        )
        if st.fresh:
            if await self._panel_heading_changed(handle):  # WS-82(#157): 다시 해석한 노드도 같은 더하기 확인
                raise _TargetRefused(self._panel_heading_refusal(action))
            return
        if st.reason is StalenessReason.NODE_DETACHED:
            raise _NodeDetached(st.detail)
        before_role = params.get("expected_role") or handle.role
        before_name = params.get("expected_name") if params.get("expected_name") is not None else handle.name
        raise _TargetRefused(self._identity_changed_result(
            action, st.error_code or ErrorCode.TOCTOU_MISMATCH,
            f"Staleness 검증 실패({st.reason.value}) — 다시 해석한 대상이 관찰한 요소가 아님",
            (before_role, before_name), (st.observed_role, st.observed_name), {},
        ))

    async def _wait_actionable(
        self, action: ActionType, params: Dict[str, Any], node: Any, first_doc: Any, deadline: float
    ) -> Optional[Dict[str, float]]:
        """R4 2: 효과 없는 대기 — 조각마다 페이지 안에서 결속(소유 문서)과 actionability 를 함께 본다(_ACTIONABLE_JS).

        다른 문서 소유(adoptNode)면 그 실제 소유 프레임으로 관문(_bind_or_gate), 떨어졌으면 _NodeDetached(다시 해석).
        WS-79: 반환 None = 가운데로(기존 force 입력), {x, y} = 가운데가 덮여 고른 덮이지 않은 대상 점(비 force 로 보냄).
        기한까지 덮여 있었으면 _CoveredRefused."""
        kind = _ACTIONABLE_KIND.get(action)
        if kind is None:  # 업로드: set_input_files 는 actionability 대기가 없다 — 결속만
            await self._bind_or_gate(action, params, node, first_doc)
            return None
        loop = asyncio.get_running_loop()
        why: Any = None
        while True:
            remaining_ms = (deadline - loop.time()) * 1000
            if remaining_ms <= 0:
                if why == "not hit target":
                    raise _CoveredRefused(covered_by_view(await self._cover_judge(node)))
                raise TimeoutError(f"대상이 {int(_BOUND_DEADLINE_S * 1000)}ms 안에 입력 가능해지지 않았습니다")
            try:
                why = await node.evaluate(_ACTIONABLE_JS, [first_doc, kind, int(min(_WAIT_SLICE_MS, remaining_ms))])
            except Exception as exc:  # noqa: BLE001 — 문서 소멸·문맥 교체
                raise _NodeDetached(str(exc)) from exc
            if why == "ok":
                return None
            point = _actionable_point(why)
            if point is not None:
                return point  # WS-79: 가운데가 덮여 같은 평가에서 고른 덮이지 않은 대상 점(비 force 로 보냄)
            if why in ("detached", "moved"):
                # moved → 실제 소유 프레임 관문(목록이면 manual_site)·'대상 바뀜', detached → 다시 해석(_NodeDetached)
                await self._bind_or_gate(action, params, node, first_doc)
                continue
            if (deadline - loop.time()) <= 0:
                if why == "not hit target":
                    # WS-79: 기한까지 덮여 있었다 — 고정 문구 + covered_by(입력 없음).
                    raise _CoveredRefused(covered_by_view(await self._cover_judge(node)))
                raise TimeoutError(f"대상이 {int(_BOUND_DEADLINE_S * 1000)}ms 안에 입력 가능해지지 않았습니다({why})")

    async def _bind_or_gate(self, action: ActionType, params: Dict[str, Any], node: Any, first_doc: Any) -> None:
        """R4 3: 노드가 관문 통과 문서에 그대로 붙어 있는가. 다른 문서(adoptNode)면 그 실제 소유 프레임으로 관문 —
        목록이면 manual_site 거부, 아니면 '대상 바뀜'. 떨어졌으면 _NodeDetached."""
        try:
            state = await node.evaluate(_BIND_JS, first_doc)
        except Exception as exc:  # noqa: BLE001 — 문서 소멸·문맥 교체
            raise _NodeDetached(str(exc)) from exc
        if state == 1:
            return
        if state == 0:
            raise _NodeDetached("Element is not attached to the DOM")
        try:
            owner = await node.owner_frame()
        except Exception:  # noqa: BLE001 — 소유 프레임을 못 읽음: '대상 바뀜'
            owner = None
        if owner is not None:
            refused = await self._manual_site_refusal(action, params, frame=owner)
            if refused is not None:
                raise _ManualSiteRefused(refused)
        raise _FixedNodeGone("owner document changed")

    @staticmethod
    async def _node_connected(node: Any) -> bool:
        """R3 B1: 고정 노드가 아직 그 문서에 붙어 있는가(문서가 사라졌으면 평가 자체가 실패 → False)."""
        try:
            return bool(await node.evaluate("n => n.isConnected"))
        except Exception:  # noqa: BLE001
            return False

    # -- WS-80 (#206): select 선택지 해석·확인·표시 -------------------------------------------

    async def _select_eval(self, fn: str, arg: Any, handle: Any, target: Any, fixed: bool) -> Any:
        """select 페이지 함수 fn(el, arg) 평가 — **격리 world** 에서만(페이지 world prototype·내장객체 위조가 닿지 않음).

        최상위 문서·shadow 아님이면 css 경로의 노드로(isolated_eval). 프레임·shadow(R1)는 그 프레임의 격리 world 에서 같은
        노드를 잡는다(_select_eval_scoped). 격리 world 를 못 얻음·노드를 못 정함·평가 실패면 None — 페이지 world 로 내려가지
        않는다(fail-closed: 해석은 기준 호출 그대로, 확인은 기존 사후조건 판정)."""
        css = getattr(handle, "css_path", "") or ""
        if not css:
            return None
        if self.ctx.root_page is None and not getattr(handle, "is_shadow", False):
            from perception.select_options import node_expr

            try:
                out = await self.isolated_eval(node_expr(fn, css, arg))
            except Exception:  # noqa: BLE001 — 격리 world 를 못 만듦: 판정 불가
                return None
            return out if isinstance(out, dict) and out.get("verdict") != "gone" else None
        out = await self._select_eval_scoped(fn, arg, handle, target, fixed)
        return out if isinstance(out, dict) and out.get("verdict") != "gone" else None

    async def _select_frame_world(self) -> Optional[Tuple[Any, str, bool]]:
        """지금 대상 문서(최상위 또는 switch_frame 한 프레임)의 (CDP 세션, frameId, 다른 출처 iframe 세션인가). 못 정하면 None.

        다른 출처 iframe(OOPIF)은 그 프레임의 CDP 세션(루트 frameId), 같은 프로세스 프레임은 최상위 게이트 세션의 프레임
        트리에서 (name, url) 조상 사슬이 정확히 하나로 맞는 frameId 를 쓴다(둘 이상이면 None — 다른 프레임을 읽지 않는다)."""
        top = self._top_page()
        frame = self.ctx.page if self.ctx.root_page is not None else None
        if frame is None or frame is getattr(top, "main_frame", None):
            return await self._gate_cdp_for(top), "", False
        oopif = await self._select_oopif_cdp(top, frame)
        if oopif is not None:
            tree = (await oopif.send("Page.getFrameTree")).get("frameTree") or {}
            root_id = str((tree.get("frame") or {}).get("id") or "")
            return (oopif, root_id, True) if root_id else None
        chain: List[Tuple[str, str]] = []
        cur = frame
        while cur is not None and cur is not getattr(top, "main_frame", None):
            chain.append((str(cur.name or ""), str(cur.url or "")))
            cur = cur.parent_frame
        if cur is None:
            return None
        chain.reverse()
        cdp = await self._gate_cdp_for(top)
        tree = (await cdp.send("Page.getFrameTree")).get("frameTree") or {}
        level = [tree]
        for name, url in chain:
            nxt = []
            for node in level:
                for child in node.get("childFrames") or []:
                    f = child.get("frame") or {}
                    if str(f.get("name") or "") == name and str(f.get("url") or "") + str(f.get("urlFragment") or "") == url:
                        nxt.append(child)
            level = nxt
        if len(level) != 1:
            return None
        frame_id = str((level[0].get("frame") or {}).get("id") or "")
        return (cdp, frame_id, False) if frame_id else None

    async def _select_oopif_cdp(self, top: Any, frame: Any) -> Any:
        """다른 출처 iframe 이면 그 프레임의 CDP 세션(프레임마다 하나, 재사용), 아니면 None(Playwright 가 거부)."""
        cache = self.__dict__.setdefault("_select_oopif_sessions", {})
        entry = cache.get(id(frame))
        if entry is not None and entry[0] is frame:
            return entry[1]
        try:
            session = await top.context.new_cdp_session(frame)
        except Exception:  # noqa: BLE001 — 같은 프로세스 프레임: 최상위 세션으로
            return None
        cache[id(frame)] = (frame, session)
        return session

    async def _select_same_box(self, cdp: Any, object_id: str, target: Any, fixed: bool, oopif: bool) -> bool:
        """격리 world 노드와 Playwright 입력 대상이 같은 자리(테두리 상자 1px 이내)인가 — role+name 로케이터·잡아 둔 노드처럼
        css 경로로 지목하지 않는 대상의 동일성 확인. 두 값 모두 CDP 판독(페이지 JS 가 바꿀 수 없음). 못 읽으면 False."""
        model = (await cdp.send("DOM.getBoxModel", {"objectId": object_id})).get("model") or {}
        quad = model.get("border") or []
        if len(quad) != 8:
            return False
        xs, ys = quad[0::2], quad[1::2]
        mine = [min(xs), min(ys), max(xs) - min(xs), max(ys) - min(ys)]
        if oopif:  # Playwright 는 다른 출처 iframe 의 상자에 프레임 요소 상자를 더한다 — 같은 기준으로 맞춘다
            owner = await self.ctx.page.frame_element()
            off = await owner.bounding_box()
            if not off:
                return False
            mine[0] += off["x"]
            mine[1] += off["y"]
        box = await (target.bounding_box() if fixed else target.bounding_box(timeout=5000))
        if not box:
            return False
        theirs = [box["x"], box["y"], box["width"], box["height"]]
        return all(abs(a - b) <= 1.0 for a, b in zip(mine, theirs))

    async def _select_eval_scoped(self, fn: str, arg: Any, handle: Any, target: Any, fixed: bool) -> Any:
        """프레임·shadow 의 select 함수 평가(R1) — 그 프레임의 격리 world 에서 css 경로에 맞는 노드가 정확히 1개일 때만.

        css 로 지목하지 않는 입력 대상(shadow 의 role+name 로케이터·잡아 둔 노드)은 그 노드와 같은 자리인지도 본다. 실패면 None."""
        from perception.select_options import call_fn, deep_node_expr

        css = handle.css_path
        check_box = bool(fixed or getattr(handle, "is_shadow", False))
        try:
            world = await self._select_frame_world()
            if world is None:
                return None
            cdp, frame_id, oopif = world

            async def run(context_id: int) -> Any:
                found = await cdp.send("Runtime.evaluate", {
                    "expression": deep_node_expr(css), "contextId": context_id, "returnByValue": False})
                object_id = (found.get("result") or {}).get("objectId")
                if found.get("exceptionDetails") or not object_id:
                    return None
                try:
                    if check_box and not await self._select_same_box(cdp, object_id, target, fixed, oopif):
                        return None
                    called = await cdp.send("Runtime.callFunctionOn", {
                        "objectId": object_id, "functionDeclaration": call_fn(fn),
                        "arguments": [{"value": arg}], "returnByValue": True})
                finally:
                    try:
                        await cdp.send("Runtime.releaseObject", {"objectId": object_id})
                    except Exception:  # noqa: BLE001 — 문서가 이미 바뀜: 무해
                        pass
                if called.get("exceptionDetails"):
                    return None
                return (called.get("result") or {}).get("value")

            return await self._in_gate_world(cdp, frame_id, run)
        except Exception:  # noqa: BLE001 — 격리 world 를 못 얻음: 판정 불가(fail-closed)
            return None

    async def _select_display_scoped(self, expression: str) -> Any:
        """프레임 관찰의 선택지 표시 식을 그 프레임의 격리 world 에서 평가(R1). 못 하면 RuntimeError(표시 생략)."""
        world = await self._select_frame_world()
        if world is None:
            raise RuntimeError("프레임 격리 world 없음")
        cdp, frame_id, _ = world

        async def run(context_id: int) -> Any:
            return await cdp.send("Runtime.evaluate", {
                "expression": expression, "contextId": context_id, "returnByValue": True})

        res = await self._in_gate_world(cdp, frame_id, run)
        if not isinstance(res, dict) or res.get("exceptionDetails"):
            raise RuntimeError("프레임 격리 world 평가 실패")
        return (res.get("result") or {}).get("value")

    async def _resolve_select(self, handle: Any, params: Dict[str, Any], target: Any, fixed: bool) -> Optional[Dict[str, Any]]:
        """select_option 인자 해석(관문 앞 1회). 반환 verdict: ok(index·value·label) / fail(reason·indices) / index(total) /
        not_select / gone, 또는 None(해석 불가 — 기존 Playwright 호출 그대로)."""
        from perception.select_options import RESOLVE_FN

        if params.get("value") is not None:
            arg: Dict[str, Any] = {"value": str(params["value"])}
        else:
            arg = {"index": int(params.get("index") or 0)}
        out = await self._select_eval(RESOLVE_FN, arg, handle, target, fixed)
        return out if isinstance(out, dict) and isinstance(out.get("verdict"), str) else None

    def _select_refusal(self, action: ActionType, handle: Any, params: Dict[str, Any],
                        resolved: Optional[Dict[str, Any]]) -> Optional[ActionResult]:
        """해석 결과 → 거부 응답(입력 없음 — retry_safe) 또는 None(진행). 후보는 index 만(라벨 글자 없음)."""
        from perception import select_options as so

        if resolved is None:
            return None
        verdict = resolved.get("verdict")
        if verdict == "fail":
            reason = str(resolved.get("reason"))
            if reason not in so.FAIL_MESSAGES:
                return None
            indices = [int(i) for i in resolved.get("indices") or [] if isinstance(i, int)][:so.MAX_CANDIDATES]
            cand: Dict[str, Any] = {"reason": reason, "indices": indices}
            total = resolved.get("total")
            if isinstance(total, int) and total > len(indices):
                cand["total"] = total
            return self._result(success=False, action=action, retry_safe=True, error_code=ErrorCode.OPTION_NOT_FOUND,
                                error_message=so.FAIL_MESSAGES[reason], data={"select_candidates": cand})
        if verdict == "index":
            total = resolved.get("total")
            index = int(params.get("index") or 0)
            if isinstance(total, int) and not 0 <= index < total:
                return self._result(success=False, action=action, retry_safe=True,
                                    error_code=ErrorCode.OPTION_NOT_FOUND,
                                    error_message=so.FAIL_MESSAGES["out_of_range"],
                                    data={"select_candidates": {"reason": "out_of_range", "total": total}})
            return None
        if verdict == "not_select" and getattr(handle, "role", None) == "combobox":
            # T3: 대리 위젯 — 숨긴 select 에 값을 넣거나 짝을 짓지 않는다(고정 안내만).
            return self._result(success=False, action=action, retry_safe=True,
                                error_code=ErrorCode.ELEMENT_NOT_INTERACTABLE, error_message=so.PROXY_HINT,
                                data={"hint": so.PROXY_HINT})
        return None

    async def describe_proxy_for_gate(self, element_id: Any) -> Optional[Dict[str, Any]]:
        """WS-84 (#224): 대상이 구조로 증명된 대리 위젯(숨긴 select 의 짝)이면 {"field": 숨긴 select 의 필드 라벨}, 아니면 None.

        HITL 강화 전용(판정 입력에 더하기만) — 판정은 격리 world(_select_eval)에서만, combobox·option(R1: 위젯이 소유한 listbox
        항목)이 아니거나 못 읽거나 짝이
        증명되지 않거나 필드 라벨이 없으면 None(기준 판정 그대로)."""
        from perception.select_options import proxy_fn

        handle = self.ctx.engine.get_handle(element_id) if element_id else None
        if handle is None or getattr(handle, "role", None) not in ("combobox", "option") \
                or getattr(handle, "is_shadow", False):
            return None
        out = await self._select_eval(proxy_fn(), {}, handle, None, False)
        field = out.get("field") if isinstance(out, dict) and out.get("verdict") == "proxy" else None
        return {"field": field} if isinstance(field, str) and field.strip() else None

    async def describe_proxy_selector_for_gate(self, selector: str) -> Optional[Dict[str, Any]]:
        """WS-84 R1 (검증 B1): click(selector) 대상의 증명된 대리 위젯 필드 라벨 — describe_proxy_for_gate 의 selector 판.

        Playwright 로케이터가 정확히 1개이고, 격리 world 에서 같은 selector(css)가 문서·열린 shadow 전체에서 정확히 1개이며 두
        노드가 같은 자리(테두리 상자, CDP 판독)일 때만 그 노드로 판정한다(_select_eval_scoped). 위젯 안쪽 요소(표시 칸·화살표)는
        그 위젯으로, 위젯이 소유한 listbox 항목은 그 위젯으로 귀속(pxOwner). css 가 아닌 selector·못 읽음·짝 미증명은 None."""
        from types import SimpleNamespace

        from perception.select_options import proxy_fn

        try:
            locator = self.ctx.page.locator(selector)
            count = await locator.count()
            ended = await self._selector_zero_end(count)
            if ended is not None:
                return ended  # WS-111: 0개를 본 호출은 여기서 끝난다
            if count != 1:
                return None
        except Exception as exc:  # noqa: BLE001 — 의도된 fail-safe: 못 읽음 = 기준 판정 그대로(강화만)
            return self._selector_syntax_end(exc)
        node = SimpleNamespace(css_path=selector, is_shadow=False)
        out = await self._select_eval_scoped(proxy_fn(), {}, node, locator.first, True)
        field = out.get("field") if isinstance(out, dict) and out.get("verdict") == "proxy" else None
        return {"field": field} if isinstance(field, str) and field.strip() else None

    async def _annotate_select_options(self, page: Any, elements: Any, data: Dict[str, Any]) -> None:
        """관찰 data 에 select 선택지 블록(data.select_options)을 싣는다 — 관찰된 combobox 가 없으면 평가하지 않는다(바이트·
        비용 그대로). 표시 전용(핸들·실행 무관): 실패해도 관찰은 그대로 성공한다."""
        from perception import select_options as so

        try:
            targets, handles = so.select_targets(self.ctx.engine, elements)
            if not targets:
                return
            if self.ctx.root_page is None:
                raw = await self.isolated_eval(so.display_expr(targets))
            else:  # R1: 프레임도 그 프레임의 격리 world 에서만(페이지 world 에서 읽은 라벨 순서는 싣지 않는다)
                raw = await self._select_display_scoped(so.display_expr(targets))
        except Exception as exc:  # noqa: BLE001 — 부가 정보
            logger.debug("select 선택지 수집 실패: %s", type(exc).__name__)
            return
        so.apply_block(data, raw, handles)

    # -- WS-82 (#157): 달 패널 표제 첫 조각 — 기준 확인에 더하기만 -------------------------------

    async def _record_panel_heads(self, repeated: Any, page: Any) -> None:
        """관찰 때: 표시 형성(서로 다른 표제 세트)의 구성원 → 패널 경로·표제 첫 조각(격리 world 판독)을 (element_id, css_path,
        epoch) 키 표에 둔다(관찰마다 새로). 표제 원문은 이 표에만 — 블록의 내부 키는 꺼내(pop) 응답·로그·레시피에 싣지 않는다.
        첫 조각을 못 읽으면 표를 비운다(기준 판정만)."""
        from perception.repeated import HEADS_KEY, panel_firsts_expr

        heads = repeated.pop(HEADS_KEY, None) if isinstance(repeated, dict) else None
        table: Dict[Tuple[str, str, int], Tuple[str, Any, Any]] = {}
        self.__dict__["_panel_heads"] = table
        if not isinstance(heads, dict) or not heads:
            return
        paths = sorted({p for p in heads.values() if isinstance(p, str) and p})
        try:
            firsts = await self._doc_isolated_eval(panel_firsts_expr(paths))
        except Exception as exc:  # noqa: BLE001 — 판독 불가: 표 없음(기준 판정만)
            logger.debug("패널 표제 판독 실패: %s", type(exc).__name__)
            return
        if not isinstance(firsts, list) or len(firsts) != len(paths):
            return
        first_of = dict(zip(paths, firsts))
        for eid, path in heads.items():
            handle = self.ctx.engine.get_handle(eid)
            first = first_of.get(path)
            if handle is None or not handle.css_path or not isinstance(first, str) or not first:
                continue
            table[(handle.element_id, handle.css_path, handle.epoch)] = (path, first, page)

    def _panel_entry(self, handle: Any) -> Optional[Tuple[str, Any, Any]]:
        table = self.__dict__.get("_panel_heads") or {}
        key = (getattr(handle, "element_id", None), getattr(handle, "css_path", None), getattr(handle, "epoch", None))
        return table.get(key)

    def _inherit_panel_entry(self, old: Any, new: Any) -> None:
        """치유로 채택한 핸들은 원래 핸들의 패널 표제 확인을 잇는다(group_path 승계와 같은 이유)."""
        entry = self._panel_entry(old)
        if entry is not None and getattr(new, "css_path", None):
            self.__dict__.setdefault("_panel_heads", {})[(new.element_id, new.css_path, new.epoch)] = entry

    async def _panel_heading_changed(self, handle: Any) -> bool:
        """실행 직전: 대상이 관찰 때 달력 묶음 구성원이었으면 그 패널 표제 첫 조각을 **격리 world**·같은 프레임에서 다시 읽어
        다르면 True(거부). 표에 없거나·다른 문서/프레임이거나·판독 실패면 False — 기준(v1.16.0) 판정만 남는다(더하기만)."""
        entry = self._panel_entry(handle)
        if entry is None:
            return False
        path, first, page = entry
        if page is not self.ctx.page:
            return False
        from perception.repeated import panel_firsts_expr

        try:
            got = await self._doc_isolated_eval(panel_firsts_expr([path]))
        except Exception as exc:  # noqa: BLE001 — 판독 불가: 기준 판정만
            logger.debug("패널 표제 판독 실패: %s", type(exc).__name__)
            return False
        if not isinstance(got, list) or len(got) != 1 or (got[0] is not None and not isinstance(got[0], str)):
            return False
        return got[0] != first

    def _panel_heading_refusal(self, action: ActionType) -> ActionResult:
        """기존 GROUP_CHANGED 거부와 같은 모양(TOCTOU·재관찰·changed.kinds=['text']) — 표제 원문은 싣지 않는다."""
        from actions.group_changed import MARK_CHANGED, MARK_SAME, refusal_data

        group_changed, hint = refusal_data(MARK_SAME, MARK_CHANGED, heading_only=True)  # 자리값(표제 원문 아님)
        return self._result(
            success=False,
            action=action,
            retry_safe=True,
            error_code=ErrorCode.TOCTOU_MISMATCH,
            error_message=f"Staleness 검증 실패(묶음 바뀜) — 치유하지 않음: {hint}",
            reobserve_required=True,
            data={"group_changed": group_changed, "hint": hint},
        )

    # -- WS-82 (#198·#158): 활성 오버레이 — 감지(격리 world)·관찰 순서 후처리·클릭 뒤 열림 신호 ---------------

    async def _doc_isolated_eval(self, expression: str) -> Any:
        """관찰 대상 문서(최상위 또는 switch_frame 한 프레임)의 격리 world 평가. 못 하면 예외(부르는 쪽이 꺼짐 처리)."""
        if self.ctx.root_page is None:
            return await self.isolated_eval(expression)
        return await self._select_display_scoped(expression)

    async def _overlay_detect(self) -> Optional[Dict[str, Any]]:
        """{"on", "kinds", "opened", "nonce"} 또는 None(판독 불가 = 꺼짐). 감지한 레이어 노드는 격리 world 전역에만 둔다."""
        import secrets

        from perception import overlay as ov

        nonce = secrets.token_hex(8)
        try:
            keep = [self.__dict__["_overlay_nonce"]] if self.__dict__.get("_overlay_nonce") else []
            raw = await self._doc_isolated_eval(ov.detect_expr(nonce, keep))
        except Exception as exc:  # noqa: BLE001 — 부가 처리: 꺼짐(관찰은 지금 그대로)
            logger.debug("오버레이 감지 실패: %s", type(exc).__name__)
            return None
        det = ov.parse_detect(raw)
        if det is not None:
            det["nonce"] = nonce
        return det

    async def _outside_modal(self, handle: Any) -> Optional[Dict[str, List[str]]]:
        """WS-87(#222, 리뷰 B1): 실행 직전 — 열린 모달(top layer·보이는 aria-modal) 밖 대상이면 {"kinds": [...]}, 아니면 None.

        같은 감지(격리 world, WS-82)와 판정 노드 = 실행 노드(핸들 css_path) 결속. shadow 핸들(경로 없음)·판독 실패·상한 초과는
        None(신호 생략, fail-open). 관찰 문서(최상위 또는 switch_frame 한 프레임)만 본다 — 프레임 안에서 최상위 모달은 범위 밖(NB5).
        """
        import secrets

        from perception import overlay as ov

        path = getattr(handle, "css_path", "") or ""
        if not path or getattr(handle, "is_shadow", False):
            return None
        try:
            raw = await asyncio.wait_for(self._doc_isolated_eval(ov.outside_modal_expr(secrets.token_hex(8), path)),
                                         _OVERLAY_SIGNAL_TIMEOUT_S)
        except Exception as exc:  # noqa: BLE001 — 부가 신호: 생략(액션은 그대로)
            logger.debug("모달 밖 대상 판독 실패: %s", type(exc).__name__)
            return None
        return ov.parse_outside_modal(raw)

    async def _overlay_order(self, page: Any, observed: Any, overlay: Dict[str, Any], top_n: int,
                             full: bool) -> Tuple[Any, Optional[Dict[str, Any]]]:
        """감지가 켜진 관찰(엔진은 full 로 불렸다)의 순서 후처리(리뷰 B3). 반환: (관찰, data.overlay 또는 None).

        * 기본(top-N): v1160 고정은 엔진 원래 순서·집합(= full[:N] — 점수기가 전부 정렬 뒤 자르므로 top-N 호출과 같다)으로
          먼저. base 접두 N−q 는 그대로, base 밖 오버레이 구성원 q(≤N/2)개가 꼬리를 대신해 총 N(`overlay.plan_top_n`).
          추가 구성원만 2차 고정을 받고 base 핸들의 고정은 원복한다. 반환하지 않은 full 핸들은 등록 해제(옛 id 오클릭 0).
        * 전체(force_full_tree): 고정은 원래 순서로, 목록은 오버레이 구성원을 앞에(크기 상한이 접두만 남겨도 남게).
        구성원 판독이 실패하면 base 그대로(기본은 top-N 결과와 같은 바이트).
        """
        from perception import overlay as ov
        from perception import repeated_v1160
        from perception.engine import _summarize, estimate_tokens

        engine = self.ctx.engine
        els = list(observed.elements)

        def with_elements(items: List[Any]) -> Any:
            summary = _summarize(items)
            return observed.model_copy(update={"elements": items, "axtree_summary": summary,
                                               "token_count": estimate_tokens(summary)})

        members: Optional[List[bool]] = None
        try:
            paths = []
            for e in els:
                h = engine.get_handle(e.element_id)
                paths.append(h.css_path if h is not None and h.css_path and not h.is_shadow else "")
            members = ov.parse_members(await self._doc_isolated_eval(ov.members_expr(overlay["nonce"], paths)), len(els))
        except Exception as exc:  # noqa: BLE001 — 구성원 판독 불가: base 그대로
            logger.debug("오버레이 구성원 판독 실패: %s", type(exc).__name__)
        if full:
            await repeated_v1160.annotate_repeated(page, engine, els)
            if members is not None:
                self.__dict__["_layer_ids"] = self._layer_scope(els, members, list(range(len(els))))[1]
            if members is None or not any(members):
                return observed, None
            order = ov.plan_full(len(els), members)
            if order == list(range(len(els))):
                return observed, None
            return with_elements([els[i] for i in order]), {"kinds": overlay["kinds"], "promoted": sum(members)}
        n = min(top_n, len(els))
        base = els[:n]
        await repeated_v1160.annotate_repeated(page, engine, base)
        final_idx, _pushed = ov.plan_top_n(len(els), members, top_n) if members is not None else (list(range(n)), [])
        # WS-95a(#275): 반환 안 된 레이어 구성원(extras)은 반복 묶음 입력용으로 핸들을 남긴다 — 응답 묶음에 안 실리면
        # 관찰 끝(release_layer_extras)에서 해제한다.
        extras, layer_ids = self._layer_scope(els, members, final_idx) if members is not None else ([], None)
        self.__dict__["_layer_extra"] = extras
        self.__dict__["_layer_ids"] = layer_ids
        keep = {els[i].element_id for i in final_idx} | {e.element_id for e in extras}
        store = getattr(engine, "_handles", None)
        if isinstance(store, dict):
            if not self._staged_observe():  # WS-105: 공개 후보는 활성 표가 누를 수 있는 id 를 정한다(핸들 유지)
                for e in els:
                    if e.element_id not in keep:
                        store.pop(e.element_id, None)
            self.__dict__["_layer_handles"] = {e.element_id: store.get(e.element_id) for e in extras}
        added = [els[i] for i in final_idx if i >= n]
        if not added and not extras:
            return with_elements(base), None
        final = [els[i] for i in final_idx]
        saved = {}
        for e in final:
            h = engine.get_handle(e.element_id)
            if h is not None:
                saved[e.element_id] = (h.group_path, h.group_heading)
        added_ids = {e.element_id for e in added}
        # 2차 고정(호출 수 2 유지): 최종 목록 + extras — extras 도 v1160 고정을 받고, base 핸들은 1차 결과로 원복.
        await repeated_v1160.annotate_repeated(page, engine, final + extras)
        for eid, (path, pin) in saved.items():
            if eid not in added_ids:
                h = engine.get_handle(eid)
                if h is not None:
                    h.group_path, h.group_heading = path, pin
        if not added:
            return with_elements(base), None
        return with_elements(final), {"kinds": overlay["kinds"], "promoted": len(added)}

    def _layer_scope(self, els: List[Any], members: List[bool],
                     final_idx: List[int]) -> Tuple[List[Any], Optional[frozenset]]:
        """WS-95a(#275): (반환 안 된 레이어 구성원 — 엔진 순위 순, 레이어 구성원 id 집합 또는 None).

        구성원이 없으면 ([], None) — 반복 묶음 입력·우선순위가 기준 그대로(바이트 동일)."""
        if not any(members):
            return [], None
        fset = set(final_idx)
        extras = [els[i] for i in range(len(els)) if members[i] and i not in fset]
        return extras, frozenset(els[i].element_id for i in range(len(els)) if members[i])

    def release_layer_extras(self, keep: Any) -> None:
        """WS-95a: 마지막 관찰의 추가 레이어 구성원 중 keep(응답에 실린 id)에 없는 것을 등록 해제(보이지 않는 살아 있는 id 0).

        크기 맞춤이 묶음을 더 뺄 때마다 다시 불린다 — 해제만 하므로(되살리지 않음) 여러 번 불려도 안전."""
        from perception.public_ids import external_holder

        holder = external_holder()
        if holder is not None:
            # WS-105: 공개 후보의 크기 맞춤 — 활성 표가 표시 id 만 공개한다(엔진 핸들은 지우지 않는다).
            return
        extras = self.__dict__.get("_layer_extra") or []
        if not extras:
            return
        store = getattr(self.ctx.engine, "_handles", None)
        held = self.__dict__.get("_layer_handles") or {}
        kept = []
        for e in extras:
            if e.element_id in keep:
                kept.append(e)
            elif isinstance(store, dict) and store.get(e.element_id) is held.get(e.element_id):
                store.pop(e.element_id, None)  # 같은 관찰의 그 핸들만(다른 핸들로 바뀌었으면 건드리지 않는다)
        self.__dict__["_layer_extra"] = kept

    def _release_previous_layer_extras(self) -> None:
        """WS-95a R1: 새 관찰(엔진 등록 직후)에서 이전 관찰의 추가 레이어 구성원 핸들을 해제 — 엔진이 같은 id 를 새 핸들로
        다시 매겼으면(이번 관찰의 요소) 건드리지 않고, 이전 관찰의 그 핸들 객체가 남아 있을 때만 지운다."""
        held = self.__dict__.get("_layer_handles") or {}
        store = getattr(self.ctx.engine, "_handles", None)
        if not held or not isinstance(store, dict):
            return
        for eid, h in held.items():
            if h is not None and store.get(eid) is h:
                store.pop(eid, None)

    # -- WS-81 (#207): 숨긴 체크박스·라디오 ----------------------------------------------------

    def _hidden_label_entry(self, handle: Any) -> Optional[Tuple[Any, Any]]:
        """마지막 관찰이 data.hidden_controls 로 노출한 그 라벨 핸들이면 (핸들, 노드 핀), 아니면 None(같은 객체만 —
        재관찰로 같은 id 가 다른 노드를 가리키면 아님)."""
        labels = self.__dict__.get("_hidden_labels") or {}
        entry = labels.get(getattr(handle, "element_id", None)) if handle is not None else None
        return entry if entry is not None and entry[0] is handle else None

    def _is_hidden_label(self, handle: Any) -> bool:
        return self._hidden_label_entry(handle) is not None

    async def _hidden_state(self, handle: Any, target: Any, fixed: bool) -> Optional[Dict[str, Any]]:
        """라벨 핸들의 숨긴 control 짝·상태(격리 world 에서만 — _select_eval 재사용). shadow·못 읽음은 None(기준 동작).

        R1 B1: 관찰이 노출한 라벨이면 관찰 때 격리 world 에 고정한 노드(라벨·input)와 지금 노드가 같은지 대조한다 — 다르거나
        대조 불가(핀 없음·판독 실패)면 verdict moved(누르지 않음). id 유무와 무관."""
        entry = self._hidden_label_entry(handle)
        if getattr(handle, "is_shadow", False) or not getattr(handle, "css_path", ""):
            return {"verdict": "moved"} if entry is not None else None
        from perception import hidden_controls as hc

        pin = entry[1] if entry is not None else None
        if entry is not None and not (isinstance(pin, list) and len(pin) == 2 and pin[0]):
            return {"verdict": "moved"}
        arg = {"pin": pin} if entry is not None else {}
        out = await self._select_eval(hc.fn(hc.STATE_FN), arg, handle, target, fixed)
        if isinstance(out, dict) and out.get("verdict") in ("none", "unpaired", "moved", "paired"):
            return out
        return {"verdict": "moved"} if entry is not None else None

    def _hidden_moved(self, action: ActionType) -> "_HiddenRefused":
        from perception.hidden_controls import MOVED_MESSAGE

        return _HiddenRefused(self._result(
            success=False, action=action, retry_safe=True, error_code=ErrorCode.TOCTOU_MISMATCH,
            error_message=MOVED_MESSAGE, reobserve_required=True))

    async def _annotate_hidden_controls(self, page: Any, elements: Any, data: Dict[str, Any]) -> None:
        """관찰 data 에 숨긴 checkbox/radio 블록(data.hidden_controls)과, 짝 라벨이 프루닝됐으면 그 라벨 추가 요소를 싣는다.

        격리 world 에서만 읽는다(프레임은 그 프레임의 격리 world). 숨긴 control 이 없거나 못 읽으면 아무것도 바꾸지 않는다."""
        import secrets

        from perception import hidden_controls as hc

        self.__dict__["_hidden_labels"] = {}
        try:
            targets, handles = hc.scan_targets(self.ctx.engine, elements)
            nonce = secrets.token_hex(8)  # R1 B1: 이 관찰의 노드 핀 묶음 식별(격리 world 전역)
            # WS-105: 슬롯은 관찰마다 — 활성 공개 관찰의 슬롯(keep)만 남기고 정리한다.
            keep = [self.__dict__["_hc_nonce"]] if self.__dict__.get("_hc_nonce") else []
            self.__dict__["_hc_nonce"] = nonce
            expr = hc.scan_expr(targets, nonce, keep)
            if self.ctx.root_page is None:
                raw = await self.isolated_eval(expr)
            else:
                raw = await self._select_display_scoped(expr)
            self.__dict__["_hidden_labels"] = hc.apply_block(data, raw, handles, self.ctx.engine, nonce)
        except Exception as exc:  # noqa: BLE001 — 부가 정보
            logger.debug("숨긴 control 수집 실패: %s", type(exc).__name__)

    @staticmethod
    async def _type_fenced(action: ActionType, params: Dict[str, Any], target: Any, text: str, guard: Any,
                           before_enter: Any = None, press_enter: Any = None) -> None:
        """WS-85 R1: text 를 줄바꿈 앞뒤로 나눠 입력 — 조각 입력과 Enter 마다 바로 앞에서 관문(guard: 문서 확인 포함).
        WS-88 (#248 B4): Enter 마다 그 앞에서 before_enter(같은 칸 재판정 — 관문보다 앞, 관문과 키 사이 await 없음).
        WS-91 F1: press_enter(target) 가 있으면 Enter 를 그것으로(nav_settle=False 면 no_wait_after)."""
        buf = ""
        for ch in text:
            if ch not in "\r\n":
                buf += ch
                continue
            if buf:
                await guard(action, params)
                await target.type(buf, timeout=5000)
                buf = ""
            if before_enter is not None:
                await before_enter()
            await guard(action, params)
            if press_enter is not None:
                await press_enter(target)
            else:
                await target.press("Enter", timeout=5000)
        if buf:
            await guard(action, params)
            await target.type(buf, timeout=5000)

    async def _send_to_target(
        self, action: ActionType, handle: ElementHandle, params: Dict[str, Any], target: Any, *, fixed: bool,
        bind: Any = None, progress: Optional[Dict[str, bool]] = None, point: Optional[Dict[str, float]] = None,
    ) -> None:
        """target(Locator, 또는 fixed=True 면 고정 노드 Playwright ElementHandle — 승인 결속·R3 고정)으로 입력을 보낸다.

        WS-79: 포인터 입력(click·check·hover·download trigger)은 _pointer_call 로 — 가운데가 덮였으면 덮이지 않은 대상
        점으로 비 force(point 는 결속 경로에서 _wait_actionable 이 고른 점).

        bind(R4, 목록이 있을 때 — 관문 통과 문서의 JS 핸들)가 있으면 관문 직후 결속 확인(_bind_or_gate)을 하고 대기 없는
        즉시 입력(force)을 보낸다 — actionability 대기는 _bound_input 이 효과 없이 먼저 끝냈다. progress 는 입력 호출이
        하나라도 끝났는지(다시 해석해 새 노드로 이어 보내지 않기 위해).
        """
        # WS-64 R1 B1·R2 B1: 페이지를 바꾸는 **모든** 호출 바로 앞에 공통 관문(_manual_guard) — 앞선 await(민감 칸 판정·
        # clear·글자 사이) 동안 페이지가 목록 사이트로 바뀌었을 수 있다. 관문과 그 호출 사이에는 (R4: 결속 확인 CDP 왕복
        # 하나 말고는) await 가 없다.
        fk: Dict[str, Any] = {"force": True} if bind is not None else {}
        #: WS-103 (#317): 출처에 묶인 비밀값 입력의 결속(고정 노드의 격리 world 정체·문서) — 관문마다 다시 본다.
        secret_bind: Dict[str, Any] = {}

        async def guard(act: ActionType, prm: Dict[str, Any]) -> None:
            # WS-85 R1 (검증 B2): 게이트 판정 뒤 대상 문서가 바뀌었으면(이동 시작·loaderId) 보내지 않는다 — 목록 관문·결속보다
            # 앞(관문과 입력 사이 왕복을 늘리지 않는다).
            refused = await self._fence_refusal(act)
            if refused is not None:
                await self._manual_guard(act, prm)  # 목록 사이트로 바뀌었으면 그 거부(manual_site)가 우선
                raise _TargetRefused(refused)
            await self._manual_guard(act, prm)
            if bind is not None:
                await self._bind_or_gate(act, prm, target, bind)
            if secret_bind:
                # WS-103: 입력 호출 바로 앞 — 결속한 그 노드가 같은 문서에 붙어 있고 그 문서 출처가 허용인가. 아니면 보내지 않는다
                # (앞서 관문을 통과한 입력 호출이 있었다면 일부 입력됐을 수 있어 중단·재관찰 모양).
                if not await self._secret_origin_recheck(secret_bind["ident"]):
                    raise _TargetRefused(self._secret_origin_refusal(act, partial=secret_bind["passed"] > 0))
                secret_bind["passed"] += 1

        def sent() -> None:
            if progress is not None:
                progress["sent"] = True

        lines = False  # WS-111 (#258): text 에 줄바꿈이 있다
        newline: Optional[str] = None  # WS-111 (#258): 새 판정 대상(한 줄 칸 + 끝 줄바꿈 1개)의 본문
        enter_fixed = fixed  # WS-103: 비밀값 결속으로 고정 노드가 돼도 Enter 재판정 조건은 원래 대상 종류 그대로

        async def before_enter() -> None:
            # WS-88 (#248 B4): 고정 노드(게이트 묶음)일 때만 — Enter 직전 같은 칸 재판정.
            if lines and params.get(_CONCEAL_KEY) and not params.get("clear_before", True):
                # WS-111 (#258): 덧붙인 민감 칸의 전체 값 — Enter 로 문서가 떠나면 뒤에서는 읽지 못한다.
                await self._register_field_value(target, lines)
            if newline is not None:
                # WS-111 (#258): 그 Enter 를 받을 칸의 정체 — 관문보다 앞(관문과 키 사이 await 를 늘리지 않는다).
                self._newline_next = (await self._newline_ident(handle, target, fixed), newline,
                                      self._live_fence() is not None and not self._manual_active())
            if enter_fixed:
                await self._enter_recheck(action, handle, params, target)

        if action is ActionType.CLICK:
            button = params.get("button", "left")
            # WS-81: 관찰이 노출한 짝 라벨이면 전후 상태를 격리 world 에서 읽는다(관문 앞 — 토글 의미는 그대로).
            params.pop(_HIDDEN_CLICK_KEY, None)
            params.pop(_HIDDEN_CONFIRMED_KEY, None)
            state = await self._hidden_state(handle, target, fixed) if self._is_hidden_label(handle) else None
            if isinstance(state, dict) and state.get("verdict") == "moved":
                raise self._hidden_moved(action)
            # WS-90 R1 (검증 B1): 누를 그 노드의 정체(backendNodeId)·문서(loaderId)를 입력 직전에 잡는다 — 목적 판정은 그
            # 노드에서만(클릭 때 같은 selector 의 새 노드로 바뀌어도 그 새 노드를 읽지 않는다). 관문 앞(관문과 입력 사이 무 await).
            self._clicked_node = await self._capture_clicked_node(handle, params, target, fixed)
            # WS-102 (#315): 그 노드가 소유 listbox 가 확정된 ARIA option 이면 클릭 전 선택 상태와 원본(option·소유자)을
            # 격리 world 에 보관한다 — 사후 판정은 성공 합류 지점(_run_element_action)에서 그 원본으로만.
            self._option_pre = await self._option_state_before(handle)
            await self._pointer_call(action, params, target, guard, fk, point,
                                     lambda **kw: target.click(button=button, **kw))
            sent()
            if isinstance(state, dict) and state.get("verdict") == "paired":
                after = await self._hidden_state(handle, target, fixed)
                if isinstance(after, dict) and after.get("verdict") == "moved":
                    params[_HIDDEN_CONFIRMED_KEY] = False  # R1 B1: 사후 대조에서 다른 노드 — 성공으로 보고하지 않는다
                elif isinstance(after, dict) and after.get("verdict") == "paired" and \
                        isinstance(after.get("checked"), bool) and after["checked"] is not state.get("checked"):
                    params[_HIDDEN_CLICK_KEY] = {"checked_before": not after["checked"],
                                                 "checked_after": after["checked"]}

        elif action is ActionType.TYPE_TEXT:
            # 치환된 값은 _resolve_secret에서 이미 params에 반영돼 있다.
            text = params.get("text", "")
            if params.get(_SECRET_ORIGIN_KEY):
                # WS-103 (#317): 첫 부작용 전 — 입력할 노드를 고정하고 그 소유 문서의 실효 출처로 판정한다. 이후 clear·글자·
                # 개행·Enter 는 모두 이 노드로만, 관문(guard)마다 같은 노드·같은 문서·허용 출처를 다시 본다.
                target, ident = await self._secret_origin_bind(action, handle, target, fixed)
                fixed = True
                secret_bind.update(ident=ident, passed=0)
            # WS-55 R2(검증 B1-R1): 민감 칸 판정은 이 액션의 **첫 부작용 전**(clear·focus·첫 input 이벤트 이전, 대상
            # 해석 직후)에 한다. clear 도 input 이벤트를 일으키므로 그 사이 페이지가 type 을 바꾸거나 노드를 교체하면
            # 최초의 password 정보가 사라진다. 한 번이라도 민감이면 액션 끝까지 유지(sticky)하고, 보수적으로
            # clear 후·입력 후에도 다시 보아 새로 민감해진 칸도 등록한다(OR). SecretStore 해석 값은 _resolve_secret
            # 에서 이미 등록했다. 일반 칸의 값(검색어)은 에이전트가 자기 호출 인자로 이미 아는 값이라 등록하지 않는다
            # (과잉 가림 방지, 결정 A).
            lines = _has_newline(params)  # WS-111 (#258): 첫 부작용 뒤 판독은 사라진 칸을 30초 기다리지 않는다
            await self._mark_sensitive_input(handle, params, text)
            if params.get("clear_before", True):
                await guard(action, params)  # R2 B1: clear(fill("")) 도 페이지를 바꾼다 — 민감 칸 판정 await 뒤 재판정
                await target.fill("", timeout=5000, **fk)
                sent()
                await self._mark_sensitive_input(handle, params, text, soon=True if lines else None)
            newline = _newline_body(params)
            if newline is not None and not await self._single_line(target):
                newline = None  # textarea·contenteditable: 줄바꿈도 글자다 — 기존 판정
            if self._manual_active():
                # R2 B1: 목록이 있으면 포커스·글자마다 재판정(글자 사이에 목록 사이트로 바뀌면 남은 글자를 보내지 않음).
                # Playwright type 과 같은 입력(포커스 + 키보드 type) — 프레임 안이어도 키보드는 최상위 Page 의 것.
                # R4: 글자마다 관문 뒤 소유 문서 결속(bind)도 다시 본다 — 떨어졌거나 다른 문서면 남은 글자를 보내지 않는다.
                await guard(action, params)
                await (target.focus() if fixed else target.focus(timeout=5000))
                sent()
                keyboard = self._top_page().keyboard
                for ch in text:
                    if bind is None and fixed and not await self._node_connected(target):
                        # R3 B1: 앞 글자 사이 고정 노드가 떨어졌다(문서 교체) — 남은 글자를 새 문서의 포커스로 보내지 않는다.
                        # 관문보다 앞에 둔다(관문과 키 사이에는 await 를 두지 않는다 — R2 B1).
                        raise RuntimeError("Element is not attached to the DOM")
                    if ch in "\r\n":
                        await before_enter()  # WS-88 B4: 줄바꿈(Enter)도 그 앞에서 같은 칸 재판정
                    await guard(action, params)
                    if newline is not None and ch in "\r\n":
                        self._enter_arm()
                        self._newline_mark()
                    await keyboard.type(ch)
            else:
                if newline is not None or (self._live_fence() is not None and ("\n" in text or "\r" in text)):
                    # WS-85 R1 (검증 B2): 줄바꿈(Enter = 폼 제출)마다 그 앞에서 문서 확인 — 글자 입력 중 문서가 바뀌면 새 문서의
                    # 폼으로 Enter 를 보내지 않는다. Playwright type 의 '\n'·'\r' 은 Enter 한 번(같은 키)이다.
                    await self._type_fenced(action, params, target, text, guard, before_enter, self._press_enter)
                else:
                    await guard(action, params)
                    await target.type(text, timeout=5000)
                sent()
            await self._mark_sensitive_input(handle, params, text, after_input=True, target=target, fixed=fixed,
                                             soon=newline is None if lines else None)
            if params.get(_CONCEAL_KEY):
                await self._mark_concealed_field()  # R1 (검증 B3): 뒤 press_key Enter 도 이 칸을 민감 칸으로
            elif params.get("clear_before", True):
                # WS-88 R2 (재검증 C1): 성공한 평범한 대체 입력(clear 후 입력) — 그 칸의 가림 표식을 지운다(덧붙임은 유지).
                await self._unmark_concealed_field(target, fixed, text)
            if params.get(_CONCEAL_KEY) and not params.get("clear_before", True):
                # WS-78 NB1: 덧붙이기(clear_before=false)면 칸 전체 값(기존 값 + 친 글자)도 등록한다 — 인자 text 만
                # 등록하면 칸에 남은 앞부분과 이어진 완성값이 가려지지 않는다.
                await self._register_field_value(target, lines)
            # R1 B2: 반환 직전 확인(enter_tail_final)이 기준 실패 문구를 만들 기대값·가림 여부(사후조건 판정과 같은 params).
            self._enter_expect = (params.get("text"), bool(params.get(_CONCEAL_KEY)))
            if params.get("press_enter"):
                # WS-91 (#246): Enter 를 보낼 그 노드의 정체·지금 값 — 관문보다 앞(관문과 키 사이 await 를 늘리지 않는다).
                await self._enter_node_note(handle, params, target, fixed)
                await before_enter()  # WS-88 (#248 B4): 입력 뒤 Enter 직전 같은 칸 재판정(관문보다 앞)
                await guard(action, params)
                await self._press_enter(target)  # WS-91 F1·F2: nav_settle=False 면 no_wait_after + 동기 리스너

        elif action is ActionType.SELECT_OPTION:
            # WS-80: Playwright 의 value-or-label 첫 일치 대신 한 번 해석한다(정확한 value → 정규화 라벨 1개). 해석은 관문
            # 앞이다 — 관문과 입력 사이에 새 await 를 두지 않는다(WS-64). 해석 불가(평가 실패)면 기존 호출 그대로.
            from perception import select_options as so

            resolved = await self._resolve_select(handle, params, target, fixed)
            refused = self._select_refusal(action, handle, params, resolved)
            if refused is not None:
                raise _SelectRefused(refused)
            await guard(action, params)
            if resolved is not None and resolved.get("verdict") == "ok":
                await target.select_option(index=int(resolved["index"]), timeout=5000, **fk)
                sent()
                # 사후 확인: 고른 option 이 해석한 그 option 인가(해석과 입력 사이 선택지 순서 변경 — TOCTOU). 확실히
                # 다를 때만 거부한다(문서 이동 등으로 읽지 못하면 기존 사후조건 판정).
                check = await self._select_eval(so.CONFIRM_FN, {
                    "index": int(resolved["index"]), "value": resolved.get("value"), "label": resolved.get("label")},
                    handle, target, fixed)
                if isinstance(check, dict) and check.get("verdict") == "differ":
                    raise _SelectRefused(self._select_mismatch(action))
                if isinstance(check, dict) and check.get("verdict") == "match":
                    params[_SELECT_CONFIRMED_KEY] = True
            elif params.get("value") is not None:
                await target.select_option(value=params["value"], timeout=5000, **fk)
            else:
                await target.select_option(
                    index=params.get("index", 0), timeout=5000, **fk
                )
                if resolved is not None and resolved.get("already") is True:
                    params[_SELECT_AGAIN_KEY] = resolved
            sent()

        elif action is ActionType.CHECK_BOX:
            # WS-81: 대상이 숨긴 checkbox/radio 의 라벨이면 짝을 격리 world 에서 확인한다(관문 앞). operable:false·짝 미확정은
            # 누르지 않고 고정 안내로 거부, 짝이면 기존 check()/_pointer_call 그대로 + 사후 확인(label.control.checked).
            # 못 읽으면(None) 기준 동작 그대로(페이지 world 로 내려가지 않음).
            from perception import hidden_controls as hc

            params.pop(_HIDDEN_CONFIRMED_KEY, None)
            want = bool(params.get("checked", True))
            state = await self._hidden_state(handle, target, fixed)
            verdict = state.get("verdict") if isinstance(state, dict) else None
            if verdict == "moved":
                raise self._hidden_moved(action)
            if verdict == "unpaired" or (verdict == "paired" and state.get("operable") is not True):
                hint = hc.HINTS["unpaired" if verdict == "unpaired" else "inoperable"]
                raise _HiddenRefused(self._result(
                    success=False, action=action, retry_safe=True, error_code=ErrorCode.ELEMENT_NOT_INTERACTABLE,
                    error_message=hint, data={"hint": hint}))
            toggle = target.check if want else target.uncheck
            await self._pointer_call(action, params, target, guard, fk, point, lambda **kw: toggle(**kw))
            sent()
            if verdict == "paired":
                after = await self._hidden_state(handle, target, fixed)
                if isinstance(after, dict) and after.get("verdict") == "moved":
                    params[_HIDDEN_CONFIRMED_KEY] = False  # R1 B1: 사후 대조에서 다른 노드
                elif isinstance(after, dict) and after.get("verdict") == "paired" and \
                        isinstance(after.get("checked"), bool):
                    params[_HIDDEN_CONFIRMED_KEY] = after["checked"] is want

        elif action is ActionType.HOVER:
            await self._pointer_call(action, params, target, guard, fk, point, lambda **kw: target.hover(**kw))
            sent()

        elif action is ActionType.UPLOAD_FILE:
            await guard(action, params)
            await target.set_input_files(
                params.get("file_paths", []), timeout=5000
            )
            sent()

        elif action is ActionType.DOWNLOAD_FILE:
            async with self.ctx.page.expect_download(
                timeout=params.get("timeout_ms", 30000)
            ) as dl:
                await self._pointer_call(action, params, target, guard, fk, point, lambda **kw: target.click(**kw))
                sent()
            download = await dl.value
            # WS-51 R4 P7: 다운로드 대상 주소도 도구가 본 주소다 — 그 비밀 값을 레지스트리에(예외를 내지 않는다).
            from security.secret_registry import register_url

            register_url(getattr(download, "url", ""))
            # save_dir 는 _dispatch_inner 에서 절대 경로로 정규화됐다(R1 NB-5).
            save_path = os.path.join(params["save_dir"], download.suggested_filename)
            from security.approve_policy import is_protected_path

            if is_protected_path(save_path):
                # WS-56 R2 B1: 최종 경로(save_dir 안 같은 이름 symlink 등) 기준으로도 보호 폴더면 저장하지 않는다.
                try:
                    await download.delete()
                except Exception:  # noqa: BLE001
                    # 의도된 fail-safe: 임시 파일 정리 실패는 무해하다(Playwright 가 컨텍스트 종료 때 지운다).
                    pass
                raise _ProtectedSaveRefused(_PROTECTED_SAVE_MESSAGE)
            await download.save_as(save_path)
            params["_downloaded_path"] = save_path

        else:
            raise ValueError(f"요소 대상 액션이 아닙니다: {action.value}")

    async def _cover_judge(self, target: Any) -> Optional[Dict[str, Any]]:
        """WS-79 (1): 읽기 전용 덮임 판정 — 클릭할 그 locator/handle 에서 따로 평가한다(capture_state 와 합치지 않음, B7).

        Locator 는 evaluate_all(기다리지 않음 — 없으면 판정 불가), 고정 노드는 ElementHandle.evaluate. 그 밖(가짜 대상)·
        평가 실패·모르는 모양은 None(판정 불가 → 기존 경로)."""
        try:
            if isinstance(target, PlaywrightLocator):
                raw = await target.evaluate_all(COVER_JUDGE_ALL_JS)
            elif isinstance(target, PlaywrightElementHandle):
                raw = await target.evaluate(COVER_JUDGE_JS)
            else:
                return None
        except Exception:  # noqa: BLE001 — 판정 불가: 기존 경로(Playwright 의 대기·hit 검사)
            return None
        return parse_judge(raw)

    async def _pointer_call(
        self, action: ActionType, params: Dict[str, Any], target: Any, guard: Any, fk: Dict[str, Any],
        point: Optional[Dict[str, float]], call: Any,
    ) -> None:
        """WS-79: 포인터 입력 — 가운데가 대상이면 기존 호출 그대로(바이트·지연 동일), 덮였으면 덮이지 않은 대상 점으로
        **비 force** position 입력, 그런 점이 없으면 기존 호출을 COVERED_CLICK_BUDGET_MS 로(스크롤 재시도·덮개 사라짐
        대기 유지). 덮임 시간 초과면 스크롤된 상태에서 한 번 더 판정 → 점이 있으면 그 점으로, 없으면 _CoveredRefused.
        모든 입력 바로 앞에 관문(guard) — 관문과 입력 사이에 await 를 두지 않는다(WS-64)."""
        if fk:
            # 목록 사이트 결속 경로(R4): actionability 는 _wait_actionable 이 끝냈다. 가운데면 기존 force 입력,
            # 고른 점이면 비 force(force 대체 점 금지 — 덮개가 그 사이 생겼으면 Playwright 가 거부).
            await guard(action, params)
            if point is None:
                await call(timeout=5000, **fk)
                return
            try:
                await call(position={"x": point["x"], "y": point["y"]}, timeout=COVERED_POINT_TIMEOUT_MS)
            except Exception as exc:  # noqa: BLE001
                if not is_pointer_intercept(exc):
                    raise
                raise _CoveredRefused(covered_by_view(await self._cover_judge(target))) from None
            _CLICK_POINT.set(click_point_view(point))
            return
        judge = await self._cover_judge(target)
        state = judge.get("s") if judge else None
        if judge is not None and state == "point":
            pos = {"x": judge["x"], "y": judge["y"]}
            await guard(action, params)
            try:
                await call(position=pos, timeout=5000)
            except Exception as exc:  # noqa: BLE001
                if not is_pointer_intercept(exc):
                    raise
                again = await self._cover_judge(target)
                raise _CoveredRefused(covered_by_view(again if again and again.get("cover") else judge)) from None
            _CLICK_POINT.set(click_point_view(judge))
            return
        await guard(action, params)
        try:
            await call(timeout=5000 if state in (None, "center", "unknown") else COVERED_CLICK_BUDGET_MS)
            return
        except Exception as exc:  # noqa: BLE001
            if not is_pointer_intercept(exc):
                raise
        # (2) 시간 초과(가로채기): Playwright 가 스크롤한 상태에서 한 번 더 판정한다.
        again = await self._cover_judge(target)
        if again is not None and again.get("s") == "point":
            pos = {"x": again["x"], "y": again["y"]}
            await guard(action, params)
            try:
                await call(position=pos, timeout=COVERED_POINT_TIMEOUT_MS)
            except Exception as exc:  # noqa: BLE001
                if not is_pointer_intercept(exc):
                    raise
            else:
                _CLICK_POINT.set(click_point_view(again))
                return
        best = again if again is not None and again.get("cover") else judge
        raise _CoveredRefused(covered_by_view(best)) from None

    async def _execute_elementless(
        self, action: ActionType, params: Dict[str, Any]
    ) -> ActionResult:
        """요소를 다루지 않는 액션을 실행한다."""
        page = self.ctx.page

        if action is ActionType.OBSERVE_PAGE:
            return await self._elementless_observe(action, params, page)

        if action is ActionType.NAVIGATE:
            return await self._elementless_navigate(action, params, page)

        if action is ActionType.GO_BACK:
            return await self._elementless_go_back(action, params, page)

        if action is ActionType.RELOAD:
            await page.reload(timeout=params.get("timeout_ms", 30000))
            self.ctx.engine.bump_epoch("reload")
            return self._result(
                success=True, action=action, retry_safe=True, data={"url": page.url}
            )

        if action is ActionType.SCROLL:
            return await self._elementless_scroll(action, params, page)

        if action is ActionType.PRESS_KEY:
            return await self._elementless_press_key(action, params)

        if action is ActionType.WAIT_FOR:
            return await self._wait_for(params)

        if action is ActionType.EXTRACT:
            return await self._extract(params)

        if action is ActionType.TAKE_SCREENSHOT:
            return await self._elementless_screenshot(action, params, page)

        if action is ActionType.SWITCH_FRAME:
            return await self._switch_frame(params)

        if action is ActionType.HANDLE_DIALOG:
            refused = await self._manual_site_refusal(action, params)  # WS-64 R1 B1: 예약 직전 재판정
            if refused is not None:
                return refused
            accept = params.get("accept", True)
            # WS-30: 다음 다이얼로그 처리를 예약한다. 실제 처리는 탭에 단 리스너
            # (_on_dialog)가 한다 — 같은 리스너가 다이얼로그 발생을 효과 신호로 기록한다.
            self._dialog_arm = {"accept": accept, "prompt_text": params.get("prompt_text")}
            self._install_dialog_listener()
            return self._result(
                success=True, action=action, retry_safe=False, data={"accept": accept}
            )

        if action is ActionType.TAB_CONTROL:
            return await self._dispatch_tab_control(action, params)

    async def _elementless_observe(self, action: ActionType, params: Dict[str, Any], page: Any) -> ActionResult:
        """observe_page(WS-48 분해).

        WS-105: 외부 공개 관찰(최외곽 단건 호출)이면 이 관찰이 만든 문서 측 핀(패널 표제·레이어 추가 구성원·숨은 label·
        nonce)은 **후보**로 발행 자리에 두고, 디스패처에는 직전 공개 관찰의 핀을 되돌려 둔다 — 서버가 발행할 때만 확정
        (commit_observe_pins). 경쟁에서 진 관찰·취소된 관찰은 후보만 버린다(활성 핀 불변)."""
        from perception.public_ids import external_holder

        holder = external_holder()
        if holder is None:
            return await self._observe_body(action, params, page)
        saved = {k: self.__dict__[k] for k in _OBSERVE_PIN_KEYS if k in self.__dict__}
        try:
            return await self._observe_body(action, params, page)
        finally:
            holder["pins"] = {k: self.__dict__.get(k) for k in _OBSERVE_PIN_KEYS}
            holder["pins_owner"] = self
            for k in _OBSERVE_PIN_KEYS:
                if k in saved:
                    self.__dict__[k] = saved[k]
                else:
                    self.__dict__.pop(k, None)

    def _public_group_identity(self, token: Any, observed: Any, extras: List[Any], repeated: Any,
                               data: Dict[str, Any]) -> Tuple[Any, List[Any]]:
        """WS-105 R1: 묶음이 정해진 뒤(동기) — 유지한 번호의 묶음 신원(공개 묶음 표제·소속, 실행 고정)이 그 번호의 기록과 다르면
        이 관찰 안에서 새 번호로 바꾼다(elements·묶음 블록·레이어 추가 구성원). 공개 번호 엔진이 아니면 그대로."""
        finalize = getattr(self.ctx.engine, "finalize_groups", None)
        renamed = finalize(token, repeated) if callable(finalize) else None
        if not renamed:
            return observed, extras
        from perception.public_ids import rename_observation

        observed, extras = rename_observation(observed, extras, repeated, renamed)
        data["observation"] = observed.model_dump(mode="json")
        if self.__dict__.get("_layer_extra"):
            self.__dict__["_layer_extra"] = list(extras)
        held = self.__dict__.get("_layer_handles")
        if held:
            self.__dict__["_layer_handles"] = {renamed.get(k, k): (self.ctx.engine.get_handle(renamed[k]) if k in renamed
                                                                  else v) for k, v in held.items()}
        layer_ids = self.__dict__.get("_layer_ids")
        if layer_ids:
            self.__dict__["_layer_ids"] = frozenset(renamed.get(k, k) for k in layer_ids)
        return observed, extras

    def commit_observe_pins(self, pins: Optional[Dict[str, Any]]) -> None:
        """WS-105: 발행한 공개 관찰의 후보 핀을 활성으로(서버가 동기 발행 구간에서 부른다)."""
        if not isinstance(pins, dict):
            return
        for k in _OBSERVE_PIN_KEYS:
            if k in pins:
                self.__dict__[k] = pins[k]

    def _staged_observe(self) -> bool:
        """WS-105: 지금 관찰이 외부 공개 후보인가 — 그러면 엔진 핸들을 등록 해제하지 않는다(누를 수 있는지는 활성 표가
        정한다; 여기서 지우면 패자 관찰이 활성 공개 id 의 핸들을 지울 수 있다)."""
        from perception.public_ids import external_holder

        return external_holder() is not None

    async def _observe_body(self, action: ActionType, params: Dict[str, Any], page: Any) -> ActionResult:
        self.__dict__["_panel_heads"] = {}  # WS-82: 관찰마다 새 표(엔진이 핸들을 다시 매기기 전에 비운다)
        # WS-82(#198): 활성 오버레이 감지(격리 world). 꺼짐(없음·판독 실패)이면 엔진 호출·이하 전부 지금 바이트 그대로.
        overlay = await self._overlay_detect()
        if overlay is not None and not overlay["on"]:
            overlay = None
        self.__dict__["_overlay_nonce"] = overlay["nonce"] if overlay is not None else None
        top_n = params.get("prune_top_n", 20)
        full = params.get("force_full_tree", False)
        observed = await self.ctx.engine.observe_page(
            prune_top_n=top_n,
            force_full_tree=full or overlay is not None,
            page=page,
            cdp=self.ctx.cdp,
            **({"tag_nodes": True} if getattr(self.ctx.engine, "id_source", None) is not None else {}),
        )
        token = observed  # WS-105 R1: 엔진이 이 관찰의 번호 유지 기록을 찾는 열쇠(오버레이 정렬이 사본을 만들기 전 객체)
        # WS-62: 쌍둥이 묶음(두 달 달력·상품 행)이 있을 때만 data.repeated — 없으면 키도 없다(기존 바이트 그대로).
        # R12: 핸들 고정(group_path·group_heading)은 v1.16.0 원문만 쓴다(표시 블록은 버림). data.repeated 는 R4~R6 형성 —
        # 관찰 정보 전용이라 핸들을 건드리지 않는다.
        from perception import repeated_v1160
        from perception.repeated import annotate_repeated, repeated_ids

        overlay_data: Optional[Dict[str, Any]] = None
        # WS-95a(#275): 관찰마다 새로 — 열린 레이어의 반환 안 된 구성원(extras)·레이어 구성원 id(묶음 우선순위).
        # R1(검증 B1): 이전 관찰의 extras 는 이 관찰 응답에 실리지 않는 한 해제 — 엔진이 방금 다시 매긴 id 는 새 핸들이라
        # 같은 객체(이전 관찰의 그 핸들)만 지운다. 누를 수 있는 id = 가장 최근 관찰 응답에 실린 id.
        if not self._staged_observe():
            self._release_previous_layer_extras()
        self.__dict__["_layer_extra"] = []
        self.__dict__["_layer_handles"] = {}
        self.__dict__["_layer_ids"] = None
        if overlay is None:
            await repeated_v1160.annotate_repeated(page, self.ctx.engine, observed.elements)
        else:
            observed, overlay_data = await self._overlay_order(
                page, observed, overlay, int(top_n or getattr(self.ctx.engine, "default_top_n", 20)), bool(full))
        data: Dict[str, Any] = {"observation": observed.model_dump(mode="json")}
        if overlay_data is not None:
            data["overlay"] = overlay_data
        # WS-95a: 반복 묶음 입력 = 반환 elements + 반환 안 된 레이어 구성원(elements 는 그대로). 묶음에 안 든 extras 는 해제.
        extras = list(self.__dict__.get("_layer_extra") or [])
        layer_ids = self.__dict__.get("_layer_ids")
        repeated = await annotate_repeated(page, self.ctx.engine, list(observed.elements) + extras,
                                           **({"layer_ids": layer_ids} if layer_ids else {}))
        observed, extras = self._public_group_identity(token, observed, extras, repeated, data)
        if extras and not self._staged_observe():
            self.release_layer_extras({e.element_id for e in observed.elements} | repeated_ids(repeated))
        await self._record_panel_heads(repeated, page)
        if repeated is not None:
            data["repeated"] = repeated
        # WS-80: 관찰된 네이티브 select 의 선택지(표시 전용) — select 가 없으면 키도 없다(기존 바이트 그대로).
        await self._annotate_select_options(page, observed.elements, data)
        # WS-81: 숨긴 checkbox/radio 의 짝 라벨·상태 — 없으면 키도 추가 요소도 없다(기존 바이트 그대로).
        await self._annotate_hidden_controls(page, observed.elements, data)
        return self._result(
            success=True,
            action=action,
            retry_safe=True,
            data=data,
        )

    async def _elementless_navigate(self, action: ActionType, params: Dict[str, Any], page: Any) -> ActionResult:
        """navigate(WS-48 분해)."""
        refused = self._refuse_redacted_url(action, params.get("url"))
        if refused is not None:
            return refused
        # WS-69: 2단계 — 1단계 goto(domcontentloaded) 가 커밋+DCL 을 증명하고(실패면 기존 오류), 요청이 load/networkidle
        # 이면 남은 시간으로 wait_for_load_state(요청값). 2단계의 **시간 초과만** 부분 성공(문서는 열림). 1단계가 새 문서를
        # 증명하므로 이전 문서(같은 주소 재이동)의 상태를 성공으로 오인하지 않는다(리뷰 B1).
        # R2(검증 B1-a·B1-b·B2): 2단계 시간 초과의 부분 성공은 (a) 이동 시작 뒤 주 프레임 **새 문서 커밋이 정확히 1회**
        # (goto 전에 건 이벤트 계수 — 서버 3xx 는 1회, 스크립트 이동·meta refresh·오류 문서 전환은 2회 이상), (b) 마지막
        # await 뒤 **동기적으로** 주 프레임이 오류 문서(chrome-error://)가 아니고, (c) readyState ∈ {interactive, complete}
        # (남은 예산 안에서 읽음 — 못 읽으면 실패)일 때만. 추가 판독은 시작+timeout_ms+유예 를 넘기지 않는다.
        # 단계와 무관하게 끝난 주 프레임이 오류 문서면 실패다(마지막 await 뒤 동기 확인).
        requested = params.get("wait_until", "domcontentloaded")
        timeout_ms = params.get("timeout_ms", 30000)
        started = _monotonic()
        loop = asyncio.get_running_loop()
        # 추가 판독 상한(timeout_ms=0 은 Playwright 무한 대기 — 그때는 2단계 시간 초과가 없어 판독도 없다)
        read_deadline = loop.time() + timeout_ms / 1000 + _NAV_READ_GRACE_S if timeout_ms else None
        owner = CALL_OWNER.get()
        if owner is not None and read_deadline is not None:
            # WS-110 C: 서버의 차단 확인도 같은 마감을 쓴다 — 한 호출 안에서 다시 이동해도 처음 것을 유지한다.
            owner.setdefault("nav_deadline", read_deadline)
        failed_navs = self._watch_failed_navigations(page)
        commits = self._watch_document_commits(page)  # goto 전 — 이동 전체의 문서 커밋을 센다
        receipt = self._nav_receipt(page) if requested != "commit" else None  # WS-110 A: 이 goto 의 문서 응답 기록
        try:
            try:
                await page.goto(
                    params["url"],
                    wait_until="commit" if requested == "commit" else "domcontentloaded",
                    timeout=timeout_ms,
                )
            except PlaywrightTimeoutError as exc:
                if receipt is not None:
                    receipt.freeze()
                    _owner_put("receipt", receipt)  # 서버의 최종 동기 판정까지 살려 둔다 — 해제는 호출의 finally
                    receipt = None
                return self._navigate_failure(action, exc)
            except Exception as exc:  # noqa: BLE001
                return self._navigate_failure(action, exc)
            self.ctx.engine.bump_epoch("navigate")  # 1단계 직후 — 부분 성공에서도 반드시 오른다(N2)
            data: Dict[str, Any] = {}
            if requested in ("load", "networkidle"):
                timed_out: Optional[BaseException] = None
                remaining = timeout_ms - (_monotonic() - started) * 1000 if timeout_ms else 0
                if timeout_ms and remaining < 1:
                    # timeout=0 은 Playwright 의 무한 대기 — 부르지 않는다(N1). R2: 예산 소진 — 부분 성공 판정(커밋 계수·
                    # readyState)을 할 시간이 없으니 보수 실패(코디네이터 승인 A).
                    return self._navigate_failure(action, PlaywrightTimeoutError(f"Timeout {timeout_ms}ms exceeded."))
                else:
                    try:
                        if requested == "networkidle" and timeout_ms == _NAV_IDLE_CAP_DEFAULT_TIMEOUT_MS:
                            # WS-93: load 까지는 남은 예산, 그 뒤 networkidle 은 min(남은 예산, 3초). 못 닿으면 아래 기존
                            # 부분 성공 그대로(reached 는 'domcontentloaded' — 어휘·hint 불변, 리뷰 B2 a).
                            await page.wait_for_load_state("load", timeout=remaining)
                            left = timeout_ms - (_monotonic() - started) * 1000
                            if left < 1:
                                # timeout=0 은 무한 대기 — 부르지 않고 2단계 시간 초과로 본다(NN3).
                                timed_out = PlaywrightTimeoutError(f"Timeout {timeout_ms}ms exceeded.")
                            else:
                                await page.wait_for_load_state("networkidle", timeout=min(left, _NAV_IDLE_CAP_MS))
                        else:
                            await page.wait_for_load_state(requested, timeout=remaining)
                    except PlaywrightTimeoutError as exc:
                        timed_out = exc  # 이것만 부분 성공 후보(N2) — 닫힘 등은 아래 기존 분류
                    except Exception as exc:  # noqa: BLE001
                        return self._navigate_failure(action, exc)
                if timed_out is not None:
                    seen_before_read = commits["count"]  # WS-92: 판독 중 커밋 여부를 가리려고 판독 전 값을 둔다
                    ready = await self._bounded_ready_state(page, read_deadline, loop)
                    # ── 마지막 await 뒤: 아래는 모두 동기 판정(그 사이 문서가 바뀔 수 없다) ──
                    if _is_error_document(page.url):
                        return self._error_document_failure(action, page.url, failed_navs)
                    documents = commits["count"]
                    if documents != 1 and not _multi_commit_settled(documents, seen_before_read, page.url):
                        # 이동 중 문서가 두 번 이상 커밋됐다(또는 셀 수 없었다) — 1단계 DCL 이 지금 문서의 것이라는
                        # 증명이 없으니 부분 성공으로 올리지 않는다(기준 동작과 같은 실패).
                        from actions.nav_failure import DOCUMENT_CHANGED_HINT as _DOCUMENT_CHANGED_HINT

                        failure = self._navigate_failure(action, timed_out)
                        failure.data["hint"] = _DOCUMENT_CHANGED_HINT.format(requested=requested)
                        return failure
                    if ready not in ("interactive", "complete"):
                        return self._navigate_failure(action, timed_out)  # 못 읽음·예산 소진·아직 loading
                    from actions.nav_failure import LOAD_STATE_TIMED_OUT_HINT

                    data["load_state"] = {"requested": requested, "reached": "domcontentloaded", "timed_out": True}
                    if documents != 1:
                        data["load_state"]["documents"] = documents  # WS-92: 정수만(고정 형식) — 주소 원문 없음
                    data["hint"] = LOAD_STATE_TIMED_OUT_HINT.format(requested=requested)
                elif _is_error_document(page.url):  # 2단계 완료 — 그 await 뒤 동기 확인
                    return self._error_document_failure(action, page.url, failed_navs)
            elif _is_error_document(page.url):
                return self._error_document_failure(action, page.url, failed_navs)
            if _unrequested_blank(params.get("url"), page.url):
                # WS-98 (#259): 요청하지 않은 빈 문서로 끝났다 — 모든 성공 합류점(부분 성공 포함) 뒤 마지막 동기 확인.
                return self._unrequested_blank_failure(action)
            # WS-98 (#259): 이 navigate 가 **성공으로** 끝났을 때만 그 대상(page)·요청 주소를 남긴다 — 디스패처 끝·public return
            # 의 최종 blank 판정이 같은 대상을 본다. 실패 결과를 다른 경로가 바꾼 성공(PDF 다운로드 → 문서 결과 등)은 보지 않는다.
            self._ws98_nav = (params.get("url"), page)
            _owner_put("nav", self._ws98_nav)
            return self._result(
                success=True, action=action, retry_safe=True, data={"url": page.url, **data}
            )
        finally:
            self._unwatch_document_commits(commits)
            self._unwatch_failed_navigations(page, failed_navs)
            if receipt is not None:
                receipt.close()

    def _nav_receipt(self, page: Any) -> Any:
        """WS-110 A (#311): 서버 호출 안이면 이 goto 의 응답 기록을 건다(앞 시도의 기록은 버린다). 밖이면 None."""
        owner = CALL_OWNER.get()
        if owner is None:
            return None
        from actions.nav_receipt import NavReceipt

        stale = owner.pop("receipt", None)
        if stale is not None:
            stale.close()
        return NavReceipt(page)

    async def _bounded_ready_state(self, page: Any, deadline: Optional[float], loop: Any) -> Optional[str]:
        """주 프레임 readyState 를 navigate 예산(deadline, loop 시각) 안에서 읽는다 — 넘기거나 못 읽으면 None (WS-69 R2)."""
        budget = None if deadline is None else deadline - loop.time()
        if budget is not None and budget <= 0:
            return None
        try:
            value = await asyncio.wait_for(self._main_ready_state(page), budget)
        except Exception:  # noqa: BLE001 — TimeoutError 포함: 보수 실패
            return None
        return value if isinstance(value, str) else None

    async def _main_ready_state(self, page: Any) -> Any:
        """주 프레임 문서의 document.readyState (WS-69 R2 — 시험이 이 판독을 지연·고장으로 바꿔 끼운다)."""
        return await page.evaluate("document.readyState")

    def _watch_document_commits(self, page: Any) -> Dict[str, Any]:
        """주 프레임 새 문서 커밋 계수기(WS-69 R2) — goto 전에 걸고 finally 에서 해제.

        Playwright 공개 page 'framenavigated' 는 같은 문서 안 이동(pushState·hash)에도 발화해(실측) 문서 교체와 구분할
        수 없다. 그래서 주 프레임 자신의 'navigated' 이벤트에서 newDocument 가 있고 error 가 없는 것(=새 문서 커밋)만
        센다(Playwright 내부 이벤트 — 같은 메시지 처리에서 frame.url 도 갱신되므로 계수와 page.url 이 어긋나지 않는다).
        최상위 Page 가 아니거나(switch_frame 안) 이벤트를 걸 수 없으면 count=None — 부분 성공을 내지 않는다.
        """
        state: Dict[str, Any] = {"count": None, "unwatch": None}
        frame = getattr(page, "main_frame", None)
        emitter = getattr(getattr(frame, "_impl_obj", None), "_event_emitter", None)
        if frame is None or emitter is None or not callable(getattr(emitter, "on", None)):
            return state

        def handler(event: Any) -> None:
            if isinstance(event, dict) and "newDocument" in event and "error" not in event:
                state["count"] += 1

        try:
            emitter.on("navigated", handler)
        except Exception:  # noqa: BLE001
            return state
        state["count"] = 0
        state["unwatch"] = lambda: emitter.remove_listener("navigated", handler)
        return state

    def _unwatch_document_commits(self, state: Dict[str, Any]) -> None:
        if state.get("unwatch") is None:
            return
        try:
            state["unwatch"]()
        except Exception:  # noqa: BLE001
            pass

    def _watch_failed_navigations(self, page: Any) -> Dict[str, Any]:
        """이동 중 실패한 주 프레임 문서 요청의 net 오류를 모은다 — 오류 문서 실패의 원인 kind 용 (WS-69 R1)."""
        state: Dict[str, Any] = {"errors": [], "handler": None}
        on = getattr(page, "on", None)
        frame = getattr(page, "main_frame", page)
        if not callable(on):
            return state

        def handler(request: Any) -> None:
            try:
                if request.is_navigation_request() and request.frame is frame and request.failure:
                    state["errors"].append(str(request.failure))
            except Exception:  # noqa: BLE001
                pass

        try:
            on("requestfailed", handler)
            state["handler"] = handler
        except Exception:  # noqa: BLE001
            pass
        return state

    def _unwatch_failed_navigations(self, page: Any, state: Dict[str, Any]) -> None:
        if state.get("handler") is None:
            return
        try:
            page.remove_listener("requestfailed", state["handler"])
        except Exception:  # noqa: BLE001
            pass

    def _error_document_failure(self, action: ActionType, url: str, failed_navs: Dict[str, Any]) -> ActionResult:
        """주 프레임이 브라우저 오류 문서로 끝난 이동 — E_NAVIGATE_TIMEOUT + nav_failure(원인 net 오류가 있으면 그 kind)."""
        cause = failed_navs["errors"][-1] if failed_navs.get("errors") else "원인 미상"
        return self._navigate_failure(
            action, RuntimeError(f"이동 후 주 프레임이 브라우저 오류 문서입니다({url}): {cause}"))

    def _unrequested_blank_failure(self, action: ActionType) -> ActionResult:
        """WS-98 (#259): 요청하지 않은 about:blank 로 끝난 navigate — 기존 이동 실패 모양(E_NAVIGATE_TIMEOUT, retry_safe=true,
        nav_failure.kind=other + hint). 문구는 고정(chrome-error 같은 거짓 원인을 쓰지 않는다)."""
        return self._navigate_failure(action, RuntimeError(UNREQUESTED_BLANK_MESSAGE))

    def unrequested_blank_final(self, result: ActionResult, requested: Any, page: Any) -> ActionResult:
        """WS-98 (#259): public return 직전 **동기** 확인(왕복 0) — 성공 navigate 인데 그 요청의 대상 탭(page) 최종 주소가 요청하지
        않은 about:blank 면 기존 이동 실패 모양으로. 닫힌·다른 탭·실패 결과는 그대로."""
        if not result.success or result.action is not ActionType.NAVIGATE or page is None or _page_closed(page):
            return result
        try:
            url = page.url
        except Exception:  # noqa: BLE001 — 읽지 못함: 지금 판정 그대로
            return result
        if not _unrequested_blank(requested, url):
            return result
        return self._unrequested_blank_failure(result.action)

    def _selector_syntax_result(self, action: ActionType, code: ErrorCode, selector: Any) -> ActionResult:
        """표준 CSS 선택자 문법 오류 — 못 찾음 계열 코드 + data.selector_error + hint (WS-69 B4)."""
        return self._result(
            success=False,
            action=action,
            retry_safe=True,
            error_code=code,
            error_message=f"선택자 문법 오류(표준 CSS 아님): {selector}",
            data={"selector_error": True, "hint": SELECTOR_SYNTAX_HINT},
        )

    def _navigate_failure(self, action: ActionType, exc: BaseException) -> ActionResult:
        """navigate 실패 결과 — 코드는 기존 그대로, 이동 실패(E_NAVIGATE_TIMEOUT)에는 data.nav_failure + hint (WS-69)."""
        code = (ErrorCode.DOWNLOAD_FAILED if "Download is starting" in str(exc)
                # WS-50: 닫힌 페이지·컨텍스트·브라우저는 이동 시간 초과가 아니다.
                else ErrorCode.PAGE_CRASHED if _is_target_closed(exc)
                else ErrorCode.NAVIGATE_TIMEOUT)
        data: Dict[str, Any] = {}
        if code is ErrorCode.NAVIGATE_TIMEOUT:
            from actions.nav_failure import attach_nav_failure

            attach_nav_failure(data, str(exc))  # 분류는 원문(바이트 불변) — 응답 문구만 첫 줄
        return self._result(
            success=False,
            action=action,
            retry_safe=True,
            error_code=code,
            error_message=public_error_text(exc),  # WS-87(U1): 호출 기록(이동 대상 중복·여러 줄) 제외
            data=data or None,
        )

    def _refuse_redacted_url(self, action: ActionType, url: Any) -> Optional[ActionResult]:
        """WS-51: 결과에서 가린 주소(`[REDACTED]` 표지)를 그대로 넘기면 이동하지 않고 E_INVALID_URL.

        표지 문자열로 사이트에 요청이 나가면 토큰이 필요한 페이지가 깨지고(대기열 이탈 등) 의미 없는 요청이
        남는다. 원문은 서버 안에만 있으니 reload·go_back·탭 전환이나 링크 재추출로 가게 안내한다.
        """
        from security.public_url import REDACTED_NAVIGATE_HINT, has_redaction_mark

        if not has_redaction_mark(url):
            # WS-51 R3 등록 지점 (b): 이동 대상(navigate·tab create)의 비밀 값을 goto 전에 레지스트리에 — 이동이
            # 실패해 오류 문구(`Page.goto: … navigating to "URL"`)에 실려도 그 값은 가려진다. 예외를 내지 않는다.
            from security.secret_registry import register_url

            register_url(url)
            return None
        return self._result(
            success=False,
            action=action,
            retry_safe=True,
            error_code=ErrorCode.INVALID_URL,
            error_message=REDACTED_NAVIGATE_HINT,
        )

    async def _elementless_go_back(self, action: ActionType, params: Dict[str, Any], page: Any) -> ActionResult:
        """go_back(WS-48 분해)."""
        response = await page.go_back(timeout=params.get("timeout_ms", 10000))
        if response is None:
            return self._result(
                success=False,
                action=action,
                retry_safe=True,
                error_code=ErrorCode.NO_HISTORY,
                error_message="이전 히스토리가 없습니다.",
            )
        self.ctx.engine.bump_epoch("go_back")
        return self._result(
            success=True, action=action, retry_safe=True, data={"url": page.url}
        )

    def _watch_scroll_doc_change(self, top: Any) -> Dict[str, Any]:
        """WS-100 (#282): 스크롤 동안 최상위 Page 주 프레임의 문서 바뀜을 듣는다(리스너만 — 왕복·대기 0).

        새 문서 커밋은 navigate 의 기존 계수기(_watch_document_commits)를 그대로 쓰고, 같은 문서의 주소 변경은 주
        프레임 'framenavigated' 마다 첫 '#' 앞부분을 직전 주소와 비교해 한 번이라도 다르면 latch 를 켠다(/a→/b→/a 도
        잡는다 — 시작·끝 비교가 아니다). hash-only·주소 그대로인 history state 변경·하위 프레임 이동은 세지 않는다.
        이벤트 API 가 없으면(가짜 페이지) 아무것도 걸지 않는다.
        """
        state: Dict[str, Any] = {"commits": self._watch_document_commits(top), "url_changed": False, "handler": None}
        on = getattr(top, "on", None)
        main = getattr(top, "main_frame", None)
        if main is None or not callable(on) or not callable(getattr(top, "remove_listener", None)):
            return state
        try:
            last = [str(top.url).split("#", 1)[0]]
        except Exception:  # noqa: BLE001 — 주소를 못 읽으면 주소 비교는 하지 않는다
            return state

        def handler(frame: Any) -> None:
            if frame is not main:
                return
            try:
                url = str(frame.url).split("#", 1)[0]
            except Exception:  # noqa: BLE001
                return
            if url != last[0]:
                state["url_changed"] = True
            last[0] = url

        try:
            on("framenavigated", handler)
        except Exception:  # noqa: BLE001
            return state
        state["handler"] = handler
        state["page"] = top
        return state

    def _unwatch_scroll_doc_change(self, state: Dict[str, Any]) -> bool:
        """리스너를 떼고, 감시 구간에 주 프레임 새 문서 커밋 또는 주소 변경이 있었는지 돌려준다."""
        self._unwatch_document_commits(state["commits"])
        if state.get("handler") is not None:
            try:
                state["page"].remove_listener("framenavigated", state["handler"])
            except Exception:  # noqa: BLE001
                pass
        return (state["commits"].get("count") or 0) > 0 or bool(state["url_changed"])

    async def _elementless_scroll(self, action: ActionType, params: Dict[str, Any], page: Any) -> ActionResult:
        """scroll(WS-48 분해). WS-100: 감시 구간은 첫 판독 전부터 재시도 끝까지 — 실패·취소에도 finally 에서 해제.

        본 문서 변경은 self._scroll_doc_changed 에도 남긴다 — 판독 실패가 dispatch 의 기존 E_PAGE_CRASHED 로 합류해도
        flag 만 합치도록(오류 모양은 그대로). 취소처럼 응답이 없는 경로는 다음 dispatch 입구에서 지워진다.
        """
        watch = self._watch_scroll_doc_change(self._top_page())
        try:
            result = await self._scroll_and_judge(action, params, page)
        finally:
            changed = self._unwatch_scroll_doc_change(watch)
            self._scroll_doc_changed = changed
        if changed:
            result.reobserve_required = True
        return result

    async def _scroll_and_judge(self, action: ActionType, params: Dict[str, Any], page: Any) -> ActionResult:
        """요소 없는 스크롤 본체 — 높이/실제 이동량/150ms 대기/문맥 파괴 시 1회 재시도/성공 판정(기존 그대로)."""
        distance = params.get("distance", 500)
        delta = distance if params.get("direction", "down") == "down" else -distance
        try:
            changed, moved = await self._scroll_once(page, delta)
        except Exception as exc:  # noqa: BLE001
            # WS-24 F1: 검색 제출 직후처럼 스크롤 중 문서가 바뀌면 Playwright 가
            # "Execution context was destroyed" 를 던진다(로컬 재현). 이 경우만
            # 새 문서 로드를 짧게 기다려 1회 재시도하고, 재관찰을 요구한다.
            # 다른 예외는 삼키지 않는다(dispatch 의 PAGE_CRASHED 로 간다).
            if _CONTEXT_DESTROYED not in str(exc):
                raise
            try:
                await page.wait_for_load_state(
                    "domcontentloaded", timeout=_SCROLL_RELOAD_WAIT_MS
                )
            except Exception:  # noqa: BLE001 - 대기 실패는 재시도 결과로 판정
                pass
            _, moved = await self._scroll_once(page, delta)
            changed = True
        data: Dict[str, Any] = {"scrolled": delta}
        if moved is not None:
            data["scrolled_px"] = moved
        if moved == 0:
            # WS-30b: 정보만 추가 — 성공 판정·reobserve_required 규칙은 그대로다.
            data["no_effect"] = True
            data["hint"] = SCROLL_NO_EFFECT_HINT
        return self._result(
            success=True,
            action=action,
            retry_safe=True,
            data=data,
            # 동적 노드가 로드되었거나 문서가 바뀌었으면 재관찰이 필요하다.
            reobserve_required=changed,
        )

    async def _key_field_before(self, top: Any) -> Tuple[Any, bool, str]:
        """WS-78 T1 B2: 키 **전** 포커스 노드를 잡아 민감 여부·현재 값을 본다. 반환 (노드 핸들|None, 민감, 값).

        판정 불가(포커스 없음·다른 출처 iframe 'opaque'·닫힌 shadow·평가 실패·상한 초과)는 (None, False, "") — 한계로
        문서화(docs/security.md). 노드 핸들은 키 뒤 **그 노드**의 값을 읽는 데 쓴다(Tab 으로 포커스가 옮겨도 같은 노드).
        WS-78 R1 R3: 서버가 미리 시작해 둔 판정(prefetch_key_judge — 기존 레시피 스냅숏 평가와 겹쳐 돈다)이 같은 Page·짧은
        시간 안의 것이면 그것을 쓴다(새 왕복 없음). 아니면 버리고 지금 판정한다.
        """
        pre, self._key_prefetch = getattr(self, "_key_prefetch", None), None
        if pre is not None:
            if pre[0] is top and time.monotonic() - pre[2] <= _KEY_PREFETCH_MAX_AGE_S:
                try:
                    return await asyncio.wait_for(pre[1], _KEY_FIELD_TIMEOUT_S)
                except Exception:  # noqa: BLE001
                    return None, False, ""
            self._drop_prefetch(pre)
        try:
            return await asyncio.wait_for(self._key_field_judge(top), _KEY_FIELD_TIMEOUT_S)
        except Exception:  # noqa: BLE001 — 판정 불가(앞 이동이 진행 중이면 평가가 이동 끝까지 멈출 수 있다)
            return None, False, ""

    def prefetch_key_judge(self) -> None:
        """WS-78 R1 R3: press_key 의 키 전 판정을 미리 시작한다 — 서버가 기존 평가(레시피 기록 스냅숏)와 겹쳐 돌린다.
        판정은 읽기뿐이고 키보다 앞서 끝난다(press_key 가 키 전에 기다린다). 쓰이지 않으면 drop_key_prefetch."""
        self.drop_key_prefetch()
        try:
            top = self._top_page()
            task = asyncio.ensure_future(self._key_field_judge(top))
        except Exception:  # noqa: BLE001 — 미리 못 하면 press_key 가 직접 판정
            return
        self._key_prefetch = (top, task, time.monotonic())

    def drop_key_prefetch(self) -> None:
        """쓰이지 않은 미리 판정을 버린다(잡은 핸들은 놓아 준다)."""
        pre, self._key_prefetch = getattr(self, "_key_prefetch", None), None
        if pre is not None:
            self._drop_prefetch(pre)

    def _drop_prefetch(self, pre: Any) -> None:
        def _release(task: Any) -> None:
            try:
                node = task.result()[0]
            except BaseException:  # noqa: BLE001 — 취소·실패 = 놓을 핸들 없음
                return
            if node is not None and not isinstance(node, _PlainKey):
                self._dispose_later(node)

        pre[1].add_done_callback(_release)

    async def _key_field_judge(self, top: Any) -> Tuple[Any, bool, str]:
        # WS-78 R1 R3: 평가 한 번으로 민감·sticky·식별 열쇠를 함께 본다 — 일반 칸은 핸들을 잡지 않는다(핸들·노드 평가·
        # 해제 왕복 없음). 민감(또는 sticky 그 노드)일 때만 키 뒤 **그 노드**를 읽을 핸들을 잡는다.
        sticky = getattr(self, "_sticky_key_node", None)
        try:
            info = await top.evaluate(_KEY_FOCUS_JS, sticky)
        except Exception:  # noqa: BLE001 — 다른 문서의 sticky 핸들 등: 그 기준을 놓고 한 번 더(sticky 없이)
            if sticky is None:
                raise
            self._sticky_key_node = None
            self._dispose_later(sticky)
            info = await top.evaluate(_KEY_FOCUS_JS, None)
        if not isinstance(info, dict):
            return None, False, ""
        if not (info.get("s") or info.get("same")):
            # WS-85 (#218): 격리 world 판독은 키 **뒤**(_key_plain_after, 리뷰 B4 '입력 직후') — 키 전 왕복을 늘리지 않는다.
            pv = info.get("pv")
            return _PlainKey(str(info.get("k") or ""), pv if isinstance(pv, str) else None), False, ""
        node = await top.evaluate_handle(_FOCUS_NODE_JS)
        if node.as_element() is None:
            self._dispose_later(node)
            return _NoNode(), True, str(info.get("v") or "")  # 키 뒤 못 읽음 = fail-closed 신호(키 전 값 등록)
        return node, True, str(info.get("v") or "")

    @staticmethod
    def _dispose_later(node: Any) -> None:
        """핸들을 놓아 준다 — 기다리지 않는다(문서 이동 중이면 해제 왕복도 이동 끝까지 멈출 수 있다)."""
        async def _go() -> None:
            try:
                await asyncio.wait_for(node.dispose(), _KEY_FIELD_TIMEOUT_S)
            except Exception:  # noqa: BLE001
                pass

        try:
            asyncio.get_running_loop().create_task(_go())
        except Exception:  # noqa: BLE001
            pass

    @staticmethod
    async def _key_field_read(node: Any) -> Optional[Dict[str, Any]]:
        """키 뒤 그 노드의 {s, v}. 못 읽으면 None(문서 이동·노드 소멸)."""
        try:
            info = await node.evaluate(_KEY_FIELD_JS)
        except Exception:  # noqa: BLE001
            return None
        return info if isinstance(info, dict) else None

    async def _key_field_after(self, node: Any, sensitive: bool, before: str, data: Dict[str, Any],
                               pending: Any = None, deadline: Optional[float] = None) -> None:
        """WS-78 T1 B2~B4: 키 **뒤** 그 노드의 값을 읽어, 키 전·키 뒤 어느 쪽이든 민감이면(sticky·OR) 칸 전체 값을
        자격증명 등급으로 등록한다. 누적 값을 매번 통째로 등록하고 앞서 등록한 접두는 그대로 둔다(B3, 지우는 API 없음).
        민감인데 키 뒤 값을 못 읽으면(상한 안에 못 읽음 포함) 키 전 값만 등록하고 data 에 고정 신호(B4, 값 없음).
        일반 칸은 아무것도 붙이지 않는다. pending: 키 직후 시작해 둔 읽기(이동 대기와 겹쳐 돈다).
        deadline: WS-89 키 뒤 판독 공유 마감(없으면 지금부터 상한).
        """
        if pending is None:
            pending = asyncio.ensure_future(self._key_field_read(node))
        try:
            info = await asyncio.wait_for(pending, _key_read_budget(deadline))
        except Exception:  # noqa: BLE001 — Enter 제출 직후 평가가 새 문서 도착까지 멈추는 경우(실측) 등
            info = None
        after: Optional[str] = None
        if info is not None:
            sensitive = sensitive or bool(info.get("s"))
            after = str(info.get("v") or "")
        self.last_key_sensitive = sensitive
        if sensitive and after is not None:
            # 이 노드를 다음 키의 sticky 기준으로 둔다(앞 기준 노드는 놓아 준다).
            old, self._sticky_key_node = getattr(self, "_sticky_key_node", None), node
            if old is not None and old is not node:
                self._dispose_later(old)
        else:
            self._dispose_later(node)
        if not sensitive:
            return
        from security.secret_registry import register_secret_values

        register_secret_values([v for v in (before, after) if v])
        if after is None:
            data["sensitive_input"] = {"value_read": False, "hint": SENSITIVE_VALUE_UNREAD}

    async def _elementless_press_key(self, action: ActionType, params: Dict[str, Any]) -> ActionResult:
        """press_key(WS-48 분해)."""
        raw_key = str(params.get("key", ""))
        key = _normalize_key(raw_key)
        # 키보드·문서 이동은 최상위 Page 의 것이다 — 프레임 안이어도 포커스된 요소가
        # 키를 받는다(Frame 에는 .keyboard 가 없다, WS-30).
        top = self._top_page()
        self.last_key_sensitive = False
        frame_ctx = self.ctx.page if self.ctx.root_page is not None else None
        # WS-56 R2 B2: 사람 승인으로 연 키 입력 — 키를 받을 포커스 노드가 승인 때 잡은 그 노드(그 목적지)여야 한다.
        pin = self._current_pin()
        refused = self._elementless_pin_refusal(
            action, pin, await self._pin_mismatch_for(pin, params) if pin is not None else None)
        if refused is not None:
            return refused
        # WS-78 T1 B2: 민감 판정은 키 **전**(키의 input 이벤트로 type 이 바뀌기 전) — 목록 재판정(키 직전)보다 앞에 둔다.
        node, sensitive, before = await self._key_field_before(top)
        watch = None
        if self.ctx.nav_settle:
            # 프레임 안이면 그 프레임 문서의 이동도 기다린다(R1 BLOCKING-5 와 같은 감시).
            watch = _NavWatch(top, frame=frame_ctx) if frame_ctx is not None else _NavWatch(top)
        # WS-85 R1 (검증 B2): 게이트 판정 뒤 문서가 바뀌었으면 키를 보내지 않는다(목록 재판정보다 앞 — 그것이 키 직전).
        # 목록 사이트로 바뀌었으면 그 거부(manual_site)가 우선한다.
        fenced = await self._fence_refusal(action)
        refused = await self._manual_site_refusal(action, params)  # WS-64 R1 B1: 키 입력 직전 재판정
        if refused is None:
            refused = fenced
        if refused is not None:
            if watch is not None:
                watch.close()
            if node is not None and not isinstance(node, _PlainKey):
                self._dispose_later(node)
            return refused
        enter_tail = key == "Enter" and not self.ctx.nav_settle
        try:
            if key == "Enter":
                # WS-91 (#246): Enter 뒤 문서 요청 기록(동기 — 판정과 키 사이 await 없음). WS-98 (#257): nav_settle=True 도
                # 기록만 한다(마감 없음 — 최종 판정용).
                self._enter_arm()
            await top.keyboard.press(key)
        except Exception as exc:  # noqa: BLE001
            if watch is not None:
                watch.close()
            if node is not None and not isinstance(node, _PlainKey):
                await self._key_field_after(node, sensitive, before, {})
            # WS-78 R1(#200): 키 원문(에이전트 유래 — Playwright 문구에도 반복된다)은 가린 뒤 고정 길이로 자른다.
            return self._result(
                success=False,
                action=action,
                retry_safe=False,  # 키 입력은 발송 후 재시도 위험
                error_code=ErrorCode.KEY_PRESS_FAILED,
                error_message=(f"{_bounded_echo(str(exc), _KEY_ERROR_TEXT_CHARS)} (입력값: "
                               f"{_bounded_echo(repr(raw_key), _KEY_ERROR_ECHO_CHARS)} -> "
                               f"{_bounded_echo(repr(key), _KEY_ERROR_ECHO_CHARS)})"),
            )
        self._fence_disarm()
        data: Dict[str, Any] = {"key": key}
        # 키 뒤 곧바로 그 노드 값 읽기를 시작하고 이동 대기와 겹쳐 돌린다 — Enter 제출 직후의 평가는 새 문서가 올
        # 때까지 멈출 수 있어(실측) 기다리지 않고, 대기가 끝난 뒤 짧은 상한 안에서만 결과를 받는다.
        pending = None
        iso_pending = None
        if isinstance(node, _PlainKey):
            pending = asyncio.ensure_future(self._key_plain_read(top, node.k))
            # WS-85 (#218, 리뷰 B4): 키 직후 격리 world 의 activeElement 도 읽는다(OR) — 페이지가 type getter 를 바꿔도 원본.
            iso_pending = asyncio.ensure_future(self._isolated_focus_field())
        elif node is not None:
            pending = asyncio.ensure_future(self._key_field_read(node))
        # WS-25: Enter 폼 제출은 키 입력이 즉시 끝나도 결과 문서는 늦게 온다
        # (G마켓 0.7~0.9초). 떠나는 중인 페이지를 관찰하지 않게 기다린다.
        if watch is not None:
            self._nav_info = await watch.settle()
        # WS-89(#244): 키 뒤 판독(페이지·격리·오버레이) 공유 마감 — 이동 대기 **뒤**에 잡는다(키 시각에 잡으면 nav_settle
        # 무이동의 감지 창이 오버레이 예산을 먹는다, WS-82). 판독이 멈춰도 키 뒤 대기는 합쳐 이 상한 하나.
        deadline = time.monotonic() + _KEY_FIELD_TIMEOUT_S
        self._post_key_deadline = deadline
        if enter_tail:
            # WS-91 F3 (#244 서버 경로): 서버 차단 판정도 이 마감 안에서만(nav_settle=False Enter).
            self.last_input_deadline = deadline
            watch = self.__dict__.get("_enter_watch")
            if watch is not None:
                watch.deadline = deadline
        if isinstance(node, _PlainKey):
            # WS-78 R1 R3: 일반 칸 키 뒤 확인(OR) — 서버가 자리를 주면 기존 차단 판정과 겹쳐 돌게 맡긴다(추가 대기 없음).
            enter = None
            if key == "Enter":
                # WS-91 (#246): Enter 뒤 상태 — 문서 상태는 지금(nav_settle=True 의 이동 대기 결과)·리스너(False)로.
                nav = self._nav_info
                enter = (node, "navigated" if nav.get("nav_committed") else
                         "navigating" if nav.get("nav_timed_out") else "same",
                         self.__dict__.get("_enter_watch") if enter_tail else None)  # WS-98: True 는 기존처럼 리스너 없이
            task = asyncio.ensure_future(self._key_plain_after(top, pending, iso_pending, node.k, deadline, enter))
            defer = KEY_AFTER_DEFER.get()
            if defer is not None:
                defer.append(task)
            else:
                await task
        elif node is not None:
            await self._key_field_after(node, sensitive, before, data, pending, deadline)
        return self._result(
            success=True, action=action, retry_safe=False, data=data
        )

    @staticmethod
    async def _key_plain_read(top: Any, k: str) -> Optional[Dict[str, Any]]:
        """WS-78 R1 R3: 키 뒤 지금 포커스가 키 전 그 노드(열쇠 k)면 {s, v}, 아니면·못 읽으면 None."""
        try:
            info = await top.evaluate(_KEY_FOCUS_AFTER_JS, k)
        except Exception:  # noqa: BLE001
            return None
        return info if isinstance(info, dict) else None

    def _enter_key_sensitive(self, iso: Any, k: str) -> bool:
        """WS-91 R1 B4: press_key Enter 의 after_enter 생략 판정 — 세션 단위가 아니라 **그 노드**: 격리 판독이 비밀번호 칸(s)이거나
        가림 표식(cm — SecretStore 값·민감 입력을 친 칸, WS-88 노드+문서 결속)이면 민감. 가림 표식을 넣은 적이 있는데 키 뒤
        격리 판독이 키 전 그 노드(k)의 '표식 없음'을 보이지 못하면(판독 실패·다른 노드) 보수로 민감(fail-closed)."""
        if isinstance(iso, dict) and (iso.get("s") is True or iso.get("cm") is True):
            return True
        if not self.__dict__.get("_concealed_marked"):
            return False
        return not (isinstance(iso, dict) and bool(k) and iso.get("k") == k and iso.get("cm") is False)

    async def _key_plain_after(self, top: Any, pending: Any, iso_pending: Any = None, k: str = "",
                               deadline: Optional[float] = None, enter: Any = None) -> None:
        """WS-78 R1 R3: 키 전 일반 칸이 키 뒤 민감이 됐으면(OR) 그 값을 등록하고 다음 키의 sticky 노드로 둔다.

        WS-85 (#218): iso_pending = 키 직후 격리 world 판독({s, v, k}) — 페이지 판독이 일반이어도 격리 world 가 비밀번호 칸으로
        보면 민감(OR, 값은 격리 world 의 원본 value). 못 읽으면 페이지 판독 그대로(민감 처리로 넘기지 않는다).
        R1 (검증 B1·한계 2): 격리 판독 노드가 키 전 그 노드(식별 열쇠 k)일 때만 — 키(Tab·입력 이벤트)가 포커스를 다른
        비밀번호 칸으로 옮겼으면 더하지 않는다(기준 동작).
        WS-89 (#244): 두 판독은 함께 기다린다 — 공유 마감(deadline, 없으면 지금부터 상한) 하나. 마감 안에 못 끝낸 판독은
        취소하고 판독 없음(실패도 같음) — 마감 뒤 도착한 격리 판독은 쓰지 않는다(docs/security.md WS-85 한계).
        WS-91 (#246): enter(Enter 키의 키 전 칸)가 있으면 같은 판독으로 after_enter 를 정한다(새 왕복 없음) — 민감이면 없음."""
        futs = [f for f in (pending, iso_pending) if f is not None]
        done: Any = set()
        if futs:
            done, rest = await asyncio.wait(futs, timeout=_key_read_budget(deadline))
            for f in rest:
                f.cancel()

        def _read(f: Any) -> Any:
            # 못 끝냄·취소·실패 = 판독 없음(지금 판정 그대로)
            if f is None or f not in done or f.cancelled() or f.exception() is not None:
                return None
            return f.result()

        info, iso = _read(pending), _read(iso_pending)
        if enter is not None and not self._enter_key_sensitive(iso, k):
            self._key_enter = (enter[0], info if isinstance(info, dict) else None, enter[1], enter[2])
            self.take_after_enter()
        if not (isinstance(info, dict) and info.get("s")):
            if not (isinstance(iso, dict) and iso.get("s") is True and k and iso.get("k") == k):
                return
            info = {"s": True, "v": str(iso.get("v") or "")}
        self.last_key_sensitive = True
        value = str(info.get("v") or "")
        if value:
            from security.secret_registry import register_secret_values

            register_secret_values([value])
        try:
            node = await asyncio.wait_for(top.evaluate_handle(_FOCUS_NODE_JS), _KEY_FIELD_TIMEOUT_S)
        except Exception:  # noqa: BLE001 — sticky 를 못 잡아도 다음 키 전 판정이 password 를 본다
            return
        if node.as_element() is None:
            self._dispose_later(node)
            return
        old, self._sticky_key_node = getattr(self, "_sticky_key_node", None), node
        if old is not None and old is not node:
            self._dispose_later(old)

    async def _elementless_screenshot(self, action: ActionType, params: Dict[str, Any], page: Any) -> ActionResult:
        """take_screenshot(WS-48 분해)."""
        if params.get("annotate_som"):
            if not self.ctx.som_enabled:
                # PRD §8-2: 게이트 OFF면 레거시 클라이언트 보호를 위해
                # 미구현 코드를 그대로 반환한다(actions_test/mcp_smoke 의존).
                return self._result(
                    success=False,
                    action=action,
                    retry_safe=True,
                    error_code=ErrorCode.FEATURE_NOT_IMPLEMENTED,
                    error_message="SoM 주석은 som_enabled 게이트가 꺼져 있어 비활성입니다.",
                )
            if self.ctx.root_page is not None:
                # SoM 좌표는 최상위 뷰포트 기준인데 프레임 안 후보는 프레임 기준이다.
                return self._result(
                    success=False,
                    action=action,
                    retry_safe=True,
                    error_code=ErrorCode.SCREENSHOT_FAILED,
                    error_message=(
                        "프레임 안에서는 SoM 주석 스크린샷을 지원하지 않습니다. "
                        "switch_frame(to_main=true) 로 최상위 문서로 돌아간 뒤 시도하십시오."
                    ),
                )
            return await self._screenshot_som(action)
        # WS-30: 프레임에는 screenshot 이 없다('Frame' object has no attribute ...) —
        # 프레임 안이면 최상위 페이지를 찍고 프레임 영역을 data 로 알린다.
        shot_page = self._top_page()
        extra: Dict[str, Any] = {}
        from actions.page_image import CaptureRefused, capture_page, drop_image, offer_image

        drop_image()
        full_page = bool(params.get("full_page", False))
        try:
            # WS-109: CSS 픽셀 크기 — 일반 캡처의 이미지 픽셀이 곧 click(x, y) 좌표다. 민감 칸은 이 한 장 위에서 가린다.
            # caret="initial": 기본값은 입력칸마다 style 을 고쳐 페이지 DOM 을 바꾼다.
            shot = await capture_page(
                self, shot_page, lambda: shot_page.screenshot(full_page=full_page, scale="css", caret="initial"),
                full_page=full_page)
            if self.ctx.root_page is not None:
                extra["captured"] = "root_page"
                extra["frame_url"] = page.url
                try:
                    box = await (await page.frame_element()).bounding_box()
                except Exception:  # noqa: BLE001
                    box = None
                extra["frame_bbox"] = box
        except CaptureRefused as exc:
            return self._capture_refused(action, exc)
        except Exception as exc:  # noqa: BLE001
            return self._result(
                success=False,
                action=action,
                retry_safe=True,
                error_code=ErrorCode.SCREENSHOT_FAILED,
                error_message=f"스크린샷 실패: {type(exc).__name__}",
            )
        offer_image(shot)
        return self._result(
            success=True, action=action, retry_safe=True,
            data={"bytes": len(shot.png), **extra},
        )

    def _capture_refused(self, action: ActionType, exc: Exception) -> ActionResult:
        """WS-109: 가림·좌표·크기를 확신할 수 없어 이미지를 주지 않는다(고정 문구 — 페이지 글자 없음)."""
        return self._result(
            success=False, action=action, retry_safe=True, error_code=ErrorCode.SCREENSHOT_FAILED,
            error_message=f"스크린샷 이미지를 돌려주지 않았습니다: {exc}.",
        )

    async def _click_coordinates(
        self, action: ActionType, params: Dict[str, Any]
    ) -> ActionResult:
        """뷰포트 좌표 클릭 (v1.1 재동결, Tier-2 SoM / Canvas 폴백).

        DOM 대상이 없으므로 요소 staleness 검증 대신 **epoch 일치**로
        시점을 검증한다. 좌표는 SoM 스크린샷을 찍은 그 스냅샷에서만
        의미가 있고, 페이지가 바뀌었다면 같은 좌표가 다른 것을 가리킨다.

        사후조건은 DOM 신호로만 잡을 수 있다. Canvas 클릭은 DOM을 바꾸지
        않는 것이 정상이므로, 무변화를 실패로 처리하지 않고
        `data["silent"]=True`로 보고해 호출자(루프/VLM)가 판단하게 한다.
        """
        # 좌표는 최상위 뷰포트 기준이다 — 프레임 안이어도 최상위 Page 로 누른다(WS-30).
        page = self._top_page()
        x, y = int(params["x"]), int(params["y"])

        claimed_epoch = params.get("epoch")
        current = self.ctx.engine.epoch
        if claimed_epoch is None or int(claimed_epoch) != current:
            return self._result(
                success=False,
                action=action,
                retry_safe=True,
                error_code=ErrorCode.TOCTOU_MISMATCH,
                error_message=(
                    f"좌표 클릭 epoch 불일치: 요청 {claimed_epoch}, 현재 {current}. "
                    "SoM 스크린샷을 다시 찍으십시오."
                ),
                reobserve_required=True,
            )

        found = CLICKING.get()
        viewport = page.viewport_size or {}
        vw, vh = viewport.get("width", 0), viewport.get("height", 0)
        if found is None and vw and vh and (x >= vw or y >= vh):  # 찾은 좌표면 아래 화면 비교가 '바뀐 화면'으로 거부한다
            return self._result(
                success=False,
                action=action,
                retry_safe=True,
                error_code=ErrorCode.ELEMENT_NOT_FOUND,
                error_message=f"좌표 ({x}, {y})가 뷰포트 {vw}x{vh} 밖입니다.",
            )

        # WS-56 R2 B2: 사람 승인으로 연 좌표 클릭 — 그 지점의 노드가 승인 때 잡은 그 노드(그 목적지)여야 한다.
        pin = self._current_pin()
        refused = self._elementless_pin_refusal(
            action, pin, await self._pin_mismatch_for(pin, params) if pin is not None else None)
        if refused is not None:
            return refused

        # WS-109: 화면에서 찾은 좌표면 옮기기 전에, 그리고 옮긴 뒤 누르기 직전에 그때 그 화면인지 본다(그 밖의 좌표는 추가 왕복 0).
        if found is not None:
            refused = await self._found_point_refusal(action, found)
            if refused is not None:
                return refused

        before = await self._capture_state(page)
        button = params.get("button", "left")
        refused = await self._manual_site_refusal(action, params)  # WS-64 R1 B1: 포인터 입력 직전 재판정
        if refused is not None:
            return refused
        if pin is not None:
            # R3 B1: 이동(hover)이 대상을 바꿀 수 있다 — 먼저 옮기고 반영된 뒤 그 지점 노드를 다시 본다(아직 안 누름).
            refused = self._elementless_pin_refusal(action, pin, await self._pin_after_move(page, pin, params))
            if refused is not None:
                return refused
        if pin is not None:
            refused = await self._manual_site_refusal(action, params)  # 이동(hover) 뒤 누르기 직전 다시
            if refused is not None:
                return refused
        if pin is None:
            # WS-85 R1 (검증 B2): 게이트 판정 뒤 문서가 바뀌었으면(이동 시작·loaderId) 누르지 않는다. R2: 목록이 있어도 같다
            # (목록 사이트 거부는 위 재판정이 먼저).
            refused = await self._fence_refusal(action)
            if refused is not None:
                return refused
        watch = _NavWatch(page) if self.ctx.nav_settle else None
        stray: Optional[str] = None
        try:
            if pin is not None:
                stray = await self._pinned_press(page, pin, button, before=self._press_guard(action, params, found))
            elif found is not None:
                guard = self._press_guard(action, params, found)
                await self._manual_guard(action, params)
                await page.mouse.move(x, y)
                await page.evaluate(_SETTLE_FRAMES_JS)  # hover 가 화면에 반영된 뒤 비교한다
                await guard()
                await page.mouse.down(button=button)
                await guard()
                await page.mouse.up(button=button)
                self._fence_disarm()
            elif self._manual_active():
                # WS-64 R2 B1: mouse.click 과 같은 입력(이동·누름·뗌)을 단계마다 재판정 — 앞 단계 await 동안 목록 사이트로
                # 바뀌면 다음 단계를 보내지 않는다(이미 누른 버튼은 떼지 않는다: 뗌도 목록 문서로 가는 입력).
                await self._manual_guard(action, params)
                await page.mouse.move(x, y)
                await self._manual_guard(action, params)
                await page.mouse.down(button=button)
                await self._manual_guard(action, params)
                await page.mouse.up(button=button)
                self._fence_disarm()  # R2: 목록 없을 때와 같이 묶음은 첫 입력 동작까지
            else:
                await page.mouse.click(x, y, button=button)
                self._fence_disarm()
        except _ManualSiteRefused as exc:
            if watch is not None:
                watch.close()
            return exc.result
        except Exception as exc:  # noqa: BLE001
            if watch is not None:
                watch.close()
            return self._result(
                success=False,
                action=action,
                retry_safe=True,
                error_code=ErrorCode.ELEMENT_NOT_INTERACTABLE,
                error_message=f"좌표 클릭 발송 실패: {public_error_text(exc)}",  # WS-87(B5)
            )
        if stray is not None:
            if watch is not None:
                watch.close()
            return self._result(
                success=False,
                action=action,
                retry_safe=False,  # 눌림 이벤트는 이미 나갔다(승인 노드 밖으로 가는 것은 막음)
                error_code=ErrorCode.TOCTOU_MISMATCH,
                error_message=(f"승인한 대상이 바뀌어 실행하지 않았습니다({stray}). 자동으로 다시 시도하지 말고 "
                               "다시 관찰해 화면을 확인하세요."),
                reobserve_required=True,
            )
        # WS-25: 좌표 클릭(mouse.click)은 이동을 기다리지 않는다 — 여기서 기다린다.
        if watch is not None:
            self._nav_info = await watch.settle()
        try:
            after = await self._capture_state(page)
        except Exception:  # noqa: BLE001
            if not self._nav_info:
                raise
            return self._result(
                success=True,
                action=action,
                retry_safe=is_retry_safe(action, FailurePhase.POST_DISPATCH),
                reobserve_required=True,
                data={"coordinates": {"x": x, "y": y}, "signals": ["navigation_started"],
                      "silent": False},
            )
        post = verify_post_condition(before, after)
        return self._result(
            success=True,
            action=action,
            retry_safe=is_retry_safe(action, FailurePhase.POST_DISPATCH),
            data={
                "coordinates": {"x": x, "y": y},
                "signals": post.signals,
                "silent": not post.satisfied,
            },
        )

    async def _found_point_refusal(self, action: ActionType, found: FoundPoint) -> Optional[ActionResult]:
        """WS-109: 화면에서 찾은 좌표의 주변·문서·스크롤이 찾을 때와 다르면(확인 실패 포함) 거부 결과. 발송 전에만 부른다."""
        why = await screen_changed(self, found)
        if why is None:
            return None
        return self._result(
            success=False, action=action, retry_safe=True, error_code=ErrorCode.TOCTOU_MISMATCH, reobserve_required=True,
            error_message=f"찾은 좌표의 화면이 그때와 달라 누르지 않았습니다({why}). 다시 관찰한 뒤 필요하면 다시 찾으세요.",
        )

    def _press_guard(self, action: ActionType, params: Dict[str, Any], found: Optional[FoundPoint]) -> Any:
        """누름·뗌 바로 앞에서 차례로 부르는 관문. 찾은 좌표면 첫 번째(누름 앞)에서 화면을 마지막으로 비교한다."""
        pending = [found] if found is not None else []

        async def guard() -> None:
            if pending:
                refused = await self._fence_refusal(action) or await self._found_point_refusal(action, pending.pop())
                if refused is not None:
                    raise _ManualSiteRefused(refused)
            await self._manual_guard(action, params)

        return guard

    async def _pin_after_move(self, page: Any, pin: Any, params: Dict[str, Any]) -> Optional[str]:
        """R3 B1: 좌표로 마우스를 옮기고(hover 적용) 반영된 뒤 그 지점 노드가 승인 노드인가. 다르면 사유(누르지 않음)."""
        try:
            await page.mouse.move(int(params["x"]), int(params["y"]))
            await page.evaluate(_SETTLE_FRAMES_JS)
        except Exception as exc:  # noqa: BLE001 — 옮기지 못하면 누르지 않는다
            return f"좌표 이동 실패: {type(exc).__name__}"
        mismatch = await self._pin_mismatch_for(pin, params)
        return f"마우스 이동 뒤 {mismatch}" if mismatch else None

    @staticmethod
    async def _pinned_press(page: Any, pin: Any, button: str, before: Any = None) -> Optional[str]:
        """R3 B1: 승인 노드 감시를 건 채 누르고 뗀다. 실제 눌림 이벤트가 다른 노드로 갔으면(막았음) 또는 승인 노드에
        닿은 눌림을 하나도 보지 못했으면 사유, 아니면 None.

        WS-64 R2 B1: before(공통 관문)가 있으면 누름·뗌 각각 바로 앞에서 부른다(감시 설치 await 뒤 재판정)."""
        try:
            guard = await pin.node.evaluate_handle(_POINT_GUARD_ARM_JS)
        except Exception as exc:  # noqa: BLE001 — 감시를 걸 수 없으면 누르지 않는다
            return f"실제 눌림 대상 감시 실패: {type(exc).__name__}"
        seen: Any = None
        try:
            if before is not None:
                await before()
            await page.mouse.down(button=button)
            if before is not None:
                await before()
            await page.mouse.up(button=button)
        finally:
            try:
                seen = await guard.evaluate(_POINT_GUARD_READ_JS)
            except Exception:  # noqa: BLE001 — 문서가 바뀌었으면(이동) 기록을 못 읽는다
                seen = None
            try:
                await guard.dispose()
            except Exception:  # noqa: BLE001
                pass
        if not isinstance(seen, dict):
            # 눌림으로 문서가 이동해 기록이 사라짐 — 승인 노드 밖 이벤트는 감시가 막았으므로 이동은 승인 노드의 것.
            return None
        bad = [str(b) for b in seen.get("bad") or []]
        if bad:
            return "실제 눌림 대상이 승인한 노드가 아님: " + ", ".join(bad[:4])
        ok = set(str(o) for o in seen.get("ok") or [])
        if not ok & {"pointerdown", "mousedown"} or not ok & {"pointerup", "mouseup"}:
            return "실제 눌림이 승인한 노드에 닿았는지 확인하지 못함"
        return None

    async def _dispatch_tab_control(
        self, action: ActionType, params: Dict[str, Any]
    ) -> ActionResult:
        """탭 생성/전환/종료/목록 (PRD §4.1 tab_control 4서브커맨드).

        `BrowserCore`가 주입되지 않은 경우(단위 테스트 등)에는 페이지의
        컨텍스트를 직접 사용해 최소 동작을 제공한다.
        """
        command = str(params.get("command", "")).lower()
        core = self.ctx.core

        if core is None:
            return self._result(
                success=False,
                action=action,
                retry_safe=True,
                error_code=ErrorCode.FEATURE_NOT_IMPLEMENTED,
                error_message="tab_control에는 BrowserCore 주입이 필요합니다.",
            )

        try:
            if command == "list":
                tabs = core.tabs()
                return self._result(
                    success=True,
                    action=action,
                    retry_safe=True,
                    data={
                        "tabs": [
                            {"tab_id": t.tab_id, "url": t.page.url} for t in tabs
                        ],
                        "count": len(tabs),
                        "active": core.active_tab_id,
                    },
                )

            if command in ("create", "new"):
                # 계약(TabControlInput)은 "create", 내부 호출 호환용으로 "new" 도 받는다.
                refused = self._refuse_redacted_url(action, params.get("url"))
                if refused is not None:
                    return refused
                # WS-98 (#172): 이전 활성 탭·문맥(page·root·tab)을 잡는다 — 이 호출이 만든 새 탭만 소유하고, 실패면 되돌린다.
                # (이동 예외는 core.new_tab 이 그 탭을 닫고 이전 활성으로 되돌린 뒤 낸다 — 문맥은 아직 바꾸지 않았다.)
                prev = (core.active_tab_id, self.ctx.page, self.ctx.root_page, self.ctx.tab_id)
                tab = await core.new_tab(
                    core.active_profile, url=params.get("url")
                )
                if params.get("url") and _is_error_document(tab.page.url):
                    # 예외 없이 오류 문서로 끝났다 — 실패 종류를 새 탭에서 먼저 정한 뒤 되돌린다.
                    failure = self._error_document_failure(action, tab.page.url, {})
                    await self._create_rollback({"tab_id": tab.tab_id, "prev": prev})
                    return self._create_failure(failure)
                # 새 탭이 활성 대상이 되도록 디스패처 컨텍스트를 갱신한다.
                self._set_active_page(tab.page, tab.tab_id)
                self.ctx.engine.bump_epoch("tab_new")
                if params.get("url"):
                    _owner_put("create", {"tab_id": tab.tab_id, "prev": prev})
                return self._result(
                    success=True,
                    action=action,
                    retry_safe=False,
                    reobserve_required=True,
                    data={"tab_id": tab.tab_id, "url": tab.page.url},
                )

            if command == "switch":
                tab_id = params.get("tab_id")
                tab = core.get_tab(tab_id) if tab_id else None
                if tab is None:
                    return self._result(
                        success=False,
                        action=action,
                        retry_safe=True,
                        error_code=ErrorCode.TAB_NOT_FOUND,
                        error_message=f"탭을 찾을 수 없습니다: {tab_id}",
                    )
                core.set_active_tab(tab.tab_id)
                self._set_active_page(tab.page, tab.tab_id)
                # 탭 전환은 컨텍스트 전환이므로 에포크를 올린다 (PRD §4.2).
                self.ctx.engine.bump_epoch("tab_switch")
                return self._result(
                    success=True,
                    action=action,
                    retry_safe=True,
                    reobserve_required=True,
                    data={"tab_id": tab.tab_id, "url": tab.page.url},
                )

            if command == "close":
                tab_id = params.get("tab_id") or self.ctx.tab_id
                if core.get_tab(tab_id) is None:
                    return self._result(
                        success=False,
                        action=action,
                        retry_safe=True,
                        error_code=ErrorCode.TAB_NOT_FOUND,
                        error_message=f"탭을 찾을 수 없습니다: {tab_id}",
                    )
                closing = core.get_tab(tab_id)
                replaced = False
                if len(core.tabs()) == 1:
                    # WS-50: 마지막 탭을 닫으면 브라우저(영속 컨텍스트)가 함께 꺼진다 — 빈 탭을 먼저 만들어
                    # 활성으로 두고 닫는다(거부하지 않음: 습관적으로 닫는 에이전트가 실패 루프에 빠지지 않게).
                    blank = await core.new_tab(closing.profile_name)
                    core.set_active_tab(blank.tab_id)
                    self._set_active_page(blank.page, blank.tab_id)
                    replaced = True
                await core.close_tab(tab_id)
                remaining = core.tabs()
                if remaining:
                    core.set_active_tab(remaining[0].tab_id)
                    self._set_active_page(remaining[0].page, remaining[0].tab_id)
                self.ctx.engine.bump_epoch("tab_close")
                data: Dict[str, Any] = {"closed": tab_id, "remaining": len(remaining)}
                if replaced:
                    data["replaced_with_blank"] = True
                    data["hint"] = LAST_TAB_REPLACED_HINT
                return self._result(
                    success=True,
                    action=action,
                    retry_safe=False,
                    reobserve_required=True,
                    data=data,
                )
        except Exception as exc:  # noqa: BLE001
            fail_data: Optional[Dict[str, Any]] = None
            if command == "create" and params.get("url") and not _is_target_closed(exc):
                # WS-69: 새 탭 이동 실패의 종류(오류 코드는 그대로). 코어에 남은 새 탭과 디스패처 활성 페이지의
                # 불일치는 이번 범위 밖(NB 이슈로 기록).
                from actions.nav_failure import attach_nav_failure

                fail_data = attach_nav_failure({}, str(exc))
            return self._result(
                success=False,
                action=action,
                retry_safe=False,
                error_code=ErrorCode.PAGE_CRASHED,
                error_message=f"탭 제어 실패: {public_error_text(exc)}",  # WS-87(B4): 분류(fail_data)는 원문
                data=fail_data,
            )

        return self._result(
            success=False,
            action=action,
            retry_safe=True,
            error_code=ErrorCode.FEATURE_NOT_IMPLEMENTED,
            error_message=(
                f"알 수 없는 서브커맨드: {command!r} "
                "(create / switch / close / list 중 하나여야 합니다)"
            ),
        )

    async def _dispatch_unknown(
        self, action: ActionType, params: Dict[str, Any]
    ) -> ActionResult:
        return self._result(
            success=False,
            action=action,
            retry_safe=True,
            error_code=ErrorCode.FEATURE_NOT_IMPLEMENTED,
            error_message=f"미지원 액션: {action.value}",
        )

    async def _wait_for(self, params: Dict[str, Any]) -> ActionResult:
        page = self.ctx.page
        condition = params.get("condition", "stabilize")
        timeout = params.get("timeout_ms", 10000)
        try:
            if condition == "selector":
                await page.wait_for_selector(params["selector"], timeout=timeout)
            elif condition == "network_idle":
                await page.wait_for_load_state("networkidle", timeout=timeout)
            elif condition == "spa_route":
                start_url = page.url
                deadline = time.perf_counter() + timeout / 1000
                while page.url == start_url and time.perf_counter() < deadline:
                    await page.wait_for_timeout(100)
                if page.url == start_url:
                    raise TimeoutError("SPA 라우팅이 발생하지 않았습니다.")
            else:  # stabilize
                await page.wait_for_load_state("domcontentloaded", timeout=timeout)
                await page.wait_for_timeout(200)
        except Exception as exc:  # noqa: BLE001
            return self._result(
                success=False,
                action=ActionType.WAIT_FOR,
                retry_safe=True,
                error_code=ErrorCode.TIMEOUT,
                error_message=f"{condition} 대기 실패: {public_error_text(exc)}",  # WS-79 B8: 호출 기록(요소 HTML) 제외
            )
        return self._result(
            success=True,
            action=ActionType.WAIT_FOR,
            retry_safe=True,
            data={"condition": condition},
        )

    async def _extract_view(self, selector: str, attrs: List[str]) -> Optional[Tuple[List[Dict[str, Any]], List[bool],
                                                                                    List[bool]]]:
        """WS-94: extract_all 항목·렌더 여부·오버레이 소속(격리 world 한 번, `actions.extract_visible`). 못 읽으면 None."""
        import secrets

        from actions import extract_visible as ev

        try:
            raw = await asyncio.wait_for(self._doc_isolated_eval(ev.extract_all_expr(secrets.token_hex(8), selector,
                                                                                     attrs)),
                                         _EXTRACT_VIEW_TIMEOUT_S)
        except Exception as exc:  # noqa: BLE001 — 못 읽으면 기준 호출 그대로(selector 오류·못 찾음 판정도 거기서)
            logger.debug("extract_all 격리 판독 실패: %s", type(exc).__name__)
            return None
        return ev.parse_rows(raw)

    def take_extract_layers(self, items: Any) -> Optional[List[bool]]:
        """WS-94(B3): 직전 extract_all 의 항목별 오버레이 소속(1회 소비). 그 결과의 항목 목록과 같을 때만(아니면 None)."""
        held, self._extract_layers = getattr(self, "_extract_layers", None), None
        if held is None or not isinstance(items, list):
            return None
        ref, layer = held
        if len(ref) != len(items) or (ref is not items and ref != items):
            return None
        return list(layer)

    async def _extract(self, params: Dict[str, Any]) -> ActionResult:
        page = self.ctx.page
        # 필수 인자 누락은 KeyError 예외가 아니라 명확한 실패로 보고한다.
        # 예외로 터지면 상위에서 원인을 알 수 없고 스텝만 낭비된다.
        # 실측 — LLM이 selector 없이 extract를 호출해 KeyError가 났다.
        selector = params.get("selector")
        if not selector:
            # 계약에 INVALID_SELECTOR가 없다(동결). 셀렉터가 없으면
            # 요소를 특정할 수 없으므로 ELEMENT_NOT_FOUND로 매핑한다.
            return self._result(
                success=False,
                action=ActionType.EXTRACT,
                retry_safe=True,
                error_code=ErrorCode.ELEMENT_NOT_FOUND,
                error_message="extract에는 selector가 필요합니다 (CSS 선택자).",
            )
        attributes: Sequence[str] = params.get("attributes", [])
        extract_all = params.get("extract_all", False)
        self._extract_layers = None
        if extract_all:
            # WS-94(#272): 렌더되지 않는 항목 제외 + 열린 오버레이 소속(격리 world 한 번). 못 읽으면 아래 기준 호출 그대로.
            view = await self._extract_view(selector, list(attributes))
            if view is not None:
                from actions.extract_visible import keep_rendered

                items, layer, omitted = keep_rendered(*view)
                if any(layer):
                    self._extract_layers = (items, layer)
                data: Dict[str, Any] = {"items": items}
                if omitted:
                    data["hidden_omitted"] = omitted
                return self._result(success=True, action=ActionType.EXTRACT, retry_safe=True, data=data)

        try:
            payload = await page.evaluate(
                """
                (args) => {
                  const nodes = args.all
                    ? Array.from(document.querySelectorAll(args.selector))
                    : [document.querySelector(args.selector)].filter(Boolean);
                  return nodes.map((el) => {
                    const item = { text: (el.innerText || el.textContent || '').trim() };
                    for (const attr of args.attrs) item[attr] = el.getAttribute(attr);
                    return item;
                  });
                }
                """,
                {"selector": selector, "attrs": list(attributes), "all": extract_all},
            )
        except Exception as exc:  # noqa: BLE001
            if not _is_selector_syntax_error(exc):
                raise  # 진짜 JS 오류는 기존 포괄 처리(WS-69 B4 — SyntaxError 일반 매칭 금지)
            return self._selector_syntax_result(ActionType.EXTRACT, ErrorCode.ELEMENT_NOT_FOUND, selector)
        if not payload:
            _owner_put("extract_zero", True)  # WS-110 F: 문법은 맞고 0건 — 서버가 안내를 고를 때만 쓴다(응답 키 아님)
            return self._result(
                success=False,
                action=ActionType.EXTRACT,
                retry_safe=True,
                error_code=ErrorCode.ELEMENT_NOT_FOUND,
                error_message=f"셀렉터에 해당하는 요소가 없습니다: {selector}",
            )
        return self._result(
            success=True,
            action=ActionType.EXTRACT,
            retry_safe=True,
            data={"items": payload if extract_all else payload[0]},
        )

    async def _screenshot_som(self, action: ActionType) -> ActionResult:
        """Tier-2 SoM 스크린샷 (PRD §3.1, §3.4). `som_enabled` 게이트 통과 후에만 호출.

        반환 data:
        * som_tags        — [{tag, role, name, bbox, selector_path}] (프루닝 이전 후보, 최대 60)
        * image_b64       — 라벨이 얹힌 뷰포트 PNG (1280×720)
        * image_tokens    — 계약 상수 SOM_IMAGE_TOKENS_PER_CAPTURE (예산 누적용)
        * candidate_count — 후보 수. 0이면 순수 Canvas 등 DOM 타깃이 없는 페이지이며,
                            호출자는 이를 좌표 모드 전환 신호로 쓴다(옵션 B).
                            따라서 0개도 **성공**으로 반환한다.

        vision 패키지는 지연 import — SoM이 꺼진 배포에서 dispatcher가
        vision 의존을 끌고 들어오지 않게 한다.
        """
        import base64

        from contracts import thresholds
        from actions.page_image import CaptureRefused, drop_image, offer_image
        from vision import collect_candidates
        from vision.overlay import capture_som, ensure_viewport

        drop_image()
        try:
            await ensure_viewport(self.ctx.page)  # 후보 좌표·가림 자리·이미지가 같은 화면 크기를 보게 먼저 맞춘다
            candidates = await collect_candidates(self.ctx.page)
            shot = await capture_som(self, self.ctx.page, candidates)
            png = shot.png
        except CaptureRefused as exc:
            return self._capture_refused(action, exc)
        except Exception as exc:  # noqa: BLE001
            return self._result(
                success=False,
                action=action,
                retry_safe=True,
                error_code=ErrorCode.SCREENSHOT_FAILED,
                error_message=f"SoM 캡처 실패: {type(exc).__name__}",  # WS-87(B3): 첫 줄도 페이지가 던진 문구 — 스크린샷과 같게
            )

        offer_image(shot)
        return self._result(
            success=True,
            action=action,
            retry_safe=True,
            data={
                "bytes": len(png),
                "som_tags": [
                    {
                        "tag": c.tag,
                        "role": c.role,
                        "name": c.name,
                        "bbox": c.bbox.model_dump(),
                        # 루프가 후보를 재구성해 bind_tag에 넘길 때 필요하다.
                        "selector_path": c.selector_path,
                    }
                    for c in candidates
                ],
                "image_b64": base64.b64encode(png).decode("ascii"),
                "image_tokens": thresholds.SOM_IMAGE_TOKENS_PER_CAPTURE,
                "candidate_count": len(candidates),
            },
        )

    @staticmethod
    async def _query_frame_element(context: Any, selector: str) -> Any:
        try:
            return await context.query_selector(selector)
        except Exception:  # noqa: BLE001 — 잘못된 셀렉터는 '못 찾음'으로 보고한다
            return None

    async def _switch_frame(self, params: Dict[str, Any]) -> ActionResult:
        """iframe·shadow 컨텍스트 전환 (WS-30: 상대 → 절대 순서).

        frame_selector 는 **현재 컨텍스트(지금 들어가 있는 프레임) 기준으로 먼저** 찾고,
        없으면 **최상위 문서 기준으로** 찾는다. 예전에는 최상위 기준으로 먼저 찾아, outer
        안에서 `iframe` 을 다시 주면 항상 outer 가 잡혔다(에이전트 헛돌기 16회).
        to_main=true 는 최상위 문서로 돌아간다.
        """
        page = self.ctx.page
        frame_selector = params.get("frame_selector")
        if frame_selector:
            if params.get("to_main"):
                return self._result(
                    success=False,
                    action=ActionType.SWITCH_FRAME,
                    retry_safe=True,
                    error_code=ErrorCode.FRAME_NOT_FOUND,
                    error_message="to_main 과 frame_selector 는 함께 지정할 수 없습니다.",
                )
            root = self.ctx.root_page
            resolved_from = "current_frame"
            element = await self._query_frame_element(page, frame_selector)
            if element is None and root is not None and root is not page:
                element = await self._query_frame_element(root, frame_selector)
                resolved_from = "root"
            frame = None
            if element is not None:
                try:
                    frame = await element.content_frame()
                except Exception:  # noqa: BLE001
                    frame = None
            if frame is None:
                children = await self._child_frames(page)
                current_url = self._current_url()
                hints = ", ".join(c["selector_hint"] or c["url"] for c in children) or "없음"
                return self._result(
                    success=False,
                    action=ActionType.SWITCH_FRAME,
                    retry_safe=True,
                    error_code=ErrorCode.FRAME_NOT_FOUND,
                    error_message=(
                        f"프레임을 찾을 수 없습니다: {frame_selector} "
                        f"(현재 프레임 {current_url} 과 최상위 문서에서 찾음; "
                        f"현재 프레임 안 iframe: {hints})"
                    ),
                    data={
                        "current_frame_url": current_url,
                        "frame_depth": (await self._frame_depth_path(page))[0]
                        if self.ctx.root_page is not None else 0,
                        "child_frames": children,
                    },
                )

            # **전환한 프레임을 실제 활성 컨텍스트로 만든다.**
            # epoch만 올리고 프레임을 저장하지 않으면 이후 관찰이 계속
            # 메인 문서를 본다(실측 — switch_frame 성공 후에도 관찰
            # 결과가 전환 전과 동일했다).
            if self.ctx.root_page is None:
                self.ctx.root_page = page
            self.ctx.page = frame
            self.ctx.engine.bump_epoch("switch_frame")
            data = await self._frame_data(frame)
            data["resolved_from"] = resolved_from
            return self._result(
                success=True,
                action=ActionType.SWITCH_FRAME,
                retry_safe=True,
                data=data,
            )

        # frame_selector가 없으면 메인 문서로 복귀한다.
        if params.get("to_main"):
            if self.ctx.root_page is not None:
                self.ctx.page = self.ctx.root_page
                self.ctx.root_page = None
                self.ctx.engine.bump_epoch("switch_frame")
            return self._result(
                success=True,
                action=ActionType.SWITCH_FRAME,
                retry_safe=True,
                data={
                    "frame_url": self.ctx.page.url,
                    "frame_depth": 0,
                    "frame_path": [],
                    "child_frames": await self._child_frames(self.ctx.page),
                },
            )

        shadow_selector = params.get("shadow_root_selector")
        try:
            exists = await page.evaluate(
                "(sel) => { const el = document.querySelector(sel); "
                "return !!(el && el.shadowRoot); }",
                shadow_selector,
            )
        except Exception as exc:  # noqa: BLE001
            if not _is_selector_syntax_error(exc):
                raise
            return self._selector_syntax_result(ActionType.SWITCH_FRAME, ErrorCode.SHADOW_ROOT_NOT_FOUND,
                                                shadow_selector)
        if not exists:
            return self._result(
                success=False,
                action=ActionType.SWITCH_FRAME,
                retry_safe=True,
                error_code=ErrorCode.SHADOW_ROOT_NOT_FOUND,
                error_message=f"Shadow root를 찾을 수 없습니다: {shadow_selector}",
            )
        self.ctx.engine.bump_epoch("switch_shadow")
        return self._result(
            success=True,
            action=ActionType.SWITCH_FRAME,
            retry_safe=True,
            data={"shadow_root": shadow_selector},
        )
