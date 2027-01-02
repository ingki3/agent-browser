"""BrowserMCPServer 의 대역 밖 승인 두 가지 (WS-56): MCP elicitation(클라이언트의 사람 확인) · 사이트별 상시 허용 정책.

고위험 액션이 HITL 게이트에 막히면(그리고 이 호출에 approval_id 가 없으면) `_check_hitl` 이 여기 `_out_of_band`
를 부른다. 순서:

1. **정책**(사람 CLI `agent-browser approve-policy` 가 프로필 안 0600 파일에 쓴 것) — (origin, 액션, [대상 이름]) 이
   맞고 최고위험 범주(security.approve_policy.forbidden_category)가 아니면 실행(`data.approval.via="policy"`).
   범주에 걸리면 `data.approval.policy_refused=<범주>` 를 남기고 다음 단계로.
2. **elicitation** — 이 도구 호출을 보낸 클라이언트가 초기화 때 elicitation 을 선언했으면, 같은 호출 안에서
   `elicitation/create`(빈 스키마 = 버튼 승인만)를 보내고 기다린다(상한 `elicit_timeout`). accept 면 실행 직전에
   승인 증표 실행 경로와 같은 재확인(대상 digest: 이름·문맥·탭·origin·epoch + 요소 연결·role·이름)을 하고 자가
   치유를 끈 채 실행(`data.approval.via="elicitation"`). 바뀌었으면 E_TOCTOU_MISMATCH.
3. 그 밖(decline·cancel·시간 초과·오류·미지원) → None: 기존 경로(창이 있으면 증표, headless 면 안내) 그대로.
   응답했으면 `data.elicitation.answer` 만 덧붙인다. 미지원 클라이언트는 아무것도 덧붙이지 않는다(바이트 동일).

신뢰 경계: elicitation 응답은 서버가 보낸 JSON-RPC 요청 id 에 대한 클라이언트 응답만 SDK 가 이어 준다 — 도구 인자나
서버 도구로는 만들 수 없다. 그 클라이언트(예: Hermes gateway 의 텔레그램 버튼)가 정말 사람에게 물었는지는 서버가
확인할 수 없다 — 클라이언트를 신뢰하는 등급이다(README '사람 인계' 절 한계).

이 모듈은 WS-48 분리 모듈이 아니다(새 코드) — 전역 이름은 이 모듈에서 찾는다. 이름은 mcp_server 가 재수출한다.
"""

from __future__ import annotations

import asyncio
import logging
import secrets
from contextvars import ContextVar
from typing import Any, Dict, Optional

from contracts import ActionResult, ActionType, ErrorCode
from interface.server_workspace import _call_field

logger = logging.getLogger("interface.mcp_server")

#: elicitation 응답 대기 상한(초). 승인 증표 수명(approval_ttl_s)보다 길지 않다.
ELICIT_TIMEOUT_S = 120.0

#: 이 도구 호출을 보낸 MCP 클라이언트 세션(create_server 의 도구 처리기가 호출마다 설정). 직접 call_tool(테스트·
#: 하네스) 에는 없다 → elicitation 없음.
CURRENT_ELICITOR: ContextVar[Optional["Elicitor"]] = ContextVar("agent_browser_elicitor", default=None)
#: 응답 action → data.elicitation.answer
_STATUS = {"decline": "declined", "cancel": "cancelled", "timeout": "timeout", "error": "error"}


async def _release(dispatcher: Any, pin: Any) -> None:
    if pin is None:
        return
    release = getattr(dispatcher, "release_pin", None)
    if release is not None:
        await release(pin)


def elicit_timeout(approval_ttl_s: float) -> float:
    return float(min(ELICIT_TIMEOUT_S, float(approval_ttl_s)))


