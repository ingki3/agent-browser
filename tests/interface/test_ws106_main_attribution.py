"""WS-106 (#294) — 주 문서 click 즉시 판정의 자발 변화 귀속.

근거: .hermes/plans/ws106-107-plan.md(확정 1A — 같은 노드를 바꾼 진짜 효과의 거짓 실패는 수용),
.hermes/plans/ws106-evidence/review.md(P1·P2, 확정 권고 1–3). 측정 fixture 는 ws97-evidence/fxserver.py 의 ⑥(1초 시계)·
⑥c(250ms 광고)와 리뷰 scratch(probe·controls·edge·flows)를 저장소 시험 서버로 옮긴 것.

규칙(확정 권고 1·2):
* 주 문서 요소 click 의 즉시 결과가 **약한 신호**(text_changed·dom_delta)뿐일 때만 같은 문서의 **격리 world** 기록기로
  한 번 판정한다. 강한 신호(주소·새 탭·대상 속성·값·checked·문서 커밋·dialog)와 목적 신호는 귀속하지 않는다.
* 기각되면 기존 WS-97 늦은 효과 창으로 **한 번만** 넘긴다(재클릭 없음). 창이 근거 없이 끝나면 기존 E_TIMEOUT 3초 문구.
* 사후 관찰 300ms 를 기다릴 때는 대기 **전부터** 창의 문서·이력 기준과 이벤트를 보존한다(그 사이 pushState·이동·popup).
* 기록기 접근이 페이지에 부작용을 남기지 않는다(주 world 전역·MutationObserver 를 쓰지 않음).

실제 BrowserMCPServer.call_tool 경로, 로컬 http.server(127.0.0.1)만 쓴다. 공개 사이트 없음.
"""

from __future__ import annotations

import asyncio
import threading
import time
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any, Dict, List, Optional

import pytest

from actions import dispatcher as dmod
from interface.mcp_server import BrowserMCPServer, envelope_dict

from test_run_cli import requires_chromium  # noqa: F401

pytestmark = requires_chromium

#: 모든 페이지 공통: 실제로 발송된 클릭 수(capture 단계 — 페이지 핸들러와 무관).
_HITS = "<script>window.hits=0;document.addEventListener('click',()=>window.hits++,true)</script>"
#: 250ms 광고 회전(같은 노드 재사용) — ⑥c.
_AD = ("<p id=c>0</p><script>window.ticks=0;window.period=250;window.lastTick=performance.now();let n=0;setInterval(()=>{"
       "document.getElementById('c').textContent='ad'+(++n);window.ticks++;window.lastTick=performance.now()},250)"
       "</script>")
#: 100ms 광고(같은 노드 재사용) — 변형 시험용. 액션 창(약 250ms)마다 틱이 여러 번 들어와 즉시 틱이 위상과 무관하게 보장된다.
_AD100 = ("<p id=c>0</p><script>window.ticks=0;let n=0;setInterval(()=>{document.getElementById('c').textContent="
          "'ad'+(++n);window.ticks++},100)</script>")
#: 100ms 시계(목적 신호 분리용 — 빠른 자발 변화).
_FAST = ("<p id=c>0</p><script>window.ticks=0;setInterval(()=>{document.getElementById('c').textContent="
         "String(performance.now());window.ticks++},100)</script>")
#: 클릭 %d ms 뒤 동작 + 같은 노드(#c)의 틱 두 번 — 클릭 20ms 뒤(액션 창)·480ms 뒤(사후 관찰 창). 리뷰 controls 'with'(100·390ms
#: 자발 틱)를 클릭 시각 기준으로 고정해 부하에서도 '액션 창 + 사후 창에서 바뀐 노드 = 자발' 이 되게 한다.
_GAP = ("<button onclick=\"setTimeout(()=>{%s},%d)\">Go</button><p id=c>0</p>"
        "<script>window.tick=()=>{c.textContent=String(performance.now())};document.addEventListener('mousedown',"
        "()=>{setTimeout(window.tick,20);setTimeout(window.tick,480)},true)</script>")
#: 클릭 전에 단 한 번 바뀌고 끝나는 별도 노드(검증 r0 P2 oldmenu·oldfocus·oldshadow — 기록 장착 뒤가 되게 350ms) — 조용하지 않지만 자발 노드는 #c 뿐.
_NOISE = "<p id=c>0</p><script>setTimeout(()=>{document.getElementById('c').textContent='finished'},350)</script>"

