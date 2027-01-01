"""BrowserMCPServer 의 HITL 승인 게이트·승인 증표 사용·대상 판정(WS-29·30·31·39).

WS-48: interface/mcp_server.py 에서 동작 무변경으로 옮겼다. 이름은 mcp_server 가 재수출한다.
"""

from __future__ import annotations

from typing import Any, Dict, Optional

from contracts import ActionResult, ActionType, ErrorCode
from interface.server_common import _iso


def pre_approve_hint(action: ActionType, element_name: str) -> str:
    """`--pre-approve` 에 그대로 넣으면 이 액션을 여는 값 (HITLGate._is_pre_approved 형식).

    요소 이름이 없으면(업·다운로드, press_key 등) 이름 매칭이 불가능하므로 `<action>:*`.
    """
    name = (element_name or "").strip()
    return f"{action.value}:{name}" if name else f"{action.value}:*"


def _signals_of(info: Any) -> tuple:
    """페이지에서 읽은 대상 정보의 문맥 신호 [[원천, 텍스트], …] → 게이트 입력 튜플 (WS-31)."""
    if not isinstance(info, dict):
        return ()
    out = []
    for item in info.get("signals") or ():
        if isinstance(item, (list, tuple)) and len(item) == 2:
            out.append((str(item[0]), str(item[1])))
    return tuple(out)


def blocked_hint_text(hint: str, approval_id: str = "") -> str:
    """무인 차단 메시지 끝에 붙는 사람(운영자)용 해결 경로."""
    text = ""
    if approval_id:
        text += approve_hint_text(approval_id)
    return text + (
        f" — 이 액션을 허용하려면 서버를 `--pre-approve \"{hint}\"` 으로 다시 띄우거나"
        " `--mode interactive` 를 쓰세요. 사용자에게 이 안내를 전하고 멈추세요."
    )


def approve_hint_text(approval_id: str) -> str:
    """승인 증표 해결 경로 (WS-29): 사람만 승인할 수 있다 — 에이전트에게 승인 도구는 없다."""
    return (
        f" — 사람에게 `agent-browser approve {approval_id}` 실행을 요청하세요"
        f"(승인 뒤 같은 인자에 approval_id 를 더해 다시 호출, browser_approval_wait 로 대기)"
    )


#: Chromium 실측(WS-30 R1, 제출 버튼 있는 폼): 포커스된 <input type=…> 에서 Enter 가 폼을 제출하는 type.
#: text/search/email/number/password/tel/url/date/time/datetime-local/month/week/checkbox/radio/range
#: + 버튼형 submit/image. 제출 안 함: color/file/button/reset(reset 은 폼을 비운다 — 제출은 아님).
#: type 속성이 없거나 모르는 값이면 브라우저는 text 로 다룬다 → el.type 은 'text' 로 읽힌다.
_ENTER_SUBMITS_INPUT_TYPES = frozenset({
    "text", "search", "email", "number", "password", "tel", "url",
    "date", "time", "datetime-local", "month", "week",
    "checkbox", "radio", "range", "submit", "image",
})


#: 키로 누르면 그 요소를 클릭하는 input type(이름 게이트 대상).
_BUTTON_INPUT_TYPES = frozenset({"submit", "button", "reset", "image"})


# -- WS-88 (#248): Enter-on-field 판정 — press_key Enter·type_text(press_enter)·type_text 개행이 같이 쓴다 ---------------

#: B2: 민감 칸 autocomplete 토큰(cc-* 는 접두로 따로 본다).
_ENTER_SENSITIVE_AUTOCOMPLETE = frozenset({"one-time-code", "current-password", "new-password"})
#: B2: 이 경로 한정 민감 칸 이름 낱말(한글 — 부분 문자열, 정규화 뒤). 기존 HIGH/MEDIUM 키워드 표는 바꾸지 않는다.
_ENTER_SENSITIVE_WORDS = ("카드번호", "카드 번호", "인증번호", "인증 번호", "비밀번호", "패스워드", "로그인", "보안코드",
                          "보안 코드", "주민등록번호", "계좌번호", "계좌 번호", "일회용 비밀", "아이디")
#: '아이디어' 는 아이디가 아니다.
_ENTER_SENSITIVE_EXCEPT = ("아이디어",)
#: B2: 영문 식별자·이름 토큰(class_tokens 로 나눈 낱말) — 한 낱말과 두 낱말 이음.
_ENTER_SENSITIVE_TOKENS = frozenset({
    "password", "passwd", "pwd", "pw", "passcode", "otp", "cvc", "cvv", "csc", "login", "signin", "logon",
    "username", "userid", "cardnumber", "cardnum", "ccnum", "creditcard",
})
_ENTER_SENSITIVE_PAIRS = frozenset({
    ("card", "number"), ("card", "no"), ("security", "code"), ("verification", "code"), ("sign", "in"),
    ("log", "in"), ("one", "time"), ("user", "name"), ("user", "id"), ("credit", "card"),
})
#: 판정 보조 사실(키워드 매칭 안 함)과 제출 목적지 원천 — 기본 제출 버튼·항목 신호에서는 빼고 게이트가 따로 싣는다.
_ENTER_SKIP_SOURCES = frozenset({"nav_link", "form_method", "role", "tab_context", "edit_context",
                                 "form_action", "formaction"})
#: GET 예외를 줄 수 있는 폼 컨트롤 수 상한(판독기 _ENTER_FACTS_JS 의 200 과 같다 — 넘으면 다 보지 못했다).
_ENTER_CONTROLS_CAP = 200
#: 칸에서 Enter 의 효과가 '그 칸 안'인 요소(제출 아님 — 이름·문맥 신호로 판정). 그 밖(body·div 등)은 기존 표 그대로.
_ENTER_FIELD_ROLES = frozenset({"combobox", "searchbox", "textbox", "spinbutton"})


def _as_dict(value: Any) -> Dict[str, Any]:
    return value if isinstance(value, dict) else {}


def _enter_words_hit(text: str) -> bool:
    from security.hitl import class_tokens, normalize_gate_text

    norm = normalize_gate_text(text)
    if norm:
        for word in _ENTER_SENSITIVE_WORDS:
            idx = norm.find(word)
            while idx != -1:
                if not any(norm.startswith(ex, idx) for ex in _ENTER_SENSITIVE_EXCEPT):
                    return True
                idx = norm.find(word, idx + 1)
    tokens = class_tokens(text)
    if any(t in _ENTER_SENSITIVE_TOKENS for t in tokens):
        return True
    return any((a, b) in _ENTER_SENSITIVE_PAIRS for a, b in zip(tokens, tokens[1:]))


def _enter_autocomplete_hit(value: Any) -> bool:
    for token in str(value or "").lower().split():
        if token.startswith("cc-") or token in _ENTER_SENSITIVE_AUTOCOMPLETE:
            return True
    return False


