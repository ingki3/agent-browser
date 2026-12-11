"""WS-102 (#315): 커스텀 ARIA listbox 항목(role=option) 클릭이 값 불변인데 성공으로 보고되지 않는다.

확정 스펙(.hermes/plans/ws102-confirmed.md, ws102-evidence/v2-confirmed.md §2):
- role=option 이고 소유 listbox(조상 또는 aria-owns 유일)가 확인되는 클릭에만 선택 확인을 한다.
- 클릭 직전 그 노드(원본)와 소유자를 격리 world 에 보관하고 그 원본으로만 사후 판독한다(제거된 option 포함).
- 근거는 정확한 aria-selected 또는 확인된 소유 combobox 표시값과 이름의 정확한 일치뿐(부분 문자열·유사도 없음).
- 판독 결과: 확인된 선택(confirmed) / 확실한 불변(unchanged) / 판독 불가·대응 불명(unknown — 기존 판정 유지).
- 확실한 불변이면 재클릭 없이 기존 즉시 no-effect 모양(E_TIMEOUT, retry_safe=false, reobserve_required=true).
- 그 밖(정상·재선택·multi 변화·이동·축약 표시)은 기능을 끈 실행과 공개 봉투 바이트가 같다.

구조 모형은 라이브러리 실물이 아니라 구조를 닮은 독립 합성 모형이다(radix·headless·mui·react-select·datalist-ARIA).
로컬 loopback 서버만 쓴다(외부 요청 없음).
"""

from __future__ import annotations

import json
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any, Dict, Tuple
from urllib.parse import parse_qs, quote, urlsplit

import pytest

from test_scroll_navigation import requires_chromium  # noqa: E402

MODELS = ("radix", "headless", "mui", "react-select", "datalist")
#: 원래 선택 / 새 선택(이름) — 합성 값.
OLD, NEW = "Alpha", "Beta"


def widget(model: str, case: str) -> Tuple[str, str]:
    """구조 모형 HTML. case: normal·unchanged·reselect·multi·move·transform·contains·multi_same·noowner·generic."""
    multi = case in ("multi", "multi_same")
    already = case in ("reselect", "multi", "multi_same")
    name = "Beta (추천)" if case == "transform" else NEW
    shown = NEW if already else ("Beta Extra" if case == "contains" else OLD)
    if model == "headless":
        attrs = 'data-headlessui-state="active"'  # aria-selected 생략
    elif model == "react-select":
        attrs = 'aria-selected="false"'
    else:
        attrs = 'aria-selected="' + ("true" if already else "false") + '"'
    if model == "headless" and multi and case == "multi_same":
        attrs = 'aria-selected="true"'
    combo = f'<button id=combo role=combobox aria-controls=choices aria-expanded=true>{shown}</button>'
    if model in ("mui", "datalist"):
        combo = f'<input id=combo role=combobox aria-controls=choices aria-expanded=true value="{shown}">'
    if model == "react-select":
        # 표시는 별도 SingleValue, combobox 는 빈 검색 input — option 은 선택 뒤 제거된다.
        combo = (f'<div id=singleValue>{shown}</div>'
                 '<input id=combo role=combobox aria-controls=choices aria-expanded=true value="">')
    list_role = "group" if case == "noowner" else "listbox"
    opt_role = "button" if case == "generic" else "option"
    option = f'<div id=opt role={opt_role} tabindex=0 {attrs}>{name}</div>'
    box = (f'<div id=choices role={list_role} ' + ("aria-multiselectable=true" if multi else "")
           + f'>{option}<div role=option aria-selected=false>Gamma</div></div>')
    if case == "move":
        effect = "location.href='/arrived'"
    elif case == "multi":
        effect = ("o.setAttribute('aria-selected',o.getAttribute('aria-selected')==='true'?'false':'true');"
                  "R('#result').textContent='Changed multi'")
    elif case == "multi_same":
        effect = "R('#result').textContent='Closed only'"
    else:
        effect = ""
        if case not in ("unchanged", "contains"):
            if model == "react-select":
                effect = f"R('#singleValue').textContent='{NEW}';"
            elif model in ("mui", "datalist"):
                effect = f"c.value='{NEW}';"
            else:
                effect = f"c.textContent='{NEW}';"
            if model != "headless":
                effect += "o.setAttribute('aria-selected','true');"
            effect += f"R('#result').textContent='Current {NEW}';"
        effect += "c.setAttribute('aria-expanded','false');R('#choices').remove();"
    content = combo + box + f'<p id=result>Current {shown}</p>'
    script = ("const c=R('#combo'),o=R('#opt');window.hits=0;"
              "o.onclick=()=>{window.hits++;" + effect + "};")
    return content, script


