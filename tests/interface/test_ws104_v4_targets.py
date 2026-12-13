"""WS-104 (#313) 재계획 v4 · v4 확정 — 증분 대상 축소와 호출별 판정값, OFF 격리.

설계: `.hermes/plans/ws104-observation-delta.md` '재계획 v4'·'v4 확정' 절, 리뷰 `ws104-evidence/review-v4.md` 확정 권고 문구.

* 대상: ON 외부 단건, 실제 id 경로의 click(element_id)·check_box·select_option 성공만. 승인(최초·재판정 HIGH 허용, 승인 증표·정책·
  elicitation)·제출(실행 노드·연결 control 의 submit/default/image, 입력 전~공개 확정 사이의 submit 이벤트·이동 시작)·민감(실행 노드·
  포커스)이 **확정 음성**일 때만 후보를 만든다. 그 밖은 후보 0, 원래 응답 그대로.
* 모든 짝은 실제 효과(window.hits·체크·선택·포커스)와 후보 수(격리 후보 관찰 진입 수)를 함께 단언한다.
* OFF: 입구 한 번의 분기로 기존 경로 — WS-104 함수·리스너·owner 기록·후보가 0 인지 호출 수로 단언한다.
"""

from __future__ import annotations

import inspect
import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any, Dict, List
from urllib.parse import urlsplit

import pytest

import test_ws104_observation_delta as v3
from contracts import ErrorCode
from test_run_cli import requires_chromium

pytestmark = requires_chromium

HEAD, menu = v3.HEAD, v3.menu
server, call, obs, arg, delta, hits, wire = v3.server, v3.call, v3.obs, v3.arg, v3.delta, v3.hits, v3.wire
spy_candidates = v3.spy_candidates

#: 제출 모형 — onsubmit 이 기본 이동을 취소하고 hits·Extra 를 바꾼다(실제 submit 이벤트 증거, 서버 전송 주장 아님).
FORM = ("<form id=f method=get action=/form onsubmit=\"event.preventDefault();hits.push('submit');xs.hidden=false\">"
        "<input aria-label=Query name=q id=qq>"
        "<button id=send type=submit>Search</button>"
        "<button id=plain type=button onclick=\"hits.push('plain');xp.hidden=false\">Preview</button>"
        "<button id=dflt onclick=\"hits.push('dflt')\">Apply</button>"
        "<button id=js type=button onclick=\"hits.push('js');f.requestSubmit()\">Lookup</button>"
        "<button id=raw type=button onclick=\"hits.push('raw');HTMLFormElement.prototype.submit.call(f)\">Direct</button>"
        "</form><button id=xs hidden>Extra</button><button id=xp hidden>Shown</button>")

