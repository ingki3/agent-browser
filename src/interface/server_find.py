"""BrowserMCPServer 의 화면에서 위치 찾기(WS-109 2단계, #331): browser_find_on_screen 과 그 좌표의 클릭 관문.

`serve --vision-locate` 일 때만 켜진다. 좌표만 돌려주고 누르지 않는다 — 누르기는 browser_click 이 기존 관문을 그대로 지나고,
찾은 좌표면 (1) 설명으로 본 위험 등급을 더하고 (2) 사람 승인을 그 발행 기록에 묶고 (3) 그때 그 화면일 때만 누른다.

그림이 나가는 길은 여기 하나다. 보내기 직전마다(1차·2차 확인 각각) `_find_check` 를 통과해야 하고, 하나라도 걸리거나 확인하지
못하면 보내지 않는다. 응답에는 고정 문구만 싣는다 — 모델이 쓴 글자·설명 원문·예외 본문은 어디에도 남기지 않는다.
"""

from __future__ import annotations

import asyncio
import logging
import time
from typing import Any, Dict, Optional

from actions.found_point import (
    CLICKING,
    FoundPoint,
    PointLedger,
    capture_viewport,
    cut_patch,
    intent_mark,
    new_find_id,
    screen_changed,
    top_loader,
    view_of,
)
from actions.page_image import CaptureRefused
from actions.screen_watch import PageReading, ScreenWatch, blocked_screen
from contracts import ActionResult, ActionType, ErrorCode
from interface.server_common import undeclared_args_message
from interface.server_schema import FIND_TOOL, declared_args, undeclared_keys

logger = logging.getLogger("interface.mcp_server")

MAX_QUERY_CHARS = 256
#: 감시 해제(정리)를 기다리는 상한(초).
_END_TIMEOUT_S = 1.0

#: 보내지 않은 이유(고정 어휘) → (오류 코드, 고정 문구).
REFUSALS: Dict[str, tuple] = {
    "sensitive_field": (ErrorCode.SCREENSHOT_FAILED, "비밀번호·인증번호 칸이 있는 화면이라 이미지를 보내지 않았습니다."),
    "secret_on_screen": (ErrorCode.SCREENSHOT_FAILED, "등록된 비밀 값이 화면에 있어 이미지를 보내지 않았습니다."),
    "secret_in_query": (ErrorCode.SCREENSHOT_FAILED, "설명(query)에 등록된 비밀 값이 있어 보내지 않았습니다."),
    "blocked_screen": (ErrorCode.CAPTCHA_DETECTED,
                       "차단·캡차 화면이라 이미지를 보내지 않았습니다. 이 도구는 캡차 풀이나 차단 우회에 쓸 수 없습니다."),
    "human_control": (ErrorCode.HITL_UNATTENDED_BLOCKED,
                      "사람이 조작 중이거나 로그인·비밀 입력을 기다리는 중이라 이미지를 보내지 않았습니다."),
    "approval_code": (ErrorCode.SCREENSHOT_FAILED, "사람이 승인 확인 중이라(창에 확인 코드 표시) 이미지를 보내지 않았습니다."),
    "manual_site": (ErrorCode.HITL_UNATTENDED_BLOCKED, "사람이 직접 조작할 사이트라 이미지를 보내지 않았습니다."),
    "page_changed": (ErrorCode.TOCTOU_MISMATCH, "확인하는 동안 페이지가 바뀌어 멈췄습니다. 다시 관찰한 뒤 시도하세요."),
    "unreadable": (ErrorCode.SCREENSHOT_FAILED, "보내도 되는 화면인지 확인하지 못해 이미지를 보내지 않았습니다."),
    "budget": (ErrorCode.COST_LIMIT_EXCEEDED, "화면 찾기의 1시간 호출 상한에 닿았습니다. 관찰·추출로 진행하거나 나중에 다시 시도하세요."),
    "too_many_points": (ErrorCode.COST_LIMIT_EXCEEDED, "이 문서에서 찾은 좌표가 너무 많습니다. 페이지를 새로 연 뒤 시도하세요."),
}
UNCONFIRMED_NOTE = ("두 번째 확인을 통과하지 못한 좌표입니다. 바로 누르지 말고 browser_take_screenshot 으로 화면을 다시 보고 "
                    "대상이 맞는지 판단하세요.")
LOCKED_NOTE = ("같은 자리가 다른 화면이나 다른 설명으로 이미 나갔던 좌표라 새 문서가 열릴 때까지 쓸 수 없습니다.")