class Elicitor:
    """한 도구 호출의 클라이언트 세션 — 그 호출에 묶인 elicitation 요청을 보낸다."""

    def __init__(self, session: Any, related_request_id: Any = None) -> None:
        self.session = session
        self.related_request_id = related_request_id

    def supported(self) -> bool:
        """클라이언트가 초기화 capabilities 에 elicitation 을 선언했는가. 확인 실패 = 미지원."""
        try:
            from mcp import types as t

            return bool(self.session.check_client_capability(
                t.ClientCapabilities(elicitation=t.ElicitationCapability())))
        except Exception:  # noqa: BLE001 - 확인 불가 = 미지원(기존 경로)
            return False

    async def ask(self, message: str, timeout_s: float) -> str:
        """'accept' | 'decline' | 'cancel' | 'timeout' | 'error'. 실패는 모두 accept 가 아니다(fail-closed)."""
        send = getattr(self.session, "elicit_form", None) or getattr(self.session, "elicit", None)
        if send is None:
            return "error"
        try:
            result = await asyncio.wait_for(
                send(message, {"type": "object", "properties": {}}, self.related_request_id), timeout_s)
        except asyncio.TimeoutError:
            return "timeout"
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001 - 클라이언트 오류 응답·검증 실패·끊김
            logger.info("elicitation 실패(%s) — 기존 승인 경로로", type(exc).__name__)
            return "error"
        action = getattr(result, "action", None)
        return action if action in ("accept", "decline", "cancel") else "error"


def elicitation_message(action: ActionType, element_name: str, origin: str, tab_id: str,
                        reason: str, nonce: str, destination: Optional[Dict[str, Any]] = None) -> str:
    """사람에게 보일 승인 문구. 페이지 유래 문자열은 가림(WS-51) → 코드 흉내 숫자 가림 → 표시 살균(제어·양방향).

    R2 B3: destination(승인 대상 노드의 실행 의미 — 링크 href · 폼 action/method/target)이 있으면 '목적지' 줄을 더한다
    (주소는 public_url 가림 · 코드 흉내 숫자 가림 · 표시 살균). 실행 직전 같은 값인지 다시 본다.
    """
    from interface.handoff import SITE_NAME_LABEL, display_safe, mask_code_like
    from security.public_url import public_text, public_url

    name = display_safe(mask_code_like(public_text(str(element_name or ""))), 120) or "(이름 없음)"
    site = display_safe(public_url(str(origin or "")), 120) or "(알 수 없음)"
    why = display_safe(mask_code_like(public_text(str(reason or ""))), 200)
    dest = destination_text(destination)
    return "\n".join([
        f"agent-browser 고위험 동작 승인 요청 [{nonce}]",
        "'항상 허용'·'세션 허용'은 누르지 마세요 — 이번 한 건만 승인하세요"
        "(사이트별 상시 허용은 터미널 `agent-browser approve-policy` 로만).",
        f"동작: {action.value}",
        f"대상: {SITE_NAME_LABEL} {name}",
        f"사이트: {site}",
        *([f"목적지: {dest}"] if dest else []),
        f"탭: {display_safe(str(tab_id or ''), 40)}",
        f"이유: {why}",
        "승인하면 실행 직전에 대상이 그대로인지 다시 확인합니다. 요청한 적 없는 동작이면 거절하세요.",
    ])


def destination_text(meaning: Any) -> str:
    """승인 대상의 목적지 한 줄(표시용, 가림 적용). 링크면 href, 폼 제출이면 'METHOD action'. 없으면 ''."""
    from interface.handoff import display_safe, mask_code_like
    from security.public_url import public_text, public_url

    if not isinstance(meaning, dict):
        return ""

    def url(raw: Any) -> str:
        return display_safe(mask_code_like(public_url(str(raw or ""))), 200)

    def page_text(raw: Any, limit: int) -> str:
        # R3 B5: 주소 밖 페이지 유래 문자열(target 창 이름·method)도 WS-51 레지스트리 가림 → 코드 흉내 가림 → 표시 살균.
        return display_safe(mask_code_like(public_text(str(raw or ""))), limit)

    target = str(meaning.get("target") or "")
    suffix = f" (새 창/프레임: {page_text(target, 40)})" if target and target != "_self" else ""
    if meaning.get("href"):
        return url(meaning["href"]) + suffix
    if meaning.get("action"):
        method = page_text(meaning.get("method") or "get", 10).upper()
        return f"{method} {url(meaning['action'])}" + suffix
    return ""