def _enter_sensitive(info: Dict[str, Any]) -> str:
    """B2: 대상 칸(또는 그 칸이 속한 폼의 컨트롤)이 민감 칸인가 — 근거('password'·'autocomplete'·'field_name') 또는 ''.

    type=password, autocomplete(cc-*·one-time-code·current-password·new-password), 칸 이름 낱말(이 경로 한정 상수 — 접근성
    이름·aria·title·placeholder 는 이름에, id·name·class 는 식별자 토큰으로). 폼 컨트롤은 type·autocomplete·name·id 만 본다.
    """
    enter = _as_dict(info.get("enter"))
    if enter.get("concealed") is True:
        # R1 (검증 B3): 격리 world 가림 표식 — 이 칸에 SecretStore 값·민감 입력을 쳤다(press_key Enter 도 type_text 의
        # _CONCEAL_KEY·SecretStore 키 판정과 같은 결론).
        return "secret_value"
    if str(info.get("type") or "").lower() == "password":
        return "password"
    if _enter_autocomplete_hit(enter.get("autocomplete")):
        return "autocomplete"
    texts = [str(info.get("name") or "")]
    for src, text in _signals_of(info):
        if src in ("aria", "title", "id", "name_attr", "class", "testid"):
            texts.append(text)
    if any(_enter_words_hit(t) for t in texts if t):
        return "field_name"
    for ctl in _as_dict(enter.get("form")).get("controls") or ():
        if not isinstance(ctl, dict):
            continue
        if str(ctl.get("type") or "").lower() == "password":
            return "password"
        if _enter_autocomplete_hit(ctl.get("autocomplete")):
            return "autocomplete"
        if _enter_words_hit(str(ctl.get("name_attr") or "")) or _enter_words_hit(str(ctl.get("id") or "")):
            return "field_name"
    return ""


def _enter_plain_signals(signals: Any) -> tuple:
    """판정 보조 사실·제출 목적지·보이는 글자(칸의 내용 — 사용자 입력)를 뺀 신호."""
    return tuple(s for s in _signals_of({"signals": signals}) if s[0] not in _ENTER_SKIP_SOURCES and s[0] != "text")


def _enter_get_form(info: Dict[str, Any]) -> Optional[tuple]:
    """B1: '검색형 제출'(명시 GET) 예외 — 줄 수 있으면 (판정 신호, 근거 부가정보), 아니면 None(폼 제출 HIGH).

    조건: 폼 method 속성이 명시적으로 'get', 기본 제출 버튼 formmethod 가 없거나 'get', 폼 안 iframe·frame·object·embed 0개,
    컨트롤을 다 읽음(상한 이하). 신호: 제출 목적지(formaction > form action — 쿼리까지, form_method 신호 없음 = path_only 아님),
    기본 제출 버튼 이름·신호, 모든 컨트롤의 name·id·고정 value(hidden 포함 — 한글 값은 문자열, 그 밖은 식별자 토큰).
    """
    enter = _as_dict(info.get("enter"))
    form = enter.get("form")
    if not isinstance(form, dict) or form.get("method_attr") != "get":
        return None
    if form.get("frames") != 0:
        return None
    if form.get("submitter_undetermined") is not False:
        return None  # R1 (검증 B1): 기본 제출자(HTML 규칙 — image·form= 바깥 포함)를 정하지 못함 = 폼 제출
    controls = form.get("controls")
    total = form.get("controls_total")
    if not isinstance(controls, list) or not isinstance(total, int) or total > _ENTER_CONTROLS_CAP \
            or len(controls) != total:
        return None
    submitter = form.get("submitter") if isinstance(form.get("submitter"), dict) else None
    if submitter is not None and submitter.get("formmethod") not in (None, "get"):
        return None
    out: list = []
    action = form.get("action_attr")
    if submitter is not None and submitter.get("formaction") is not None:
        action = submitter.get("formaction")
    if action:
        out.append(("form_action", str(action)))
    if submitter is not None:
        if submitter.get("name"):
            out.append(("detail", str(submitter["name"])))
        out.extend(_enter_plain_signals(submitter.get("signals")))
    for ctl in controls:
        if not isinstance(ctl, dict):
            return None
        for key, src in (("name_attr", "name_attr"), ("id", "id")):
            if ctl.get(key):
                out.append((src, str(ctl[key])))
        value = ctl.get("value")
        if value:
            value = str(value)
            out.append(("value" if any("\uac00" <= ch <= "\ud7a3" for ch in value) else "name_attr", value))
    extra: Dict[str, Any] = {"enter_target": "form_get"}
    origin, doc = str(form.get("action_origin") or ""), str(form.get("doc_origin") or "")
    if origin and doc and origin != doc:
        extra["enter_action_origin"] = origin  # NN8: 입력값이 다른 출처로 간다 — 목적지를 보인다
    return tuple(out), extra


def _enter_field_verdict(info: Dict[str, Any], get_ok: bool) -> tuple:
    """WS-88 (#248 B3): 입력칸에서 Enter → (폼 제출, 대상 이름, 판정 불가 사유, 문맥 신호, 근거 부가정보).

    한 함수를 press_key Enter·type_text(press_enter)·type_text 개행이 같이 쓴다. get_ok: 명시 GET 예외를 줄 수 있는가
    (격리 world 판독이 있을 때만 — 낮춤은 격리 확인 필수, NN9). 규칙:
    * 민감 칸(B2) → 항상 폼 제출(HIGH).
    * 폼 안 암묵 제출 칸(_ENTER_SUBMITS_INPUT_TYPES, 버튼형 제외) → 폼 제출(HIGH). 명시 GET 예외(B1)면 제출 아님 —
      칸·목적지·기본 버튼·컨트롤 신호로 키워드 판정.
    * 버튼·링크·폼 안 select·알 수 없는 요소 → 기존 표(_focus_verdict) 그대로.
    * 그 밖의 입력칸(폼 밖 input·textarea·contenteditable·combobox 등) → 제출 아님, 칸 이름·문맥 신호(+ activedescendant
      항목 이름·신호, NN2)로 판정. 칸의 보이는 글자(입력 내용)는 보지 않는다.
    """
    if info.get("opaque"):
        return False, "", "포커스가 다른 출처 프레임 안에 있음", (), {}
    tag = str(info.get("tag") or "")
    itype = str(info.get("type") or "")
    in_form = bool(info.get("in_form"))
    name = str(info.get("name") or "")
    roles = {s[1].strip().lower() for s in _signals_of(info) if s[0] == "role"}
    field = (tag == "TEXTAREA" or bool(info.get("editable")) or (tag == "INPUT" and itype not in _BUTTON_INPUT_TYPES)
             or bool(roles & _ENTER_FIELD_ROLES))
    sensitive = _enter_sensitive(info) if field else ""
    if sensitive:
        return True, "", "", (), {"enter_target": "sensitive_field", "sensitive": sensitive}
    if in_form and tag == "INPUT" and itype in _ENTER_SUBMITS_INPUT_TYPES and itype not in _BUTTON_INPUT_TYPES:
        got = _enter_get_form(info) if get_ok else None
        if got is None:
            return True, "", "", (), {}  # 폼 제출 — 근거는 기존 source=form_submit 그대로(봉투 불변)
        signals, extra = got
        return False, name, "", _enter_plain_signals(info.get("signals")) + signals, extra
    base = _focus_verdict("enter", info)
    if base[0] or base[1] or base[2] or not field:
        return base + ({},)
    signals = _enter_plain_signals(info.get("signals"))
    enter = _as_dict(info.get("enter"))
    option = enter.get("active_option") if isinstance(enter.get("active_option"), dict) else None
    if option is not None:
        if option.get("name"):
            signals = signals + (("detail", str(option["name"])),)
        signals = signals + _enter_plain_signals(option.get("signals"))
    return False, name, "", signals, {"enter_target": "field" if in_form else "no_form"}


def _secret_text(params: Dict[str, Any], store: Any) -> bool:
    """B2: 입력값이 SecretStore 키 문구(SECRET_KEY_PATTERN)이고 그 키가 실제로 풀리는가 — 자격증명 + Enter = 로그인 제출.

    저장소가 없으면 디스패처도 바꾸지 않으므로 비밀이 아니다. 저장소를 묻지 못하면(예외) 비밀로 본다(fail-closed)."""
    from security.secrets import KEY_PATTERN

    text = params.get("text")
    if not isinstance(text, str) or not KEY_PATTERN.match(text) or store is None:
        return False
    try:
        return bool(store.resolve(text).resolved)
    except Exception:  # noqa: BLE001 — 의도된 fail-closed
        return True