PAGES: Dict[str, str] = {
    "/form": HEAD + FORM + menu(4),
    "/check": HEAD + "<form id=f onsubmit=\"event.preventDefault();hits.push('submit')\">"
                     "<input type=checkbox id=c1 aria-label=Notify onchange=\"hits.push('c1')\">"
                     "<input type=checkbox id=c2 aria-label=Remind onchange=\"hits.push('c2');f.requestSubmit()\">"
                     "<select id=s1 aria-label=Size onchange=\"hits.push('s1:'+this.value)\"><option>S</option>"
                     "<option>M</option></select>"
                     "<select id=s2 aria-label=Color onchange=\"hits.push('s2:'+this.value);f.requestSubmit()\">"
                     "<option>R</option><option>G</option></select></form>" + menu(4),
    "/hidden": HEAD + "<form id=f onsubmit=\"event.preventDefault();hits.push('submit')\">"
                      "<input type=checkbox id=h1 style=\"display:none\" onchange=\"hits.push('h1')\"><label for=h1>Alerts</label>"
                      "<input type=checkbox id=h2 style=\"display:none\" onchange=\"hits.push('h2');f.requestSubmit()\">"
                      "<label for=h2>News</label></form>" + menu(4),
    "/risk": HEAD + "<button id=pay onclick=\"hits.push('pay');this.setAttribute('aria-pressed','true')\">주문 확정</button>"
                    "<input type=checkbox id=agree aria-label=\"결제 동의\" onchange=\"hits.push('agree')\">"
                    "<select id=method aria-label=결제수단 onchange=\"hits.push('method:'+this.value)\"><option>A</option>"
                    "<option>B</option></select>"
                    "<input type=checkbox id=c1 aria-label=Notify onchange=\"hits.push('c1')\">"
                    "<select id=s1 aria-label=Size onchange=\"hits.push('s1:'+this.value)\"><option>S</option>"
                    "<option>M</option></select>" + menu(4),
    "/sens": HEAD + "<input aria-label=Query id=qq><input type=password aria-label=Pass id=pw>"
                    "<select id=mon aria-label=Month autocomplete=cc-exp-month onchange=\"hits.push('mon')\">"
                    "<option>01</option><option>02</option></select>"
                    "<select id=s1 aria-label=Size onchange=\"hits.push('s1')\"><option>S</option><option>M</option>"
                    "</select>" + menu(4),
    # 열린 shadow 안 폼 — submit 이벤트는 shadow 밖으로 나오지 않는다(감시가 못 보는 제출): 실행 노드 성격(정적 판정)이 잡는다.
    "/shadow": HEAD + "<div id=host></div><script>const r=host.attachShadow({mode:'open'});"
                      "r.innerHTML='<form onsubmit=\"event.preventDefault();hits.push(\\'submit\\');"
                      "this.querySelector(\\'b\\').textContent=\\'sent\\'\"><b>idle</b>"
                      "<button id=ss type=submit>Send</button></form>"
                      "<button id=sp type=button onclick=\"hits.push(\\'plain\\');this.setAttribute(\\'aria-pressed\\',\\'true\\')\">"
                      "Peek</button>';</script>" + menu(4),
    "/invalid": HEAD + "<form onsubmit=\"event.preventDefault();hits.push('submit')\">"
                       "<input aria-label=Memo required oninvalid=\"hits.push('invalid');this.form.querySelector('button').setAttribute('aria-pressed','true')\">"
                       "<button type=submit>Verify</button>"
                       "<button type=button onclick=\"hits.push('note');this.setAttribute('aria-pressed','true')\">Note</button>"
                       "</form>" + menu(4),
    # 사후조건 재시도(멱등 조작만): 첫 변경을 다음 틱에 되돌려 1회 재시도 — 앞선 제출(양성)을 뒤 시도가 지우지 않는다.
    "/retry": HEAD + "<form id=f onsubmit=\"event.preventDefault();hits.push('submit')\">"
                     "<input type=checkbox id=r1 aria-label=Notify onchange=\"hits.push('r1');"
                     "if(!window.o1){window.o1=1;setTimeout(()=>{this.checked=false},40)}\">"
                     "<input type=checkbox id=r2 aria-label=Remind onchange=\"hits.push('r2');"
                     "if(!window.o2){window.o2=1;f.requestSubmit();setTimeout(()=>{this.checked=false},40)}\">"
                     "</form>" + menu(4),
}


@pytest.fixture(scope="module")
def site():
    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):  # noqa: N802
            body = PAGES.get(urlsplit(self.path).path) or v3.PAGES.get(urlsplit(self.path).path)
            data = (body or "<p>none</p>").encode()
            self.send_response(200 if body else 404)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def log_message(self, *a: Any) -> None:
            pass

    srv = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    try:
        yield f"http://127.0.0.1:{srv.server_address[1]}"
    finally:
        srv.shutdown()
        srv.server_close()


def none(r: Any) -> bool:
    """후보 0 의 응답 쪽: 증분 키 없음."""
    return delta(r) is None and "observation_delta" not in r.data


async def checked(p: Any, sel: str) -> bool:
    return await p.is_checked(sel)