def page_html(path: str) -> str:
    u = urlsplit(path)
    q = parse_qs(u.query)
    if u.path == "/widget":
        content, script = widget(q.get("model", ["radix"])[0], q.get("case", ["normal"])[0])
        if q.get("shadow"):
            return ('<!doctype html><div id=host></div><script>const r=document.querySelector("#host")'
                    '.attachShadow({mode:"open"});r.innerHTML=' + json.dumps(content)
                    + ';const R=(s)=>r.querySelector(s);' + script + '</script>')
        return ('<!doctype html><body>' + content + '<script>const R=(s)=>document.querySelector(s);'
                + script + '</script></body>')
    if u.path == "/frame":
        return '<!doctype html><iframe id=child style="height:400px;width:700px" src="' + q["src"][0] + '"></iframe>'
    if u.path == "/native":
        return ('<!doctype html><label>Theme<select id=n><option value=alpha>Alpha</option>'
                '<option value=beta>Beta</option></select></label>')
    if u.path == "/datalist":
        return ('<!doctype html><label>Fruit<input id=fruit list=fruit-values></label>'
                '<datalist id=fruit-values><option value=Beta></datalist>')
    if u.path == "/arrived":
        return "<!doctype html><h1>Arrived</h1>"
    return "<!doctype html>unknown"


@pytest.fixture(autouse=True)
def _isolated_roots(tmp_path_factory, monkeypatch):
    from browser.serve_profile import PROFILE_ROOT_ENV
    from interface.handoff import STATE_ROOT_ENV

    monkeypatch.setenv(STATE_ROOT_ENV, str(tmp_path_factory.mktemp("ab-servers") / "servers"))
    monkeypatch.setenv(PROFILE_ROOT_ENV, str(tmp_path_factory.mktemp("ab-profiles") / "profiles"))


@pytest.fixture(scope="module")
def local():
    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):  # noqa: N802
            body = (b"User-agent: *\nAllow: /\n" if self.path.startswith("/robots.txt")
                    else page_html(self.path).encode())
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *args):  # noqa: ANN002
            pass

    srv = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    t = threading.Thread(target=srv.serve_forever, daemon=True)
    t.start()
    try:
        yield f"http://127.0.0.1:{srv.server_address[1]}"
    finally:
        srv.shutdown()
        srv.server_close()
        t.join()


class _Clock:
    """dispatcher 지연 생산자(time.perf_counter)만 고정 — 봉투 바이트 비교용(다른 필드는 손대지 않음)."""

    def __getattr__(self, key: str) -> Any:
        return getattr(time, key)

    def perf_counter(self) -> float:
        return 1000.0


def _no_effect_message() -> str:
    from actions.dispatcher import click_unsatisfied_message
    from actions.verification import PageStateSnapshot, verify_post_condition

    empty = PageStateSnapshot(url="", dom_node_count=0)
    return click_unsatisfied_message(verify_post_condition(empty, empty).detail, window_entered=False)