PAGES: Dict[str, str] = {
    # 정상 클릭(⓪·⓪b·토글·목록 추가·글자 없는 노드 추가·표시 전환·열린 shadow)
    "f0": '<button onclick="document.getElementById(\'m\').textContent=\'완료\'">Go</button><p id=m></p>',
    "f0b": '<a target=_blank href="/t">Go</a>',
    "toggle": "<button aria-pressed=false onclick=\"this.setAttribute('aria-pressed','true')\">Go</button>",
    "listadd": ("<ul id=l><li>one</li></ul><button onclick=\"l.append(Object.assign(document.createElement('li'),"
                "{textContent:'item '+l.children.length}))\">Go</button>"),
    "domadd": "<div id=m></div><button onclick=\"m.append(document.createElement('i'))\">Go</button>",
    "show": "<div id=m hidden>hello shown</div><button onclick=\"m.hidden=false\">Go</button>",
    "showcls": ("<style>.x{display:none}</style><div id=m class=x>hello shown</div>"
                "<button onclick=\"m.className=''\">Go</button>"),
    "shadow": ("<div id=m></div><script>m.attachShadow({mode:'open'}).innerHTML='<span>old</span>'</script>"
               "<button onclick=\"m.shadowRoot.firstChild.textContent='changed'\">Go</button>"),
    "shadow-inner": ("<div id=host></div><script>const r=host.attachShadow({mode:'open'});"
                     "r.innerHTML='<button id=b>Go</button><p id=done hidden>주문이 확정되었습니다</p>';"
                     "r.getElementById('b').addEventListener('click',()=>{r.getElementById('done').hidden=false})"
                     "</script>"),
    "focuscss": ("<style>#w .l{display:none}#w:focus-within .l{display:block}</style>"
                 "<div id=w><button>Go</button><div class=l>menu item</div></div>"),
    # 자발 페이지 — ⑥c 무반응 / 별도 노드 효과 / 같은 노드 효과(수용한 거짓 실패) / 독립 강한 효과
    "f6c": _AD + "<button>Go</button>",
    "ad-other": _AD + "<p id=m></p><button onclick=\"m.textContent='real'\">Go</button>",
    "ad-same": _AD + "<button onclick=\"c.textContent='real';window.did=1\">Go</button>",
    "ad-toggle": _AD + ("<button aria-pressed=false onclick=\"this.setAttribute('aria-pressed','true');"
                        "c.textContent='real'\">Go</button>"),
    "ad-blank": _AD + '<a target=_blank href="/t">Go</a>',
    "ad-link": _AD + '<a href="/done">Go</a>',
    "ad-alert": _AD + "<button onclick=\"alert('바로')\">Go</button>",
    "ad-listadd": _AD + ("<ul id=l><li>one</li></ul><button onclick=\"l.append(Object.assign("
                         "document.createElement('li'),{textContent:'item'}))\">Go</button>"),
    "ad-domadd": _AD + "<div id=m></div><button onclick=\"m.append(document.createElement('i'))\">Go</button>",
    # 열린 shadow·표시 전환의 자발/효과 양방향
    "ad-shadow": ("<div id=h></div><button>Go</button><script>window.ticks=0;const r=h.attachShadow({mode:'open'});"
                  "r.innerHTML='<p>0</p>';let n=0;setInterval(()=>{r.firstChild.textContent='ad'+(++n);window.ticks++},100)"
                  "</script>"),
    "ad-shadow-other": ("<div id=h></div><div id=g></div><button onclick=\"g.shadowRoot.firstChild.textContent="
                        "'changed'\">Go</button><script>window.ticks=0;const r=h.attachShadow({mode:'open'});"
                        "r.innerHTML='<p>0</p>';g.attachShadow({mode:'open'}).innerHTML='<span>old</span>';"
                        "let n=0;window.period=250;window.lastTick=performance.now();setInterval(()=>{"
                        "r.firstChild.textContent='ad'+(++n);window.ticks++;window.lastTick=performance.now()},250)</script>"),
    "ad-show": ("<div id=m>hello flicker</div><button>Go</button><script>window.ticks=0;window.period=250;"
                "window.lastTick=performance.now();setInterval(()=>{m.hidden=!m.hidden;window.ticks++;"
                "window.lastTick=performance.now()},250)</script>"),
    "ad-show-real": _AD + "<div id=m hidden>hello shown</div><button onclick=\"m.hidden=false\">Go</button>",
    "ad-attr": _AD100 + ("<div id=e></div><span id=s></span><b id=lbl>label</b><button onclick=\"e.setAttribute("
                      "'data-x','1');s.className='y';lbl.setAttribute('aria-busy','true')\">Go</button>"),
    "ad-focuscss": _AD100 + ("<style>#w .l{display:none}#w:focus-within .l{display:block}</style>"
                          "<div id=w><button>Go</button><div class=l>menu item</div></div>"),
    # 매번 자식을 갈아 끼운 뒤 글자를 쓰는 광고(리뷰 P2 — 반복 교체된 부모와 새 자식)
    "rotate": ("<div id=slot><p>old</p></div><button>Go</button><script>window.ticks=0;setInterval(()=>{"
               "const n=document.createElement('p');slot.replaceChildren(n);n.textContent=String(performance.now());"
               "window.ticks++},120)</script>"),
    # 목적 신호: 빠른 시계 + 편집 칸
    "ad-input": _FAST + "<input aria-label=Go>",
    # ⑥ 1초 시계(노드 재사용) — 마지막 틱 시각을 남겨 위상을 맞춘다
    "f6": ("<p id=c>0</p><button>Go</button><script>window.ticks=0;window.lastTick=performance.now();let n=0;"
           "setInterval(()=>{document.getElementById('c').textContent=String(++n);window.ticks++;"
           "window.lastTick=performance.now()},1000)</script>"),
    # 300ms 관찰 중 이동·pushState·popup·dialog(리뷰 P1 대기 공백)
    "gap-push": _GAP % ("history.pushState({},'','/done')", 420),
    "gap-nav": _GAP % ("location.href='/done'", 420),
    "gap-popup": _GAP % ("window.open('/t')", 420),
    "gap-alert": _GAP % ("alert('늦은 알림')", 420),
    "gap-text": _GAP % ("c.textContent='late text'", 420),
    # 기준선 짧음·충분함(리뷰 edge cold·tick·tickok)
    "tick-click": ("<button>Go</button><p id=c>0</p><script>window.tick=()=>{c.textContent=String(performance.now())};"
                   "document.addEventListener('mousedown',()=>{setTimeout(window.tick,20);setTimeout(window.tick,480)},"
                   "true)</script>"),
    "tick": "<button>Go</button><p id=c>0</p><script>window.tick=()=>{c.textContent=String(performance.now())}</script>",
    "tickok": ("<button onclick=\"m.textContent='real'\">Go</button><p id=c>0</p><p id=m></p>"
               "<script>window.tick=()=>{c.textContent=String(performance.now())}</script>"),
    # 기록기 부작용 감시: 주 world 전역·MutationObserver 사용을 페이지가 기록
    "poison": (_AD100 + "<p id=out>clean</p><button>Go</button><script>window.moOpts=[];"
               "const ob=MutationObserver.prototype.observe;MutationObserver.prototype.observe=function(t,o){"
               "window.moOpts.push(JSON.stringify(o||{}));return ob.call(this,t,o)};"
               "for(const k of ['__abMainRec','__abTopRec']){Object.defineProperty(window,k,{configurable:true,"
               "get(){out.textContent='RECORDER SIDE EFFECT';return undefined},set(v){out.textContent="
               "'RECORDER SIDE EFFECT'}})}</script>"),
    "poison-other": (_AD100 + "<p id=out>clean</p><p id=m></p><button onclick=\"m.textContent='real'\">Go</button>"
                     "<script>window.moOpts=[];const ob=MutationObserver.prototype.observe;"
                     "MutationObserver.prototype.observe=function(t,o){window.moOpts.push(JSON.stringify(o||{}));"
                     "return ob.call(this,t,o)}</script>"),
    # batch·재생·치유(리뷰 flows)
    "flow": ("<div><button id=go data-testid=go onclick=\"window.fire()\">Go</button></div><p id=c>0</p>"
             "<p id=out>old</p><button onclick=\"nextHits++;this.textContent='done'\">Next</button><script>"
             "window.fired=0;window.nextHits=0;window.fire=()=>{fired++;if(window.good)out.textContent='real'};"
             "setInterval(()=>c.textContent=String(performance.now()),110)</script>"),
    "t": "<h1>새 탭 대상</h1>",
    "done": "<h1>예약이 확정되었습니다</h1>",
}