class ElicitMixin:
    """BrowserMCPServer 의 대역 밖 승인(WS-56) — 상태: `_approval_via`(이번 호출 실행 근거), `_policy_store`.

    호출별 상태(`_approval_via`·`_oob_note`·`_approval_pin`, 그리고 WorkspaceMixin 의 `_used_approval`·
    `_pending_gate_basis`)는 인스턴스가 아니라 **호출별 묶음(WS-57 `_CALL_STATE`, `_call_field`)** 에 둔다 — elicitation
    이 최대 120초 기다리는 동안 같은 서버의 다른 도구 호출이 그 값을 지우거나 가져가지 않게(SDK 는 요청마다 다른
    태스크). WS-56 R4: 예전 호출별 ContextVar 5개를 WS-57 체계 하나로 합쳤다.

    실행 직렬화(WS-56 R2 B4·R3 B6 → R4 통일): 재확인 → 실제 입력 → 효과 판정은 `_call_tool` 이 쥔 **작업 공간 직렬화
    구간**(WS-57 `_dispatch_serial`) 안이다 — 서버 단위 별도 락은 없다. 사람 응답 대기(elicitation)만 그 구간을 잠시
    놓고(`_serial_pause`) 응답 뒤 다시 잡은 다음 대상·문맥·의미를 다시 판정한다(R3 B3).
    """

    #: 이번 호출이 정책·elicitation 으로 열렸으면 결과에 실을 data.approval 원본(_run_gated_action 이 꺼낸다).
    _approval_via = _call_field("_approval_via")
    #: 차단 결과에 덧붙일 정보(policy_refused·elicitation 응답) — 이번 호출에서만.
    _oob_note = _call_field("_oob_note")
    #: 이번 호출을 연 사람 승인의 대상 노드(승인 요청 때 잡음) — 디스패처는 이 노드에만 동작한다(B1).
    _approval_pin = _call_field("_approval_pin")

    _policy_store: Any = None

    def _approval_policies(self) -> Any:
        """serve --profile 로 잡은 프로필의 정책 저장소. 프로필이 없으면 None(정책 없음)."""
        from pathlib import Path

        from security.approve_policy import POLICY_FILE, PolicyStore

        lock = getattr(self, "_profile_lock", None)
        if self.profile is None or lock is None or not getattr(lock, "held", False):
            return None
        path = Path(lock.path) / POLICY_FILE
        if self._policy_store is None or self._policy_store.path != path:
            self._policy_store = PolicyStore(path)
        return self._policy_store

    async def _out_of_band(self, action: ActionType, params: Dict[str, Any], decision: Any, ctx: Any,
                           report_basis: bool) -> Any:
        """True = 실행(정책·elicitation 승인), ActionResult = 그 결과로 끝(대상 바뀜 등), None = 기존 경로."""
        self._oob_note = None
        if not self._oob_bindable(action, params):
            # R3 B1: 고위험 좌표 클릭은 버튼 승인·정책으로 열지 않는다 — 이동(hover) 뒤 실제 눌림 대상을 신뢰 이벤트
            # 전달 전에 끝까지 증명할 수 없다(페이지의 먼저 등록된 capture 리스너). 터미널 승인(증표+확인 코드)만.
            return None
        if self._policy_pass(action, ctx) is True:
            return await self._policy_run(action, params, decision, report_basis)
        elicitor = CURRENT_ELICITOR.get()
        if elicitor is None or not elicitor.supported():
            return None
        components = self._approval_components(action, params, dict(decision.basis))
        # B1: 사람에게 묻는 지금의 실제 노드를 잡는다 — 못 잡으면 결속할 수 없으니 묻지 않는다(기존 경로).
        # R2 B2: 좌표(hit-test 노드)·키(포커스 노드)도 같은 규칙.
        pinned = await self._pin_approval_target(params)
        if isinstance(pinned, ActionResult):
            return pinned  # WS-111: 그사이 0개 — 묻지 않고 끝낸다
        if pinned is False:
            return None
        message = elicitation_message(action, ctx.element_name or ctx.selector, components["origin"],
                                      components["tab_id"], decision.reason, secrets.token_hex(3),
                                      destination=getattr(pinned, "meaning", None))
        self._approval_pin = pinned
        try:
            # 사람 응답 대기는 작업 공간 직렬화 구간 밖(WS-56 R4) — 그동안 같은 작업 공간의 다른 호출이 돈다. 구간을
            # 다시 잡은 **뒤** 재확인(R3 B3: 그사이 바뀐 대상·목적지·조작권)·실제 입력·효과 판정.
            async with self._serial_pause():
                answer = await elicitor.ask(message, elicit_timeout(self.hub.approval_ttl_s))
            checked = (await self._recheck_after_accept(action, params, components)
                       if answer == "accept" else None)
        except BaseException:
            await self._drop_approval_pin()
            raise
        if answer != "accept":
            await self._drop_approval_pin()
            note = dict(self._oob_note or {})
            note["elicitation"] = {"answer": _STATUS.get(answer, "error")}
            self._oob_note = note
            return None
        if checked is not None:
            await self._drop_approval_pin()
            return checked
        via: Dict[str, Any] = {"via": "elicitation"}
        if self._oob_note and "policy_refused" in self._oob_note:
            via["policy_refused"] = self._oob_note["policy_refused"]
        self._approval_via = via
        if report_basis:
            self._pending_gate_basis = dict(decision.basis)
        return True

    @staticmethod
    def _oob_bindable(action: ActionType, params: Dict[str, Any]) -> bool:
        """대역 밖 승인(정책·elicitation) 대상인가. 요소(element_id·selector) 없는 좌표 클릭은 아니다(R3 B1)."""
        if action is ActionType.CLICK and not params.get("element_id") and not params.get("selector") \
                and params.get("x") is not None:
            return False
        return True

    async def _policy_run(self, action: ActionType, params: Dict[str, Any], decision: Any,
                          report_basis: bool) -> Any:
        """정책 일치 → 대상 노드를 잡고, 대상·문맥·실행 의미·정책·금지 범주를 다시 판정(R3 B3).

        R4: 이 판정은 작업 공간 직렬화 구간 안에서 한다 — 앞선 호출(타이머·이동)은 이미 끝났고 다른 호출은 끼지 않는다.
        결속 불가(노드를 못 잡음)면 정책으로 열지 않는다(None — 기존 경로).
        """
        via = self._approval_via
        components = self._approval_components(action, params, dict(decision.basis))
        pinned = await self._pin_approval_target(params)
        if pinned is False or isinstance(pinned, ActionResult):
            self._approval_via = None
            return pinned or None  # WS-111: 그사이 0개면 그 결과로 끝낸다
        self._approval_pin = pinned
        try:
            # R3 B3 → R4: 정책 판정 자체가 작업 공간 직렬화 구간 안(_call_tool)이라 판정과 실행 사이에 락 대기가 없다.
            # 노드를 잡은 지금 대상·문맥·의미·정책·금지 범주를 한 번 더 판정한다(같은 구간 안 — 다른 호출이 끼지 않음).
            checked, now_ctx = await self._recheck_target(action, params, components, "policy")
            if checked is None:
                self._oob_note = None
                if self._policy_pass(action, now_ctx) is not True:
                    checked = self._oob_toctou(action, "정책 다시 판정: 지금 대상은 정책으로 열 수 없음",
                                               via="policy", extra=self._oob_note)
        except BaseException:
            self._approval_via = None
            await self._drop_approval_pin()
            raise
        if checked is not None:
            self._approval_via = None
            await self._drop_approval_pin()
            return checked
        self._approval_via = via
        if report_basis:
            self._pending_gate_basis = dict(decision.basis)
        return True

    def _policy_pass(self, action: ActionType, ctx: Any) -> Any:
        """정책 일치 + 최고위험 아님 → True(이번 호출 via=policy). 범주 거부는 _oob_note 에 남긴다."""
        store = self._approval_policies()
        if store is None:
            return None
        row = store.match(self._current_origin(), action, ctx.element_name)
        if row is None:
            return None
        from security.approve_policy import forbidden_category

        category = forbidden_category(ctx)
        if category is not None:
            self._oob_note = {"policy_refused": category}
            return None
        self._approval_via = {"via": "policy", "policy": {
            "origin": row["origin"], "action": row["action"], "target_name": row.get("target_name")}}
        return True

    async def _recheck_after_accept(self, action: ActionType, params: Dict[str, Any],
                                    components: Dict[str, Any]) -> Optional[ActionResult]:
        """사람이 승인한 그 대상인가 — 승인 증표 실행 경로(_use_approval)와 같은 재확인. 직렬화 구간을 다시 잡은 뒤 부른다."""
        return (await self._recheck_target(action, params, components, "elicitation"))[0]

    async def _recheck_target(self, action: ActionType, params: Dict[str, Any], components: Dict[str, Any],
                              via: str) -> tuple:
        """직렬화 구간 안 재확인. 반환: (거부 ActionResult 또는 None, 지금 대상의 게이트 문맥 또는 None)."""
        from interface.handoff import DIGEST_KEYS, action_digest, normalize_components

        # 기다리는 동안 사람이 조작권을 가져갔으면 실행하지 않는다.
        refused = await self._refuse_before_validation(action, params, {})
        if refused is not None:
            return refused, None
        # WS-105: 기다리는 동안 새 공개 관찰이 이 id 를 빼면(또는 문서가 바뀌면) 실행하지 않는다 — 활성 id 재검사.
        refused = self._public_id_refusal(action, params)
        if refused is not None:
            return refused, None
        target = await self._gate_target(action, params)
        if isinstance(target, ActionResult):
            return target, None
        gate_ctx = self._gate_context(action, target)
        decision = self._hitl.evaluate(gate_ctx)
        now = self._approval_components(action, params, dict(decision.basis))
        if action_digest(now) != action_digest(components):
            before, after = normalize_components(components), normalize_components(now)
            diff = ", ".join(k for k in DIGEST_KEYS if before.get(k) != after.get(k)) or "내용"
            return self._oob_toctou(action, f"승인 뒤 바뀜: {diff}", via=via), None
        check = getattr(self._dispatcher, "approval_target_check", None)
        if check is None:
            fresh = {"fresh": False, "detail": "대상 확인 불가"}  # fail-closed
        else:
            try:
                fresh = await check(params)
            except Exception as exc:  # noqa: BLE001
                fresh = {"fresh": False, "detail": f"대상 확인 실패: {type(exc).__name__}"}
        if not fresh.get("fresh"):
            refused = self._oob_toctou(action, str(fresh.get("detail") or ""), via=via)
            if fresh.get("group_changed") is True:
                refused.reobserve_required = True  # WS-62 NB1: 묶음(달·행)이 바뀌었다
            return refused, None
        # B1: 이름·role·css 가 같아도 승인 요청 때 그 노드가 아니면(새 노드로 교체) 실행하지 않는다.
        same = await self._pinned_check(self._approval_pin, params)
        if not same.get("fresh"):
            return self._oob_toctou(action, str(same.get("detail") or ""), via=via), None
        return None, gate_ctx  # R3 B3: 정책 재판정은 이 (구간 안) 문맥으로

    async def _pin_approval_target(self, params: Dict[str, Any]) -> Any:
        """사람 승인을 요청하는 지금 대상 노드를 잡는다(B1). None = 요소 대상 아님(좌표·키 — 결속 대상 없음),
        False = 요소 대상인데 못 잡음(fail-closed), ActionResult = 누를 대상 없음(WS-111), 그 밖 = 잡은 노드(PinnedTarget)."""
        from actions.dispatcher import ActionDispatcher

        if ActionDispatcher.pin_key(params) is None:
            return None
        pin = getattr(self._dispatcher, "pin_target", None)
        if pin is None:
            return False
        try:
            got = await pin(params)
        except Exception as exc:  # noqa: BLE001
            logger.info("승인 대상 노드 확인 실패(%s)", type(exc).__name__)
            return False
        return self._selector_ended(got) or got.get("pin") or False

    async def _pinned_check(self, pin: Any, params: Dict[str, Any]) -> Dict[str, Any]:
        """실행 직전 지금 대상이 잡아 둔 그 노드인가. 요소 대상이 아니면 통과, 확인 수단·노드가 없으면 실패."""
        from actions.dispatcher import ActionDispatcher

        if ActionDispatcher.pin_key(params) is None:
            return {"fresh": True, "detail": ""}
        check = getattr(self._dispatcher, "pinned_target_check", None)
        if pin is None or check is None:
            return {"fresh": False, "detail": "승인 때 잡은 대상 노드 없음"}  # fail-closed
        try:
            return await check(pin, params)
        except Exception as exc:  # noqa: BLE001
            return {"fresh": False, "detail": f"대상 노드 확인 실패: {type(exc).__name__}"}

    async def _drop_approval_pin(self) -> None:
        """이번 호출의 잡은 노드를 놓는다(호출 끝·실행 안 함)."""
        pin, self._approval_pin = self._approval_pin, None
        await _release(self._dispatcher, pin)

    def _elicitation_toctou(self, action: ActionType, detail: str) -> ActionResult:
        return self._oob_toctou(action, detail)

    def _oob_toctou(self, action: ActionType, detail: str, via: str = "elicitation",
                    extra: Optional[Dict[str, Any]] = None) -> ActionResult:
        approval: Dict[str, Any] = {"via": via, "reason": "target_changed", "detail": detail}
        if extra and "policy_refused" in extra:
            approval["policy_refused"] = extra["policy_refused"]
        what = "승인한" if via == "elicitation" else "정책으로 연"
        return self._error_result(
            action,
            ErrorCode.TOCTOU_MISMATCH,
            f"{what} 대상이 바뀌어 실행하지 않았습니다(" + detail + "). 다시 관찰한 뒤 호출하세요 — "
            "다시 승인을 묻습니다.",
            data={"approval": approval},
        )

    def _attach_oob_note(self, result: ActionResult) -> ActionResult:
        """기존 경로(차단) 결과에 이번 호출의 정책 거부 범주·elicitation 응답을 덧붙인다."""
        note, self._oob_note = self._oob_note, None
        if not note:
            return result
        if "policy_refused" in note:
            approval = result.data.get("approval")
            approval = dict(approval) if isinstance(approval, dict) else {}
            approval["policy_refused"] = note["policy_refused"]
            result.data["approval"] = approval
        if "elicitation" in note:
            result.data["elicitation"] = note["elicitation"]
            if note["elicitation"]["answer"] == "declined":
                result.error_message = ("사람이 승인 요청을 거절했습니다 — 같은 동작을 다시 요청하지 말고 사용자에게 "
                                        "확인하세요. " + (result.error_message or ""))
        return result

    def _attach_via_outcome(self, via: Dict[str, Any], result: ActionResult) -> None:
        """정책·elicitation 으로 실행한 결과에 data.approval(via·outcome). 불확실하면 재시도 금지."""
        from interface.server_hitl import _UNCERTAIN_CODES

        unknown = (not result.success) and result.error_code in _UNCERTAIN_CODES
        info = dict(via)
        info["outcome"] = "outcome_unknown" if unknown else ("succeeded" if result.success else "failed")
        if unknown:
            result.retry_safe = False
            info["note"] = ("실행 결과가 불확실합니다(이미 실행됐을 수 있음). 자동으로 다시 시도하지 말고 "
                            "화면을 관찰해 확인하세요.")
        result.data["approval"] = info