def assert_no_effect(r: Any) -> None:
    """기존 즉시 no-effect 모양 — 새 코드·새 키·페이지 값 없음."""
    from contracts import ErrorCode
    from interface.mcp_server import envelope_json

    assert r.success is False, r
    assert r.error_code is ErrorCode.TIMEOUT
    assert r.retry_safe is False
    assert r.reobserve_required is True
    assert r.error_message == _no_effect_message()
    wire = envelope_json(r)
    for page_value in (NEW, OLD, "Extra", "추천"):
        assert page_value not in wire, wire


async def _nav(s, url: str) -> None:
    r = await s.call_tool("browser_navigate", {"url": url})
    assert r.success, r.error_message


async def _option_id(s, name: str = NEW) -> Dict[str, Any]:
    obs = await s.call_tool("browser_observe_page", {"prune_top_n": 80})
    els = [e for e in obs.data["observation"]["elements"] if e["role"] == "option" and e["name"].startswith(name)]
    assert els, obs.data["observation"]["elements"]
    return {"element_id": els[0]["element_id"], "epoch": obs.snapshot_epoch}


async def _state(s) -> Dict[str, Any]:
    """독립 판독(테스트 oracle) — 페이지 표시·누른 횟수."""
    page = s._dispatcher.ctx.page
    return await page.evaluate("""() => {const r=document.querySelector('#host')?.shadowRoot||document;
      const c=r.querySelector('#combo'), sv=r.querySelector('#singleValue'), o=r.querySelector('#opt');
      return {display: sv ? sv.textContent : (c ? (c.tagName==='INPUT' ? c.value : c.textContent) : null),
              hits: window.hits, selected: o ? o.getAttribute('aria-selected') : 'removed'}}""")


async def _click(s, local: str, model: str, case: str, route: str = "selector", **extra: str):
    query = f"/widget?model={model}&case={case}" + "".join(f"&{k}={v}" for k, v in extra.items())
    await _nav(s, local + query)
    args = {"selector": "#opt"} if route == "selector" else await _option_id(s, "Beta")
    return await s.call_tool("browser_click", args)


# -- 값 불변 = 실패 (5 모형 × id·selector) ----------------------------------------------------------------


@requires_chromium
@pytest.mark.parametrize("route", ["selector", "element"])
async def test_unchanged_value_is_existing_no_effect_failure(local, route):
    from interface.mcp_server import BrowserMCPServer

    async with BrowserMCPServer(headless_retry=False) as s:
        for model in MODELS:
            r = await _click(s, local, model, "unchanged", route)
            st = await _state(s)
            assert st["display"] in (OLD, ""), f"fixture: 값이 그대로여야 한다 {model} {st}"
            assert st["hits"] == 1, f"재클릭 없음: {model} {st}"
            if model == "react-select":
                # R1: 원본 option 이 목록째 분리됐고 combobox 는 빈 검색 input(표시는 별도 SingleValue) — 분리된 옛
                # aria-selected 만으로는 확실한 불변이 아니다(가상 목록 행 교체의 정상 선택과 구별 불가). unknown = 기존 판정.
                assert r.success is True, r
                continue
            assert_no_effect(r)


# -- 그 밖 = 기능을 끈 실행과 봉투 바이트 동일 ----------------------------------------------------------------


async def _wire(s, local, monkeypatch, model, case, off: bool, verdicts=None) -> str:
    from actions import dispatcher as dmod
    from actions.dispatcher import ActionDispatcher
    from interface.mcp_server import envelope_json

    await _nav(s, local + f"/widget?model={model}&case={case}")
    s._dispatcher.ctx.engine._epoch = 1000
    real = ActionDispatcher._option_verdict
    with monkeypatch.context() as m:
        if off:
            async def disabled(self, handle):  # noqa: ANN001 — 기능을 끈 기준(v1.28.0 판정)
                return None
            m.setattr(ActionDispatcher, "_option_state_before", disabled)
        elif verdicts is not None:
            def spy(pre, post):
                v = real(pre, post)
                verdicts.append(v)
                return v
            m.setattr(ActionDispatcher, "_option_verdict", staticmethod(spy))
        m.setattr(dmod, "time", _Clock())
        r = await s.call_tool("browser_click", {"selector": "#opt"})
    return envelope_json(r)


