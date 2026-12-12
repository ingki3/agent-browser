"""WS-102 R1: 독립 검증의 회귀 두 건을 시험으로 고정한다(.hermes/state/ws102/report-verify.md R1·R2).

R1 (P1) — 가상 listbox 가 클릭한 행을 새 행으로 바꿔 끼우고(원본 option 분리), combobox 는 빈 검색 input 이며 실제
선택 표시는 별도 output 인 구조. 분리된 옛 option 의 낡은 aria-selected 만으로 '확실한 불변'을 내면 정상 선택·multi
해제가 거짓 실패가 된다. 원본이 분리됐고 현재 선택 표시와의 대응도 모르면 unknown(기존 판정 유지)이어야 한다.
원본이 연결된 채 남는 값 불변은 계속 실패다. 경로: selector(내부 role ''), 관찰 id, batch, 레시피 record→save→run.

R2 (P2) — 일반 button click(selector·id)에 선택 확인 때문에 추가되는 CDP 호출은 0회다(적용 판정은 기존 결속 판독에
묶는다). 기능을 끈 실행과 같은 click 의 CDPSession.send 호출 수를 방법별로 대조한다.

모형은 검증 하네스(verify/ws102/verify/harness/custom.py)의 virtual 모형을 옮긴 합성 값이다. 로컬 loopback 만 쓴다.
"""

from __future__ import annotations

import json
import threading
from collections import Counter
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any, Dict
from urllib.parse import parse_qs, urlsplit

import pytest

from test_scroll_navigation import requires_chromium  # noqa: E402

LABEL = "Cobalt"


def virtual_html(case: str, record: bool) -> str:
    """검증 virtual 모형: 행 재활용(클릭한 원본 행을 복제본으로 교체 — 분리된 옛 행은 갱신되지 않음), 빈 검색 combobox,
    별도 표시 output. case: normal·unchanged·multi. record 면 기록 중(window.recording)에는 옛 행도 갱신한다."""
    multi = case == "multi"
    selected = multi  # multi 는 이미 선택된 항목의 해제(true→false)
    new_sel = "String(!selected)" if multi else "'true'"
    content = (
        '<input id=search role=combobox aria-controls=menu aria-expanded=true aria-label="Palette search" value="">'
        f'<output id=display>{LABEL if selected else "Ochre"}</output>'
        '<section id=menu role=listbox aria-label="Palette" ' + ("aria-multiselectable=true" if multi else "") + '>'
        f'<div id=choice role=option tabindex=0 aria-label="{LABEL}" aria-selected="{"true" if selected else "false"}">'
        f'<span aria-hidden=true>&#9670;</span><strong>{LABEL}</strong><small>Cool pigment</small></div>'
        '<div role=option aria-label="Ochre" aria-selected=false>Ochre</div></section><p id=status>Ready</p>')
    effect = "const old=R('#choice');const selected=old.getAttribute('aria-selected')==='true';"
    if case == "unchanged":
        effect += "R('#status').textContent='Menu dismissed';"
    else:
        effect += ("const next=old.cloneNode(true);next.setAttribute('aria-selected'," + new_sel + ");"
                   f"old.replaceWith(next);R('#display').textContent='{LABEL}';R('#status').textContent='Applied pigment';")
        if record:
            effect += "if(window.recording)old.setAttribute('aria-selected'," + new_sel + ");"
    effect += "R('#search').setAttribute('aria-expanded','false');"
    if not multi:
        effect += "R('#menu').style.display='none';"
    script = ("window.hits=0;window.recording=true;R('#choice').onclick=()=>{window.hits++;"
              "if(window.mode==='unchanged'){R('#status').textContent='Menu dismissed';"
              "R('#search').setAttribute('aria-expanded','false');R('#menu').style.display='none';return;}"
              + effect + "};")
    return ('<!doctype html><main id=root>' + content + '</main><script>const root=document.querySelector("#root");'
            'const R=s=>root.querySelector(s);' + script + '</script>')


PLAIN = ('<!doctype html><button id=plain onclick="this.setAttribute(\'aria-pressed\',\'true\');'
         'document.querySelector(\'#result\').textContent=\'Done\'">Apply blue</button><p id=result>Ready</p>')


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
            u = urlsplit(self.path)
            q = parse_qs(u.query)
            if u.path.startswith("/robots.txt"):
                body = b"User-agent: *\nAllow: /\n"
            elif u.path == "/widget":
                body = virtual_html(q.get("case", ["normal"])[0], bool(q.get("record"))).encode()
            elif u.path == "/plain":
                body = PLAIN.encode()
            else:
                body = b"<!doctype html>unknown"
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