def _gate_rank(action: ActionType, domain: str, name: str, submits_form: bool, unresolved: str,
               signals: tuple) -> tuple:
    """한 판정 결과의 위험 순위 (WS-67). 판정 불가 > 폼 제출 > 신호(키워드) > 없음.

    격리 world 판정과 페이지 world 판정을 **각각** 기존 `assess_risk` 로 분류한 뒤 이 순위로 높은
    쪽을 고른다(필드 단위 OR 아님). (등급, 근거 범주) 튜플 — 같으면 기존 판정을 쓴다.
    """
    from security import ActionContext, RiskLevel
    from security.hitl import assess_risk

    assessed = assess_risk(ActionContext(
        action=action, element_name=name, domain=domain, submits_form=submits_form,
        unresolved_target=unresolved, signals=signals,
    ))
    level = {RiskLevel.LOW: 0, RiskLevel.MEDIUM: 1, RiskLevel.HIGH: 2}[assessed.risk]
    source = assessed.basis.get("source")
    if source == "unresolved":
        category = 3
    elif source == "form_submit":
        category = 2
    elif assessed.basis.get("matched_keyword"):
        category = 1
    else:
        category = 0
    return level, category


async def _isolated(reader: Any, *args: Any) -> Optional[Dict[str, Any]]:
    """격리 world 판정 호출 (WS-67). 판정기가 없거나 실패하면 None — 기존 판정만 쓴다(강화만)."""
    if reader is None:
        return None
    try:
        out = await reader(*args)
    except Exception:  # noqa: BLE001 — 의도된 fail-safe: 격리 판정 실패 = 지금 동작 그대로
        return None
    return out if isinstance(out, dict) else None


def _focus_verdict(kind: str, info: Dict[str, Any]) -> tuple:
    """포커스 요소 정보 → (폼 제출, 대상 이름, 판정 불가 사유, 문맥 신호) (WS-30 R1, WS-67 에서 분리)."""
    tag = str(info.get("tag") or "")
    itype = str(info.get("type") or "")
    in_form = bool(info.get("in_form"))
    name = str(info.get("name") or "")
    # WS-31: 키가 그 요소를 **누르는** 경우에만 문맥 신호를 본다(클릭과 같은 판정).
    signals = _signals_of(info)
    if kind == "enter":
        if in_form and tag == "INPUT" and itype in _ENTER_SUBMITS_INPUT_TYPES:
            # 한 줄 입력칸·체크박스 등에서 Enter = 암묵적 폼 제출(버튼형이면 그 버튼 이름도).
            return True, name if itype in _BUTTON_INPUT_TYPES else "", "", ()
        if in_form and tag == "SELECT":
            return True, "", "", ()
    if in_form and (
        (tag == "BUTTON" and itype in ("", "submit"))
        or (tag == "INPUT" and itype in ("submit", "image"))
    ):
        # 폼 안 제출 버튼을 키로 누름 = 폼 제출(이름이 '다음' 이어도).
        return True, name, "", signals
    if tag in ("BUTTON", "A", "SUMMARY") or (tag == "INPUT" and itype in _BUTTON_INPUT_TYPES):
        # 포커스된 버튼·링크에서 Enter/Space = 그 요소 클릭 — 이름·문맥 게이트를 탄다.
        return False, name, "", signals
    if info.get("unknown_tag") and info.get("inside_form"):
        # 폼 안 사용자 정의 요소(폼 연계 요소일 수 있음) — 키 동작을 확정할 수 없다.
        return False, name, f"폼 안의 알 수 없는 요소({tag.lower()})에 포커스", ()
    return False, "", "", ()


def _point_verdict(target: Dict[str, Any]) -> tuple:
    """좌표 대상 해석 결과({name, info}) → (이름, 신호, 판정 불가 사유, 근거 부가정보) (WS-31)."""
    info = target.get("info") or {}
    extra = {
        "coordinate_target": "interactive" if info.get("interactive") else "non_interactive",
        "tag": str(info.get("tag") or ""),
    }
    unresolved = ""
    if not info.get("interactive") and info.get("inside_form"):
        unresolved = "좌표가 폼 안의 비상호작용 요소 위(무엇이 일어날지 판정 불가)"
    return str(target.get("name") or ""), _signals_of(info), unresolved, extra


#: 승인 증표로 실행했는데 결과가 이 코드면 실행 여부가 불확실하다(outcome_unknown, 재시도 금지).
_UNCERTAIN_CODES = frozenset({
    ErrorCode.TIMEOUT, ErrorCode.PAGE_CRASHED, ErrorCode.NAVIGATE_TIMEOUT,
})