class FindMixin:
    """BrowserMCPServer 의 화면 찾기 — 상태(장부·예산·설정)는 지연 생성."""

    FIND_TOOL = FIND_TOOL

    def require_vision_key(self) -> Any:
        """화면 찾기 설정(키 확인 포함). 키가 없으면 vision.locate.VisionKeyMissing."""
        config = self.__dict__.get("_vision_config")
        if config is None:
            from vision.locate import locate_config

            config = self.__dict__["_vision_config"] = locate_config()
        return config

    def _vision_budget(self) -> Any:
        budget = self.__dict__.get("_vision_calls")
        if budget is None:
            from vision.locate import CallBudget

            budget = self.__dict__["_vision_calls"] = CallBudget()
        return budget

    def _found_ledgers(self) -> Dict[str, PointLedger]:
        return self.__dict__.setdefault("_found_ledger_book", {})

    # ------------------------------------------------------------------ 도구

    @staticmethod
    def _find_refused(why: str) -> Dict[str, Any]:
        code, message = REFUSALS[why]
        return {"success": False, "error_code": code.value, "error_message": message, "data": {"reason": why}}

    async def _find_tool(self, args: Dict[str, Any]) -> Dict[str, Any]:
        """browser_find_on_screen. 입력 검증은 준비(브라우저 시작·창 전환) 앞에서 끝낸다."""
        from interface.on_demand import SWITCH_WAIT_S
        from security.secret_registry import mask_registered
        from vision.locate import VisionKeyMissing

        def failed(code: ErrorCode, message: str) -> Dict[str, Any]:
            return {"success": False, "error_code": code.value, "error_message": message}

        extra = undeclared_keys(FIND_TOOL, args, True)
        if extra:
            return failed(ErrorCode.FEATURE_NOT_IMPLEMENTED,
                          undeclared_args_message(extra, declared_args(FIND_TOOL, True) or ()))
        query = args.get("query")
        if not isinstance(query, str) or not query.strip() or len(query) > MAX_QUERY_CHARS:
            return failed(ErrorCode.FEATURE_NOT_IMPLEMENTED,
                          f"입력 검증 실패: query 는 비어 있지 않은 {MAX_QUERY_CHARS}자 이하 문자열입니다.")
        query = query.strip()
        try:
            self.require_vision_key()
        except VisionKeyMissing as exc:
            return failed(ErrorCode.FEATURE_NOT_IMPLEMENTED, str(exc))
        if mask_registered(query) != query:
            return self._find_refused("secret_in_query")

        if self._window is not None:
            blocked = await self._on_demand_enter(ActionType.OBSERVE_PAGE)
            if blocked is not None:
                return failed(blocked.error_code or ErrorCode.TIMEOUT, blocked.error_message or "")
        elif not await self._await_gate(SWITCH_WAIT_S):
            return failed(ErrorCode.TIMEOUT, "로그인 창을 준비 중입니다; 잠시 뒤 다시 호출하세요.")
        self._inflight += 1  # 관문 검사와 등록 사이에 await 없음 — 창 전환은 이 호출이 끝나길 기다린다
        try:
            if not self._started:
                await self.start()
            await self._ensure_workspace()
            if self.hub.opened:
                await self._poll_handoff()
            why = self._find_state()
            if why:
                return self._find_refused(why)
            async with self._dispatch_serial():
                return await self._find_serial(query)
        finally:
            self._inflight -= 1

    async def _find_serial(self, query: str) -> Dict[str, Any]:
        """작업 공간 직렬화 구간 안의 찾기 한 번."""
        from interface.server_workspace import current_workspace
        from vision.locate import MODEL, TOTAL_TIMEOUT_S, SendRefused

        started = time.monotonic()
        workspace = current_workspace()
        page = self._dispatcher._top_page()
        watch = ScreenWatch(self._dispatcher, page, True)
        run: Dict[str, Any] = {"page": page, "watch": watch, "workspace": workspace, "epoch": self._engine.epoch,
                               "gen": self._pixel_gen, "why": "timeout"}
        try:
            try:
                await asyncio.wait_for(self._find_ask(run, query), TOTAL_TIMEOUT_S)
            except asyncio.TimeoutError:
                pass  # 1차 답이 없으면 timeout, 있으면 미확인 좌표
            if run.get("point") is None:
                return {"success": True, "data": {"found": False, "reason": run["why"], "model": MODEL,
                                                  "latency_ms": round((time.monotonic() - started) * 1000)}}
            return await self._find_issue(run, query, MODEL, started)
        except SendRefused as exc:
            return self._find_refused(exc.why)
        except CaptureRefused:
            return self._find_refused("unreadable")
        except Exception as exc:  # noqa: BLE001 — 확인·캡처 실패: 문구에 페이지 글자가 있을 수 있어 종류만 남긴다
            logger.debug("화면 찾기 실패 (%s)", type(exc).__name__)
            return self._find_refused("unreadable")
        finally:
            try:
                await asyncio.wait_for(watch.end(), _END_TIMEOUT_S)
            except Exception:  # noqa: BLE001 — 문서가 이미 바뀜·닫힘: 감시도 함께 사라졌다
                pass

    async def _find_ask(self, run: Dict[str, Any], query: str) -> None:
        """감시 → 확인 → 캡처 → (확인) 1차 → 조각 → (확인) 2차. 결과는 run 에 적는다(시간 초과로 끊겨도 남게)."""
        from vision.locate import PixelLocator, SendRefused

        page = run["page"]
        reading = await run["watch"].arm()
        run["frames"] = reading.frames
        await self._find_judge(run, reading)
        self._captures_inflight += 1  # 확인 코드 표시는 이 캡처가 끝나길 기다린다(위 판정과 등록 사이에 await 없음)
        try:
            image = await capture_viewport(self._dispatcher, page)
        finally:
            self._captures_inflight -= 1
        run["view"] = view_of(image)

        async def check() -> None:
            await self._find_judge(run, await run["watch"].check())

        async with PixelLocator(self.require_vision_key(), self._vision_budget(), run["workspace"]) as model:
            answer = await model.locate(image.png, image.width, image.height, query, check)
            if answer.point is None:
                run["why"] = answer.why
                return
            run["patch"], zoom = await cut_patch(self._dispatcher, page, image.png, *answer.point, zoom=True)
            run["confirmed"] = False
            run["point"] = answer.point
            try:
                run["confirmed"] = await model.confirm(zoom, query, check)
            except SendRefused as exc:
                if exc.why != "budget":
                    raise  # 그사이 보내면 안 되는 화면이 됐다 — 좌표도 버린다

    async def _find_issue(self, run: Dict[str, Any], query: str, model: str, started: float) -> Dict[str, Any]:
        """좌표를 장부에 적고 돌려준다. 그사이 문서·상태가 바뀌었으면 버린다."""
        from security import ActionContext
        from security.hitl import assess_risk

        loader = await top_loader(self._dispatcher, run["page"])
        why = self._find_state(run)
        if why or not loader or all(loader != used for _, used in run["frames"]):
            return self._find_refused(why or "page_changed")
        (x, y), epoch = run["point"], run["epoch"]
        assessed = assess_risk(ActionContext(action=ActionType.CLICK, element_name=query))
        ledger = self._found_ledgers().setdefault(run["workspace"], PointLedger())
        ledger.prune(epoch, loader)
        if ledger.full and (x, y) not in ledger.points:
            return self._find_refused("too_many_points")
        point = ledger.issue(FoundPoint(
            find_id=new_find_id(), epoch=epoch, x=x, y=y, loader=loader, view=run["view"], patch=run["patch"],
            intent=intent_mark(query), risk=assessed.risk, keyword=str(assessed.basis.get("matched_keyword") or "")))
        latency = round((time.monotonic() - started) * 1000)
        if point is None:
            return {"success": True, "data": {"found": False, "reason": "point_locked", "note": LOCKED_NOTE,
                                              "model": model, "latency_ms": latency}}
        data: Dict[str, Any] = {"found": True, "x": x, "y": y, "epoch": epoch, "confirmed": run["confirmed"],
                                "model": model, "latency_ms": latency}
        if not run["confirmed"]:
            data["note"] = UNCONFIRMED_NOTE
        return {"success": True, "data": data}

    # ------------------------------------------------------------------ 보내기 전 확인

    def _find_state(self, run: Optional[Dict[str, Any]] = None) -> str:
        """서버 쪽 상태(동기 — 이 판정 뒤 보내기까지 await 가 없게). 막을 이유가 없으면 ''."""
        from interface.handoff import HOLDER_AGENT

        hub = self.hub
        if (hub.holder != HOLDER_AGENT or (hub.requested and hub.secret_wanted) or hub.login is not None
                or not self._gate.is_set()):
            return "human_control"
        if self._pixels_blocked() or (run is not None and run["gen"] != self._pixel_gen):
            return "approval_code"
        if run is not None and (self._engine.epoch != run["epoch"] or self._dispatcher._top_page() is not run["page"]):
            return "page_changed"
        return ""

    async def _find_judge(self, run: Dict[str, Any], reading: PageReading) -> None:
        """이 판독과 지금 상태로 그림을 보내도 되는가. 아니면 SendRefused(고정 사유)."""
        from security.manual_sites import manual_site_hit
        from vision.locate import SendRefused

        page = run["page"]
        # 민감 신호를 먼저 본다 — 페이지가 함께 바뀌었어도 사유가 분명하게.
        if reading.protected:
            raise SendRefused("sensitive_field")
        if reading.secret:
            raise SendRefused("secret_on_screen")
        if reading.why:
            raise SendRefused(reading.why)
        if reading.frames != run["frames"]:
            raise SendRefused("page_changed")
        if str(page.url).split(":", 1)[0] in ("chrome-error", "chrome", "chrome-extension", "devtools"):
            raise SendRefused("unreadable")
        status = self._page_status.judge_status_for(page) if self._page_status is not None else None
        blocked = await blocked_screen(page, reading, status)
        if blocked is not False:
            raise SendRefused("unreadable" if blocked is None else "blocked_screen")
        # 좌표 클릭과 같은 범위(모든 프레임·부모·연 탭)로 본다. 인계 안내는 띄우지 않는다.
        if await manual_site_hit(self._dispatcher.ctx, ActionType.CLICK, {"x": 0, "y": 0}, self._manual_list()) is not None:
            raise SendRefused("manual_site")
        if self.hub.opened:
            await self._poll_handoff()
        why = self._find_state(run)
        if why:
            raise SendRefused(why)

    # ------------------------------------------------------------------ 찾은 좌표의 클릭

    async def _found_point_enter(self, action: ActionType, params: Dict[str, Any]) -> Optional[ActionResult]:
        """이 호출이 찾은 좌표의 클릭이면 그 기록을 묶는다(CLICKING). 쓸 수 없는 좌표면 거부 결과. 무관하면 왕복 0."""
        from interface.server_workspace import current_workspace

        CLICKING.set(None)
        if action is not ActionType.CLICK or params.get("element_id") or params.get("selector") or params.get("x") is None:
            return None
        key, epoch = (int(params["x"]), int(params["y"])), params.get("epoch")
        books = self._found_ledgers()
        own = books.get(current_workspace())
        point = own.points.get(key) if own is not None else None
        why = ""
        if point is None:
            if not any(p is not None and p.epoch == epoch for p in (book.points.get(key) for book in books.values())):
                return None
            why = "다른 작업 공간에서 찾은 좌표"
        else:
            try:
                loader = await top_loader(self._dispatcher, self._dispatcher._top_page())
            except Exception:  # noqa: BLE001 — 지금 문서를 못 읽음: 같은 문서라고 보지 않는다
                loader = ""
            if loader != point.loader:
                if loader and point.epoch != epoch:
                    return None  # 새 문서의 새 epoch — 옛 기록과 무관한 좌표
                why = "문서가 바뀜"
            elif point.locked:
                why = "같은 자리가 다른 화면이나 다른 설명으로 다시 나온 좌표"
        if why:
            refused = self._error_result(action, ErrorCode.TOCTOU_MISMATCH,
                                         f"찾은 좌표를 쓸 수 없어 누르지 않았습니다({why}). 다시 관찰한 뒤 필요하면 다시 찾으세요.")
            refused.retry_safe = refused.reobserve_required = True
            return refused
        CLICKING.set(point)
        return None

    def _found_point_leave(self) -> None:
        CLICKING.set(None)

    def _found_point_risk(self) -> Dict[str, Any]:
        point = CLICKING.get()
        return {} if point is None else {"found_risk": point.risk, "found_keyword": point.keyword}

    def _found_point_basis(self, basis: Dict[str, Any]) -> Dict[str, Any]:
        """승인 digest 용 근거 사본 — 찾은 좌표면 발행 기록의 불투명 id 를 묶는다."""
        point = CLICKING.get()
        return dict(basis) if point is None else {**basis, "found_point": point.find_id}

    def _found_point_label(self) -> str:
        point = CLICKING.get()
        return "" if point is None else f"화면에서 찾은 대상 ({point.x}, {point.y})"

    @staticmethod
    def _found_point_help(approval_id: str) -> str:
        from interface.server_hitl import approve_hint_text

        fixed = " 화면에서 찾은 고위험 대상은 사전 승인(--pre-approve)으로 열리지 않습니다."
        return fixed + (approve_hint_text(approval_id) if approval_id
                        else " 사람이 볼 브라우저 창이 있어야 승인할 수 있습니다.")

    async def _found_point_fresh(self, target: Dict[str, Any]) -> Dict[str, Any]:
        """승인 증표를 쓰기 전: 찾은 좌표면 화면이 그때 그대로인가."""
        point = CLICKING.get()
        why = None if point is None else await screen_changed(self._dispatcher, point)
        return target if why is None else {"fresh": False, "detail": why}