def _no_effect_message() -> str:
    from actions.dispatcher import click_unsatisfied_message
    from actions.verification import PageStateSnapshot, verify_post_condition

    empty = PageStateSnapshot(url="", dom_node_count=0)
    return click_unsatisfied_message(verify_post_condition(empty, empty).detail, window_entered=False)


async def _nav(s, url: str) -> None:
    r = await s.call_tool("browser_navigate", {"url": url})
    assert r.success, r.error_message


async def _state(s) -> Dict[str, Any]:
    """독립 판독(테스트 oracle) — 지금 문서의 #choice(교체됐으면 새 행) 선택·표시·누른 횟수."""
    return await s._dispatcher.ctx.page.evaluate("""() => {const c=document.querySelector('#choice');
      return {selected: c ? c.getAttribute('aria-selected') : null,
              display: document.querySelector('#display').textContent, hits: window.hits}}""")


async def _click(s, route: str) -> Dict[str, Any]:
    """route 별 같은 click — 반환은 공개 결과 dict(success·error_code)."""
    if route == "batch":
        out = await s.call_server_tool("browser_batch",
                                       {"steps": [{"action": "click", "target": {"role": "option", "name": LABEL}}]})
        return {"success": out["success"], "wire": json.dumps(out, ensure_ascii=False)}
    if route == "selector":
        args: Dict[str, Any] = {"selector": "#choice"}
    else:
        obs = await s.call_tool("browser_observe_page", {"prune_top_n": 80})
        els = [e for e in obs.data["observation"]["elements"] if e["role"] == "option" and LABEL in e["name"]]
        assert els, obs.data["observation"]["elements"]
        args = {"element_id": els[0]["element_id"], "epoch": obs.snapshot_epoch}
    r = await s.call_tool("browser_click", args)
    return {"success": r.success, "result": r, "wire": json.dumps(r.model_dump(mode="json"), ensure_ascii=False)}


ROUTES = ("selector", "element", "batch")


# -- R1: 분리된 원본 + 빈 검색 input = unknown(기존 성공), 연결된 원본의 값 불변 = 실패 ---------------------------


@requires_chromium
@pytest.mark.parametrize("route", ROUTES)
async def test_virtual_recycled_row_selection_is_not_false_failure(local, route):
    """정상 선택: 원본 행은 분리되고 새 행이 aria-selected=true·표시 Cobalt — 거짓 실패(E_TIMEOUT) 금지."""
    from interface.mcp_server import BrowserMCPServer

    async with BrowserMCPServer(headless_retry=False) as s:
        await _nav(s, local + "/widget?case=normal")
        out = await _click(s, route)
        st = await _state(s)
    assert st == {"selected": "true", "display": LABEL, "hits": 1}, f"fixture: 실제로 선택돼야 한다 {st}"
    assert out["success"] is True, out["wire"]
    assert "E_TIMEOUT" not in out["wire"], out["wire"]


@requires_chromium
@pytest.mark.parametrize("route", ROUTES)
async def test_virtual_multiselect_deselect_is_success(local, route):
    """multi 해제(true→false)는 정상 토글 — 원본 행이 분리돼 옛 true 가 남아도 실패로 만들지 않는다."""
    from interface.mcp_server import BrowserMCPServer

    async with BrowserMCPServer(headless_retry=False) as s:
        await _nav(s, local + "/widget?case=multi")
        out = await _click(s, route)
        st = await _state(s)
    assert st["selected"] == "false" and st["hits"] == 1, f"fixture: 해제돼야 한다 {st}"
    assert out["success"] is True, out["wire"]
    assert "E_TIMEOUT" not in out["wire"], out["wire"]