async def value(p: Any, sel: str) -> str:
    return await p.eval_on_selector(sel, "e => e.value")


async def focused(p: Any) -> str:
    return await p.evaluate("document.activeElement && document.activeElement.id")


# ------------------------------------------------------------------ R0 재현 (검증 보고 report-verify-r0 P2)


async def test_r0_preapproved_space_submit_has_no_delta(site, monkeypatch):
    """`run.sh audit submissions`: 사전 승인 Space 로 제출 — 효과는 submit, 증분·후보 0(Space 는 대상에서 빠졌다)."""
    async with server(site, "/form", recipes=False, pre_approved_actions=("press_key:*", "click:*")) as (b, p):
        seen = spy_candidates(b, monkeypatch)
        await p.focus("#send")
        await obs(b)
        r = await call(b, "press_key", key="Space")
        assert r.success and await hits(p) == ["submit"] and await p.is_visible("#xs"), r.error_message
        assert none(r) and seen == [], wire(r)


async def test_r0_preapproved_click_has_no_delta(site, monkeypatch):
    """사전 승인(HIGH 허용) click — 효과 pay, 증분·후보 0."""
    async with server(site, "/risk", recipes=False, pre_approved_actions=("click:*",)) as (b, p):
        seen = spy_candidates(b, monkeypatch)
        a = await obs(b)
        r = await call(b, "click", **arg(a, "주문 확정"))
        assert r.success and await hits(p) == ["pay"], r.error_message
        assert none(r) and seen == [], wire(r)


# ------------------------------------------------------------------ 제출 / 무제출 짝


@pytest.mark.parametrize("name, effect, submits", [
    ("Search", ["submit"], True),            # 명시 submit 버튼(취소된 제출)
    ("Apply", ["dflt", "submit"], True),     # type 생략 = default submit
    ("Lookup", ["js", "submit"], True),      # type=button → requestSubmit (JS 제출, 취소)
    ("Preview", ["plain"], False),           # 폼 안 type=button — 폼 소속만으로 제출로 보지 않는다
])
async def test_click_submit_and_plain_pairs(site, monkeypatch, name, effect, submits):
    async with server(site, "/form", recipes=False) as (b, p):
        seen = spy_candidates(b, monkeypatch)
        a = await obs(b)
        r = await call(b, "click", **arg(a, name))
        assert r.success and await hits(p) == effect, (r.error_message, await hits(p))
        if submits:
            assert none(r) and seen == [], wire(r)
        else:
            assert len(seen) == 1 and await p.is_visible("#xp")
            assert [e["name"] for e in delta(r)["added"]] == ["Shown"], wire(r)


@pytest.mark.parametrize("name, effect", [("Send", ["submit"]), ("Peek", ["plain"])])
async def test_shadow_root_targets_have_no_candidate(site, monkeypatch, name, effect):
    """열린 shadow 안 — 그 안의 submit 이벤트는 문서 감시에 닿지 않아 제출 없음을 증명할 수 없다: 실제 효과, 후보 0."""
    async with server(site, "/shadow", recipes=False) as (b, p):
        seen = spy_candidates(b, monkeypatch)
        a = await obs(b)
        r = await call(b, "click", **arg(a, name))
        assert r.success and await hits(p) == effect, (r.error_message, await hits(p))
        assert none(r) and seen == [], wire(r)


@pytest.mark.parametrize("name, effect, submits", [("Verify", ["invalid"], True), ("Note", ["note"], False)])
async def test_blocked_submit_caught_by_node_nature(site, monkeypatch, name, effect, submits):
    """필수 칸이 비어 제출이 막힌 submit 버튼(submit 이벤트 없음 — invalid 만) — 실행 노드 성격(폼 소유 submit)으로 후보 0."""
    async with server(site, "/invalid", recipes=False) as (b, p):
        seen = spy_candidates(b, monkeypatch)
        a = await obs(b)
        r = await call(b, "click", **arg(a, name))
        assert r.success and await hits(p) == effect, (r.error_message, await hits(p))
        if submits:
            assert none(r) and seen == [], wire(r)
        else:
            assert len(seen) == 1, wire(r)


