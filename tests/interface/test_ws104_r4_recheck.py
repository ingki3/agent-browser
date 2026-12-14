"""WS-104 R4 결정 — 판정 구간(입력 직전 ~ 후보 관찰 완료) 경계 고정 + publish 직전 재확인.

설계: `.hermes/plans/ws104-observation-delta.md` 'R4 결정' 절. 검증 보고 `report-verify-r3.md` P2(마지막 대조 뒤 페이지 타이머가
**기존** div 에 attachShadow + 폼 + requestSubmit 을 하면 문서 childList 기록도, window 로 오는 submit 도 없어 증분이 나갔다)의
재현(`verify-r3/timing.py` tail)을 두 지점으로 나눠 고정한다.

* 구간 안: 후보 관찰 **전**(격리 후보 관찰 진입 직전 훅)에 페이지 타이머가 기존 div 에 열린·닫힌 root + 폼을 붙여 제출 —
  4조작(click·check_box·select 변경·select 같은 값) 모두 후보를 버리고 원래 응답(효과는 그대로).
* 직전 재확인: 후보 관찰·마지막 대조 **뒤**, 재확인 지점(`_delta_recheck`) 앞 훅에서 같은 변화 — 후보가 있는 3조작은 후보를
  버린다(select 값 변경은 원래 후보가 없어 재확인 지점에 오지 않음 — 기존 생략 그대로임을 함께 단언).
  같은 훅에서 폼·shadow 와 무관한 글자 변화만 있으면 증분이 그대로 붙는다(과잉 생략 없음). 재확인 회수 실패도 버린다.
* 재확인 뒤 publish 까지 await 가 없다(소스 구조 단정). 남은 틈(재확인 뒤 ~ publish)은 단언하지 않는다 — 문서의 한계.
"""

from __future__ import annotations

import ast
import asyncio
import inspect
import textwrap
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any, Dict

import pytest

import test_ws104_observation_delta as v3
from test_run_cli import requires_chromium

pytestmark = requires_chromium

server, call, obs, arg, delta, hits, wire = v3.server, v3.call, v3.obs, v3.arg, v3.delta, v3.hits, v3.wire
spy_candidates = v3.spy_candidates

_CONTROLS = ("<button type=button onclick=\"act('click')\">Preview</button>"
             "<input id=c type=checkbox aria-label=Notify onchange=\"act('check')\">"
             "<select id=s aria-label=Size onchange=\"act('select')\"><option>S</option><option>M</option></select>"
             "<button hidden id=extra>Extra</button>")

#: 검증 R3 timing.py 모형: 이미 연결된 div(host)에 root 를 붙이고 그 안 폼을 requestSubmit(제출 핸들러는 기록 후 이동만 취소).
_SCRIPT = ("<script>function act(n){hits.push(n);extra.hidden=false}"
           "function late(mode){const r=host.attachShadow({mode});const f=document.createElement('form');"
           "r.appendChild(f);f.onsubmit=e=>{e.preventDefault();hits.push('submit')};f.requestSubmit()}"
           "function plain(){note.textContent='after'}</script>")

PAGE = v3.HEAD + _CONTROLS + "<div id=host><span>t</span></div><p id=note>before</p>" + _SCRIPT + v3.menu(6)


@pytest.fixture(scope="module")
def site():
    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):  # noqa: N802
            data = PAGE.encode()
            self.send_response(200)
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


def original(r: Any) -> bool:
    """후보를 버린 반환값: 증분 키 없음, 재관찰 유도 없음(원래 조작 결과 그대로)."""
    return delta(r) is None and "observation_delta" not in r.data and r.reobserve_required is False


OPS = [
    ("click", {}, "click"),
    ("check_box", {"checked": True}, "check"),
    ("select_option", {"value": "M"}, "select"),   # 변경
    ("select_option", {"value": "S"}, "select"),   # 같은 값(onchange 는 실행된다)
]
_IDS = ["click", "check", "select-change", "select-same"]
_NAMES = {"click": "Preview", "check_box": "Notify", "select_option": "Size"}


def _hook(monkeypatch: Any, method: str, state: Dict[str, Any], script: str, until: str) -> None:
    """ToolsMixin.<method> 진입 직전(조작 호출에서 한 번)에 페이지 타이머로 script 를 예약하고, 페이지가 until 을 참으로 만들
    때까지 기다린 뒤 원래 메서드를 부른다 — 변화가 그 지점 **앞**에서 끝났음이 결정적이다."""
    from interface.server_tools import ToolsMixin

    real = getattr(ToolsMixin, method)

    async def hooked(self: Any, *a: Any, **kw: Any) -> Any:
        page = state.get("page")
        if page is not None and not state.get("fired"):
            state["fired"] = True
            await page.evaluate(f"setTimeout(() => {{{script}}}, 0)")
            for _ in range(100):
                if await page.evaluate(until):
                    break
                await asyncio.sleep(0.01)
            state["done"] = bool(await page.evaluate(until))
        return await real(self, *a, **kw)

    monkeypatch.setattr(ToolsMixin, method, hooked)