class HitlMixin:
    """BrowserMCPServer 의 HITL 승인 게이트·승인 증표 사용·대상 판정(WS-29·30·31·39) (WS-48 믹스인 — 상태는 BrowserMCPServer.__init__)."""

    #: WS-56 R1 B1: 증표별로 잡아 둔 대상 노드 장부 상한(서버 메모리 — 넘치면 오래된 것부터 놓는다).
    #: (클래스 속성 — WS-48 분리 모듈의 함수는 mcp_server 전역으로 돌아 모듈 전역을 새로 둘 수 없다.)
    _PIN_BOOK_CAP = 32
    #: WS-85 (#211, WS-86 리뷰 B1): 위험을 낮추는 문맥 예외(탭·편집)의 META 원천 — 격리 world 판독이 확인할 때만 쓴다.
    _CONTEXT_SOURCES = frozenset({"tab_context", "edit_context"})
    #: WS-85 (#163, 리뷰 B2): 판독할 수 있어야 하는 대상인데 격리 world 판독이 실패했다(페이지 판정 < HIGH 면 승인 경로).
    ISOLATED_UNRESOLVED = "격리 판정 불가"

    @classmethod
    def _context_signals(cls, signals: tuple) -> tuple:
        return tuple(s for s in signals if s[0] in cls._CONTEXT_SOURCES)

    @classmethod
    def _without_context(cls, signals: tuple) -> tuple:
        return tuple(s for s in signals if s[0] not in cls._CONTEXT_SOURCES)

    @classmethod
    def _with_isolated_context(cls, info: Any, isolated_info: Any) -> Any:
        """페이지 world 판독 정보의 문맥 예외 사실을 버리고 격리 world 판독의 것으로 바꾼 사본(WS-85 #211 B1). 격리 판독이
        없으면 예외 없음(강화만). info 가 dict 가 아니면 그대로."""
        if not isinstance(info, dict):
            return info
        out = dict(info)
        iso = _signals_of(isolated_info) if isinstance(isolated_info, dict) else ()
        out["signals"] = [list(s) for s in cls._without_context(_signals_of(info)) + cls._context_signals(iso)]
        return out

    def _current_origin(self) -> str:
        from urllib.parse import urlsplit

        ctx = getattr(self._dispatcher, "ctx", None)
        page = getattr(ctx, "root_page", None) or getattr(ctx, "page", None) or self._page
        try:
            parts = urlsplit(getattr(page, "url", "") or "")
            return f"{parts.scheme}://{parts.netloc}".lower() if parts.scheme else ""
        except ValueError:
            return ""

    def _attach_approval_outcome(self, approval_id: str, result: ActionResult) -> None:
        """승인 증표로 실행한 결과에 outcome 을 붙인다. 불확실하면 outcome_unknown(자동 재시도 금지)."""
        unknown = (not result.success) and result.error_code in _UNCERTAIN_CODES
        outcome = "outcome_unknown" if unknown else ("succeeded" if result.success else "failed")
        self.hub.set_outcome(approval_id, outcome)
        info: Dict[str, Any] = {"approval_id": approval_id, "status": "used", "outcome": outcome}
        if unknown:
            result.retry_safe = False
            info["note"] = ("실행 결과가 불확실합니다(이미 실행됐을 수 있음). 자동으로 다시 시도하지 말고 "
                            "화면을 관찰해 확인하세요. 이 증표는 다시 쓸 수 없습니다.")
        result.data["approval"] = info

    def _approval_components(self, action: ActionType, params: Dict[str, Any],
                             basis: Dict[str, Any]) -> Dict[str, Any]:
        return {
            "action": action.value,
            "params": params,
            "gate_basis": basis,
            "tab_id": self._core.active_tab_id if self._core else "",
            "origin": self._current_origin(),
            "snapshot_epoch": self._engine.epoch if self._engine else 0,
        }

    async def _use_approval(self, approval_id: str, action: ActionType, params: Dict[str, Any],
                            components: Dict[str, Any]) -> Any:
        """승인 증표 사용(WS-29 R1 NB-1). True = 통과(증표 소모, 이번 호출은 치유 끔),
        ActionResult = 대상이 승인 때와 달라 거부(증표는 승인 상태로 남음), dict = 증표 거부 사유.

        digest(대상 이름·문맥 근거·탭·origin·epoch 재계산)가 같아야 하고, element_id 대상이 관찰 때 그
        요소 그대로(연결·role·이름)여야 한다 — 같은 이름의 다른 버튼으로 바뀌었으면 누르지 않는다.
        """
        ok, why, reason_code = self.hub.check_approval(approval_id, components)
        if not ok:
            changed = (await self._found_point_fresh({"fresh": True}) if reason_code in ("target_changed", "mismatch")
                       else {"fresh": True})
            if not changed["fresh"]:  # WS-109: 승인 근거가 어긋난 까닭이 찾은 화면이 바뀐 것 — 새 승인이 아니라 재관찰
                return self._target_changed(action, approval_id, changed)
            return {"approval_id": approval_id, "reason": why, "reason_code": reason_code}
        # WS-56 R2 B4 → R4: 재확인~실제 입력~효과 판정은 _call_tool 이 쥔 작업 공간 직렬화 구간 안(다른 호출과 겹치지 않음).
        check = getattr(self._dispatcher, "approval_target_check", None)
        if check is None:
            target = {"fresh": False, "detail": "대상 확인 불가"}  # fail-closed
        else:
            try:
                target = await check(params)
            except Exception as exc:  # noqa: BLE001
                target = {"fresh": False, "detail": f"대상 확인 실패: {type(exc).__name__}"}
        if target.get("fresh"):
            # WS-56 R1 B1: 이름·role·css 가 같아도 증표 발급(승인 요청) 때 잡은 그 노드여야 한다.
            target = await self._pinned_check(self._approval_pins().get(approval_id), params)
        if target.get("fresh"):
            target = await self._found_point_fresh(target)  # WS-109: 증표를 쓰기 전에 화면도 그때 그 화면인가
        if not target.get("fresh"):
            return self._target_changed(action, approval_id, target)
        ok, why = self.hub.consume_approval(approval_id, components)
        if not ok:  # 그사이 다른 호출이 썼다
            return {"approval_id": approval_id, "reason": why, "reason_code": "used"}
        self._used_approval = approval_id
        # 증표는 한 번 쓴다 — 잡은 노드는 이번 호출의 실행 대상으로 넘기고(디스패처가 그 노드에만) 장부에서 뺀다.
        self._approval_pin = self._approval_pins().pop(approval_id, None)
        return True

    def _target_changed(self, action: ActionType, approval_id: str, target: Dict[str, Any]) -> ActionResult:
        """승인한 대상이 승인 때와 다름 — 거부 결과(증표는 쓰지 않는다)."""
        refused = self._error_result(
            action,
            ErrorCode.TOCTOU_MISMATCH,
            "승인한 대상이 바뀌어 실행하지 않았습니다(" + str(target.get("detail") or "") + "). "
            "다시 관찰하세요 — 같은 대상이면 이 승인으로 다시 호출할 수 있고, 다르면 새 승인이 필요합니다.",
            data={"approval": {"approval_id": approval_id, "status": "approved",
                               "reason": "target_changed",
                               "detail": str(target.get("detail") or "")}},
        )
        if target.get("group_changed") is True or self._found_point_label():
            # WS-62 NB1: 묶음(달·행)이 바뀌었다 — 재관찰해야 고를 수 있다. WS-109: 찾은 좌표도 화면을 다시 봐야 한다.
            refused.reobserve_required = True
        return refused

    def _approval_pins(self) -> Dict[str, Any]:
        """승인 증표 id → 발급(승인 요청) 때 잡은 대상 노드(WS-56 R1 B1). 서버 메모리, 지연 생성."""
        return self.__dict__.setdefault("_approval_pin_book", {})

    async def _pin_for_token(self, approval_id: str, pinned: Any) -> None:
        """증표 발급 때 잡은 대상 노드를 적어 둔다. 못 잡았으면 장부에 없음 → 사용 때 대상 바뀜으로 거부(fail-closed)."""
        from interface.server_elicit import _release

        if not pinned:
            return
        book = self._approval_pins()
        book[approval_id] = pinned
        while len(book) > self._PIN_BOOK_CAP:  # 오래된 것부터 놓는다(증표 상한과 같은 취지)
            oldest = next(iter(book))
            await _release(self._dispatcher, book.pop(oldest))

    async def _check_hitl(
        self, action: ActionType, params: Dict[str, Any], approval_id: Any = None
    ) -> Optional[ActionResult]:
        """고위험 액션 승인 게이트. 차단 시 ActionResult를 반환한다."""
        target = await self._gate_target(action, params)
        if isinstance(target, ActionResult):
            return target
        element_name, selector, submits_form, unresolved, signals, basis_extra, report_basis = target
        # WS-88 (#248 B4): 입력 전 판정의 위험 순위 — Enter 직전 재판정(_enter_recheck)이 이보다 높으면 Enter 를 보내지 않는다.
        self._enter_gate_rank = _gate_rank(action, self._current_domain(), element_name, submits_form, unresolved, signals)

        gate_ctx = self._gate_context(action, target)
        decision = self._hitl.evaluate(gate_ctx)
        if decision.allowed:
            moved = self._selector_moved()
            if moved is not None:
                return moved  # WS-111: 문서가 바뀌는 중에 0개를 봤다 — 그 뒤 나타난 노드는 판정한 적이 없다
            if approval_id:
                refused = self._found_point_retry(action, str(approval_id))  # WS-109: 증표가 다른 찾기의 것이면 저위험이어도 거부
                if refused is not None:
                    return refused
            if report_basis:
                self._pending_gate_basis = dict(decision.basis)
            return None

        # WS-56: approval_id 없는 호출은 먼저 대역 밖 승인 — 사람 CLI 정책, 그다음 클라이언트 elicitation(사람 버튼).
        # 둘 다 아니면(거절·시간 초과·미지원) 아래 기존 경로 그대로.
        self._oob_note = None
        if not approval_id:
            oob = await self._out_of_band(action, params, decision, gate_ctx, report_basis)
            if oob is True:
                return None
            if isinstance(oob, ActionResult):
                return oob

        # WS-29: 승인 증표 — 사람이 대역 밖(`agent-browser approve` + 창의 확인 코드)에서 승인한
        # 바로 그 행동만 통과. R1: 사람이 볼 창이 없으면(headless) 증표를 발급하지 않는다 —
        # 확인 코드를 띄울 곳이 없어 사람만 승인할 수 있다는 보장이 없다.
        ap: Any = None
        approval: Optional[Dict[str, Any]] = None
        if self._human_can_see():
            issued = await self._approval_or_pass(action, params, approval_id, decision, report_basis,
                                                  element_name, selector)
            if issued is None or isinstance(issued, ActionResult):
                return issued
            ap, approval, rejected = issued
        else:
            rejected = None
        return self._attach_oob_note(
            self._hitl_blocked_result(action, decision, element_name, ap, approval, rejected))

    # -- WS-85 R1 (검증 B2·B3): 게이트 판정 문서·노드와 실제 입력의 묶음 ---------------------------------------

    async def _gate_fence_begin(self, action: ActionType, params: Dict[str, Any]) -> None:
        """이 호출의 게이트 판정 문서를 잡는다(디스패처 begin_gate_fence). 못 걸면 묶음 없이(지금 동작).

        press_key 는 게이트가 포커스를 판정하는 키(Enter·Space — key_kind)만 — 글자 키는 판정하지 않으므로 묶을 것이 없고, 키 전
        왕복을 늘리지 않는다(WS-78 R3)."""
        from actions.dispatcher import GATE_FENCED_ACTIONS, key_kind

        begin = getattr(self._dispatcher, "begin_gate_fence", None)
        if begin is None or action not in GATE_FENCED_ACTIONS:
            return
        if action is ActionType.PRESS_KEY and not key_kind(str(params.get("key", ""))):
            return
        if action is ActionType.TYPE_TEXT and not self._dispatcher._fence_binds(action, params):
            # 줄바꿈·press_enter 없는 입력은 게이트가 페이지에서 판정한 것이 없다: 묶을 것이 없고 평범한 입력에 왕복을 더하지
            # 않는다. WS-88 (#248 B5): press_enter 는 게이트가 그 칸을 판정하므로 묶는다.
            return
        self._enter_gate_rank = None
        try:
            await begin(self._gate_recheck)
        except Exception:  # noqa: BLE001 — 가짜 페이지·닫힌 탭: 묶음 없이
            self._gate_fence_end()
            return
        arm = getattr(self._dispatcher, "arm_enter_check", None)
        if arm is not None and action is ActionType.TYPE_TEXT:
            arm(self._enter_recheck)  # WS-88 (#248 B4): Enter 직전 같은 칸 재판정

    def _gate_fence_end(self) -> None:
        end = getattr(self._dispatcher, "end_gate_fence", None)
        if end is not None:
            end()

    def _note_gate_node(self, key: tuple, iso: Any, judged: bool) -> None:
        """게이트가 격리 world 로 판정한 노드를 디스패처 묶음에 적는다 — 두 판독이 그 노드를 읽지 못했으면 None."""
        note = getattr(self._dispatcher, "note_gate_node", None)
        if note is None:
            return
        info_ok = judged and isinstance(iso, dict) and isinstance(iso.get("info"), dict)
        note(key, iso.get("node") if info_ok else None)

    async def _gate_recheck(self, action: ActionType, params: Dict[str, Any]) -> bool:
        """실행 직전 입력 노드가 게이트가 판정한 노드가 아닐 때(판정 때 없음·같은 css 복제·치유) 그 대상을 같은 판정으로
        다시 본다(페이지·격리 판독, 판정 노드를 다시 적음). 허용이면 True — 아니면 디스패처가 실행하지 않는다."""
        target = await self._gate_target(action, params)
        if isinstance(target, ActionResult) or self._selector_moved() is not None:
            return False
        return bool(self._hitl.evaluate(self._gate_context(action, target)).allowed)

    def _selector_ended(self, read: Any) -> Optional[ActionResult]:
        """WS-111 (#338): selector 판독이 '누를 대상 없음'(0개·문법 오류)이면 그 결과 — 게이트는 허용·승인 요청·증표 소비보다
        먼저 이 호출을 끝낸다. 문서가 바뀌는 중에 본 0 은 이 호출에 적어 두고(_selector_moved) 기존 판정으로 보낸다."""
        if not isinstance(read, dict):
            return None
        if isinstance(read.get("moved"), ActionResult):
            self._call_state()["selector_moved"] = read["moved"]
        absent = read.get("absent")
        return absent if isinstance(absent, ActionResult) else None

    def _selector_moved(self) -> Optional[ActionResult]:
        return self._call_state().get("selector_moved")

    async def _enter_recheck(self, action: ActionType, params: Dict[str, Any]) -> bool:
        """WS-88 (#248 B4): 입력 뒤 Enter 직전 같은 칸을 같은 판정(페이지·격리 world, 판정 노드를 다시 적음)으로 다시 본다. 위험
        순위가 입력 전 게이트 판정 이하면 True — 올라갔으면 디스패처가 Enter 를 보내지 않는다(typed_without_enter)."""
        stored = self.__dict__.get("_enter_gate_rank")
        target = await self._gate_target(action, params)
        if stored is None or isinstance(target, ActionResult):
            return False
        element_name, _selector, submits_form, unresolved, signals = target[:5]
        return _gate_rank(action, self._current_domain(), element_name, submits_form, unresolved, signals) <= stored

    def _gate_context(self, action: ActionType, target: tuple) -> Any:
        """_gate_target 해석 결과 → 게이트 판정 입력(ActionContext)."""
        from security import ActionContext

        element_name, selector, submits_form, unresolved, signals, basis_extra, _report = target
        return ActionContext(
            action=action,
            element_name=element_name,
            selector=selector,
            domain=self._current_domain(),
            submits_form=submits_form,
            unresolved_target=unresolved,
            signals=signals,
            basis_extra=basis_extra,
            **self._found_point_risk(),
        )

    async def _gate_target(self, action: ActionType, params: Dict[str, Any]) -> Any:
        """게이트가 판정할 대상 해석. 반환: (이름, selector, 폼 제출, 판정 불가 사유, 문맥 신호,
        근거 부가정보, 통과해도 근거를 싣는가) 튜플 또는 모호한 selector(WS-39)·누를 대상 없음(WS-111) 거부 ActionResult."""
        element_name = ""
        element_id = params.get("element_id")
        if element_id and self._engine is not None:
            handle = self._engine.get_handle(element_id)
            if handle is not None:
                element_name = handle.name

        submits_form = False
        unresolved = ""
        selector = params.get("selector", "") or ""
        dispatcher = self._dispatcher
        #: WS-31: 이름 밖 문맥 신호(보이는 텍스트·aria·alt·목적지·식별자·의사요소)와 근거 부가정보.
        signals: tuple = ()
        basis_extra: Dict[str, Any] = {}
        #: 통과해도 결과에 gate_basis 를 싣는가(좌표 클릭 — 어떤 요소로 판정했는지 알린다).
        report_basis = False
        if action is ActionType.CLICK and element_id:
            if dispatcher is None:
                unresolved = "대상을 읽을 수 없음"
            else:
                target, iso = await self._page_and_isolated(
                    dispatcher.describe_element_for_gate(element_id), "isolated_element_info_for_gate", element_id)
                unresolved = str(target.get("unresolved") or "")
                signals = _signals_of(target.get("info"))
                if not unresolved and "info" in target:
                    _name, signals, unresolved = self._combine_isolated(element_name, target.get("info"), iso,
                                                                        keep_name=True)
                # R1 (검증 B3): 두 판독이 모두 그 노드를 읽었을 때만 '판정한 노드' — 지금 DOM 에 없었으면(missing) 판정한
                # 노드 없음으로 두어, 디스패처가 실제 입력 노드를 다시 판정하게 한다.
                self._note_gate_node(("element_id", str(element_id)), iso, "info" in target)
        elif action is ActionType.CLICK and selector:
            # WS-30 추가 A: selector 문자열이 아니라 페이지에서 읽은 대상 이름으로 판정한다.
            # 여러 개·읽기 실패면 판정 불가 → 고위험(fail-closed). 0개·문법 오류는 누를 대상이 없어 여기서 끝난다(WS-111).
            if dispatcher is None:
                unresolved = "selector 대상을 읽을 수 없음"
            else:
                target = await dispatcher.describe_selector_target(selector)
                ended = self._selector_ended(target)
                if ended is not None:
                    return ended
                element_name = str(target.get("name") or "")
                unresolved = str(target.get("unresolved") or "")
                signals = _signals_of(target.get("info"))
                ambiguous = self._ambiguous_low_risk(action, selector, target.get("ambiguous"))
                if ambiguous is not None:
                    return ambiguous
                iso = None
                if not unresolved and "info" in target:
                    iso = await self._isolated_read("isolated_selector_info_for_gate", selector)
                    ended = self._selector_ended(iso)
                    if ended is not None:
                        return ended
                    element_name, signals, unresolved = self._combine_isolated(element_name, target.get("info"), iso)
                self._note_gate_node(("selector", str(selector)), iso, iso is not None)
        elif action is ActionType.CLICK and params.get("x") is not None:
            # WS-31: 좌표 클릭도 그 좌표가 누를 요소(상호작용 조상)의 이름·문맥으로 판정한다.
            element_name, signals, unresolved, basis_extra = await self._point_target(params)
            report_basis = True
        elif action is ActionType.TYPE_TEXT and self._enters(params):
            # WS-88 (#248 B3): press_enter·개행 입력 = 그 칸에서 Enter — press_key Enter 와 같은 Enter-on-field 판정.
            submits_form, name, unresolved, signals, basis_extra = await self._enter_field_target(params, element_id)
            if name and " ".join(name.split()) != " ".join(element_name.split()):
                signals = signals + (("detail", name),)  # 지금 읽은 이름도 판정에(관찰 이름은 element_name)
            element_name = element_name or name
            report_basis = bool(basis_extra.get("enter_action_origin"))  # NN8: 다른 출처 목적지는 통과해도 알린다
        elif action is ActionType.PRESS_KEY:
            submits_form, name, unresolved, signals, basis_extra = await self._press_key_target(params)
            element_name = name or element_name
            report_basis = bool(basis_extra.get("enter_action_origin"))
        if action in (ActionType.CLICK, ActionType.SELECT_OPTION) and dispatcher is not None and not unresolved:
            if element_id:
                signals = signals + await self._proxy_field_signals(action, params, "describe_proxy_for_gate",
                                                                    element_id)
            elif action is ActionType.CLICK and selector:
                # R1 (검증 B1): selector 로 해석한 1개 대상(모호함 검사 뒤)도 같은 짝 판독·필드 신호(네이티브 일관성).
                field = await self._proxy_field_signals(action, params, "describe_proxy_selector_for_gate", selector)
                if isinstance(field, ActionResult):
                    return field
                signals = signals + field
        return element_name, selector, submits_form, unresolved, signals, basis_extra, report_basis

    async def _page_and_isolated(self, page_read: Any, reader_name: str, *args: Any) -> tuple:
        """WS-85 (#163): 페이지 world 판독(page_read 코루틴)과 같은 대상의 격리 world 판독을 **병렬로**(지연 최소). 반환
        (페이지 결과, 격리 결과 — 판독기가 없으면 None, 예외·모양 틀림은 {"unresolved"})."""
        import asyncio

        return tuple(await asyncio.gather(page_read, self._isolated_read(reader_name, *args)))

    async def _isolated_read(self, reader_name: str, *args: Any) -> Optional[Dict[str, Any]]:
        reader = getattr(self._dispatcher, reader_name, None)
        if reader is None:
            return None
        try:
            out = await reader(*args)
        except Exception as exc:  # noqa: BLE001 — 판독 실패는 부르는 쪽 규칙(B2)으로
            return {"unresolved": f"격리 판독 실패: {type(exc).__name__}"}
        return out if isinstance(out, dict) else {"unresolved": "격리 판독 실패"}

    def _combine_isolated(self, name: str, info: Any, iso: Any, keep_name: bool = False) -> tuple:
        """WS-85 (#163 B1·B2, #211 B1): 페이지·격리 world 판독을 각각 _gate_rank 로 분류해 높은 쪽(같으면 페이지).

        문맥 예외(탭·편집)는 격리 판독의 것만 두 판정에 쓴다. 판독기가 없으면(가짜 디스패처) 기존 판정 그대로. 판독할 수
        있어야 하는데(페이지 world 로는 읽힘) 격리 판독이 실패했고 페이지 판정이 HIGH 보다 낮으면 판정 불가(승인 경로) — 페이지
        world 로 내려가지 않는다. 반환 (이름, 신호, 판정 불가 사유). keep_name: element_id(이름은 관찰 값 — NB4)."""
        page_signals = _signals_of(info)
        if iso is None:
            return name, page_signals, ""
        domain = self._current_domain()
        iso_info = iso.get("info") if isinstance(iso, dict) else None
        if not isinstance(iso_info, dict):
            page_signals = self._without_context(page_signals)
            if _gate_rank(ActionType.CLICK, domain, name, False, "", page_signals)[0] < 2:
                return name, page_signals, self.ISOLATED_UNRESOLVED
            return name, page_signals, ""
        iso_signals = _signals_of(iso_info)
        page_signals = self._without_context(page_signals) + self._context_signals(iso_signals)
        iso_name = name if keep_name else str(iso_info.get("name") or "")
        if (_gate_rank(ActionType.CLICK, domain, iso_name, False, "", iso_signals)
                > _gate_rank(ActionType.CLICK, domain, name, False, "", page_signals)):
            return iso_name, iso_signals, ""
        return name, page_signals, ""

    async def _proxy_field_signals(self, action: ActionType, params: Dict[str, Any], reader_name: str,
                                   target: Any) -> Any:
        """WS-84 (#224): 구조로 증명된 대리 위젯이면 숨긴 select 의 필드 라벨(예: '결제수단')을 판정 신호로 더한다 — 대리
        위젯의 이름은 현재 값('카드')이라 그것만 보면 결제 위젯이 LOW 로 통과한다(리뷰 F4). select_option 이면 고르려는
        값도 더한다. 강화만(더하기) — 짝 미증명·못 읽음은 기준 그대로. R1: 대상은 element_id 또는 selector(판독기 이름으로 고름),
        위젯 안쪽 요소·그 위젯이 소유한 listbox 항목도 그 위젯으로 귀속(판독기 쪽 pxOwner). 그사이 대상이 0개가 됐으면
        누를 대상 없음 ActionResult(WS-111)."""
        reader = getattr(self._dispatcher, reader_name, None)
        proxy = await _isolated(reader, target)
        ended = self._selector_ended(proxy)
        if ended is not None:
            return ended
        field = proxy.get("field") if proxy else None
        if not isinstance(field, str) or not field:
            return ()
        out = [("detail", field)]
        if action is ActionType.SELECT_OPTION and params.get("value") is not None:
            out.append(("detail", str(params["value"])))
        return tuple(out)

    @staticmethod
    def _enters(params: Dict[str, Any]) -> bool:
        text = str(params.get("text") or "")
        return bool(params.get("press_enter")) or "\n" in text or "\r" in text

    def _enter_pick(self, action: ActionType, a: tuple, b: tuple) -> tuple:
        """두 Enter 판정 중 위험 순위가 높은 쪽(같으면 a — 페이지 world 판정)."""
        domain = self._current_domain()
        if _gate_rank(action, domain, b[1], b[0], b[2], b[3]) > _gate_rank(action, domain, a[1], a[0], a[2], a[3]):
            return b
        return a

    async def _enter_field_target(self, params: Dict[str, Any], element_id: Any) -> tuple:
        """WS-88 (#248): type_text 의 press_enter·개행 입력 — 입력할 그 칸의 Enter-on-field 판정. 반환 (폼 제출, 이름, 판정 불가
        사유, 문맥 신호, 근거 부가정보).

        페이지 world(describe_element)·격리 world(isolated_element_info_for_gate(enter=True)) 판독을 병렬로 읽어 각각 판정하고 높은 쪽.
        낮춤(명시 GET·폼 밖 칸)은 격리 판독이 있을 때만이다: press_enter 는 격리 판독이 없거나 실패하면(판독기 없음 포함) 기존
        '폼 제출' HIGH(fail-closed). 개행만 있는 입력은 WS-85 규칙 그대로(판독기 없음 = 페이지 판정, 격리 실패 = 판정 불가).
        입력값이 풀리는 SecretStore 키거나 이미 민감 칸으로 표시된 호출(_CONCEAL_KEY — Enter 직전 재판정)은 민감 칸(B2)."""
        from actions.dispatcher import _CONCEAL_KEY

        dispatcher = self._dispatcher
        press = bool(params.get("press_enter"))
        high: tuple = (True, "", "", (), {})
        unread: tuple = high if press else (False, "", "입력 대상을 읽을 수 없음", (), {})
        if dispatcher is None:
            return unread
        store = getattr(getattr(dispatcher, "ctx", None), "secrets", None)
        if params.get(_CONCEAL_KEY) or _secret_text(params, store):
            return True, "", "", (), {"enter_target": "sensitive_field", "sensitive": "secret_value"}
        info, iso = await self._page_and_isolated(dispatcher.describe_element(element_id),
                                                  "isolated_element_info_for_gate", element_id, True)
        self._note_gate_node(("element_id", str(element_id)), iso, info is not None)  # WS-85 R1 (검증 B2·B3)
        if not isinstance(info, dict):
            return unread
        iso_info = iso.get("info") if isinstance(iso, dict) else None
        if iso is not None:
            # WS-85 (#211 B1): 문맥 예외(탭·편집)는 격리 world 판독이 확인할 때만.
            info = self._with_isolated_context(info, iso_info)
        if isinstance(iso_info, dict):
            return self._enter_pick(ActionType.TYPE_TEXT, _enter_field_verdict(info, True),
                                    _enter_field_verdict(iso_info, True))
        page_v = _enter_field_verdict(info, False)
        if press:
            return self._enter_pick(ActionType.TYPE_TEXT, page_v, high)
        if iso is None:
            return page_v  # 판독기 없음(가짜 디스패처) — 페이지 판정만(지금 동작)
        if page_v[0] or page_v[2]:
            return page_v
        return False, "", self.ISOLATED_UNRESOLVED, (), {}

    async def _approval_or_pass(self, action: ActionType, params: Dict[str, Any], approval_id: Any,
                                decision: Any, report_basis: bool, element_name: str,
                                selector: str) -> Any:
        """승인 증표 사용 또는 새 증표 발급(사람이 볼 창이 있을 때만).

        반환: None = 증표로 통과, ActionResult = 대상이 승인 때와 달라 거부·누를 대상 없음(WS-111),
        (발급한 증표, data.approval, 거부된 증표 사유 또는 None) = 차단 결과에 싣는다.
        """
        components = self._approval_components(action, params, self._found_point_basis(decision.basis))
        rejected: Optional[Dict[str, Any]] = None
        if approval_id:
            passed = await self._use_approval(str(approval_id), action, params, components)
            if passed is True:
                if report_basis:
                    self._pending_gate_basis = dict(decision.basis)
                return None
            if isinstance(passed, ActionResult):
                return passed
            rejected = passed
        pinned = await self._pin_approval_target(params)
        if isinstance(pinned, ActionResult):
            return pinned  # WS-111: 노드를 잡으려는 지금 0개 — 증표를 발급하지 않는다
        ap = self.hub.issue_approval(components, {
            "target": self._found_point_label() or element_name or selector,
            "reason": decision.reason,
            "domain": self._current_domain(),
        })
        await self._pin_for_token(ap.approval_id, pinned)
        # NB-7: action_digest 는 싣지 않는다 — 사람 CLI 가 상태 파일에서 읽는다.
        approval = {
            "approval_id": ap.approval_id,
            "expires_at": _iso(ap.expires),
            "how_to_approve": (f"사람이 터미널에서: agent-browser approve {ap.approval_id} "
                               "(브라우저 창에 뜨는 확인 코드 입력)"),
        }
        if rejected is not None:
            approval["rejected"] = rejected
            if rejected.get("reason_code") == "target_changed":
                approval["reason"] = "target_changed"
        return ap, approval, rejected

    def _hitl_blocked_result(self, action: ActionType, decision: Any, element_name: str, ap: Any,
                             approval: Optional[Dict[str, Any]],
                             rejected: Optional[Dict[str, Any]]) -> ActionResult:
        """게이트 차단 결과(메시지·gate_basis·승인 증표·사람용 해결 경로)."""
        message = decision.reason
        if decision.requires_confirmation and decision.dialog is not None:
            # 대화형 모드: 클라이언트가 렌더링할 정형 모달을 함께 전달한다.
            message = decision.dialog.message
        if rejected is not None:
            message = f"승인 증표 거부: {rejected['reason']}. " + message

        data: Dict[str, Any] = {
            "requires_confirmation": decision.requires_confirmation,
            "risk": decision.risk.value,
            "dialog": (
                decision.dialog.model_dump(mode="json") if decision.dialog else None
            ),
            # WS-31: 운영자가 왜 막혔는지 — {name, matched_keyword, source, …}.
            "gate_basis": dict(decision.basis),
        }
        if approval is not None:
            data["approval"] = approval
        approval_id_hint = ap.approval_id if ap is not None else ""
        code = decision.error_code or ErrorCode.HITL_UNATTENDED_BLOCKED
        if self._found_point_label():
            message += self._found_point_help(approval_id_hint)  # WS-109: 사전승인으로 열리지 않는다
        elif code is ErrorCode.HITL_UNATTENDED_BLOCKED:
            # WS-30 항목 5: 에이전트가 "어떻게 승인하나요?"로 멈추지 않게, 사람(운영자)이
            # 할 수 있는 해결 경로만 알린다 — 다른 도구로 돌아가는 방법은 알리지 않는다.
            hint = pre_approve_hint(action, element_name)
            message += blocked_hint_text(hint, approval_id_hint)
            data["pre_approve_hint"] = hint
        elif approval_id_hint:
            message += approve_hint_text(approval_id_hint)

        return self._error_result(action, code, message, data=data)

    def _ambiguous_low_risk(self, action: ActionType, selector: str,
                            ambiguous: Any) -> Optional[ActionResult]:
        """selector 가 여러 요소에 맞을 때 (WS-39): 후보가 **모두** 저위험이면 승인 대신 모호함 오류.

        모호함은 에이전트가 스스로 풀 수 있다(관찰 → element_id) — 사람 승인으로 보내면 승인 명령을
        칠 수 없는 사용자(텔레그램 등)에서 진행이 막힌다(실사용 2026-10-10, '항공편 더보기').
        각 후보를 기존 판정(`assess_risk`: 이름·selector·문맥 신호)으로 보고 하나라도 HIGH 면 None —
        기존 판정 불가 승인 경로(fail-closed)를 그대로 탄다. 어느 쪽이든 누르지 않는다.

        E_ELEMENT_NOT_FOUND 인 까닭: '정확히 하나'인 대상을 찾지 못한 것이다(디스패처의 selector
        0개·여러 개 응답, element_id 누락과 같은 코드). NOT_INTERACTABLE 은 찾은 요소가 비활성·가림 등
        으로 못 누르는 경우라 뜻이 다르다.
        """
        if not isinstance(ambiguous, dict):
            return None
        infos = ambiguous.get("infos")
        count = int(ambiguous.get("count") or 0)
        if not isinstance(infos, list) or count < 2 or len(infos) != count:
            return None
        from actions.dispatcher import ambiguous_message, ambiguous_target_view
        from security.hitl import assess_risk
        from security import ActionContext, RiskLevel

        for info in infos:
            if not isinstance(info, dict):
                return None
            assessed = assess_risk(ActionContext(
                action=action,
                element_name=str(info.get("name") or ""),
                selector=selector,
                domain=self._current_domain(),
                signals=_signals_of(info),
            ))
            if assessed.risk is RiskLevel.HIGH:
                return None
        result = self._error_result(
            action,
            ErrorCode.ELEMENT_NOT_FOUND,
            ambiguous_message(count),
            data={"ambiguous_target": ambiguous_target_view(count, infos)},
        )
        return result.model_copy(update={"reobserve_required": True, "retry_safe": True})

    async def _press_key_target(self, params: Dict[str, Any]) -> tuple:  # noqa: C901
        """press_key 가 폼 제출·버튼 활성화인지 실제 포커스 요소로 판정한다 (WS-30 항목 6, R1).

        반환: (submits_form, 대상 이름, 판정 불가 사유, 문맥 신호, 근거 부가정보). 무엇이 제출하는지는 Chromium 실측 표
        (`_ENTER_SUBMITS_INPUT_TYPES` 등)를 따른다. 포커스는 최상위 Page 기준(키가 가는 곳)으로 읽는다 —
        `ActionDispatcher.focused_target`. WS-88 (#248 B3): Enter 는 type_text(press_enter)·개행과 같은 Enter-on-field 판정
        (_enter_field_verdict) — 명시 GET 예외는 격리 world 판독이 있을 때만(NN9), 없으면 기존 표대로 폼 제출.
        """
        from actions.dispatcher import key_kind

        kind = key_kind(str(params.get("key", "")))
        if not kind:
            return False, "", "", (), {}
        dispatcher = self._dispatcher
        enter = kind == "enter"
        info = await dispatcher.focused_target() if dispatcher is not None else None
        if info is None:
            # Enter·Space 모두 요소를 누를 수 있다 — 대상을 모르면 판정 불가(fail-closed).
            return False, "", "포커스 요소를 읽을 수 없음", (), {}
        if info.get("opaque"):
            return False, "", "포커스가 다른 출처 프레임 안에 있음", (), {}
        # WS-67 (#141): 같은 포커스를 격리 world 에서도 읽어(페이지가 form getter 등을 지워도 원본)
        # 각각 위험 분류한 뒤 높은 쪽을 쓴다. 격리 판정이 없으면(실패·OOPIF) 기존 판정 그대로.
        reader = getattr(dispatcher, "isolated_focus_target", None)
        isolated = await _isolated(reader)
        if reader is not None:
            # WS-85 (#211 B1): 문맥 예외(탭·편집)는 격리 world 판독이 확인할 때만 — 페이지 world 의 것은 버린다.
            info = self._with_isolated_context(info, isolated)
        if enter:
            if isinstance(isolated, dict):
                return self._enter_pick(ActionType.PRESS_KEY, _enter_field_verdict(info, True),
                                        _enter_field_verdict(isolated, True))
            return _enter_field_verdict(info, False)
        verdict = _focus_verdict(kind, info) + ({},)
        if isinstance(isolated, dict):
            return self._enter_pick(ActionType.PRESS_KEY, verdict, _focus_verdict(kind, isolated) + ({},))
        return verdict

    async def _point_target(self, params: Dict[str, Any]) -> tuple:
        """좌표 클릭의 대상 해석 (WS-31). 반환: (이름, 신호, 판정 불가 사유, 근거 부가정보).

        디스패처가 어차피 거부할 좌표(epoch 불일치·뷰포트 밖)는 해석하지 않는다 — 클릭이 일어나지
        않으므로 그 오류(TOCTOU/ELEMENT_NOT_FOUND)를 그대로 받게 한다.

        정책(Tier-2 SoM 의 본래 용도 — 캔버스·이름 없는 그림): 상호작용 조상이 없고, 폼 안도 아니고,
        문맥 신호에 위험 단어도 없으면 저위험으로 통과시키고 근거(coordinate_target=non_interactive)
        를 남긴다. 폼 안의 비상호작용 요소는 무엇이 일어날지 몰라 판정 불가(fail-closed).
        """
        dispatcher = self._dispatcher
        if dispatcher is None:
            return "", (), "좌표 대상을 읽을 수 없음", {}
        if not dispatcher.coordinates_dispatchable(params):
            return "", (), "", {"coordinate_target": "rejected_by_dispatcher"}
        x, y = int(params["x"]), int(params["y"])
        target = await dispatcher.describe_point(x, y)
        if target.get("unresolved"):
            return "", (), str(target["unresolved"]), {"coordinate_target": "unresolved"}
        # WS-67 (#141): 같은 좌표를 격리 world 에서도 판정해(DOM.getNodeForLocation → 원본 prototype)
        # 각각 위험 분류한 뒤 높은 쪽을 쓴다. 격리 판정이 없으면(IFRAME 위·실패) 기존 판정 그대로.
        reader = getattr(dispatcher, "isolated_point_target", None)
        isolated = await _isolated(reader, x, y)
        if reader is not None:
            # WS-85 (#211 B1): 문맥 예외(탭·편집)는 격리 world 판독이 확인할 때만 — 페이지 world 의 것은 버린다.
            target = dict(target, info=self._with_isolated_context(target.get("info") or {},
                                                              (isolated or {}).get("info")))
        verdict = _point_verdict(target)
        if isinstance(isolated, dict):
            other = _point_verdict(isolated)
            domain = self._current_domain()
            if (_gate_rank(ActionType.CLICK, domain, other[0], False, other[2], other[1])
                    > _gate_rank(ActionType.CLICK, domain, verdict[0], False, verdict[2], verdict[1])):
                return other
        return verdict

    def _current_domain(self) -> str:
        try:
            from urllib.parse import urlparse

            return urlparse(self._page.url).hostname or ""
        except Exception:  # noqa: BLE001
            # 의도된 fail-safe(WS-48 점검): URL 을 못 읽으면 빈 도메인으로 본다.
            return ""