async def test_click_direct_form_submit_navigation_has_no_candidate(site, monkeypatch):
    """form.submit() 직접 호출(submit 이벤트 없음) — 문서 이동 시작으로 잡는다. 후보 0."""
    async with server(site, "/form", recipes=False) as (b, p):
        seen = spy_candidates(b, monkeypatch)
        a = await obs(b)
        r = await call(b, "click", **arg(a, "Direct"))
        assert r.success, r.error_message
        assert "q=" in p.url
        assert none(r) and seen == [], wire(r)


@pytest.mark.parametrize("label, sel, submits", [("Notify", "#c1", False), ("Remind", "#c2", True)])
async def test_visible_checkbox_submit_pair(site, monkeypatch, label, sel, submits):
    async with server(site, "/check", recipes=False) as (b, p):
        seen = spy_candidates(b, monkeypatch)
        a = await obs(b)
        r = await call(b, "check_box", checked=True, **arg(a, label))
        assert r.success and await checked(p, sel), r.error_message
        if submits:
            assert await hits(p) == ["c2", "submit"]
            assert none(r) and seen == [], wire(r)
        else:
            assert await hits(p) == ["c1"]
            assert len(seen) == 1 and delta(r) is not None, wire(r)


@pytest.mark.parametrize("how", ["check_box", "click"])
@pytest.mark.parametrize("label, sel, submits", [("Alerts", "#h1", False), ("News", "#h2", True)])
async def test_hidden_label_two_paths_submit_pair(site, monkeypatch, how, label, sel, submits):
    """숨은 체크박스의 라벨 — check_box·click 두 경로. 무제출은 후보를 만들고 숨은 문맥으로 생략(재관찰), 제출은 후보 0."""
    async with server(site, "/hidden", recipes=False) as (b, p):
        seen = spy_candidates(b, monkeypatch)
        a = await obs(b)
        kw: Dict[str, Any] = {"checked": True} if how == "check_box" else {}
        r = await call(b, how, **kw, **arg(a, label))
        assert r.success and await checked(p, sel), (r.error_message, await hits(p))
        if submits:
            assert await hits(p) == ["h2", "submit"]
            assert none(r) and seen == [] and r.reobserve_required is False, wire(r)
        else:
            assert await hits(p) == ["h1"]
            assert len(seen) == 1 and v3.omitted(r), wire(r)


@pytest.mark.parametrize("label, sel, val, submits", [
    ("Size", "#s1", "M", False), ("Size", "#s1", "S", False),
    ("Color", "#s2", "G", True), ("Color", "#s2", "R", True),
])
async def test_select_change_and_same_value_submit_pairs(site, monkeypatch, label, sel, val, submits):
    """select 변경·같은 값 각각의 제출/무제출 — 같은 값도 onchange 가 실행된다."""
    async with server(site, "/check", recipes=False) as (b, p):
        seen = spy_candidates(b, monkeypatch)
        a = await obs(b)
        r = await call(b, "select_option", value=val, **arg(a, label))
        assert r.success and await value(p, sel) == val, r.error_message
        tag = sel[1:]
        if submits:
            assert await hits(p) == [f"{tag}:{val}", "submit"]
            assert none(r) and seen == [], wire(r)
        else:
            assert await hits(p) == [f"{tag}:{val}"]
            assert len(seen) == 1
            if val == "S":
                assert delta(r) is not None, wire(r)  # 같은 값 — 선택 문맥 그대로
            else:
                assert v3.omitted(r), wire(r)  # 선택 표시가 바뀜 — 선택 문맥 동등성 불명(v3 규칙)


# ------------------------------------------------------------------ 승인 경로 (세 조작마다)