#: 실제로 판정에 들어갔는가(공허한 바이트 대조 방지) — 이동은 기존 이동 판정이 우선이라 판정하지 않는다.
EXPECTED_VERDICTS = {
    "normal": ["confirmed"], "reselect": ["confirmed"], "multi": ["confirmed"], "move": [],
    "transform": ["confirmed"],  # 보관한 option 의 aria-selected=true 가 근거(표시 가공과 무관)
}


@requires_chromium
@pytest.mark.parametrize("model", MODELS)
async def test_other_cases_match_baseline_bytes(local, monkeypatch, model):
    """정상·재선택·multi 변화·이동·축약 표시 — 기능을 끈 실행(기준 판정)과 공개 봉투 바이트가 같다."""
    from interface.mcp_server import BrowserMCPServer

    async with BrowserMCPServer(headless_retry=False) as s:
        for case in ("normal", "reselect", "multi", "move", "transform"):
            verdicts: list = []
            base = await _wire(s, local, monkeypatch, model, case, off=True)
            cand = await _wire(s, local, monkeypatch, model, case, off=False, verdicts=verdicts)
            assert json.loads(base)["success"] is True, (model, case, base)
            assert cand == base, (model, case)
            want = EXPECTED_VERDICTS[case]
            if model == "headless" and case == "transform":
                want = ["unknown"]  # aria-selected 없음 + 축약 표시 = 대응 불명
            assert verdicts == want, (model, case, verdicts)


@requires_chromium
async def test_transform_without_aria_selected_is_unknown_not_failure(local, monkeypatch):
    """축약 표시(Beta (추천)→Beta)이고 aria-selected 도 없다 — 정확한 대응 없음 = unknown → 기존 성공 유지.

    이것은 선택 확인 성공 보증이 아니다(지원하지 않는 대응의 한계)."""
    from actions.dispatcher import ActionDispatcher
    from interface.mcp_server import BrowserMCPServer

    verdicts = []
    real = ActionDispatcher._option_verdict

    def spy(pre, post):
        v = real(pre, post)
        verdicts.append(v)
        return v

    monkeypatch.setattr(ActionDispatcher, "_option_verdict", staticmethod(spy))
    async with BrowserMCPServer(headless_retry=False) as s:
        r = await _click(s, local, "headless", "transform")
        assert (await _state(s))["display"] == NEW
    assert r.success is True, r
    assert verdicts == ["unknown"]


# -- 경계: 부분 문자열·multi ---------------------------------------------------------------------------------


@requires_chromium
async def test_substring_display_is_not_selection(local):
    """표시가 'Beta Extra' 그대로인데 'Beta' 를 눌렀다 — 이름 포함은 선택 근거가 아니다."""
    from interface.mcp_server import BrowserMCPServer

    async with BrowserMCPServer(headless_retry=False) as s:
        r = await _click(s, local, "radix", "contains")
        assert (await _state(s))["display"] == "Beta Extra"
    assert_no_effect(r)


@requires_chromium
async def test_multiselect_boundaries(local):
    """생략→true 는 성공, true→true(목록만 닫힘)는 실패, true→false 해제는 성공."""
    from interface.mcp_server import BrowserMCPServer

    async with BrowserMCPServer(headless_retry=False) as s:
        r = await _click(s, local, "headless", "multi")  # 생략 → true
        assert (await _state(s))["selected"] == "true"
        assert r.success is True, r
        r = await _click(s, local, "radix", "multi")  # true → false
        assert (await _state(s))["selected"] == "false"
        assert r.success is True, r
        r = await _click(s, local, "radix", "multi_same")  # true → true
        assert (await _state(s))["selected"] == "true"
        assert_no_effect(r)