#: R1 (검증 r0) 반례 — 속성 안 JS 문자열은 백틱.
PAGES.update({
    # P1: 같은 slot 이 자식 하위 트리(div>b)를 갈아 끼우고 그 아래 b 에 글자를 쓰는 광고 — 하위 트리 전체가 자발 부모 몫
    "nested": ("<div id=slot></div><button>Go</button><script>window.ticks=0;let n=0;setInterval(()=>{"
               "slot.innerHTML='<div><b id=c></b></div>';document.getElementById('c').textContent='ad'+(++n);"
               "window.ticks++},100)</script>"),
    # P1: 광고 + pointerenter 로 별도 Label 에 CSS 규칙 없는 class — 보이는 것이 바뀌지 않는 속성은 효과가 아니다
    "ad-mark": _AD100 + '<span id=m>Label</span><button onpointerenter="m.classList.add(`tracking`)">Go</button>',
    # P1: 장착 뒤(160ms) 생긴 열린 shadow 광고 — 처음 본 root 의 과거를 조용했다고 보지 않는다
    "lazy": ("<button>Go</button><div id=host></div><script>window.ticks=0;setTimeout(()=>{const sr=host.attachShadow("
             "{mode:'open'});sr.innerHTML='<p>0</p>';let i=0;setInterval(()=>{sr.firstChild.textContent='ad'+(++i);"
             "window.ticks++},70)},160)</script>"),
    # P2: 클릭 전에 한 번만 바뀐 별도 노드(#c) + 진짜 표시 효과 — 버튼 조상 class·:focus-within·기존 host 의 새 root
    "old-menu": _NOISE + ("<style>#panel:not(.expanded) #m{display:none}</style><section id=panel>"
                          '<button onclick="panel.classList.add(`expanded`)">Go</button><div id=m>Result</div></section>'),
    "old-focus": _NOISE + ("<style>section:not(:focus-within) #m{display:none}</style><section><button>Go</button>"
                           "<div id=m>Result</div></section>"),
    "old-shadow": _NOISE + ('<div id=host></div><button onclick="host.attachShadow({mode:`open`}).innerHTML='
                            '`<span>Result</span>`">Go</button>'),
    # P1 취소: 450ms 뒤 replaceState 만 — 창 근거가 아니다(기준 E_TIMEOUT)
    "stale": '<button onclick="setTimeout(()=>history.replaceState({},``,`/done`),450)">Go</button>',
    # P2 dialog(검증 r0 mixed·alarm 의 시각 그대로): 380ms alert + 450ms pushState / 즉시 진짜 글자(장착 뒤 붙인 열린 root 안 — 관찰 길이가 짧아 300ms 관찰을 탄다) + 300ms alert
    "gap-alert-push": _GAP % ("alert(`늦은 알림`);window.alerted=1", 380) + (
        "<script>document.addEventListener('mousedown',()=>setTimeout(()=>history.pushState({},'','/done'),450),true)"
        "</script>"),
    "alarm": ('<div id=host></div><button onclick="host.shadowRoot.firstChild.textContent=`done`;'
              'setTimeout(()=>{alert(`later`);window.alerted=1},300)">Go</button>'),
})


def _html(body: str) -> bytes:
    return ("<!doctype html><html><head><meta charset=utf-8><title>fx</title></head><body>" + body + _HITS
            + "</body></html>").encode()


@pytest.fixture
def site():
    class H(BaseHTTPRequestHandler):
        def log_message(self, *a: Any) -> None:  # noqa: ANN401
            pass

        def do_GET(self) -> None:  # noqa: N802
            name = urllib.parse.urlparse(self.path).path.strip("/")
            if name == "robots.txt":
                body, code, ctype = b"User-agent: *\nAllow: /\n", 200, "text/plain"
            elif name in PAGES:
                body, code, ctype = _html(PAGES[name]), 200, "text/html; charset=utf-8"
            else:
                body, code, ctype = b"nf", 404, "text/plain"
            try:
                self.send_response(code)
                self.send_header("Content-Type", ctype)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
            except (BrokenPipeError, ConnectionResetError):
                pass

    srv = ThreadingHTTPServer(("127.0.0.1", 0), H)
    srv.daemon_threads = True
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    try:
        yield f"http://127.0.0.1:{srv.server_address[1]}"
    finally:
        srv.shutdown()
        srv.server_close()


def _server(**kw: Any) -> BrowserMCPServer:
    kw.setdefault("recipes", False)
    return BrowserMCPServer(headless_retry=False, **kw)