@requires_chromium
@pytest.mark.parametrize("route", ROUTES)
async def test_virtual_unchanged_with_connected_original_still_fails(local, route):
    """대조: 원본 행이 연결된 채 aria-selected=false 그대로(목록만 닫힘) — 확실한 불변, 기존 no-effect 실패."""
    from contracts import ErrorCode
    from interface.mcp_server import BrowserMCPServer

    async with BrowserMCPServer(headless_retry=False) as s:
        await _nav(s, local + "/widget?case=unchanged")
        out = await _click(s, route)
        st = await _state(s)
    assert st == {"selected": "false", "display": "Ochre", "hits": 1}, f"fixture: 값 그대로·재클릭 없음 {st}"
    assert out["success"] is False, out["wire"]
    assert "E_TIMEOUT" in out["wire"], out["wire"]
    if route != "batch":
        r = out["result"]
        assert r.error_code is ErrorCode.TIMEOUT and r.retry_safe is False and r.reobserve_required is True
        assert r.error_message == _no_effect_message()


@requires_chromium
async def test_virtual_recipe_record_save_run(local):
    """record→save→같은 URL run: 정상 재생은 성공(거짓 실패 없음), 값 불변 재생은 실패."""
    from interface.mcp_server import BrowserMCPServer

    url = local + "/widget?case=normal&record=1"
    async with BrowserMCPServer(headless_retry=False, recipes=True) as s:
        await _nav(s, url)
        rec = await _click(s, "element")
        assert rec["success"] is True, rec["wire"]
        saved = await s.call_server_tool("browser_recipe", {"op": "save", "name": "virtual palette", "last_n": 1})
        assert saved["success"], saved
        rid = saved["data"]["recipe"]["id"]
        runs = {}
        for mode in ("normal", "unchanged"):
            await _nav(s, url)
            await s._dispatcher.ctx.page.evaluate("(m) => {window.recording=false; window.mode=m}", mode)
            runs[mode] = (await s.call_server_tool("browser_recipe", {"op": "run", "id": rid}), await _state(s))
    good, good_st = runs["normal"]
    bad, bad_st = runs["unchanged"]
    assert good_st == {"selected": "true", "display": LABEL, "hits": 1}, good_st
    assert good["success"] is True, good
    assert bad_st == {"selected": "false", "display": "Ochre", "hits": 1}, bad_st
    assert bad["success"] is False, bad
    assert "E_TIMEOUT" in json.dumps(bad, ensure_ascii=False), bad


# -- R2: 일반 button click 의 추가 CDP 호출 0회 ------------------------------------------------------------------


@requires_chromium
@pytest.mark.parametrize("route", ["selector", "element"])
async def test_plain_button_click_adds_no_cdp_calls(local, monkeypatch, route):
    """일반 button(selector·관찰 id) click 의 CDPSession.send 호출 수 = 선택 확인을 끈 실행과 방법별로 같다."""
    from playwright.async_api import CDPSession

    from actions.dispatcher import ActionDispatcher
    from interface.mcp_server import BrowserMCPServer

    counts: Counter = Counter()
    real_send = CDPSession.send

    async def send(self, method, params=None):  # noqa: ANN001
        counts[method] += 1
        return await real_send(self, method, params)

    monkeypatch.setattr(CDPSession, "send", send)
    real_before = ActionDispatcher._option_state_before
    calls: list = []

    async def disabled(self, handle):  # noqa: ANN001 — 기능을 끈 기준: 판독 없이 적용 대상 아님
        return None

    async def spy(self, handle):  # noqa: ANN001
        calls.append(handle.role)
        return await real_before(self, handle)

    async def one(s, off: bool) -> Counter:
        await _nav(s, local + "/plain")
        if route == "selector":
            args: Dict[str, Any] = {"selector": "#plain"}
        else:
            obs = await s.call_tool("browser_observe_page", {"prune_top_n": 80})
            el = next(e for e in obs.data["observation"]["elements"] if e["role"] == "button")
            args = {"element_id": el["element_id"], "epoch": obs.snapshot_epoch}
        with monkeypatch.context() as m:
            m.setattr(ActionDispatcher, "_option_state_before", disabled if off else spy)
            counts.clear()
            r = await s.call_tool("browser_click", args)
            got = Counter(counts)
        assert r.success is True, r
        return got

    async with BrowserMCPServer(headless_retry=False) as s:
        await one(s, True)  # 예열: 세션 최초 1회 준비(Page.enable 등)는 대조에서 뺀다
        for i in range(3):
            order = (True, False) if i % 2 == 0 else (False, True)
            got = {off: await one(s, off) for off in order}
            assert got[False] == got[True], (route, i, got[False] - got[True], got[True] - got[False])
    assert calls, "선택 확인 경로가 실제로 호출돼야 한다(공허한 대조 방지)"