RISKY = [("click", "주문 확정", {}, "#pay", ["pay"]),
         ("check_box", "결제 동의", {"checked": True}, "#agree", ["agree"]),
         ("select_option", "결제수단", {"value": "B"}, "#method", ["method:B"])]
PLAIN = [("click", "Day02", {}, None, ["q2"]),
         ("check_box", "Notify", {"checked": True}, "#c1", ["c1"]),
         ("select_option", "Size", {"value": "M"}, "#s1", ["s1:M"])]


@pytest.mark.parametrize("op, name, kw, sel, effect", RISKY)
async def test_preapproved_high_has_no_candidate(site, monkeypatch, op, name, kw, sel, effect):
    """CLI 사전 허용(이름·와일드카드)으로 HIGH 허용 — 실제 효과, 후보 0."""
    async with server(site, "/risk", recipes=False, pre_approved_actions=(f"{op}:*",)) as (b, p):
        seen = spy_candidates(b, monkeypatch)
        a = await obs(b)
        r = await call(b, op, **kw, **arg(a, name))
        assert r.success and await hits(p) == effect, r.error_message
        assert none(r) and seen == [], wire(r)


@pytest.mark.parametrize("op, name, kw, sel, effect", PLAIN)
async def test_ordinary_allowed_builds_candidate(site, monkeypatch, op, name, kw, sel, effect):
    """같은 사전 허용 서버에서 일반(LOW) 허용 — 후보를 만든다(증분 또는 v3 문맥 생략)."""
    async with server(site, "/risk", recipes=False, pre_approved_actions=(f"{op}:*",)) as (b, p):
        seen = spy_candidates(b, monkeypatch)
        a = await obs(b)
        r = await call(b, op, **kw, **arg(a, name))
        assert r.success and await hits(p) == effect, r.error_message
        assert len(seen) == 1 and (delta(r) is not None or v3.omitted(r)), wire(r)


class _Accept:
    asked = 0

    def supported(self) -> bool:
        return True

    async def ask(self, *a: Any, **kw: Any) -> str:
        self.asked += 1
        return "accept"


@pytest.mark.parametrize("op, name, kw, sel, effect", RISKY)
async def test_elicitation_accept_has_no_candidate(site, monkeypatch, op, name, kw, sel, effect):
    from interface.mcp_server import CURRENT_ELICITOR

    async with server(site, "/risk", recipes=False) as (b, p):
        seen = spy_candidates(b, monkeypatch)
        a = await obs(b)
        gate = _Accept()
        token = CURRENT_ELICITOR.set(gate)
        try:
            r = await call(b, op, **kw, **arg(a, name))
        finally:
            CURRENT_ELICITOR.reset(token)
        assert gate.asked == 1 and r.success and await hits(p) == effect, r.error_message
        assert none(r) and seen == [], wire(r)


@pytest.mark.parametrize("matched", [True, False])
@pytest.mark.parametrize("op, name, kw, sel, effect", PLAIN)
async def test_manual_site_match_and_mismatch(site, monkeypatch, matched, op, name, kw, sel, effect):
    """직접 조작 목록 일치 — 거부·효과 0·후보 0. 무관한 목록 — 일반 경로(후보)."""
    from security.manual_sites import ManualSites

    entry = urlsplit(site).netloc if matched else "localhost:1"
    async with server(site, "/risk", recipes=False, manual_sites=ManualSites.of([entry])) as (b, p):
        seen = spy_candidates(b, monkeypatch)
        a = await obs(b)
        r = await call(b, op, **kw, **arg(a, name))
        if matched:
            assert not r.success and r.error_code is ErrorCode.HITL_UNATTENDED_BLOCKED and await hits(p) == []
            assert none(r) and seen == [], wire(r)
        else:
            assert r.success and await hits(p) == effect, r.error_message
            assert len(seen) == 1, wire(r)


# ------------------------------------------------------------------ 민감 / 일반 포커스