async def call(s: BrowserMCPServer, name: str, args: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    return envelope_dict(await s.call_tool("browser_" + name, dict(args or {})))


def _attr(s: BrowserMCPServer) -> Optional[Dict[str, Any]]:
    """이번 click 의 주 문서 귀속 판독(응답에는 싣지 않는 내부 기록). 판정하지 않았으면 None."""
    return s._dispatcher.__dict__.get("_main_attribution")  # noqa: SLF001


async def _nav(s: BrowserMCPServer, base: str, page: str) -> None:
    tl = (await call(s, "tab_control", {"command": "list"})).get("data") or {}
    for t in (tl.get("tabs") or [])[1:]:
        await call(s, "tab_control", {"command": "close", "tab_id": t["tab_id"]})
    nav = await call(s, "navigate", {"url": f"{base}/{page}", "wait_until": "load"})
    assert nav["success"], nav


async def _target(s: BrowserMCPServer) -> Dict[str, Any]:
    o = await call(s, "observe_page", {})
    ob = o["data"]["observation"]
    el = next(e for e in ob["elements"] if (e.get("name") or "").strip() == "Go")
    return {"element_id": el["element_id"], "epoch": ob["snapshot_epoch"]}


async def _click(s: BrowserMCPServer, target: Dict[str, Any]) -> Dict[str, Any]:
    t0 = time.perf_counter()
    r = await call(s, "click", target)
    r["lat_ms"] = (time.perf_counter() - t0) * 1000
    r["window"] = s._dispatcher.__dict__.get("_late_outcome")  # noqa: SLF001
    r["attr"] = _attr(s)
    r["truth"] = await s._page.evaluate("() => ({hits: window.hits, ticks: window.ticks, path: location.pathname})")
    return r


async def _aligned_click(s: BrowserMCPServer, target: Dict[str, Any], period: float, offset: float) -> Dict[str, Any]:
    """자발 틱의 위상을 맞춰 click — 다음 틱이 click 호출 시작 뒤 offset ms 에 오게 한다(즉시 틱 보장, 페이지의 lastTick)."""
    left = await s._page.evaluate(f"() => {period} - (performance.now() - window.lastTick)")
    wait = (left - offset) if left > offset else (left + period - offset)
    await asyncio.sleep(max(0.0, wait) / 1000)
    return await _click(s, target)


async def run(s: BrowserMCPServer, base: str, page: str, think: float = 0.5) -> Dict[str, Any]:
    """fixture 를 열고 관찰 → 생각 시간(기준선) → element_id click."""
    await _nav(s, base, page)
    target = await _target(s)
    await asyncio.sleep(think)
    period = await s._page.evaluate("() => window.period || 0")
    if period:  # 자발 틱 페이지: 다음 틱이 click 시작 130ms 뒤에 오게(즉시 틱 보장)
        return await _aligned_click(s, target, period, 130)
    return await _click(s, target)


def _late_msg() -> str:
    return dmod.click_unsatisfied_message(window_entered=True, document_aborted=False)


def _expect_rejected_failure(r: Dict[str, Any]) -> None:
    """기존 WS-97 창 실패 모양(기준 E_TIMEOUT 3초 문구·두 flag·새 data 키 없음) + 클릭은 한 번만 발송."""
    assert r["truth"]["hits"] == 1, r["truth"]  # 재클릭 없음
    assert r["success"] is False, r
    assert r["error_code"] == "E_TIMEOUT", r
    assert r["retry_safe"] is False and r["reobserve_required"] is True, r
    assert r["error_message"] == _late_msg(), r["error_message"]
    assert r["window"] == "none", r["window"]
    data = r.get("data") or {}
    assert not any(k in data for k in ("dialogs", "tabs_changed", "opened_tab_ids", "top_change_attribution")), data
    assert not any(not str(x).startswith("focus_moved") for x in data.get("signals") or []), data


def _expect_attribution_rejected(r: Dict[str, Any]) -> None:
    """판정이 실제로 귀속 경로를 탔다(즉시 약한 변화가 있었고 자발 노드로 기각) — 비공허 확인."""
    a = r["attr"]
    assert isinstance(a, dict), r
    assert a["act"] >= 1 and a["spontaneous"] >= 1 and a["effect"] == 0, a


# ------------------------------------------------------------------ 수용: ⑥c 0/5, ⑥ 0/8


async def test_f6c_ad_rotation_noop_click_fails_five_of_five(site):
    """⑥c(250ms 광고, 같은 노드 재사용): 기준 5/5 거짓 성공 → 0/5. 매회 클릭 전 틱과 실제 발송 1회, 즉시 틱이 든 회차의 귀속
    기각을 확인한다."""
    exercised = 0
    async with _server() as s:
        for _ in range(5):
            await _nav(s, site, "f6c")
            target = await _target(s)
            await asyncio.sleep(0.5)
            r = await _aligned_click(s, target, 250, 130)
            assert r["truth"]["ticks"] >= 3, r["truth"]  # 클릭 전 틱(기준선)이 있었다
            _expect_rejected_failure(r)
            if r["attr"] is not None:
                _expect_attribution_rejected(r)  # 즉시 틱이 액션 창에 들어와 귀속 판정이 기각했다
                exercised += 1
    assert exercised >= 3, exercised  # 위상을 맞춰 대부분 회차가 귀속 경로를 탄다(부하로 틱이 창 밖이면 기준과 같은 창 실패)


async def test_f6_one_second_clock_noop_click_fails_eight_of_eight(site):
    """⑥(1초 시계, 노드 재사용, 기준선 2초 이상): 기준 1~2/8 거짓 성공 → 0/8. 위상을 클릭 시작 뒤 20~195ms 로 맞춰
    즉시 틱이 실제로 액션 창에 들어온 회차를 세고(비공허), 모든 회차가 기존 문구로 실패한다."""
    exercised = 0
    async with _server() as s:
        for i in range(8):
            await _nav(s, site, "f6")
            target = await _target(s)
            await asyncio.sleep(2.0)
            r = await _aligned_click(s, target, 1000, 20 + 25 * i)  # 다음 틱이 click 시작 뒤 20~195ms
            assert r["truth"]["ticks"] >= 2, r["truth"]  # 기준선(2초)에 이전 틱이 있었다
            _expect_rejected_failure(r)
            if r["attr"] is not None and r["attr"]["act"] >= 1:
                _expect_attribution_rejected(r)
                exercised += 1
    assert exercised >= 3, exercised


async def test_clock_page_late_text_window_fails_after_immediate_tick(site):
    """⑥b 강화(리뷰 P1): 빠른 광고로 클릭 전·즉시 틱을 보장하면 즉시 판정은 기각되고, 창에 넘어가 1.5초 뒤 진짜 글자
    변화(#m)가 실제로 있었어도 창 근거가 아니라 실패로 고정된다(WS-97 규칙 그대로, 귀속은 한 번)."""
    PAGES["ad-late"] = _AD100 + ("<button onclick=\"setTimeout(()=>{m.textContent='조회 완료'},1500)\">Go</button>"
                              "<p id=m></p>")
    async with _server() as s:
        r = await run(s, site, "ad-late")
        late = await s._page.evaluate("() => document.getElementById('m').textContent")
    assert late == "조회 완료"
    _expect_attribution_rejected(r)
    _expect_rejected_failure(r)


# ------------------------------------------------------------------ 정상 클릭: 성공 유지(기준선 짧음·충분함)


@pytest.mark.parametrize("page", ["f0", "f0b", "toggle", "listadd", "domadd", "show", "showcls", "shadow",
                                  "shadow-inner", "focuscss"])
@pytest.mark.parametrize("think", [0.0, 0.5])
async def test_normal_clicks_still_succeed(site, page, think):
    """정상 클릭(⓪·⓪b·토글·목록 추가·글자 없는 노드 추가·표시 전환(hidden·class)·열린 shadow 글자·shadow 안 버튼의
    hidden 해제·:focus-within CSS 표시)은 기준선이 짧든 충분하든 성공, 창에 들어가지 않는다."""
    async with _server() as s:
        r = await run(s, site, page, think=think)
    assert r["truth"]["hits"] == 1, r["truth"]
    assert r["success"] is True, (r.get("error_code"), r.get("error_message"), r.get("data"), r["attr"])
    assert r["window"] is None, r["window"]
    if page == "toggle":
        assert "element_attr_changed" in r["data"]["signals"], r["data"]
    if page == "f0b":
        assert any(x.startswith("new_tab") for x in r["data"]["signals"]), r["data"]


async def test_open_shadow_mock_site_click_is_seen(site):
    """리뷰 실측 회귀(tests/actions/test_actions.py::test_open_shadow_click_effect_is_seen) — s06 열린 shadow 의 hidden
    해제는 shadow 안 기록으로 효과다(mock_sites s06 과 같은 구조, 서버 경로)."""
    async with _server() as s:
        await _nav(s, site, "shadow-inner")
        await asyncio.sleep(0.4)
        r = await _click(s, await _target(s))
        shown = await s._page.evaluate("() => !host.shadowRoot.getElementById('done').hidden")
    assert shown is True
    assert r["success"] is True, (r.get("error_code"), r["attr"])
    assert r["attr"] is not None and r["attr"]["effect"] >= 1, r["attr"]


# ------------------------------------------------------------------ 자발 페이지 위의 진짜 효과


@pytest.mark.parametrize("page", ["ad-other", "ad-listadd", "ad-domadd", "ad-shadow-other", "ad-show-real",
                                  "ad-focuscss"])
async def test_real_effect_outside_spontaneous_node_succeeds(site, page):
    """자발 노드 밖(다른 노드 글자·목록 추가·글자 없는 노드 추가·다른 shadow·hidden 해제)을 바꾼 진짜 효과는 성공."""
    async with _server() as s:
        r = await run(s, site, page)
    assert r["truth"]["hits"] == 1
    assert r["success"] is True, (r.get("error_code"), r.get("error_message"), r["attr"])
    assert r["window"] is None
    assert r["attr"] is not None and r["attr"]["effect"] >= 1, r["attr"]


async def test_real_effect_on_spontaneous_node_is_accepted_false_failure(site):
    """수용한 거짓 실패(사용자 결정 1A): 자발 노드(광고 칸) 자체를 바꾼 진짜 효과는 E_TIMEOUT(docs/limitations.md)."""
    async with _server() as s:
        r = await run(s, site, "ad-same")
        did = await s._page.evaluate("() => window.did")
    assert did == 1  # 효과는 실제로 있었다
    _expect_attribution_rejected(r)
    _expect_rejected_failure(r)


@pytest.mark.parametrize("page,signal", [("ad-toggle", "element_attr_changed"), ("ad-blank", "new_tab"),
                                         ("ad-link", "url_changed"), ("ad-alert", "dialog_opened")])
async def test_independent_strong_effect_is_not_attributed(site, page, signal):
    """독립 강한 효과(대상 aria-pressed·새 탭·문서 이동·즉시 dialog)는 자발 페이지에서도 귀속하지 않고 성공 — 같은 노드
    (광고 칸)를 함께 바꿔도 실패로 뒤집지 않는다."""
    async with _server() as s:
        r = await run(s, site, page)
    assert r["truth"]["hits"] == 1 or page == "ad-link"
    assert r["success"] is True, (r.get("error_code"), r.get("error_message"), r.get("data"))
    assert r["window"] is None
    assert r["attr"] is None, r["attr"]  # 귀속 판독 자체가 없다
    assert any(x.startswith(signal) for x in r["data"]["signals"]), r["data"]


# ------------------------------------------------------------------ 열린 shadow·표시 전환·무관 속성·교체 광고: 자발 기각


@pytest.mark.parametrize("page", ["ad-shadow", "ad-show", "ad-attr", "rotate", "nested", "ad-mark", "lazy"])
async def test_spontaneous_variants_noop_click_fails(site, page):
    """무반응 클릭 + 열린 shadow 안 광고·스스로 깜빡이는 hidden·무관 속성(data-*·글자 없는 요소 class·aria-busy)·
    매번 자식을 갈아 끼우는 광고(새 자식은 자발 부모 몫)·R1: 자식 하위 트리(div>b)를 갈아 끼우고 손자에 글자를 쓰는 광고·
    pointerenter 로 별도 Label 에 붙는 CSS 없는 class(보이는 것 불변)·장착 뒤 생긴 열린 shadow 광고(처음 본 root 는 그때부터의
    관찰 길이) — 모두 실패."""
    exercised = 0
    reps = {"ad-show": 3, "nested": 2, "ad-mark": 2, "lazy": 2}.get(page, 1)
    async with _server() as s:
        # hidden 깜빡임은 액션 창에 짝수 번 들면 글자가 그대로다(즉시 약한 신호 없음 → 기준과 같은 창 실패) — 세 번 중 귀속 경로를 탄
        # 회차가 있어야 한다. 나머지 변형은 매 회차 탄다.
        for _ in range(reps):
            r = await run(s, site, page)
            assert r["truth"]["ticks"] >= 2, r["truth"]
            _expect_rejected_failure(r)
            a = r["attr"]
            if a is None and page == "ad-show":
                continue
            assert isinstance(a, dict) and a["effect"] == 0, a
            if page in ("rotate", "nested"):
                assert a["act"] >= 2 and a["spontaneous"] == a["act"], a  # 교체된 부모와 새 자식(손자까지) 모두 자발
            exercised += 1
    assert exercised >= (1 if page == "ad-show" else reps)


@pytest.mark.parametrize("page", ["old-menu", "old-focus", "old-shadow"])
async def test_real_display_effect_on_non_quiet_page_succeeds(site, page):
    """검증 r0 P2: 클릭 전에 별도 노드(#c)가 한 번 바뀐(조용하지 않은) 페이지에서 다른 노드의 진짜 표시 효과 — 버튼 조상 class 로
    결과 표시·:focus-within 표시·기존 host 에 열린 root 추가 — 는 기준처럼 성공(기록 act=0 일괄 기각 금지)."""
    async with _server() as s:
        r = await run(s, site, page)
        shown = await s._page.evaluate(
            "() => [document.getElementById('m')?.checkVisibility(), host?.shadowRoot?.textContent]"
            if page == "old-shadow" else "() => [document.getElementById('m').checkVisibility(), null]")
        c = await s._page.evaluate("() => c.textContent")
    assert c == "finished"  # 별도 노드는 클릭 전에 바뀌고 끝났다
    assert shown[0] is True or shown[1] == "Result", shown
    assert r["truth"]["hits"] == 1
    assert r["success"] is True, (r.get("error_code"), r.get("error_message"), r["attr"])
    assert r["window"] is None
    a = r["attr"]
    assert isinstance(a, dict) and a["quiet"] is False and a["effect"] >= 1, a


# ------------------------------------------------------------------ 목적과 효과 분리


async def test_purpose_signal_success_does_not_resurrect_rejected_text(site):
    """빠른 시계 + 편집 칸: 즉시 글자 변화는 기각되고 창 첫 주기 목적 신호(focus_target)로만 성공 — 기각한 text_changed 가
    결과 신호로 되살아나지 않는다(레시피 기대 신호에도 남지 않는다)."""
    async with _server() as s:
        r = await run(s, site, "ad-input")
    _expect_attribution_rejected(r)
    assert r["success"] is True, (r.get("error_code"), r.get("error_message"))
    assert r["window"] == "purpose", r["window"]
    signals = r["data"]["signals"]
    assert "focus_target" in signals, signals
    assert not any(x.startswith(("text_changed", "dom_delta")) for x in signals), signals
    from recipes.recorder import signal_kinds

    assert signal_kinds(signals) == [], signals


# ------------------------------------------------------------------ 300ms 관찰 중 이동·이벤트 보존


async def _gap_click(s: BrowserMCPServer, base: str, page: str) -> Dict[str, Any]:
    """기준선이 짧은 click(navigate 직후 selector) + 클릭 직후 100ms·390ms 자발 틱(리뷰 controls 'with')."""
    await _nav(s, base, page)
    await s._dispatcher._arm_main_recorder()  # noqa: SLF001 — 기준선을 지금부터(짧게) 고정한다(부하에도 < 300ms)
    t0 = time.perf_counter()
    r = await call(s, "click", {"selector": "button"})
    r["lat_ms"] = (time.perf_counter() - t0) * 1000
    r["window"] = s._dispatcher.__dict__.get("_late_outcome")  # noqa: SLF001
    r["attr"] = _attr(s)
    await asyncio.sleep(0.1)
    r["truth"] = await s._page.evaluate("() => ({hits: window.hits, path: location.pathname})") \
        if page not in ("gap-nav",) else {"hits": 1, "path": urllib.parse.urlparse(s._page.url).path}
    return r


def _expect_waited_and_rejected(r: Dict[str, Any]) -> None:
    a = r["attr"]
    assert isinstance(a, dict), r
    assert a["baseline_ms"] < dmod.TOP_SPONTANEOUS_WINDOW_MS <= a["post_ms"] + 5, a  # 사후 관찰 300ms 를 기다렸다
    assert a["spontaneous"] >= 1 and a["effect"] == 0, a


@pytest.mark.parametrize("rep", range(3))
async def test_push_state_during_observation_wait_is_kept(site, rep):
    """리뷰 3/3 누락 재현: 클릭 380ms 뒤 pushState 가 300ms 관찰 대기 중에 일어나도 창이 대기 전 이력 기준으로 잡아 성공."""
    async with _server() as s:
        r = await _gap_click(s, site, "gap-push")
    assert r["truth"]["path"] == "/done", r["truth"]
    _expect_waited_and_rejected(r)
    assert r["success"] is True, (r.get("error_code"), r.get("error_message"), r["attr"])
    assert r["window"] == "effect", r["window"]
    assert any(x.startswith("url_changed") and x.endswith("/done") for x in r["data"]["signals"]), r["data"]
    from recipes.recorder import signal_kinds

    assert signal_kinds(r["data"]["signals"]) == ["url_changed"], r["data"]  # 기각한 글자 변화는 기대 종류에 없다


@pytest.mark.parametrize("page,signal", [("gap-nav", "url_changed"), ("gap-popup", "new_tab")])
async def test_navigation_and_popup_during_observation_wait_are_kept(site, page, signal):
    """관찰 대기 중의 정상 문서 커밋·popup 도 놓치지 않는다(창 근거 ①·② 그대로)."""
    async with _server() as s:
        r = await _gap_click(s, site, page)
    if page == "gap-nav":
        # 대기 뒤 판독은 새 문서라 기록이 없다(귀속 불가 → 창) — 대기 조건(짧은 기준선)이 성립했음을 본다.
        assert isinstance(r["attr"], dict) and r["attr"]["baseline_ms"] < dmod.TOP_SPONTANEOUS_WINDOW_MS, r["attr"]
        assert r["lat_ms"] >= dmod.TOP_SPONTANEOUS_WINDOW_MS, r["lat_ms"]
    else:
        _expect_waited_and_rejected(r)
    assert r["success"] is True, (r.get("error_code"), r.get("error_message"), r["attr"])
    assert r["window"] == "effect", r["window"]
    assert any(x.startswith(signal) for x in r["data"]["signals"]), r["data"]


@pytest.mark.parametrize("page", ["gap-alert", "gap-text"])
async def test_late_dialog_or_text_during_observation_wait_is_not_promoted(site, page):
    """관찰 대기 중의 늦은 dialog·글자는 승격하지 않는다 — 기존 창 실패 모양(dialogs 키 없음)."""
    async with _server() as s:
        r = await _gap_click(s, site, page)
    _expect_waited_and_rejected(r)
    assert r["success"] is False and r["error_code"] == "E_TIMEOUT", r
    assert r["window"] == "none", r["window"]
    assert r["error_message"] == _late_msg()
    assert "dialogs" not in (r.get("data") or {}), r["data"]


async def test_dialog_during_observation_wait_is_not_attached_to_window_success(site):
    """검증 r0 P2 'mixed': 관찰 대기 중 alert(클릭 150ms 뒤) + 450ms pushState — URL 로 성공은 정상이지만 대기 중 dialog 는
    응답에 붙지 않고, 기각한 글자 변화도 신호 종류(레시피 기대)에 들어가지 않는다."""
    from recipes.recorder import signal_kinds

    async with _server() as s:
        r = await _gap_click(s, site, "gap-alert-push")
        alerted = await s._page.evaluate("() => window.alerted")
    assert alerted == 1  # dialog 는 실제로 떴다(처리됨)
    assert r["truth"]["path"] == "/done", r["truth"]
    _expect_waited_and_rejected(r)
    assert r["success"] is True and r["window"] == "effect", (r.get("error_code"), r["window"])
    assert "dialogs" not in r["data"], r["data"]
    assert signal_kinds(r["data"]["signals"]) == ["url_changed"], r["data"]["signals"]


async def test_dialog_during_wait_after_accepted_attribution_is_not_attached(site):
    """검증 r0 P2 'alarm': 즉시 진짜 글자 효과를 인정했어도(짧은 관찰 길이 → 300ms 관찰) 그 대기 중 뜬 alert 는 기준처럼 붙지
    않는다. 효과는 기록 장착 뒤에 붙인 열린 root 안이라(R1 lazy 규칙) 관찰 대기가 결정적으로 일어난다."""
    async with _server() as s:
        await _nav(s, site, "alarm")
        target = await _target(s)
        await asyncio.sleep(0.4)  # 장착이 끝난 뒤
        await s._page.evaluate("() => { host.attachShadow({mode: 'open'}).innerHTML = '<p>old</p>'; }")
        r = await _click(s, target)
        await asyncio.sleep(0.1)
        alerted = await s._page.evaluate("() => window.alerted")
    assert alerted == 1
    a = r["attr"]
    assert isinstance(a, dict) and a["effect"] >= 1 and a["post_ms"] + 5 >= dmod.TOP_SPONTANEOUS_WINDOW_MS, a
    assert r["success"] is True and r["window"] is None, (r.get("error_code"), r["window"])
    assert "dialogs" not in r["data"], r["data"]
    assert not any(str(x).startswith("dialog_opened") for x in r["data"]["signals"]), r["data"]


async def test_cancelled_click_does_not_leak_window_baseline(site):
    """검증 r0 P1 'cancel': 300ms 관찰 중 호출을 취소하면 그 호출의 창 기준(문서·이력·응답 감시)이 닫힌다 — 다른 문서의 다음
    click(450ms replaceState 만 = 창 근거 아님)은 대조처럼 E_TIMEOUT 이다(옛 loader 와 비교해 url_changed 성공 금지)."""
    import contextlib

    async with _server() as s:
        disp = s._dispatcher  # noqa: SLF001
        await _nav(s, site, "f0")
        await disp._arm_main_recorder()  # noqa: SLF001 — 짧은 기준선 → 인정 쪽이면 300ms 관찰 대기
        task = asyncio.create_task(call(s, "click", {"selector": "button"}))
        for _ in range(400):
            await asyncio.sleep(0.005)
            if task.done() or (disp.__dict__.get("_main_pre") is not None and disp.__dict__.get("_main_attribution")):
                break
        assert not task.done()
        assert disp.__dict__.get("_main_pre") is not None  # 관찰 대기 중 — 창 기준을 잡아 둔 상태에서 취소한다
        task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await task
        await asyncio.sleep(0.05)
        assert disp.__dict__.get("_main_pre") is None
        for _ in range(2):
            await _nav(s, site, "stale")
            await asyncio.sleep(0.6)
            r = await _click(s, {"selector": "button"})
            assert r["truth"]["path"] == "/done", r["truth"]  # replaceState 는 실제로 일어났다
            assert r["truth"]["hits"] == 1
            assert r["success"] is False and r["error_code"] == "E_TIMEOUT", (r.get("data"), r["window"])
            assert r["window"] == "none", r["window"]


# ------------------------------------------------------------------ 기준선 짧음·충분함


async def test_short_baseline_spontaneous_tick_waits_then_rejects(site):
    """기준선이 짧으면(기록 장착 직후) 첫 틱만 보고 판단하지 않는다 — 300ms 사후 관찰에서 다시 바뀐 노드는 자발 → 실패.
    (틱은 클릭 20ms·480ms 뒤 — 리뷰 edge 'cold' 의 110·390ms 자발 틱을 클릭 시각 기준으로 고정)"""
    async with _server() as s:
        await _nav(s, site, "tick-click")
        await s._dispatcher._arm_main_recorder()  # noqa: SLF001 — 짧은 기준선 고정
        r = await _click(s, {"selector": "button"})
    _expect_waited_and_rejected(r)
    _expect_rejected_failure(r)


async def test_sufficient_baseline_rejects_without_waiting(site):
    """기준선이 충분하면(0.5초 생각 시간 안에 이미 바뀐 노드) 사후 관찰 대기 없이 기각 — 창만 이어진다."""
    PAGES["tick-fast"] = PAGES["tick"] + "<script>setInterval(window.tick,100)</script>"
    async with _server() as s:
        r = await run(s, site, "tick-fast")
    a = r["attr"]
    assert isinstance(a, dict) and a["baseline_ms"] >= dmod.TOP_SPONTANEOUS_WINDOW_MS, a
    assert a["post_ms"] < dmod.TOP_SPONTANEOUS_WINDOW_MS, a
    _expect_rejected_failure(r)


async def test_sufficient_baseline_real_effect_succeeds_without_waiting(site):
    """기준선이 충분하고 자발 노드 밖 효과면 대기 없이 성공(정상 경로 비용 0)."""
    PAGES["tickok-fast"] = PAGES["tickok"] + "<script>setInterval(window.tick,100)</script>"
    async with _server() as s:
        r = await run(s, site, "tickok-fast")
    a = r["attr"]
    assert r["success"] is True, (r.get("error_code"), a)
    assert isinstance(a, dict) and a["effect"] >= 1 and a["post_ms"] < dmod.TOP_SPONTANEOUS_WINDOW_MS, a
    assert r["window"] is None


# ------------------------------------------------------------------ 기록기 부작용 없음·한 번만


async def test_recorder_access_leaves_no_page_side_effect(site):
    """확정 권고 1: 기록기는 주 문서 **격리 world** 에 산다 — 페이지가 주 world 의 MutationObserver.observe 와 기록기 전역
    이름에 덫을 놓아도 기록기 설정(속성 필터)이 한 번도 지나가지 않고, 전역 이름이 늘지 않고, 덫 문구도 없다. 판정은
    그대로 자발 기각(실패)·별도 노드 효과(성공)."""
    names = "() => Object.getOwnPropertyNames(window)"
    async with _server() as s:
        await _nav(s, site, "poison")
        target = await _target(s)
        names0 = set(await s._page.evaluate(names))
        await asyncio.sleep(0.5)
        r = await _click(s, target)
        page = await s._page.evaluate("() => ({out: out.textContent, opts: window.moOpts})")
        added = set(await s._page.evaluate(names)) - names0
        assert page["out"] == "clean", page
        assert not any("attributeFilter" in o or "hidden" in o for o in page["opts"]), page
        assert added == set(), added
        _expect_attribution_rejected(r)
        _expect_rejected_failure(r)
        ok = await run(s, site, "poison-other")
        opts = await s._page.evaluate("() => window.moOpts")
    assert not any("attributeFilter" in o for o in opts), opts
    assert ok["success"] is True and ok["attr"]["effect"] >= 1, (ok.get("error_code"), ok["attr"])


async def test_rejection_hands_over_to_window_once_without_reclick(site, monkeypatch):
    """기각 뒤 다른 효과가 없으면 기존 WS-97 창으로 **한 번만** 넘기고 재클릭하지 않는다 — 귀속 판독도 한 번(대기 시 두 번)."""
    entered: List[int] = []
    reads: List[int] = []
    orig_window = dmod.ActionDispatcher._late_effect_window
    orig_eval = dmod.ActionDispatcher.isolated_eval

    async def window(self, *a: Any, **k: Any):  # noqa: ANN202
        entered.append(1)
        return await orig_window(self, *a, **k)

    async def isolated(self, expression: str) -> Any:
        if expression.startswith(dmod._MAIN_RECORDER_READ_HEAD):  # noqa: SLF001
            reads.append(1)
        return await orig_eval(self, expression)

    monkeypatch.setattr(dmod.ActionDispatcher, "_late_effect_window", window)
    monkeypatch.setattr(dmod.ActionDispatcher, "isolated_eval", isolated)
    PAGES["f6c-fast"] = _AD100 + "<button>Go</button>"
    async with _server() as s:
        r = await run(s, site, "f6c-fast")
    _expect_attribution_rejected(r)
    _expect_rejected_failure(r)
    assert entered == [1], entered
    assert reads == [1], reads  # 기준선 충분(0.5초) — 대기 없는 한 번


# ------------------------------------------------------------------ 판정 규칙 표(순수 함수)


@pytest.mark.parametrize("read,ok", [
    (None, False),  # 판독 불가
    ({"act": 3, "spontaneous": 0, "effect": 3, "quiet": False, "overflow": True}, False),  # 넘침
    ({"act": 2, "spontaneous": 1, "effect": 1, "quiet": False, "overflow": False}, True),  # 자발 노드 밖 효과
    ({"act": 1, "spontaneous": 1, "effect": 0, "quiet": False, "overflow": False}, False),  # 자발뿐
    ({"act": 0, "spontaneous": 0, "effect": 0, "quiet": True, "overflow": False}, True),  # 기록 밖 변화 + 조용한 페이지
    ({"act": 0, "spontaneous": 0, "effect": 0, "quiet": False, "overflow": False}, False),  # 기록 밖 변화 + 자발 페이지
])
def test_main_attributable_rule_table(read, ok):
    assert dmod._main_attributable(read) is ok  # noqa: SLF001


# ------------------------------------------------------------------ batch·재생·치유 경로 일관


async def test_batch_replay_and_heal_paths_judge_the_same(site):
    """리뷰 flows: 실제 효과로 기록한 레시피를 무효과 페이지에서 재생·묶음 실행·치유 클릭 — 모두 같은 귀속 판정으로 실패
    (재생 action_failed·stopped_at 0·E_TIMEOUT, 묶음 다음 단계 미실행, 치유는 healed=true 로 한 번 발송 뒤 E_TIMEOUT)."""
    async with _server(recipes=True, profile="ws106") as s:
        # 기록: 실제 효과(#out) — 자발 시계 위에서도 별도 노드라 성공
        await _nav(s, site, "flow")
        await s._page.evaluate("() => { window.good = true; }")
        target = await _target(s)
        await asyncio.sleep(0.45)
        rec = await call(s, "click", target)
        assert rec["success"], (rec.get("error_code"), _attr(s))
        saved = await s.call_server_tool("browser_recipe", {"op": "save", "name": "ws106-flow", "last_n": 1})
        assert saved["success"], saved
        rid = saved["data"]["recipe"]["id"]
        # 재생: 효과 없음(good 없음) — 시계 글자만 바뀐다
        await _nav(s, site, "flow")
        await asyncio.sleep(0.45)
        rep = await s.call_server_tool("browser_recipe", {"op": "run", "id": rid})
        truth = await s._page.evaluate("() => [window.fired, window.nextHits, out.textContent]")
        assert truth == [1, 0, "old"], truth
        info = rep["data"]["recipe"]
        assert rep["success"] is False and info["reason"] == "action_failed" and info["stopped_at"] == 0, rep
        assert rep["data"]["step_result"]["error_code"] == "E_TIMEOUT", rep["data"]
        # 묶음: 첫 단계 실패로 다음 단계(Next)를 누르지 않는다
        await _nav(s, site, "flow")
        await asyncio.sleep(0.45)
        batch = await s.call_server_tool("browser_batch", {"steps": [
            {"action": "click", "target": {"role": "button", "name": name}} for name in ("Go", "Next")]})
        truth = await s._page.evaluate("() => [window.fired, window.nextHits, out.textContent]")
        assert truth == [1, 0, "old"], truth
        binfo = batch["data"]["batch"]
        assert batch["success"] is False and binfo["stopped_at"] == 0, batch
        assert batch["data"]["step_result"]["error_code"] == "E_TIMEOUT", batch["data"]
        # 치유: 관찰한 노드를 같은 testid 의 새 노드로 교체 → 치유 클릭 한 번, 같은 판정으로 실패
        await _nav(s, site, "flow")
        target = await _target(s)
        await s._page.evaluate("() => { go.remove(); const n = document.createElement('button'); n.dataset.testid = 'go';"
                               " n.textContent = 'Go'; n.onclick = fire; document.body.append(n); }")
        await asyncio.sleep(0.45)
        heal = await call(s, "click", target)
        truth = await s._page.evaluate("() => [window.fired, window.nextHits, out.textContent]")
    assert truth == [1, 0, "old"], truth
    assert heal["healed"] is True, heal
    assert heal["success"] is False and heal["error_code"] == "E_TIMEOUT", heal
