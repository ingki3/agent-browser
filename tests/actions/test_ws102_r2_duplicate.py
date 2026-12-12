"""WS-102 R2: 재검증(.hermes/state/ws102/report-verify-r1.md) B2 를 시험으로 고정하고 B1 을 문서화된 한계로 단정한다.

B2 — 같은 listbox 에 이름이 같은 option 두 개(#choice false, #other true)가 있고 소유 combobox 표시가 이미 그 이름이다.
#choice 를 눌러 목록만 닫으면 원본은 연결된 채 명시적 "false"→"false", 표시도 그대로다. 이름·표시 문자열이 같다는
이유만으로 confirmed 를 내면 거짓 성공이다 — 이 세 조건이 모두 맞으면 표시 일치보다 먼저 unchanged(기존 no-effect 실패).
정상 대조(#choice true·#other false)·200ms 지연 갱신·open shadow·class-only 는 성공 그대로.

B1 — 원본 option 의 aria-selected 생략은 고치지 않는다(unknown → 기존 성공, base 와 같음). 생략을 false 로 읽으면 값을
다른 곳에 표시하는 위젯의 정상 선택이 거짓 실패로 바뀔 위험이 있다(docs/limitations.md).

모형은 재검증 하네스(verify/ws102/verify-r1/harness/variants.py)의 경계 모형을 옮긴 합성 값이다. 로컬 loopback 만 쓴다.
"""

from __future__ import annotations

import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any, Dict
from urllib.parse import parse_qs, urlsplit

import pytest

from test_scroll_navigation import requires_chromium  # noqa: E402

LABEL = "Cobalt"


def boundary_html(model: str, case: str) -> str:
    """재검증 경계 모형. model: delayed·duplicate·class-only·shadow·omitted, case: normal·unchanged(목록만 닫힘)."""
    combo = ('<input id=search role=combobox aria-controls=menu aria-expanded=true aria-label="Palette search" '
             'value="">')
    if model == "duplicate":
        combo = f'<button id=search role=combobox aria-controls=menu aria-expanded=true>{LABEL}</button>'
    attr = "" if model == "omitted" else "aria-selected=false"
    role = "class=option" if model == "class-only" else "role=option"
    other = (f'<div id=other role=option aria-label="{LABEL}" aria-selected=true>{LABEL}</div>'
             if model == "duplicate" else "")
    content = (combo + f'<section id=menu role=listbox><div id=choice {role} tabindex=0 aria-label="{LABEL}" {attr}>'
               f'{LABEL}</div>{other}</section><output id=display>{LABEL if model == "duplicate" else "Ochre"}</output>'
               '<p id=status>Ready</p>')
    effect = ("R('#status').textContent='Menu dismissed';R('#search').setAttribute('aria-expanded','false');"
              "R('#menu').style.display='none';")
    if case == "normal":
        update = f"R('#choice').setAttribute('aria-selected','true');R('#display').textContent='{LABEL}';"
        effect += f"setTimeout(()=>{{{update}}},200);" if model == "delayed" else update
        if model == "duplicate":
            effect += "R('#other').setAttribute('aria-selected','false');"
    if model == "shadow":
        setup = 'const root=document.querySelector("#host").attachShadow({mode:"open"});root.innerHTML=' \
                + json.dumps(content) + ";"
        initial = "<div id=host></div>"
    else:
        setup, initial = "const root=document;", content
    return ("<!doctype html>" + initial + "<script>" + setup + "const R=s=>root.querySelector(s);window.hits=0;"
            "R('#choice').onclick=()=>{window.hits++;" + effect + "};</script>")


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
                body = boundary_html(q.get("model", ["delayed"])[0], q.get("case", ["normal"])[0]).encode()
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


_ORACLE = """() => {const r=document.querySelector('#host')?.shadowRoot||document;const o=r.querySelector('#choice');
  window.__original||=o;const other=r.querySelector('#other');
  return {selected:o.getAttribute('aria-selected'), other:other?other.getAttribute('aria-selected'):null,
          same_original:o===window.__original, connected:o.isConnected, hits:window.hits}}"""


async def _run(local: str, model: str, case: str, route: str) -> Dict[str, Any]:
    """그 모형에서 route(selector·관찰 id) click 한 번 — 공개 결과와 독립 판독(전·후, 테스트 oracle)."""
    from interface.mcp_server import BrowserMCPServer

    async with BrowserMCPServer(headless_retry=False) as s:
        r = await s.call_tool("browser_navigate", {"url": f"{local}/widget?model={model}&case={case}"})
        assert r.success, r.error_message
        page = s._dispatcher.ctx.page
        if route == "selector":
            args: Dict[str, Any] = {"selector": "#choice"}
        else:
            obs = await s.call_tool("browser_observe_page", {"prune_top_n": 80})
            els = [e for e in obs.data["observation"]["elements"] if e["role"] == "option" and LABEL in e["name"]]
            assert els, obs.data["observation"]["elements"]
            args = {"element_id": els[0]["element_id"], "epoch": obs.snapshot_epoch}
        before = await page.evaluate(_ORACLE)
        res = await s.call_tool("browser_click", args)
        await page.wait_for_timeout(300)  # 지연 갱신(200ms)까지 본 뒤의 실제 상태
        after = await page.evaluate(_ORACLE)
    return {"result": res, "before": before, "after": after,
            "wire": json.dumps(res.model_dump(mode="json"), ensure_ascii=False)}