# -- 대조: 기존 경로 그대로 ---------------------------------------------------------------------------------


@requires_chromium
async def test_controls_keep_baseline_bytes(local, monkeypatch):
    """소유자 없는 option·일반 click(role=button)·native select·native datalist — 판독 대상 아님, 봉투 동일."""
    from actions import dispatcher as dmod
    from actions.dispatcher import ActionDispatcher
    from interface.mcp_server import BrowserMCPServer, envelope_json

    async def run(s, path, tool, args, off):
        await _nav(s, local + path)
        s._dispatcher.ctx.engine._epoch = 1000
        with monkeypatch.context() as m:
            if off:
                async def disabled(self, handle):  # noqa: ANN001
                    return None
                m.setattr(ActionDispatcher, "_option_state_before", disabled)
            m.setattr(dmod, "time", _Clock())
            return envelope_json(await s.call_tool(tool, args))

    cases = [
        ("/widget?model=radix&case=noowner", "browser_click", {"selector": "#opt"}),
        ("/widget?model=radix&case=generic", "browser_click", {"selector": "#opt"}),
        ("/native", "browser_select_option", {"selector": "#n", "value": "beta"}),
        ("/datalist", "browser_click", {"selector": "#fruit"}),
    ]
    async with BrowserMCPServer(headless_retry=False) as s:
        for path, tool, args in cases:
            base = await run(s, path, tool, dict(args), off=True)
            cand = await run(s, path, tool, dict(args), off=False)
            assert cand == base, (path, tool)


# -- 위치: top·frame·open shadow × id·selector ------------------------------------------------------------


@requires_chromium
@pytest.mark.parametrize("location", ["frame", "shadow"])
@pytest.mark.parametrize("route", ["selector", "element"])
async def test_frame_and_shadow_unchanged_fail(local, location, route):
    from interface.mcp_server import BrowserMCPServer

    async with BrowserMCPServer(headless_retry=False) as s:
        for case in ("unchanged", "normal"):
            path = f"/widget?model=radix&case={case}" + ("&shadow=1" if location == "shadow" else "")
            if location == "frame":
                await _nav(s, local + "/frame?src=" + quote(path, safe=""))
                sw = await s.call_tool("browser_switch_frame", {"frame_selector": "#child"})
                assert sw.success, sw.error_message
            else:
                await _nav(s, local + path)
            args = {"selector": "#opt"} if route == "selector" else await _option_id(s, "Beta")
            r = await s.call_tool("browser_click", args)
            if case == "unchanged":
                assert_no_effect(r)
            else:
                assert r.success is True, r


# -- 경로: batch·레시피 save→run ---------------------------------------------------------------------------


@requires_chromium
async def test_batch_uses_same_judgment(local):
    from interface.mcp_server import BrowserMCPServer

    step = {"steps": [{"action": "click", "target": {"role": "option", "name": NEW}}]}
    async with BrowserMCPServer(headless_retry=False) as s:
        await _nav(s, local + "/widget?model=radix&case=unchanged")
        bad = await s.call_server_tool("browser_batch", dict(step))
        await _nav(s, local + "/widget?model=radix&case=normal")
        good = await s.call_server_tool("browser_batch", dict(step))
    assert bad["success"] is False, bad
    assert bad["data"]["batch"]["stopped_at"] == 0, bad
    assert "E_TIMEOUT" in json.dumps(bad), bad
    assert good["success"] is True, good