@pytest.mark.parametrize("op, name, kw, check, sensitive", [
    ("click", "Pass", {}, ("focus", "pw"), True),
    ("click", "Query", {}, ("focus", "qq"), False),
    ("select_option", "Month", {"value": "02"}, ("value", "#mon"), True),
    ("select_option", "Size", {"value": "S"}, ("value", "#s1"), False),
])
async def test_sensitive_and_ordinary_targets(site, monkeypatch, op, name, kw, check, sensitive):
    async with server(site, "/sens", recipes=False) as (b, p):
        seen = spy_candidates(b, monkeypatch)
        a = await obs(b)
        r = await call(b, op, **kw, **arg(a, name))
        assert r.success, r.error_message
        if check[0] == "focus":
            assert await focused(p) == check[1]
        else:
            assert await value(p, check[1]) == kw["value"]
        if sensitive:
            assert none(r) and seen == [], wire(r)
        else:
            assert len(seen) == 1 and delta(r) is not None, wire(r)


# ------------------------------------------------------------------ 재판정 · 재시도 · 내부 호출


@pytest.mark.parametrize("high", [True, False])
async def test_recheck_high_allowance_accumulates(site, monkeypatch, high):
    """click 의 실행 직전 재판정(게이트 노드 미기록 → fence 재판정)이 HIGH 허용이면 최초 LOW 여도 후보 0. 재판정도 LOW 면 후보."""
    from actions.dispatcher import ActionDispatcher
    from security.hitl import HITLDecision, HITLGate, RiskLevel

    real_note = ActionDispatcher.note_gate_node
    real_eval = HITLGate.evaluate
    state = {"notes": 0, "evals": 0}

    def note(self: Any, key: Any, node: Any) -> None:
        state["notes"] += 1
        return real_note(self, key, None if state["notes"] == 1 else node)

    def evaluate(self: Any, ctx: Any) -> Any:
        out = real_eval(self, ctx)
        if ctx.element_name == "Day02":
            state["evals"] += 1
            if high and state["evals"] == 2:  # 재판정: 사전 허용 목록에 걸린 HIGH 허용(실제 사전 허용과 같은 모양)
                return HITLDecision(allowed=True, risk=RiskLevel.HIGH, requires_confirmation=False,
                                    reason="사전 승인 목록에 존재 (시험)", basis=out.basis)
        return out

    async with server(site, "/risk", recipes=False, pre_approved_actions=("click:*",)) as (b, p):
        seen = spy_candidates(b, monkeypatch)
        a = await obs(b)
        monkeypatch.setattr(ActionDispatcher, "note_gate_node", note)
        monkeypatch.setattr(HITLGate, "evaluate", evaluate)
        r = await call(b, "click", **arg(a, "Day02"))
        assert state == {"notes": 2, "evals": 2}, state  # 최초 판정 + 실행 직전 재판정이 실제로 일어났다
        assert r.success and await hits(p) == ["q2"], r.error_message
        if high:
            assert none(r) and seen == [], wire(r)
        else:
            assert len(seen) == 1 and delta(r) is not None, wire(r)


@pytest.mark.parametrize("op, name, kw, mark, submits", [
    ("check_box", "Notify", {"checked": True}, "r1", False),
    ("check_box", "Remind", {"checked": True}, "r2", True),
])
async def test_postcondition_retry_keeps_earlier_submit(site, monkeypatch, op, name, kw, mark, submits):
    """멱등 조작의 사후조건 재시도 — 첫 시도의 제출(양성)을 뒤 시도의 무제출이 지우지 않는다.

    click 은 부작용 액션이라 사후 재시도가 없다(기존 규칙). select_option 은 고른 직후 선택 확인이 바로 실패로 끝나 사후 재시도에
    이르는 페이지 조건이 없다(되돌림이 늦으면 성공으로 끝난다) — 보고서에 적었다."""
    async with server(site, "/retry", recipes=False) as (b, p):
        seen = spy_candidates(b, monkeypatch)
        a = await obs(b)
        r = await call(b, op, **kw, **arg(a, name))
        got = await hits(p)
        assert r.success and got.count(mark) == 2, (r.error_message, got)  # 실제로 두 번 실행(재시도)
        if submits:
            assert "submit" in got and none(r) and seen == [], wire(r)
        else:
            assert "submit" not in got and len(seen) == 1, wire(r)


