"""BrowserMCPServer 의 결과 신호 부착: 관찰 안내·헤드리스 재시도·차단/egress/업스트림/challenge.

WS-48: interface/mcp_server.py 에서 동작 무변경으로 옮겼다. 이름은 mcp_server 가 재수출한다.
"""

from __future__ import annotations

import logging
from contextlib import asynccontextmanager
from dataclasses import dataclass
from typing import Any, AsyncIterator, Dict, Optional

from playwright.async_api import Frame
from browser.headless_retry import RetryRequest
from browser.workspace import current_workspace

from contracts import ActionResult, ActionType, ErrorCode
from interface.server_common import _stderr_line

#: 분리 전과 같은 로거 이름을 쓴다(로그 레코드 불변).
logger = logging.getLogger("interface.mcp_server")

#: WS-83(B1): 주 프레임 문서의 0초 meta refresh(`content="0"`·`"0;url=…"`·`"0.5, url"`) 유무 — 격리 world 에서만 평가한다.
_META_REFRESH_NOW_JS = r"""(() => { for (const m of document.querySelectorAll('meta[http-equiv]')) {
  if (String(m.getAttribute('http-equiv') || '').trim().toLowerCase() !== 'refresh') continue;
  const c = String(m.getAttribute('content') || '').trim();
  if (/^0*(\.\d*)?\s*([;,]|$)/.test(c) && !/^\.?\s*([;,]|$)/.test(c)) return true; }
  return false; })()"""


UNOBSERVED_HINT = (
    "이 페이지를 아직 관찰하지 않았습니다 — browser_observe_page 로 요소를 확인한 뒤 element_id 로 고르세요"
)

#: WS-63 C: 보안 업체 차단·확인 화면 → 사람 인계 **안내만**(창을 열거나 재시도하지 않는다). 고정 문장만 —
#: 페이지 글자는 싣지 않는다(IPI 스캔 제외 키 `handoff`).
HANDOFF_TOOL = "browser_control_request"
HANDOFF_HINT = "보안 확인/차단 — 우회하지 않음. data.handoff 참고"
HANDOFF_STEPS_AVAILABLE = (
    "사용자에게 이 사이트가 자동 브라우저를 막았다고 알리고, 사람이 창에서 직접 확인을 통과해 줄지 동의를 받으세요.",
    "동의하면 browser_control_request(reason 에 사이트와 목적) → browser_control_wait 로 사람의 반납을 기다리세요.",
    "사람이 release 하면 같은 탭을 browser_observe_page·browser_extract 로 다시 읽으세요.",
)
HANDOFF_STEPS_UNAVAILABLE = (
    "이 서버에는 사람이 볼 창이 없어 인계할 수 없습니다 — 우회하지 마세요.",
    "사용자에게 이 링크를 직접 열어 확인하도록 안내하세요.",
)
#: 각자 기존 안내가 있는 상태(401 로그인·429 속도 제한) — 인계 안내를 붙이지 않는다.
_HANDOFF_EXCLUDED_STATUSES = frozenset({401, 429})


def challenge_handoff(challenge: Optional[Dict[str, Any]], last_status: Optional[int], *,
                      available: bool) -> Optional[Dict[str, Any]]:
    """차단·확인 화면 판정(data.challenge)이면 구조화된 사람 인계 안내, 아니면 None.

    상태 코드 + 짧은 본문만으로 잡은 일반 거부(vendor generic, 이유 "HTTP …")는 헤드리스 이름 재시도·robots
    안내가 맡으므로 제외한다. available = 이 serve 가 조작권 인계(사람이 볼 창)를 지원하는가.
    """
    if not isinstance(challenge, dict) or last_status in _HANDOFF_EXCLUDED_STATUSES:
        return None
    kind = str(challenge.get("kind") or "")
    if kind not in ("captcha", "blocked"):
        return None
    if challenge.get("vendor") == "generic" and str(challenge.get("reason") or "").startswith("HTTP "):
        return None
    steps = HANDOFF_STEPS_AVAILABLE if available else HANDOFF_STEPS_UNAVAILABLE
    return {"suggested": True, "reason": kind, "tool": HANDOFF_TOOL, "available": bool(available),
            "steps": list(steps)}


def robots_disallowed(data: Dict[str, Any]) -> bool:
    """이 응답에 robots.txt 전체 금지(data.robots.disallowed)가 실렸는가."""
    robots = data.get("robots")
    return isinstance(robots, dict) and robots.get("disallowed") is True


def settle_handoff(data: Dict[str, Any]) -> None:
    """최종 응답 기준 정리(WS-63 C R1 R2): robots 금지가 실렸으면 인계 안내와 그 hint 문장을 뺀다.

    금지 경로 방문을 사람 인계로 권하지 않는다 — robots 안내가 우선한다. 부착 순서와 무관하게 응답을
    돌려주기 직전에 한 번 부른다. 기존 hint 문장은 그대로 둔다.
    """
    if not robots_disallowed(data) or "handoff" not in data:
        return
    from security.manual_sites import is_manual_handoff

    if is_manual_handoff(data):
        return  # WS-64: 직접 조작할 사이트 인계는 robots 와 무관하다(사람이 하는 단계) — 지우지 않는다
    data.pop("handoff", None)
    hint = str(data.get("hint") or "")
    if HANDOFF_HINT in hint:
        rest = hint.replace(HANDOFF_HINT, "").strip()
        if rest:
            data["hint"] = rest
        else:
            data.pop("hint", None)


@dataclass
class _PageObservation:
    context_id: int
    url: str
    observed: bool = False
    hinted: bool = False
    #: WS-110 F: 이 기록 동안의 이동 이벤트 수 — 추출과 확인 사이에 문서가 바뀌었는지 왕복 없이 안다.
    moves: int = 0