async def _run(site: str, monkeypatch: Any, method: str, script: str, until: str, op: str, kw: Any) -> tuple:
    state: Dict[str, Any] = {}
    _hook(monkeypatch, method, state, script, until)
    async with server(site, "/", recipes=False) as (b, p):
        seen = spy_candidates(b, monkeypatch)
        a = await obs(b)
        state["page"] = p
        r = await call(b, op, **kw, **arg(a, _NAMES[op]))
        await asyncio.sleep(0.05)
        return r, seen, state, await hits(p), await p.is_visible("#extra")


# ------------------------------------------------------------------ 구간 안: 후보 관찰 전 시간차 제출


@pytest.mark.parametrize("mode", ["open", "closed"])
@pytest.mark.parametrize("op, kw, mark", OPS, ids=_IDS)
async def test_existing_host_submit_before_candidate_omits(site, monkeypatch, op, kw, mark, mode):
    r, seen, state, got, shown = await _run(site, monkeypatch, "_delta_candidate", f"late('{mode}')",
                                            "window.hits.includes('submit')", op, kw)
    assert state.get("done"), state
    assert r.success and got == [mark, "submit"] and shown, (r.error_message, got)
    assert len(seen) == 1 and original(r), wire(r)


# ------------------------------------------------------------------ 직전 재확인: 후보 관찰 뒤 ~ 재확인 전


@pytest.mark.parametrize("mode", ["open", "closed"])
@pytest.mark.parametrize("op, kw, mark", OPS, ids=_IDS)
async def test_existing_host_submit_before_recheck_drops_candidate(site, monkeypatch, op, kw, mark, mode):
    r, seen, state, got, shown = await _run(site, monkeypatch, "_delta_recheck", f"late('{mode}')",
                                            "window.hits.includes('submit')", op, kw)
    if kw.get("value") == "M":
        # select 값 변경은 선택 문맥이 바뀌어 후보 자체가 없다(기존 생략: 재관찰 true) — 재확인 지점에 오지 않는다.
        assert "fired" not in state and r.success and got == [mark] and shown, (state, got)
        assert len(seen) == 1 and delta(r) is None and r.reobserve_required is True, wire(r)
        return
    assert state.get("done"), state  # 훅이 실제로 재확인 지점 앞에서 돌았다
    assert r.success and got == [mark, "submit"] and shown, (r.error_message, got)
    assert len(seen) == 1 and original(r), wire(r)


@pytest.mark.parametrize("op, kw, mark", OPS[:2], ids=_IDS[:2])
async def test_plain_change_before_recheck_keeps_delta(site, monkeypatch, op, kw, mark):
    """같은 지점의 폼·shadow 무관 글자 변화는 재확인을 통과한다 — 증분 유지(과잉 생략 없음)."""
    r, seen, state, got, _ = await _run(site, monkeypatch, "_delta_recheck", "plain()",
                                        "note.textContent === 'after'", op, kw)
    assert state.get("done"), state
    assert r.success and got == [mark], (r.error_message, got)
    assert len(seen) == 1 and [e["name"] for e in delta(r)["added"]] == ["Extra"], wire(r)


async def test_recheck_unreadable_drops_candidate(site, monkeypatch):
    """재확인에서 구조 감시를 회수하지 못하면(판정 불명) 후보를 버린다."""
    from interface.server_tools import ToolsMixin
    from perception.observation_delta import SubmitWatch

    real_recheck, real_structure = ToolsMixin._delta_recheck, SubmitWatch.structure
    state = {"in": False, "calls": 0}

    async def recheck(self: Any, cand: Any) -> Any:
        state["in"] = True
        try:
            return await real_recheck(self, cand)
        finally:
            state["in"] = False

    async def structure(self: Any, gen: int, final: bool = False) -> Any:
        if state["in"]:
            state["calls"] += 1
            return None
        return await real_structure(self, gen, final)

    monkeypatch.setattr(ToolsMixin, "_delta_recheck", recheck)
    monkeypatch.setattr(SubmitWatch, "structure", structure)
    async with server(site, "/", recipes=False) as (b, p):
        seen = spy_candidates(b, monkeypatch)
        a = await obs(b)
        r = await call(b, "click", **arg(a, "Preview"))
        assert r.success and await hits(p) == ["click"], r.error_message
        assert state["calls"] == 1 and len(seen) == 1 and original(r), (state, wire(r))


# ------------------------------------------------------------------ 구조: 재확인 → publish 사이 await 0


def test_no_await_between_recheck_and_publish():
    """_route_tool_call(공개 호출 본문)에서 직전 재확인 호출과 동기 확정(_delta_publish) 사이에 await 가 없다 — 재확인은 확정 바로 앞이다."""
    from interface.server_tools import ToolsMixin

    tree = ast.parse(textwrap.dedent(inspect.getsource(ToolsMixin._route_tool_call)))
    marks = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Await):
            fn = getattr(node.value, "func", None)
            marks.append((node.lineno, "recheck" if getattr(fn, "attr", "") == "_delta_recheck" else "await"))
        elif isinstance(node, ast.Call) and getattr(node.func, "attr", "") == "_delta_publish":
            marks.append((node.lineno, "publish"))
    marks.sort()
    kinds = [k for _, k in marks]
    assert kinds.count("recheck") == 1 and kinds.count("publish") == 1, marks
    i, j = kinds.index("recheck"), kinds.index("publish")
    assert i < j and "await" not in kinds[i + 1:j], marks