async def test_internal_batch_and_replay_have_no_candidate(site, monkeypatch):
    """batch·재생 안쪽의 세 조작 — 실제 효과, 단계 후보 0, 응답 증분 0."""
    async with server(site, "/check") as (b, p):
        seen = spy_candidates(b, monkeypatch)
        out = await b.call_server_tool("browser_batch", {"steps": [
            {"action": "click", "target": {"role": "button", "name": "Day01"}},
            {"action": "check_box", "target": {"role": "checkbox", "name": "Notify"}, "args": {"checked": True}},
            {"action": "select_option", "target": {"role": "combobox", "name": "Size"}, "args": {"value": "M"}}]})
        assert out["success"], out
        assert await hits(p) == ["q1", "c1", "s1:M"] and await checked(p, "#c1")
        assert "observation_delta" not in json.dumps(out, ensure_ascii=False) and seen == []
    async with server(site, "/check") as (b, p):
        seen = spy_candidates(b, monkeypatch)
        a = await obs(b)
        assert (await call(b, "click", **arg(a, "Day02"))).success
        before = len(seen)
        recipes = (await b.call_server_tool("browser_recipe", {"op": "list"}))["data"]["recipes"]
        assert recipes
        await v3.nav(b, site + "/check")
        run = await b.call_server_tool("browser_recipe", {"op": "run", "id": recipes[0]["id"]})
        assert run["success"], run
        assert (await hits(p))[-1:] == ["q2"]
        assert "observation_delta" not in json.dumps(run, ensure_ascii=False) and len(seen) == before


async def test_selector_click_and_type_and_key_are_out_of_scope(site, monkeypatch):
    """v4: selector click·type_text·press_key 는 대상 밖 — 실제 효과, 후보 0, 원래 응답."""
    async with server(site, "/form", recipes=False) as (b, p):
        seen = spy_candidates(b, monkeypatch)
        await obs(b)
        r = await call(b, "click", selector="#plain")
        assert r.success and await hits(p) == ["plain"] and none(r)
        a = await obs(b)
        t = await call(b, "type_text", text="hello", **arg(a, "Query"))
        assert t.success and await value(p, "#qq") == "hello" and none(t)
        await obs(b)
        k = await call(b, "press_key", key="Tab")
        assert k.success and none(k)
        assert seen == []


# ------------------------------------------------------------------ OFF 구조 단정 (호출 수)