class SignalsMixin:
    """BrowserMCPServer 의 결과 신호 부착: 관찰 안내·헤드리스 재시도·차단/egress/업스트림/challenge (WS-48 믹스인 — 상태는 BrowserMCPServer.__init__)."""

    def _observation_state(self) -> Optional[_PageObservation]:
        """Track active tab/context and URL without a browser round trip."""
        ctx = getattr(self._dispatcher, "ctx", None)
        page = getattr(ctx, "page", None)
        if page is None:
            return None
        tab_id = str(getattr(ctx, "tab_id", ""))
        url = str(getattr(page, "url", ""))
        state = self._page_observations.get(tab_id)
        if state is None or state.context_id != id(page) or state.url != url:
            state = self._page_observations[tab_id] = _PageObservation(id(page), url)
        top = getattr(ctx, "root_page", None) or page
        # Page events also catch external/same-URL reloads. Frame contexts share
        # their root's listener; unrelated subframe navigation does not reset it.
        if hasattr(top, "on") and top not in self._observation_watches:
            self._observation_watches.add(top)

            def moved(frame: Frame) -> None:
                current = self._page_observations.get(tab_id)
                if current is not None and (frame.parent_frame is None
                                            or current.context_id == id(frame)):
                    current.observed = current.hinted = False
                    current.moves += 1
                    current.url = frame.url

            top.on("framenavigated", moved)
            top.on("close", lambda: self._page_observations.pop(tab_id, None))
        return state

    @staticmethod
    def _sparse_extract(result: ActionResult) -> bool:
        """Sparse = >= half blank text rows, or < eight non-whitespace chars.

        Count text only: raw attributes do not turn empty page text into a useful
        extraction. Evaluate before the output cap so truncation cannot fake sparsity.
        """
        items = result.data.get("items", [])
        rows = [items] if isinstance(items, dict) else items if isinstance(items, list) else []
        texts = [str(row.get("text", "") or "") for row in rows if isinstance(row, dict)]
        compact = ["".join(text.split()) for text in texts]
        return not compact or 2 * sum(not text for text in compact) >= len(compact) or sum(
            len(text) for text in compact) < 8

    async def _attach_observation_guidance(
        self, action: ActionType, params: Dict[str, Any], result: ActionResult,
    ) -> None:
        if "document" in result.data:
            return  # PDF is a virtual document; the previous DOM is not its observation.
        state = self._observation_state()
        if state is None:
            return
        moved = action in {ActionType.NAVIGATE, ActionType.GO_BACK, ActionType.RELOAD,
                           ActionType.SWITCH_FRAME} or (
            action is ActionType.TAB_CONTROL and params.get("command") != "list")
        if result.success and moved:
            state.observed = state.hinted = False
        if action is ActionType.OBSERVE_PAGE and result.success:
            state.observed = True
            from perception.page_data import summarize_page_data

            summary = await summarize_page_data(self._dispatcher.ctx.page)
            if summary:
                result.data["page_data"] = summary
        selector_failed = not result.success and result.error_code in {
            ErrorCode.ELEMENT_NOT_FOUND, ErrorCode.ELEMENT_NOT_INTERACTABLE,
            ErrorCode.FRAME_NOT_FOUND, ErrorCode.SHADOW_ROOT_NOT_FOUND,
        }
        # The existing HITL gate refuses ambiguous/unresolved selectors before
        # dispatch. Its decision stays intact; guidance still helps resolve them.
        basis = result.data.get("gate_basis")
        selector_failed = selector_failed or (
            not result.success and result.error_code is ErrorCode.HITL_UNATTENDED_BLOCKED
            and isinstance(basis, dict) and basis.get("source") == "unresolved")
        sparse = action is ActionType.EXTRACT and result.success and self._sparse_extract(result)
        if (params.get("selector") or params.get("frame_selector")) and (
                selector_failed or sparse) and not state.observed and not state.hinted:
            if "hint" not in result.data:
                zero = action is ActionType.EXTRACT and await self._zero_match_proven(params, state)
                result.data["hint"] = self._ZERO_MATCH_HINT if zero else UNOBSERVED_HINT
                state.hinted = True

    #: WS-110 F (#337): 주 문서에서 0건인 추출의 고정 안내 — 추출은 CSS 만 받으므로 element_id 를 권하지 않는다.
    _ZERO_MATCH_HINT = ("본문 전체는 body, 특정 영역은 browser_observe_page로 확인한 뒤 CSS 선택자를 쓰세요"
                        "(element_id 아님).")
    #: 위 안내가 맞는지 보는 격리 world 확인의 상한(초) — 넘으면 기존 안내.
    _ZERO_MATCH_CHECK_S = 0.25
    #: 0건 재확인·읽을 본문·문서 종류. 열린 shadow 안 글자는 body 추출에 나오지 않으므로 그런 문서는 뺀다.
    _ZERO_MATCH_FACTS_JS = r"""(sel => { const b = document.body; return document.querySelector(sel) === null
  && document.readyState !== 'loading' && /^(text\/html|application\/xhtml\+xml)$/.test(document.contentType)
  && !!b && b.innerText.trim() !== '' && !Array.from(document.querySelectorAll('*')).some(e => e.shadowRoot); })"""

    async def _zero_match_proven(self, params: Dict[str, Any], state: _PageObservation) -> bool:
        """추출 0건이 '정상으로 열린 주 문서에 그 영역이 없음'으로 확인되는가 (WS-110 F).

        실제 0건 실패에서만 격리 world 를 한 번 읽는다. 프레임 안·상태 미상/비정상·차단·빈 문서·읽는 중·문서 교체·판독
        실패는 모두 False — 부르는 쪽이 기존 안내를 그대로 쓴다.
        """
        import asyncio
        import json

        from actions.dispatcher import CALL_OWNER
        from browser.challenge import detect_challenge_strict

        before = self._call_state().get("extract_seen")
        ctx = getattr(self._dispatcher, "ctx", None)
        page = getattr(ctx, "page", None)
        reader = getattr(self._dispatcher, "isolated_top_evaluate", None)
        if (not (CALL_OWNER.get() or {}).get("extract_zero") or before is None or before[0] is not state
                or before[1] != state.moves or getattr(ctx, "root_page", None) is not None
                or self._page_status is None or reader is None):
            return False
        status = self._page_status.judge_status_for(page)
        if status is None or not 200 <= status < 300:
            return False
        facts: Dict[str, bool] = {}

        async def isolated(probe: str) -> Any:
            check = f"{self._ZERO_MATCH_FACTS_JS}({json.dumps(params['selector'])})"
            seen = await reader(f"[{probe}, {check}]")
            facts["ok"] = seen[1] is True
            return seen[0]

        try:
            found = await asyncio.wait_for(detect_challenge_strict(page, last_status=status, isolated=isolated),
                                           self._ZERO_MATCH_CHECK_S)
        except Exception:  # noqa: BLE001 — 시간 초과·판독 실패: 기존 안내
            return False
        # 마지막 await 뒤 동기 확인 — 읽는 동안 문서가 바뀌었으면 옛 문서의 안내를 붙이지 않는다.
        return (found is not None and not found.detected and facts.get("ok") is True
                and ctx.page is page and self._observation_state() is state and state.moves == before[1])

    @asynccontextmanager
    async def _present_remembered_navigation(
        self, action: ActionType, params: Dict[str, Any],
    ) -> AsyncIterator[RetryRequest | None]:
        """Reuse success only during this navigate and with current eligibility.

        Temporarily ineligible origins retain memory: the per-request checks
        still prevent renamed requests while cookies or REP restrictions exist.
        """
        from security.robots_signal import _origin

        url = params.get("url", "") if action is ActionType.NAVIGATE else ""
        origin = _origin(url)
        page = self._recipe_page()
        if (origin is None or self._headless_retry.state(origin) != "succeeded"
                or self._retry_recipe_boundary.get() or not self.headless_retry
                or not getattr(self._core, "headless", False) or page is None or self._egress is None):
            yield None
            return
        if (await self._robots.allowed(page.context, url, self._egress, self._egress_proxy) is not True
                or not await self._headless_retry.cookies_cleared(page.context, url)):
            yield None
            return
        original = await self._robots._context_user_agent(page.context)
        if (original is None or "HeadlessChrome" not in original
                or self._headless_retry.state(origin) != "succeeded"):
            yield None
            return
        async with self._headless_retry.present(page, url, original, self._robots,
                                                self._egress, self._egress_proxy,
                                                self._retry_tail_guard()) as attempt:
            yield attempt

    def _retry_tail_guard(self) -> Any:
        """WS-52: the settle tail may merge only while no human could have touched the browser.

        Captured before the navigate: any handoff event since then (take/release/request/
        login — hub.version moves), a human holder, a pending request or login job, a
        headed window, or the feature/headless turning off ends the tail without merging.
        """
        from interface.handoff import HOLDER_AGENT

        hub = self.hub
        version = hub.version

        def guard() -> bool:
            window = self._window
            return bool(self.headless_retry and getattr(self._core, "headless", False) and self._started
                        and (window is None or window.state == "headless")
                        and hub.holder == HOLDER_AGENT and not hub.requested and hub.login is None
                        and hub.version == version)

        return guard

    async def _attach_robots(self, result: ActionResult) -> None:
        """navigate·observe_page 결과에 robots.txt 의사 표시 신호(data.robots, WS-41)를 싣는다."""
        from security.robots_signal import attach_robots_signal

        ctx = getattr(self._dispatcher, "ctx", None)
        page = getattr(ctx, "root_page", None) or getattr(ctx, "page", None) or self._page
        document = result.data.get("document")
        if isinstance(document, dict) and document.get("url") and page is not None and self._egress is not None:
            signal = await self._robots.signal(page.context, document["url"], self._egress, self._egress_proxy)
            if signal:
                result.data["robots"] = signal
        else:
            await attach_robots_signal(self._robots, result, page, self._egress, self._egress_proxy)

    def _attach_remembered_identity(self, remembered: Any, result: ActionResult) -> None:
        """기억된 성공으로 처음부터 일반 Chrome 이름으로 연 navigate 결과에 data.identity 를 싣는다."""
        from browser.challenge import challenge_unchecked
        from browser.headless_retry import FAILED_NOTE, REMEMBERED_NOTE
        from security.robots_signal import _origin

        if (remembered is not None and remembered.document_requested and "document" not in result.data
                and _origin(result.current_url) == remembered.origin):
            identity = {"presented_as": "chrome", "reason": "headless_ua_blocked", "remembered": True,
                        "note": REMEMBERED_NOTE}
            # WS-52 R3: the scope exit adds cookie_write_observer when the observer starts.
            remembered.identity = identity
            status = result.data.get("last_http_status")
            if status == 403:
                self._headless_retry.mark_failed(remembered.origin or "")
                identity["retry_failed"] = True
                identity["note"] = FAILED_NOTE
            elif (isinstance(status, int) and 200 <= status < 300 and result.data.get("challenge") is None
                  and not challenge_unchecked(result.data)):
                remembered.succeeded = True  # ledger cookies this navigate caused (on scope exit)
            result.data["identity"] = identity

    async def _retry_headless_navigation(
        self, name: str, arguments: Dict[str, Any], params: Dict[str, Any], result: ActionResult,
    ) -> Optional[ActionResult]:
        """WS-44: short generic 403, confirmed REP Allow, empty-cookie origin, once.

        WS-47: "empty-cookie" means no cookie, or only cookies our earlier
        successful retries caused (exact ledger match). WS-58: instead, no login
        record for the host and no unknown HttpOnly cookie key (``block_reason``).
        A 403 challenge that is
        not retried gets data.retry_skipped with a fixed reason code + note, so
        the caller does not explain it as a temporary block.
        """
        from browser.challenge import challenge_unchecked
        from browser.headless_retry import FAILED_NOTE, SUCCESS_NOTE, skip_reason
        from security.robots_signal import _origin

        page = self._recipe_page()
        if page is None or self._egress is None or self._retry_recipe_boundary.get():
            return None  # the nested retry call itself is reported by its caller
        status = result.data.get("last_http_status")
        challenge = result.data.get("challenge")
        if (status != 403 or not isinstance(challenge, dict) or not result.success
                or "identity" in result.data):
            return None

        def skip(code: str) -> None:
            result.data["retry_skipped"] = skip_reason(code)
            return None

        if (result.data.get("load_state") or {}).get("timed_out"):
            # WS-69 N4: 부분 성공(요청한 load 상태 미도달)은 다시 이동하면 대기가 두 배 — 재시도하지 않고 이유를 남긴다.
            return skip("load_timed_out")

        if not getattr(self._core, "headless", False):
            return skip("headed")
        if not self.headless_retry:
            return skip("disabled")
        if not (challenge.get("kind") == "blocked" and challenge.get("vendor") == "generic"
                and str(challenge.get("reason") or "").startswith(f"HTTP {status} + 짧은 본문")):
            return skip("vendor_challenge")
        if self._page_status is not None and self._page_status.confirmation_for(page):
            return skip("vendor_challenge")
        origin = _origin(page.url)
        if origin is None or _origin(params.get("url", "")) != origin:
            return None
        allowed = await self._robots.allowed(page.context, page.url, self._egress, self._egress_proxy)
        # Also confirm the original navigate path when it redirected within this origin.
        if (allowed is not True or await self._robots.allowed(
                page.context, params["url"], self._egress, self._egress_proxy) is not True):
            return skip("robots_not_confirmed")
        if self._headless_retry.state(origin) == "failed":
            return skip("already_failed")
        blocked = await self._headless_retry.block_reason(page.context, page.url)
        if blocked is not None:
            # WS-58: a login record (or an unreadable one) or a new server-only cookie key;
            # WS-52 cookie_change says which kind of HttpOnly key blocked.
            result.data["retry_skipped"] = skip_reason(*blocked)
            return None
        if self._headless_retry.state(origin) is not None:
            return None  # remembered success that did not apply to this navigate
        original = await self._robots._context_user_agent(page.context)
        if original is None or "HeadlessChrome" not in original:
            return None
        if self._headless_retry.state(origin) is not None:
            return None  # another caller can reserve the origin while UA discovery awaits
        self._headless_retry.reserve(origin)  # reserve before any await/recursive navigation
        token = self._retry_recipe_boundary.set(True)
        attempt = None
        retry_arguments = dict(arguments)
        retry_arguments["url"] = params["url"].split("#", 1)[0]
        failed = unchecked = False
        try:
            async with self._headless_retry.present(page, page.url, original, self._robots,
                                                    self._egress, self._egress_proxy,
                                                    self._retry_tail_guard()) as attempt:
                retried = await self.call_tool(name, retry_arguments)
                retry_status = retried.data.get("last_http_status")
                if (attempt.document_requested and "document" not in retried.data
                        and _origin(retried.current_url) == origin):
                    failed = (not retried.success or retried.data.get("challenge") is not None
                              or not isinstance(retry_status, int) or not 200 <= retry_status < 300)
                    # Success commits state + the cookies this navigate caused when present() exits.
                    # WS-110 C: 차단 확인을 못 마쳤으면 성공으로도 실패로도 기억하지 않는다(예약만 푼다).
                    unchecked = not failed and challenge_unchecked(retried.data)
                    attempt.succeeded = not failed and not unchecked
        finally:
            self._retry_recipe_boundary.reset(token)
            if attempt is None or not attempt.document_requested or unchecked:
                self._headless_retry.release(origin)
        if not attempt.document_requested:
            # Preserve genuine gate failures, but a same-document no-op is not a retry.
            return retried if not retried.success else None
        if "document" in retried.data or _origin(retried.current_url) != origin:
            # PDF bytes use native httpx UA; a different origin's final status
            # cannot establish success/failure of the reserved source's retry.
            return retried
        identity = {"presented_as": "chrome", "reason": "headless_ua_blocked", "original_status": 403,
                    "note": SUCCESS_NOTE}
        if failed:
            self._headless_retry.mark_failed(origin)
            identity["retry_failed"] = True
            identity["note"] = FAILED_NOTE
        elif attempt.observing:
            identity["cookie_write_observer"] = True  # WS-52 R3: disclosed, never hidden
        retried.data["identity"] = identity
        return retried

    async def _attach_block_hint(self, result: ActionResult) -> None:
        """Explain server denial separately from REP, and report rate-limit timing."""
        from actions.verification import safe_page_text

        ctx = getattr(self._dispatcher, "ctx", None)
        page = getattr(ctx, "root_page", None) or getattr(ctx, "page", None) or self._page
        if page is None:
            return
        status = result.data.get("last_http_status")
        if self._page_status is not None and self._page_status.judge_status_for(page) != status:
            return  # stale SPA response status is not this document's status
        hint = ""
        if status == 429:
            retry_after = self._page_status.retry_after_for(page) if self._page_status is not None else ""
            hint = "속도 제한 — 잠시 뒤에 다시 요청하세요."
            if retry_after:
                # Keep web-derived header text in a separately scanned field:
                # IPI intentionally skips the server's fixed hint prose.
                result.data["retry_after"] = safe_page_text(retry_after, 128)
                hint += " Retry-After: " + result.data["retry_after"]
        else:
            challenge = result.data.get("challenge")
            short_denial = (isinstance(challenge, dict)
                            and str(challenge.get("reason") or "").startswith(f"HTTP {status} + 짧은 본문"))
            if (self._egress is not None and (status == 401 or status == 403 and short_denial)
                    and await self._robots.allowed(page.context, page.url, self._egress, self._egress_proxy) is True):
                hint = "robots 때문이 아님 — 사이트 서버가 이 브라우저를 막음(헤드리스 이름 차단 가능)"
                if status == 401:
                    hint += "; 401은 로그인·인증이 필요하며 이름 재시도 대상이 아닙니다."
        if hint and hint not in str(result.data.get("hint") or ""):
            result.data["hint"] = (str(result.data.get("hint") or "") + " " + hint).strip()

    def _handle_href(self, params: Dict[str, Any]) -> Optional[str]:
        """element_id 대상 핸들의 href(링크가 아니거나 핸들이 없으면 None)."""
        eid = params.get("element_id")
        if not eid or self._engine is None:
            return None
        try:
            handle = self._engine.get_handle(eid)
        except Exception:  # noqa: BLE001 - 진단용 보조 정보일 뿐
            return None
        href = getattr(handle, "href", None) if handle is not None else None
        return href if isinstance(href, str) and href else None

    def _attach_egress_block(
        self, action: ActionType, params: Dict[str, Any], result: ActionResult, before: int,
        *, target_href: Optional[str] = None, call_pages: Optional[list] = None,
    ) -> ActionResult:
        """이번 호출 중 Egress 가 막은 이동을 에이전트에게 알린다 (WS-29b).

        활성 탭의 문서 이동(요청 주소·리다이렉트 홉·현재 주소의 호스트)이 막혔으면
        data.egress 에 이유(code=egress_blocked, host, category, reason, open_with)를 싣는다.
        navigate 가 막혔으면 실패(E_INVALID_URL)로 돌려준다 — 막힌 문서를 성공으로 보고하지
        않는다. 하위 요청(이미지·비콘 등) 차단은 싣지 않는다(문서 이동만).
        클릭한 링크의 호스트(target_href, WS-38 R1 NB-3)도 이동 대상으로 본다 — 막히면 탭이
        chrome-error:// 로 바뀌어 현재 주소로는 호스트를 알 수 없기 때문이다.
        WS-57 R2(B2): 이 호출 작업 공간 탭에 귀속된 기록만 본다(_egress_record_mine) — 다른 작업 공간의 차단 호스트가
        내 오류로 복사되지 않게. 대상 호스트(또는 그 이동의 리다이렉트 앞 홉)와 맞는 기록만 — 출처 없는 fallback 없음.
        WS-57 R3(B3): 그 탭 메인 프레임 문서 요청(과 리다이렉트 체인)의 기록만 — 하위 자원 차단은 싣지 않는다. 막힌 기록이
        있어도 navigate 가 성공했고 탭이 지금 주소로 200 문서를 받았으면 성공 그대로.
        WS-83(B2, #138(1)): 귀속 후보는 이 호출의 탭(호출 전·후 최상위 Page)과 이 호출이 연 팝업·이 호출이 바꾼 opener 관계
        탭뿐이다 — 같은 작업 공간의 배경 탭이 막힌 기록을 이 탭 오류로 붙이지 않는다(Page 신원). WS-83(B1, #138(2)): JS 이동·
        0초 meta refresh 처럼 리다이렉트 체인 없이 막힌 문서 이동은 호출 창 안에 이 탭 Page 의 main_document 차단이 있고
        지금 주 프레임이 오류 문서이면 HTTP 리다이렉트 차단과 같은 분류(E_INVALID_URL + data.egress). WS-83(B3): 이 호출이 연
        팝업이 오류 문서이고 귀속 불가 기록(page 없음)의 호스트가 클릭한 링크 호스트와 같으면 click 에 data.egress(성공 유지).
        """
        if self._egress is None:
            return result
        fresh = self._egress.blocked_since(before)
        if not fresh:
            return result
        new = [d for d in fresh if self._egress_record_mine(d)]
        from urllib.parse import urlparse

        def _host(raw: Any) -> Optional[str]:
            try:
                h = urlparse(raw or "").hostname
            except ValueError:
                h = None
            return h.lower() if h else None

        top = self._call_top_page()
        pages = list(call_pages) if call_pages is not None else [top]
        hosts = {h for h in (_host(params.get("url")), _host(getattr(top, "url", None)), _host(result.current_url),
                             _host(target_href)) if h}
        in_call = [d for d in new if getattr(d, "main_document", False)
                   and any(getattr(d, "page", None) is p for p in pages if p is not None)]
        if action is not ActionType.NAVIGATE and result.success:
            relation = self._relation_block(result, in_call)
            if relation is not None:
                return self._relation_block_failure(action, result, relation)
        # WS-57 R3(B3): 탭 메인 프레임 문서 이동(과 그 리다이렉트 체인)의 차단만 — 같은 페이지 하위 자원(이미지·스크립트·
        # fetch·iframe 하위 문서)이 앞 홉 호스트가 같은 채 막혀도 문서 이동 차단이 아니다.
        hit = next((d for d in reversed(in_call)
                    if (d.host and d.host.lower() in hosts) or any(h in hosts for h in d.chain_hosts)), None)
        if hit is None and action is ActionType.NAVIGATE and top is not None:
            from actions.dispatcher import _is_error_document

            own = [d for d in in_call if getattr(d, "page", None) is top]
            if own and _is_error_document(getattr(top, "url", "")):
                hit = own[-1]  # B1: 스크립트 이동·meta refresh 차단 — 동기 확인으로 지금 오류 문서
        if hit is None:
            if action is not ActionType.NAVIGATE and call_pages is not None:
                self._attach_popup_first_block(result, fresh, call_pages, _host(target_href))
            return result
        info = hit.to_agent()
        if action is ActionType.NAVIGATE and result.success and self._main_document_loaded(hit):
            return result  # 그 뒤 문서가 실제로 열렸다(응답 200·현재 주소) — 성공 유지
        if action is ActionType.NAVIGATE:
            return self._error_result(
                action,
                ErrorCode.INVALID_URL,
                f"egress_blocked: {info['host']} ({info['category']})",
                data={"egress": info, "url": getattr(top, "url", "") or getattr(self._page, "url", "")},
            )
        result.data["egress"] = info
        return result

    def _watch_client_navigation(self, action: ActionType) -> Optional[Dict[str, Any]]:
        """WS-83(B1): navigate 동안 이 탭 주 프레임의 문서 요청(리다이렉트 홉 제외)을 센다 — 응답·실패가 오면 뺀다. 반환 때
        남은 것은 문서가 뜬 뒤 스크립트·0초 meta refresh 가 시작한 이동이다(_await_blocked_document 가 결과를 기다린다)."""
        if action is not ActionType.NAVIGATE or self._egress is None:
            return None
        top = self._call_top_page()
        on = getattr(top, "on", None)
        frame = getattr(top, "main_frame", None)
        if not callable(on) or frame is None:
            return None
        state: Dict[str, Any] = {"page": top, "pending": [], "started": 0, "handlers": []}

        def _request(req: Any) -> None:
            try:
                if req.is_navigation_request() and req.frame is frame and req.redirected_from is None:
                    state["pending"].append(req)
                    state["started"] += 1
            except Exception:  # noqa: BLE001 — 판정 불가 요청은 세지 않는다
                pass

        def _finished(req: Any) -> None:
            state["pending"] = [r for r in state["pending"] if r is not req]

        def _response(resp: Any) -> None:
            _finished(getattr(resp, "request", None))

        for event, handler in (("request", _request), ("response", _response), ("requestfailed", _finished)):
            try:
                on(event, handler)
                state["handlers"].append((event, handler))
            except Exception:  # noqa: BLE001
                pass
        return state

    async def _await_blocked_document(self, action: ActionType, before: int, watch: Optional[Dict[str, Any]],
                                      success: bool, url: Any = None) -> None:
        """WS-83(B1): navigate 반환 직전, 이 탭에서 문서 뒤에 시작된 이동(스크립트·0초 meta refresh)이 아직 응답 전이거나 이 탭
        Page 의 main_document 차단 기록이 있는데 주 프레임이 아직 오류 문서로 바뀌지 않았으면 그 결과만 짧게 기다린다(상한
        300ms — 실측: 차단 응답 뒤 오류 문서 커밋까지 수십 ms). 0초 meta refresh 는 load 뒤에야 요청이 나가므로(실측: 반환
        시점엔 요청 없음) 성공한 navigate 는 격리 world 에서 그 태그가 있는지 한 번 보고, 있을 때만 그 요청의 결과를 기다린다.
        그런 이동이 없는 일반 경로는 기다리지 않는다."""
        if watch is None:
            return
        import asyncio

        from actions.dispatcher import _is_error_document

        top = watch["page"]
        started = watch["started"]
        checked = not success
        expect = False
        from urllib.parse import urlparse

        try:
            target = (urlparse(url or "").hostname or "").lower()
        except ValueError:
            target = ""
        try:
            if target and any(getattr(d, "page", None) is top and getattr(d, "main_document", False)
                              and ((d.host or "").lower() == target or target in d.chain_hosts)
                              for d in self._egress.blocked_since(before)):
                return  # 이동 대상(또는 그 리다이렉트 홉) 차단 — 기존 판정 그대로(기다리지 않음, 응답 바이트 불변)
            for _ in range(12):
                if _is_error_document(getattr(top, "url", "")):
                    return
                own = any(getattr(d, "page", None) is top and getattr(d, "main_document", False)
                          for d in self._egress.blocked_since(before))
                if not own and not watch["pending"]:
                    if not checked:
                        checked = True
                        expect = await self._meta_refresh_due()
                    if not expect or watch["started"] > started:
                        return
                await asyncio.sleep(0.025)
        finally:
            self._unwatch_client_navigation(watch)

    async def _await_popup_block(self, action: ActionType, before: int, target_href: Any) -> None:
        """WS-83(B3): 이 호출이 연 팝업의 첫 문서가 막혔을 수 있으면(귀속 불가 차단 기록의 호스트 == 클릭한 링크 호스트) 그
        팝업이 오류 문서로 바뀌기를 짧게 기다린다(상한 300ms). 팝업이 없거나 그런 기록이 없으면 기다리지 않는다."""
        opened = list(getattr(self._dispatcher, "last_opened_pages", None) or [])
        if action is ActionType.NAVIGATE or self._egress is None or not opened or not target_href:
            return
        import asyncio
        from urllib.parse import urlparse

        from actions.dispatcher import _is_error_document

        try:
            host = (urlparse(target_href).hostname or "").lower()
        except ValueError:
            return
        if not host or not any(getattr(d, "page", None) is None and (d.host or "").lower() == host
                               for d in self._egress.blocked_since(before)):
            return
        for _ in range(12):
            if any(_is_error_document(getattr(p, "url", "")) for p in opened):
                return
            await asyncio.sleep(0.025)

    async def _meta_refresh_due(self) -> bool:
        """주 프레임 문서에 0초 meta refresh 가 있는가 — 격리 world 에서 읽는다(페이지가 판정을 속이지 못하게). 못 읽으면 False."""
        evaluate = getattr(self._dispatcher, "isolated_eval", None)
        if not callable(evaluate):
            return False
        from interface.server_signals import _META_REFRESH_NOW_JS  # 이 모듈 함수는 mcp_server 전역으로 돈다(WS-48)

        try:
            return bool(await evaluate(_META_REFRESH_NOW_JS))
        except Exception:  # noqa: BLE001 — 판정 불가 = 기다리지 않음(기존 동작)
            return False

    @staticmethod
    def _unwatch_client_navigation(watch: Optional[Dict[str, Any]]) -> None:
        if not watch:
            return
        handlers, watch["handlers"] = watch["handlers"], []
        for event, handler in handlers:
            try:
                watch["page"].remove_listener(event, handler)
            except Exception:  # noqa: BLE001
                pass

    def _call_top_page(self) -> Any:
        """이 호출 디스패처의 최상위 Page(프레임 안이면 root_page) — 없으면 서버 첫 페이지."""
        ctx = getattr(self._dispatcher, "ctx", None)
        return getattr(ctx, "root_page", None) or getattr(ctx, "page", None) or self._page

    def _call_pages(self, result: ActionResult) -> list:
        """WS-83(B2): 이 호출의 차단 귀속 후보 Page — 호출 전·후 최상위 Page, 이 호출이 연 팝업, 이 호출 중 이동한 opener
        관계 탭(data.tabs_changed). 같은 작업 공간의 다른 탭은 넣지 않는다."""
        pages = [self._call_state().get("call_top_before"), self._call_top_page()]
        pages.extend(getattr(self._dispatcher, "last_opened_pages", None) or [])
        changed = result.data.get("tabs_changed") if isinstance(result.data, dict) else None
        get_tab = getattr(self._core, "get_tab", None)
        if isinstance(changed, list) and callable(get_tab):
            for item in changed:
                tab = get_tab(item.get("tab_id")) if isinstance(item, dict) else None
                if tab is not None:
                    pages.append(tab.page)
        return [p for p in pages if p is not None]

    def _relation_pages(self, result: ActionResult) -> list:
        """WS-83 R1(B1): 이 호출 성공이 기댄 탭 밖 효과의 Page — opener 관계 탭 이동(data.tabs_changed)과 닫힘 복귀 탭
        (data.tab_closed 뒤 지금 최상위 Page). 관계 효과가 없으면 빈 목록(일반 click·이 탭 이동은 기존 판정 그대로)."""
        data = result.data if isinstance(result.data, dict) else {}
        changed = data.get("tabs_changed")
        pages = []
        get_tab = getattr(self._core, "get_tab", None)
        if isinstance(changed, list) and callable(get_tab):
            for item in changed:
                tab = get_tab(item.get("tab_id")) if isinstance(item, dict) else None
                if tab is not None:
                    pages.append(tab.page)
        if data.get("tab_closed") is not None:
            pages.append(self._call_top_page())
        return [p for p in pages if p is not None]

    def _relation_block(self, result: ActionResult, in_call: list) -> Any:
        """WS-83 R1(B1): 관계 효과로 성공한 호출의 최종 재판정 — 관계 탭 Page 의 main_document 차단 기록이 있고 그 Page 가
        지금 오류 문서이면 그 기록(마지막). 차단 기록의 호스트가 클릭 대상과 달라도(팝업 스크립트가 opener 를 보냄) Page
        신원으로 귀속한다. 없으면 None."""
        if not in_call:
            return None
        from actions.dispatcher import _is_error_document

        blocked = [p for p in self._relation_pages(result) if _is_error_document(getattr(p, "url", ""))]
        return next((d for d in reversed(in_call) if any(getattr(d, "page", None) is p for p in blocked)), None)

    def _relation_block_failure(self, action: ActionType, result: ActionResult, record: Any) -> ActionResult:
        """관계 탭 이동이 egress 에 막힌 click — navigate 차단과 같은 분류(E_INVALID_URL + data.egress). 입력은 이미 나갔으니
        재시도 안전이 아니고, 탭 밖 효과(tab_closed·tabs_changed)와 그 안내는 그대로 싣는다."""
        info = record.to_agent()
        src = result.data if isinstance(result.data, dict) else {}
        data: Dict[str, Any] = {"egress": info}
        for key in ("tab_closed", "tabs_changed", "hint"):
            if src.get(key) is not None:
                data[key] = src[key]
        return ActionResult(
            success=False, action=action, current_url=result.current_url, snapshot_epoch=result.snapshot_epoch,
            tab_id=result.tab_id, healed=result.healed, reobserve_required=True, retry_safe=False,
            error_code=ErrorCode.INVALID_URL, error_message=f"egress_blocked: {info['host']} ({info['category']})",
            data=data,
        )

    def _relation_error_documents(self, result: ActionResult, upstream_before: int) -> list:
        """WS-83 R2(R1-B1): 이 호출 중 이동한 opener 관계 탭(data.tabs_changed) 가운데 최종 주 프레임 문서가 오류 문서인 것 —
        egress 차단 기록과 무관하게. 오류 문서는 (a) 브라우저 오류 문서(_is_error_document — chrome-error://) 또는 (b) 프록시가
        업스트림에 닿지 못해 만든 502 문서(그 탭 마지막 문서 요청이 502 이고, 이 호출 창에 그 호스트·포트의 업스트림 실패
        기록이 있음 — 사이트가 실제로 준 502 는 기록이 없어 정상). [(tab_id, page, failure 문구, 업스트림 기록)] 를 돌려준다."""
        data = result.data if isinstance(result.data, dict) else {}
        changed = data.get("tabs_changed")
        get_tab = getattr(self._core, "get_tab", None)
        if not isinstance(changed, list) or not callable(get_tab):
            return []
        from urllib.parse import urlsplit

        from actions.dispatcher import _is_error_document

        navs = getattr(self._dispatcher, "last_related_nav", None) or {}
        upstream = []
        if self._egress is not None:
            upstream = [f for f in self._egress.upstream_failures_since(upstream_before) if self._egress_record_mine(f)]
        out = []
        for item in changed:
            tid = item.get("tab_id") if isinstance(item, dict) else None
            tab = get_tab(tid) if isinstance(tid, str) else None
            page = getattr(tab, "page", None)
            if page is None:
                continue
            state = navs.get(tid) if isinstance(navs, dict) else None
            if _is_error_document(getattr(page, "url", "")):
                out.append((tid, page, getattr(state, "failure", None), None))
                continue
            if getattr(state, "status", None) != 502 or not upstream:
                continue
            targets = set()
            for raw in (getattr(state, "url", None), getattr(page, "url", None)):
                try:
                    parts = urlsplit(raw or "")
                    host = (parts.hostname or "").lower()
                    port = parts.port or {"http": 80, "https": 443}.get(parts.scheme.lower())
                except ValueError:
                    continue
                if host:
                    targets.add((host, port))
            hit = next((f for f in reversed(upstream) if (f.host.lower().strip("[]"), f.port) in targets), None)
            if hit is not None:
                out.append((tid, page, None, hit))
        return out

    def _relation_error_failure(self, action: ActionType, result: ActionResult, upstream_before: int) -> ActionResult:
        """WS-83 R2(R1-B1): 성공 근거였던 관계 탭 효과의 그 탭이 오류 문서로 끝났으면(차단 기록 없음 — 리다이렉트 고리·연결
        거부) 그 효과를 인정하지 않고 관계 효과를 뺀 기준 판정으로 돌린다: 닫힘 복귀 탭이 그 오류 탭이면 기준(닫힌 탭
        E_PAGE_CRASHED), 아니고 성공 근거가 관계 탭 이동 신호뿐이었으면 기준(Silent Failure E_TIMEOUT, 같은 문구). 입력은 이미
        나갔으니 재시도 안전이 아니다. tabs_changed·tab_closed·안내는 그대로, 그 이동 실패 종류는 기존 어휘(data.nav_failure·
        업스트림 실패면 data.egress)로 싣는다. 다른 효과가 성공 근거면 그대로 둔다. 닫힘 복귀(활성 탭 전환) 자체는 이미 끝났다."""
        if action is ActionType.NAVIGATE or not result.success or not isinstance(result.data, dict):
            return result
        prior = result.data.get("egress")
        if isinstance(prior, dict) and prior.get("code") == "egress_blocked":
            return result  # 차단 기록 경로(R1)가 먼저다
        errored = self._relation_error_documents(result, upstream_before)
        if not errored:
            return result
        src = result.data
        top = self._call_top_page()
        if src.get("tab_closed") is not None:
            mine = next((e for e in errored if e[1] is top), None)
            if mine is None:
                return result
            code = ErrorCode.PAGE_CRASHED
            message = f"이 탭이 닫혔고 opener 관계 탭({mine[0]}) 이동은 오류 문서로 끝났습니다 — 클릭 효과로 보지 않습니다."
        else:
            detail = getattr(self._dispatcher, "last_relation_only", None)
            if not isinstance(detail, str):
                return result
            mine = errored[0]
            code = ErrorCode.TIMEOUT
            if action is ActionType.CLICK:
                # WS-97 B4: dispatcher(_retry_unsatisfied)와 같은 click 문구 함수 — 한 함수만 쓴다. R4(R3 검증 지적 R1): 이
                # 호출에서 늦은 효과 창이 근거 없이 끝났을 때만 3초 문구, 창 미진입(즉시 관계 탭 이동)이면 기준 문구 그대로.
                from actions.dispatcher import click_unsatisfied_message

                message = click_unsatisfied_message(
                    detail,
                    window_entered=getattr(self._dispatcher, "__dict__", {}).get("_late_outcome") == "none",
                    document_aborted=bool(src.get("nav_aborted")),
                )
            else:
                message = f"사후조건 미충족({detail}). {action.value}는 재시도 시 부작용이 중복될 수 있어 중단합니다."
        data: Dict[str, Any] = {}
        for key in ("tab_closed", "tabs_changed", "hint", "dialogs"):
            if src.get(key) is not None:
                data[key] = src[key]
        upstream = mine[3]
        if upstream is not None:
            data["egress"] = upstream.to_agent()
        elif isinstance(src.get("egress"), dict):
            data["egress"] = src["egress"]
        from actions.nav_failure import attach_nav_failure

        egress_code = data["egress"].get("code") if isinstance(data.get("egress"), dict) else None
        attach_nav_failure(data, mine[2] or "", egress_code)
        return ActionResult(
            success=False, action=action, current_url=result.current_url, snapshot_epoch=result.snapshot_epoch,
            tab_id=result.tab_id, healed=result.healed, reobserve_required=True, retry_safe=False,
            error_code=code, error_message=message, data=data,
        )

    async def _await_relation_block(self, action: ActionType, before: int, result: ActionResult) -> None:
        """WS-83 R1(B1): 관계 탭 Page 에 이 호출 창의 main_document 차단 기록이 있는데 아직 오류 문서로 바뀌지 않았으면 그
        커밋만 짧게 기다린다(상한 300ms). 관계 효과가 없거나 그런 기록이 없으면 기다리지 않는다."""
        if action is ActionType.NAVIGATE or self._egress is None or not result.success:
            return
        pages = self._relation_pages(result)
        if not pages:
            return
        import asyncio

        from actions.dispatcher import _is_error_document

        for _ in range(12):
            pending = [p for p in pages if not _is_error_document(getattr(p, "url", ""))
                       and any(getattr(d, "page", None) is p and getattr(d, "main_document", False)
                               for d in self._egress.blocked_since(before))]
            if not pending:
                return
            await asyncio.sleep(0.025)

    def _attach_popup_first_block(self, result: ActionResult, fresh: Any, call_pages: Any,
                                  link_host: Optional[str]) -> None:
        """B3: 이 호출이 연 팝업의 첫 문서 차단(귀속 불가 기록 — 새 탭 첫 요청은 Page 를 얻지 못한다)을 클릭에 단다.

        이 호출이 연 팝업이 오류 문서이고, 귀속되지 않은(page 없음) 차단 기록의 호스트가 클릭한 링크 호스트와 같을 때만.
        '귀속 불가 = 남의 것'(_egress_record_mine)은 그대로 — 이 판단은 팝업 상태 + 링크 호스트의 두 근거로만 한다.
        """
        opened = list(getattr(self._dispatcher, "last_opened_pages", None) or [])
        if not link_host or not opened or "egress" in result.data:
            return
        from actions.dispatcher import _is_error_document

        orphan = [d for d in fresh if getattr(d, "page", None) is None and (d.host or "").lower() == link_host]
        if orphan and any(_is_error_document(getattr(p, "url", "")) for p in opened if any(p is c for c in call_pages)):
            result.data["egress"] = orphan[-1].to_agent()

    def _main_document_loaded(self, record: Any) -> bool:
        """차단 기록의 탭이 지금 주소로 200 메인 문서를 받았는가 (WS-57 R3) — 막힌 이동 뒤 다른 문서가 정상으로 열렸다."""
        if self._page_status is None:
            return False
        try:
            return self._page_status.judge_status_for(record.page) == 200
        except Exception:  # noqa: BLE001 - 판정 불가는 차단 보고 유지(fail-closed)
            return False

    def _egress_record_mine(self, record: Any) -> bool:
        """egress 기록(차단·업스트림 실패)이 이 호출 작업 공간의 탭에서 나왔는가 (WS-57 R2 B2).

        기록의 Page 가 관리 탭이면 그 탭의 주인 작업 공간으로, 관리 탭이 아니면 이 호출 디스패처의 페이지일 때만.
        귀속 불가(Page 없음 — 서비스 워커 요청 등)는 어느 호출의 것도 아니다.
        """
        page = getattr(record, "page", None)
        if page is None:
            return False
        tab_for_page = getattr(self._core, "tab_for_page", None)
        tab = tab_for_page(page) if callable(tab_for_page) else None
        if tab is not None:
            return getattr(tab, "workspace", None) == current_workspace()
        ctx = getattr(self._dispatcher, "ctx", None)
        return any(page is p for p in (getattr(ctx, "page", None), getattr(ctx, "root_page", None), self._page)
                   if p is not None)

    def _attach_upstream_failure(
        self, action: ActionType, params: Dict[str, Any], result: ActionResult, before: int
    ) -> ActionResult:
        """업스트림 실패 부착(_attach_upstream_failure_core) 뒤 최종 결과에 이동 실패 종류를 붙인다 (WS-69 B3).

        차단(_attach_egress_block)·업스트림 실패가 결과를 새로 만들면 디스패처가 붙인 nav_failure 가 사라지므로,
        결과 재구성이 끝난 이 지점에서 data.egress.code(프록시 경유 — serve 는 항상)를 우선해 정한다.
        """
        return self._attach_nav_failure(
            action, params, self._attach_upstream_failure_core(action, params, result, before))

    def _attach_nav_failure(self, action: ActionType, params: Dict[str, Any], result: ActionResult) -> ActionResult:
        """navigate·tab_control create 실패에 data.nav_failure={kind[, net_error]} + hint (WS-69). 오류 코드는 그대로.

        navigate 는 이동 실패 코드(E_NAVIGATE_TIMEOUT)와 egress 차단(E_INVALID_URL + egress_blocked)만 — 닫힘
        (E_PAGE_CRASHED)·다운로드·입력 거부는 이동 실패 종류가 아니다. create 는 디스패처가 이동 실패로 본 것만.
        """
        if result.success:
            return result
        egress = result.data.get("egress") if isinstance(result.data, dict) else None
        code = egress.get("code") if isinstance(egress, dict) else None
        if action is ActionType.NAVIGATE:
            if not (result.error_code is ErrorCode.NAVIGATE_TIMEOUT
                    or (result.error_code is ErrorCode.INVALID_URL and code == "egress_blocked")):
                return result
        elif action in (ActionType.TYPE_TEXT, ActionType.PRESS_KEY, ActionType.TAB_CONTROL) and (
                result.error_code is ErrorCode.NAVIGATE_TIMEOUT and ("nav_failure" in result.data or code)):
            # WS-98 (#257·#172): Enter·create 가 새로 받은 이동 실패(E_NAVIGATE_TIMEOUT — 이 판정으로만 생긴다)도 navigate 와 같게.
            pass
        elif not (action is ActionType.TAB_CONTROL and str(params.get("command", "")).lower() == "create"
                  and "nav_failure" in result.data):
            return result
        from actions.nav_failure import attach_nav_failure

        attach_nav_failure(result.data, result.error_message, code)
        return result

    def _attach_upstream_failure_core(
        self, action: ActionType, params: Dict[str, Any], result: ActionResult, before: int
    ) -> ActionResult:
        """프록시가 업스트림에 닿지 못해 스스로 만든 502 문서를 이동 실패로 알린다 (WS-29b R1).

        프록시 없이는 브라우저가 이름 해석·접속 실패로 이동 자체를 실패시킨다(base 실측:
        E_NAVIGATE_TIMEOUT). 프록시를 거치면 그 실패가 502 문서로 바뀌어 '열렸다'로 보였다.
        이번 호출 중 프록시가 기록한 업스트림 실패(호스트·포트)가 이동 대상과 같고, 탭의 메인
        문서가 502 일 때만 해당한다 — 사이트가 실제로 준 502 는 프록시 기록이 없어 그대로 둔다.
        이미 실패한 이동(https CONNECT 실패 등)에는 이유만 싣는다.
        """
        if self._egress is None or self._dispatcher is None:
            return result
        new = [f for f in self._egress.upstream_failures_since(before) if self._egress_record_mine(f)]
        if not new:
            return result
        if result.data.get("egress") is not None:
            return result  # 차단 이유가 먼저다
        from urllib.parse import urlsplit

        ctx = getattr(self._dispatcher, "ctx", None)
        page = getattr(ctx, "page", None) or self._page
        targets = set()
        for raw in (params.get("url") if action is ActionType.NAVIGATE else None,
                    getattr(page, "url", None), result.current_url):
            try:
                parts = urlsplit(raw or "")
                host = (parts.hostname or "").lower()
                port = parts.port or {"http": 80, "https": 443}.get(parts.scheme.lower())
            except ValueError:
                continue
            if host:
                targets.add((host, port))
        hit = next((f for f in reversed(new)
                    if (f.host.lower().strip("[]"), f.port) in targets), None)
        if hit is None:
            return result
        if result.success:
            status: Optional[int] = None
            try:
                if self._page_status is not None:
                    status = self._page_status.status_for(page)
            except Exception:  # noqa: BLE001
                status = None
            if status != 502:
                return result  # 메인 문서는 정상 — 하위 요청 실패일 뿐
        info = hit.to_agent()
        if action is ActionType.NAVIGATE:
            return self._error_result(
                action,
                ErrorCode.NAVIGATE_TIMEOUT,
                f"이동 실패: {info['code']}: {info['host']}",
                data={"egress": info, "url": getattr(page, "url", "")},
            )
        if result.success and self._ws98_navigation_owned(action, params):
            if self._ws98_enter_tail_window(action):
                # WS-98 R1 (G1): nav_settle=False type_text Enter 의 기존 실패 계열(enter_tail_final 의 E_TIMEOUT)이 아직 걸릴
                # 수 있는 구간 — 여기서는 기준 그대로(egress 만 싣는다) 두고, 부른 쪽이 enter_tail_final 에 이 실패를 넘겨 기존
                # 모양으로 바꾼다(판정 순서·경합과 무관하게 기존 모양 우선).
                from actions.dispatcher import CALL_OWNER

                CALL_OWNER.get()["tail_upstream"] = (info, getattr(page, "url", ""))
            else:
                return self._ws98_upstream_failed(action, info, getattr(page, "url", ""))
        result.data["egress"] = info
        return result

    def _ws98_upstream_failed(self, action: ActionType, info: Dict[str, Any], url: Any) -> ActionResult:
        """WS-98 (#257·#172): 이 호출의 Enter·create(url) 가 연 대상 탭 주 문서가 귀속 프록시 502 — navigate 와 같은 판정·
        모양(E_NAVIGATE_TIMEOUT + egress·url, nav_failure 는 _attach_nav_failure). 입력·탭 생성은 이미 일어났다:
        retry_safe=false·재관찰. create 는 부른 쪽이 이 판정을 유지한 채 새 탭을 되돌린다."""
        failed = self._error_result(
            action,
            ErrorCode.NAVIGATE_TIMEOUT,
            f"이동 실패: {info['code']}: {info['host']}",
            data={"egress": info, "url": url},
        )
        failed.retry_safe = False
        failed.reobserve_required = True
        return failed

    def _ws98_enter_tail_window(self, action: ActionType) -> bool:
        """WS-98 R1 (G1): 이 호출이 nav_settle=False type_text Enter(마감 있는 소유 리스너)이고 아직 enter_tail_final 앞인가."""
        from actions.dispatcher import CALL_OWNER

        owner = CALL_OWNER.get()
        if owner is None or action is not ActionType.TYPE_TEXT or owner.get("tail_done"):
            return False
        watch = owner.get("watch")
        return watch is not None and getattr(watch, "deadline", None) is not None

    def _ws98_navigation_owned(self, action: ActionType, params: Dict[str, Any]) -> bool:
        """WS-98: 이 호출이 소유한 문서 이동인가 — Enter(리스너를 건 type_text·press_key) 또는 url 을 준 create(새 탭 소유)."""
        from actions.dispatcher import CALL_OWNER

        owner = CALL_OWNER.get()
        if owner is None:
            return False
        if action in (ActionType.TYPE_TEXT, ActionType.PRESS_KEY):
            return owner.get("watch") is not None
        return (action is ActionType.TAB_CONTROL and str(params.get("command", "")).lower() in ("create", "new")
                and "create" in owner)

    async def _isolated_challenge(self, page: Any, judge_status: Optional[int]) -> Any:
        """WS-85 (#171): 최상위 문서 격리 world 의 challenge 판정(같은 프로브·classify). 판정 page 가 디스패처의 최상위
        Page 가 아니거나 격리 판독기가 없거나 실패하면 None — 페이지 결과만 쓴다(지금 동작)."""
        from browser import challenge as challenge_mod

        dispatcher = self._dispatcher
        reader = getattr(dispatcher, "isolated_top_evaluate", None)
        top = getattr(dispatcher, "_top_page", None)
        try:
            if reader is None or top is None or top() is not page:
                return None
            return await challenge_mod.detect_challenge_strict(page, last_status=judge_status, isolated=reader)
        except Exception:  # noqa: BLE001 — 의도된 fail-safe: 격리 판독 실패 = 페이지 결과만(신호는 보조 정보, B2)
            return None

    def _navigate_deadline(self, result: ActionResult) -> Optional[float]:
        """WS-110 C (#260): 이 navigate 의 절대 마감(이벤트 루프 시각, timeout_ms + 판독 유예). 다른 행동·무제한(0)이면 None."""
        from actions.dispatcher import CALL_OWNER

        deadline = (CALL_OWNER.get() or {}).get("nav_deadline")
        return deadline if result.action is ActionType.NAVIGATE and isinstance(deadline, float) else None

    async def _challenge_by(self, deadline: float, page: Any, judge_status: Optional[int]) -> tuple:
        """마감까지만 두 판독을 기다린 (판정, 다 확인했는가). 끝난 양성은 기존 우선순위(격리 → 페이지)로 살린다.

        둘 중 하나라도 못 끝났으면 음성은 '확인함'이 아니다 — 페이지 판독은 페이지가 위조할 수 있고 격리 판독은 그것을
        뒤집는 근거라서다. 미결 판독은 돌아가기 전에(취소돼도) 회수한다.
        """
        import asyncio

        from actions.dispatcher import _is_error_document
        from browser import challenge as challenge_mod

        loop = asyncio.get_running_loop()
        by_page = loop.create_task(challenge_mod.detect_challenge(page, last_status=judge_status))
        by_isolated = loop.create_task(self._isolated_challenge(page, judge_status))
        readers = (by_page, by_isolated)
        try:
            await asyncio.wait(readers, timeout=max(0.0, deadline - loop.time()))
            finished = all(t.done() for t in readers)
            found = by_page.result() if by_page.done() else challenge_mod.NO_CHALLENGE
            isolated = by_isolated.result() if by_isolated.done() else None
        finally:
            for task in readers:
                task.cancel()
            await asyncio.gather(*readers, return_exceptions=True)
        if isolated is None or not isolated.detected:
            return found, finished or found.detected
        if not found.detected:
            unreachable = getattr(self._dispatcher, "top_document_unreachable", None)
            try:
                gone = unreachable is None or await asyncio.wait_for(unreachable(), max(0.0, deadline - loop.time()))
            except asyncio.TimeoutError:
                gone = _is_error_document(getattr(page, "url", ""))  # 못 읽음 — 이미 아는 주소로(왕복 없음)
            if gone:
                return found, finished
        return isolated, True

    def _mark_unchecked(self, result: ActionResult) -> None:
        """차단 확인을 마치지 못한 navigate — 성공이면 재관찰을 요구한다. 실패 응답은 그대로 둔다."""
        from browser.challenge import UNCHECKED_HINT

        self._call_state()["challenge_unchecked"] = True
        if not result.success:
            return
        result.reobserve_required = True
        # 부분 성공 안내('바로 읽어도 됩니다')는 이 안내와 어긋난다 — 상태는 data.load_state 에 남는다.
        hint = "" if "load_state" in result.data else str(result.data.get("hint") or "")
        result.data["hint"] = f"{hint} {UNCHECKED_HINT}".strip()

    async def _attach_challenge(self, result: ActionResult) -> None:
        """활성 탭 화면의 차단·캡차 판정을 result.data 에 병합한다 (WS-26).

        판정만 한다 — 풀거나 우회하지 않는다. 판정 실패는 challenge=None 으로 둔다.
        기존 data 키는 덮어쓰지 않는다.

        판정 페이지는 root_page(프레임 진입 전 최상위) → page → self._page 순이다 —
        최상위가 캡차인데 그 안 정상 iframe 에 들어가 있어도 캡차를 놓치지 않는다.
        WS-26b: 상태는 **그 페이지가** 받은 마지막 메인 문서 응답이고, 판정에는 지금
        URL 이 그 응답 URL 과 같을 때만 넘긴다(pushState 로 옮긴 SPA 화면 오판 방지).
        """
        ctx = getattr(self._dispatcher, "ctx", None)
        page = getattr(ctx, "root_page", None) or getattr(ctx, "page", None)
        if page is None:
            page = self._page
        tracker = self._page_status
        last_status: Optional[int] = None
        judge_status: Optional[int] = None
        try:
            if tracker is not None:
                last_status = tracker.status_for(page)
                judge_status = tracker.judge_status_for(page)
            else:
                last_status = self._http_status.get("last_http_status")
                judge_status = last_status
        except Exception:  # noqa: BLE001 - 상태 조회 실패로 결과를 망가뜨리지 않는다
            logger.warning("문서 상태 조회 실패 — null 로 둔다", exc_info=True)
        challenge: Optional[Dict[str, str]] = None
        unchecked = False
        try:
            import asyncio

            from browser import challenge as challenge_mod

            # WS-110 C R1: 오류 상태(400 이상)로 온 문서는 자르지 않는다 — 403 자동 재시도·차단 표시가 이 확인을 신호로 쓴다.
            refused = isinstance(judge_status, int) and judge_status >= 400
            nav_deadline = None if refused else self._navigate_deadline(result)
            # WS-85 (#171, 리뷰 B1·NB2): 같은 프로브를 격리 world 에서도(페이지가 innerText·title getter 를 바꿔도 원본)
            # 평가해 격리 결과를 먼저, 없으면 페이지 결과(OR). 격리 판독 실패는 지금처럼 페이지 결과만(challenge.py·loop 불변).
            both = asyncio.gather(
                challenge_mod.detect_challenge(page, last_status=judge_status),
                self._isolated_challenge(page, judge_status)) if nav_deadline is None else None
            # WS-91 F3 (#253·#244): nav_settle=False Enter 뒤면 디스패처 사후 판독과 같은 마감 안에서만 — 시간 초과는 기존
            # 판정 실패와 같은 challenge=None. 마감이 없으면(다른 행동·nav_settle=True) 기존 그대로.
            deadline = getattr(self._dispatcher, "last_input_deadline", None)
            # WS-97 B/02: 늦은 효과 창이 효과 없이 끝난 click — 미결 문서를 기다리는 판정은 남은 예산(click 호출 시작부터 창 +
            # LATE_EFFECT_TAIL_MS)까지만. 넘기면 판정 실패와 같은 challenge=None + reobserve_required(결과는 이미 실패).
            late = getattr(self._dispatcher, "last_late_deadline", None)
            if nav_deadline is not None:
                found, checked = await self._challenge_by(nav_deadline, page, judge_status)
                unchecked, isolated = not checked, None
            elif isinstance(late, float) and not isinstance(deadline, float):
                import time

                try:
                    found, isolated = await asyncio.wait_for(both, max(0.0, late - time.monotonic()))
                except asyncio.TimeoutError:
                    found, isolated = challenge_mod.NO_CHALLENGE, None
                    result.reobserve_required = True
            elif not isinstance(deadline, float):
                found, isolated = await both
            else:
                import time

                try:
                    found, isolated = await asyncio.wait_for(both, max(0.0, deadline - time.monotonic()))
                except asyncio.TimeoutError:
                    found, isolated = challenge_mod.NO_CHALLENGE, None
            if isolated is not None and isolated.detected and not found.detected:
                # 오류 문서(이동 실패)는 페이지 world 프로브가 돌지 않아 예전에도 판정이 없었다 — 그대로 둔다(바이트 동일).
                unreachable = getattr(self._dispatcher, "top_document_unreachable", None)
                if unreachable is None or not await unreachable():
                    found = isolated
            elif isolated is not None and isolated.detected:
                found = isolated
            if found.detected:
                challenge = {
                    "kind": found.kind.value,
                    "vendor": found.vendor,
                    "reason": found.reason,
                }
        except Exception:  # noqa: BLE001 - 판정 실패로 결과를 망가뜨리지 않는다
            logger.warning("차단 판정 실패 — challenge=None 으로 둔다", exc_info=True)
        if unchecked:
            self._mark_unchecked(result)
        result.data.setdefault("challenge", challenge)
        result.data.setdefault("last_http_status", last_status)
        from interface.server_schema import PAGE_NOT_FOUND_HINT, PAGE_NOT_FOUND_STATUSES

        if challenge is None and not unchecked and judge_status in PAGE_NOT_FOUND_STATUSES and "page_not_found" not in result.data:
            # WS-78 T2(#139): 없는 주소를 '접근 막힘'으로 오해하지 않게 — 판정용 상태(현재 URL == 응답 URL)로만 본다
            # (410 문서에서 pushState 로 옮긴 SPA 화면에는 붙이지 않음). 403/429 등 차단 신호와 겹치지 않는다.
            result.data["page_not_found"] = {"status": judge_status, "hint": PAGE_NOT_FOUND_HINT}
        if self._window is not None and challenge is not None:
            # WS-34 D3: 창에서 해결했던 사이트에서 headless 복귀 뒤 다시 차단/캡차 → 알리고, 다음
            # 조작권 요청 때 창을 서버 수명 동안 유지(sticky).
            from interface.on_demand import STICKY_PENDING_HINT

            pending = self._window.note_challenge(str(getattr(page, "url", "") or ""), challenge)
            if pending is not None:
                self._sync_window()
                _stderr_line(f"agent-browser serve: {pending['domain']} 에서 창으로 해결한 뒤 "
                             "headless 에서 다시 차단/캡차 — 다음 조작권 요청 때 창을 열고 유지합니다")
            if self._window.sticky_pending is not None:
                result.data.setdefault("window", dict(self._window.info(), hint=STICKY_PENDING_HINT))
        # WS-63 C: 사람 인계 안내만 — 창을 열거나 재시도하지 않는다. 한 응답에 한 번(기존 값 유지).
        # R1: 401/429 제외는 판정용 상태로(SPA 로 옮긴 화면에 옛 문서 상태를 쓰지 않는다 — challenge 판정과 같은 값).
        # R2: robots 금지가 이미 실렸으면 붙이지 않는다(나중에 실리는 경우는 call_tool 의 settle_handoff).
        handoff = challenge_handoff(challenge, judge_status, available=self._human_can_see())
        if handoff is not None and "handoff" not in result.data and not robots_disallowed(result.data):
            result.data["handoff"] = handoff
            hint = str(result.data.get("hint") or "")
            if HANDOFF_HINT not in hint:
                result.data["hint"] = (hint + " " + HANDOFF_HINT).strip()