ROUTES = ("selector", "element")


# -- B2: 동명 option 의 표시 일치는 연결된 원본의 명시적 미선택 불변을 이기지 못한다 ------------------------------


@requires_chromium
@pytest.mark.parametrize("route", ROUTES)
async def test_duplicate_name_unchanged_original_fails(local, route):
    """#choice 를 눌러 목록만 닫음: 원본 연결·"false"→"false"·표시 그대로 — 동명 #other 의 표시로 성공 금지."""
    from contracts import ErrorCode

    out = await _run(local, "duplicate", "unchanged", route)
    assert out["before"]["selected"] == "false" and out["before"]["other"] == "true", out["before"]
    assert out["after"] == {"selected": "false", "other": "true", "same_original": True, "connected": True,
                            "hits": 1}, f"fixture: 원본 연결·불변·1회 클릭 {out['after']}"
    r = out["result"]
    assert r.success is False, out["wire"]
    assert r.error_code is ErrorCode.TIMEOUT and r.retry_safe is False and r.reobserve_required is True, out["wire"]
    assert r.error_message == _no_effect_message()


@requires_chromium
@pytest.mark.parametrize("route", ROUTES)
async def test_duplicate_name_normal_selection_succeeds(local, route):
    """정상 대조: #choice true·#other false 로 실제 선택이 바뀜 — 성공 유지."""
    out = await _run(local, "duplicate", "normal", route)
    assert out["after"] == {"selected": "true", "other": "false", "same_original": True, "connected": True,
                            "hits": 1}, f"fixture: 실제 선택 {out['after']}"
    assert out["result"].success is True, out["wire"]
    assert "E_TIMEOUT" not in out["wire"], out["wire"]


@requires_chromium
@pytest.mark.parametrize(("model", "route"), [("delayed", "selector"), ("delayed", "element"),
                                              ("shadow", "selector"), ("shadow", "element"),
                                              ("class-only", "selector")])
async def test_boundary_normal_selection_succeeds(local, model, route):
    """정상 대조: 200ms 지연 갱신·open shadow·class-only(적용 대상 밖) — 정상 선택은 성공 그대로."""
    out = await _run(local, model, "normal", route)
    assert out["after"]["selected"] == "true" and out["after"]["hits"] == 1, f"fixture: 실제 선택 {out['after']}"
    assert out["result"].success is True, out["wire"]
    assert "E_TIMEOUT" not in out["wire"], out["wire"]


# -- B1: 문서화된 한계 — aria-selected 생략 불변은 unknown(기존 성공, base 와 같음) ------------------------------


@requires_chromium
@pytest.mark.parametrize("route", ROUTES)
async def test_omitted_aria_selected_unchanged_is_documented_limit(local, route):
    """원본 연결·생략(null)→생략·목록만 닫힘: 생략을 false 로 읽지 않으므로 unknown → 기존 판정(성공). base 와 같다.

    이 단정이 깨지면(실패로 바뀌면) 의도된 동작 변경인지 docs/limitations.md 의 한계 문장과 함께 다시 정한다."""
    out = await _run(local, "omitted", "unchanged", route)
    assert out["after"] == {"selected": None, "other": None, "same_original": True, "connected": True,
                            "hits": 1}, f"fixture: 생략 그대로 {out['after']}"
    assert out["result"].success is True, out["wire"]


# -- 판정 순서 단위 대조 -------------------------------------------------------------------------------------------


@pytest.mark.parametrize(("pre", "post", "want"), [
    # B2: 연결 원본 명시 false→false + 표시 그대로(=이름) → 표시 일치보다 먼저 불변
    ({"sel": "false", "name": LABEL, "display": LABEL, "combo": True},
     {"sel": "false", "o_live": True, "c_live": True, "display": LABEL}, "unchanged"),
    # 고유 이름의 정상 표시 확인: 표시가 이름으로 바뀜 → confirmed 유지
    ({"sel": "false", "name": LABEL, "display": "Ochre", "combo": True},
     {"sel": "false", "o_live": True, "c_live": True, "display": LABEL}, "confirmed"),
    # 원본 false→true → confirmed 유지
    ({"sel": "false", "name": LABEL, "display": LABEL, "combo": True},
     {"sel": "true", "o_live": True, "c_live": True, "display": LABEL}, "confirmed"),
    # 원본이 분리됨 → 표시 일치 confirmed 그대로(연결 조건 불충족)
    ({"sel": "false", "name": LABEL, "display": LABEL, "combo": True},
     {"sel": "false", "o_live": False, "c_live": True, "display": LABEL}, "confirmed"),
    # B1 한계: 생략(None)→생략 + 표시 일치 → confirmed 그대로(생략은 명시적 false 가 아님)
    ({"sel": None, "name": LABEL, "display": LABEL, "combo": True},
     {"sel": None, "o_live": True, "c_live": True, "display": LABEL}, "confirmed"),
])
def test_option_verdict_order(pre, post, want):
    from actions.dispatcher import ActionDispatcher

    assert ActionDispatcher._option_verdict(pre, post) == want