@requires_chromium
async def test_recipe_save_then_run_uses_same_judgment(local):
    from interface.mcp_server import BrowserMCPServer

    async with BrowserMCPServer(headless_retry=False, recipes=True) as s:
        r = await _click(s, local, "radix", "normal", route="element")
        assert r.success is True, r
        saved = await s.call_server_tool("browser_recipe", {"op": "save", "name": "pick option", "last_n": 1})
        assert saved["success"], saved
        rid = saved["data"]["recipe"]["id"]
        await _nav(s, local + "/widget?model=radix&case=unchanged")
        bad = await s.call_server_tool("browser_recipe", {"op": "run", "id": rid})
        assert (await _state(s))["hits"] == 1
        await _nav(s, local + "/widget?model=radix&case=normal")
        good = await s.call_server_tool("browser_recipe", {"op": "run", "id": rid})
    assert bad["success"] is False, bad
    assert "E_TIMEOUT" in json.dumps(bad, ensure_ascii=False), bad
    assert good["success"] is True, good


# -- 판정 단위(브라우저 없음): 근거 규칙 ------------------------------------------------------------------------


@pytest.mark.parametrize("pre,post,want", [
    ({"sel": "false", "multi": False, "name": "Beta", "display": "Alpha", "combo": True},
     {"sel": "true", "o_live": False, "c_live": True, "display": "Alpha"}, "confirmed"),
    ({"sel": "true", "multi": False, "name": "Beta", "display": "Beta", "combo": True},
     {"sel": "true", "o_live": False, "c_live": True, "display": "Beta"}, "confirmed"),  # 재선택
    ({"sel": None, "multi": False, "name": "Beta", "display": "Alpha", "combo": True},
     {"sel": None, "o_live": True, "c_live": True, "display": "Beta"}, "confirmed"),  # 정확한 표시 대응
    ({"sel": None, "multi": False, "name": "Beta (추천)", "display": "Alpha", "combo": True},
     {"sel": None, "o_live": True, "c_live": True, "display": "Beta"}, "unknown"),  # 축약 — 추측 없음
    ({"sel": "false", "multi": False, "name": "Beta", "display": "Beta Extra", "combo": True},
     {"sel": "false", "o_live": True, "c_live": True, "display": "Beta Extra"}, "unchanged"),  # 부분 문자열
    ({"sel": "false", "multi": False, "name": "Beta", "display": None, "combo": True},
     {"sel": "false", "o_live": False, "c_live": True, "display": None}, "unknown"),  # R1: 빈 검색 input·분리 = 대응 불명
    ({"sel": "false", "multi": False, "name": "Beta", "display": None, "combo": True},
     {"sel": "false", "o_live": True, "c_live": True, "display": None}, "unchanged"),  # 연결된 원본 미선택 그대로
    ({"sel": "false", "multi": False, "name": "Beta", "display": "Alpha", "combo": True},
     {"sel": "false", "o_live": False, "c_live": True, "display": "Alpha"}, "unchanged"),  # 분리돼도 표시 그대로·다름
    ({"sel": "true", "multi": True, "name": "Beta", "display": None, "combo": True},
     {"sel": "true", "o_live": False, "c_live": True, "display": None}, "unknown"),  # R1: 분리된 옛 true = 근거 아님
    ({"sel": "false", "multi": False, "name": "Beta", "display": None, "combo": True},
     {"sel": "false", "o_live": False, "c_live": False, "display": None}, "unknown"),  # 위젯 통째 사라짐
    ({"sel": None, "multi": True, "name": "Beta", "display": None, "combo": False},
     {"sel": "true", "o_live": True, "c_live": False, "display": None}, "confirmed"),  # 생략→true
    ({"sel": "true", "multi": True, "name": "Beta", "display": None, "combo": False},
     {"sel": "false", "o_live": True, "c_live": False, "display": None}, "confirmed"),  # 해제
    ({"sel": "true", "multi": True, "name": "Beta", "display": None, "combo": False},
     {"sel": "true", "o_live": True, "c_live": False, "display": None}, "unchanged"),
    ({"sel": "false", "multi": False, "name": "Beta", "display": "Alpha", "combo": True}, None, "unknown"),
])
def test_verdict_rules(pre, post, want):
    from actions.dispatcher import ActionDispatcher

    assert ActionDispatcher._option_verdict(pre, post) == want