def _ws104_spies(monkeypatch: Any) -> Dict[str, int]:
    """WS-104 가 더한 모든 함수(서버 증분 메서드·감시·판정 기록·후보 엔진 사본·투영/비교)와 그 리스너 등록, owner 기록을 센다."""
    import actions.dispatcher as disp_mod
    import perception.observation_delta as od
    from actions.dispatcher import ActionDispatcher
    from interface.server_tools import ToolsMixin
    from perception.public_ids import PublicPerceptionEngine
    from playwright.async_api import Page

    counts: Dict[str, Any] = {}

    def wrap(owner: Any, name: str, label: str) -> None:
        real = inspect.getattr_static(owner, name)
        fn = real.__func__ if isinstance(real, (staticmethod, classmethod)) else real
        counts.setdefault(label, 0)

        if inspect.iscoroutinefunction(fn):
            async def spy(*a: Any, **kw: Any) -> Any:
                counts[label] += 1
                return await fn(*a, **kw)
        else:
            def spy(*a: Any, **kw: Any) -> Any:  # type: ignore[misc]
                counts[label] += 1
                return fn(*a, **kw)
        if isinstance(real, staticmethod):
            spy = staticmethod(spy)  # type: ignore[assignment]
        monkeypatch.setattr(owner, name, spy)

    for name in dir(ToolsMixin):
        if name.startswith("_delta"):
            wrap(ToolsMixin, name, f"server.{name}")
    for name in ("candidate_copy", "adopt_candidate"):
        wrap(PublicPerceptionEngine, name, f"engine.{name}")
    for name, obj in vars(od).items():
        if inspect.isclass(obj) and obj.__module__ == od.__name__:
            for attr, member in vars(obj).items():
                if inspect.isfunction(member):
                    wrap(obj, attr, f"od.{name}.{attr}")
        elif inspect.isfunction(obj) and obj.__module__ == od.__name__:
            wrap(od, name, f"od.{name}")
    real_observe = ActionDispatcher._observe_body
    lives: List[Any] = []

    async def observe(self: Any, *a: Any, **kw: Any) -> Any:
        if lives and self is not lives[0]:
            counts["candidate_observe"] = counts.get("candidate_observe", 0) + 1
        return await real_observe(self, *a, **kw)

    monkeypatch.setattr(ActionDispatcher, "_observe_body", observe)
    real_on = Page.on

    def on(self: Any, event: str, f: Any) -> Any:
        mod = getattr(getattr(f, "__self__", f), "__module__", "") or getattr(f, "__module__", "")
        if mod == od.__name__ or type(getattr(f, "__self__", None)).__module__ == od.__name__:
            counts["page_listeners"] = counts.get("page_listeners", 0) + 1
        return real_on(self, event, f)

    monkeypatch.setattr(Page, "on", on)
    real_release = disp_mod.release_call_owner
    base_keys = {"watches", "watch", "nav", "create", "upstream", "egress_before", "approval_used", "tail_done",
                 "tail_upstream", "recipe_post"}

    def release(owner: Any) -> None:
        extra = [k for k in (owner or {}) if not isinstance(k, str) or k not in base_keys]
        counts["owner_records"] = counts.get("owner_records", 0) + len(extra)
        if extra:
            counts.setdefault("owner_keys", []).extend(map(repr, extra))  # type: ignore[union-attr]
        return real_release(owner)

    monkeypatch.setattr(disp_mod, "release_call_owner", release)
    counts["_lives"] = lives  # type: ignore[assignment]
    return counts


async def _drive(b: Any, site: str) -> None:
    """세 대상 조작·대상 밖 조작(type·키·selector)·관찰을 한 번씩."""
    a = await obs(b)
    assert (await call(b, "click", **arg(a, "Day01"))).success
    a = await obs(b)
    assert (await call(b, "check_box", checked=True, **arg(a, "Notify"))).success
    a = await obs(b)
    assert (await call(b, "select_option", value="S", **arg(a, "Size"))).success
    await v3.nav(b, site + "/form")
    a = await obs(b)
    assert (await call(b, "click", **arg(a, "Preview"))).success
    assert (await call(b, "type_text", text="x", **arg(a, "Query"))).success
    assert (await call(b, "press_key", key="Tab")).success
    assert (await call(b, "click", selector="#q2")).success


@pytest.mark.parametrize("on", [False, True])
async def test_off_runs_no_ws104_code_structurally(site, monkeypatch, on):
    """OFF: WS-104 함수 진입·리스너·owner 기록·후보 관찰이 모두 0(호출 수). ON 은 같은 흐름에서 0 이 아니다(시험이 비지 않음)."""
    counts = _ws104_spies(monkeypatch)
    async with server(site, "/check", observe_delta=on) as (b, p):
        counts["_lives"].append(b._dispatcher)  # type: ignore[union-attr]
        await _drive(b, site)
    used = {k: v for k, v in counts.items() if not k.startswith("_") and k != "owner_keys" and v}
    if on:
        assert used.get("server._delta_gated") and used.get("od.DocWatch.__init__") and used.get("candidate_observe")
        assert used.get("page_listeners") and used.get("owner_records"), used
    else:
        assert used == {}, (used, counts.get("owner_keys"))
