"""WS-104 R2 결정 — 제출 관측 범위(문서 + 모든 열린 shadow root, 중첩·조작 중 새로 붙은 것 포함)와 증명 불가 시 생략.

설계: `.hermes/plans/ws104-observation-delta.md` 'R2 결정' 절. 검증 보고 `report-verify-r1.md` P2(일반 문서 조작이 열린 shadow
안 폼을 requestSubmit 하면 제출인데도 증분을 냈다)의 재현을 짝 행렬로 고정한다.

* 행렬: 일반 문서의 조작(click·check_box·select 변경·select 같은 값) × 폼 위치 × {제출, 무제출}.
  모든 짝은 실제 효과(window.hits·Extra 표시)와 후보 수(격리 후보 관찰 진입 수)를 함께 단언한다.
* 폼 위치와 기대
  - 확정 음성 가능(PROVABLE): 일반 문서, 열린 shadow, 중첩 열린 shadow, 같은 출처 프레임, 다른 출처 프레임(이 Chromium 에서는
    같은 프로세스라 격리 world 감시가 설치된다 — 탐침으로 확인)
    → 무제출이면 후보 1(증분 또는 v3 문맥 생략), 제출이면 후보 0.
  - 증명 불가(UNPROVABLE): 닫힌 shadow root, 조작 중 새로 붙은 열린 root, 조작 중 기존 열린 root 에 새로 붙은 폼(R3 구조 변화),
    접근할 수 없는 프레임(격리 world 생성 실패 — 별도 짝)
    → 제출·무제출 모두 후보 0, 원래 응답 그대로(증분 없음, 조작은 거부하지 않는다).
"""

from __future__ import annotations

import asyncio
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any, Dict, List
from urllib.parse import urlsplit

import pytest

import test_ws104_observation_delta as v3
from test_run_cli import requires_chromium

pytestmark = requires_chromium

server, call, obs, arg, delta, hits, wire = v3.server, v3.call, v3.obs, v3.arg, v3.delta, v3.hits, v3.wire
spy_candidates = v3.spy_candidates

#: 폼을 붙일 곳(JS 식). frame 은 같은 출처(초기 about:blank) 프레임의 문서.
_DEST = {
    "plain": "document.body",
    "open": "host.attachShadow({mode:'open'})",
    "nested": "(() => {const o=host.attachShadow({mode:'open'});const d=document.createElement('div');o.appendChild(d);"
              "return d.attachShadow({mode:'open'})})()",
    "closed": "host.attachShadow({mode:'closed'})",
    "frame": "fr.contentDocument.body",
}

_CONTROLS = ("<button type=button onclick=\"act('click')\">Preview</button>"
             "<input id=c type=checkbox aria-label=Notify onchange=\"act('check')\">"
             "<select id=s aria-label=Size onchange=\"act('select')\"><option>S</option><option>M</option></select>"
             "<button hidden id=extra>Extra</button><div id=host></div>")


def _page(where: str, submits: bool) -> str:
    go = "true" if submits else "false"
    if where in _DEST:
        frame = "<iframe id=fr title=inner></iframe>" if where == "frame" else ""
        script = (f"const S={go};const f=({_DEST['frame'].split('.body')[0] if where == 'frame' else 'document'})"
                  f".createElement('form');({_DEST[where]}).appendChild(f);"
                  "f.onsubmit=e=>{e.preventDefault();hits.push('submit')};"
                  "function act(n){hits.push(n);if(S)f.requestSubmit();extra.hidden=false}")
        return v3.HEAD + _CONTROLS + frame + f"<script>{script}</script>" + v3.menu(6)
    if where == "xframe":
        # 다른 출처(localhost ↔ 127.0.0.1) 프레임 — 제출은 메시지로 시킨다(같은 프로세스라 조작 응답 전에 도착한다).
        script = (f"const S={go};onmessage=e=>{{if(e.data==='submit')hits.push('submit')}};"
                  "function act(n){hits.push(n);if(S)fr.contentWindow.postMessage('go','*');extra.hidden=false}")
        return (v3.HEAD + _CONTROLS + "<iframe id=fr title=inner src=\"http://localhost:__PORT__/inner\"></iframe>"
                + f"<script>{script}</script>" + v3.menu(6))
    if where == "late":
        # 조작이 새 host 에 열린 root 를 붙이고 그 안에 폼을 만든다(열거 뒤 새 root — 다시 대조해도 그 사이 제출을 증명 못 함).
        script = (f"const S={go};function act(n){{hits.push(n);const h=document.createElement('div');"
                  "document.body.appendChild(h);const r=h.attachShadow({mode:'open'});const g=document.createElement('form');"
                  "r.appendChild(g);g.onsubmit=e=>{e.preventDefault();hits.push('submit')};if(S)g.requestSubmit();"
                  "extra.hidden=false}")
        return v3.HEAD + _CONTROLS + f"<script>{script}</script>" + v3.menu(6)
    if where == "lateform":
        # 입력 전부터 있던 열린 root 에 조작이 새 폼을 붙인다 — root 감시가 그 제출을 본다.
        script = (f"const S={go};const r=host.attachShadow({{mode:'open'}});function act(n){{hits.push(n);"
                  "const g=document.createElement('form');r.appendChild(g);"
                  "g.onsubmit=e=>{e.preventDefault();hits.push('submit')};if(S)g.requestSubmit();extra.hidden=false}")
        return v3.HEAD + _CONTROLS + f"<script>{script}</script>" + v3.menu(6)
    raise KeyError(where)


INNER = ("<!doctype html><meta charset=utf-8><form onsubmit=\"event.preventDefault();parent.postMessage('submit','*')\">"
         "</form><script>onmessage=e=>{if(e.data==='go')document.forms[0].requestSubmit()}</script>")

PROVABLE = ("plain", "open", "nested", "frame", "xframe")
#: R3 결정: 조작 중 폼 추가(lateform — 기존 열린 root 에 새 폼)도 구조 변화라 생략한다(R2 에서는 감시가 보아 증명 가능이었다).
UNPROVABLE = ("closed", "late", "lateform")

OPS = [
    ("click", {}, "click"),
    ("check_box", {"checked": True}, "check"),
    ("select_option", {"value": "M"}, "select"),   # 변경
    ("select_option", {"value": "S"}, "select"),   # 같은 값(onchange 는 실행된다)
]
_NAMES = {"click": "Preview", "check_box": "Notify", "select_option": "Size"}


@pytest.fixture(scope="module")
def site():
    port: Dict[str, int] = {}

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):  # noqa: N802
            path = urlsplit(self.path).path
            body = None
            if path == "/inner":
                body = INNER
            else:
                parts = path.strip("/").split("/")
                if len(parts) == 2 and parts[1] in ("yes", "no"):
                    try:
                        body = _page(parts[0], parts[1] == "yes").replace("__PORT__", str(port["n"]))
                    except KeyError:
                        body = None
            data = (body or "<p>none</p>").encode()
            self.send_response(200 if body else 404)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def log_message(self, *a: Any) -> None:
            pass

    srv = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    port["n"] = srv.server_address[1]
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    try:
        yield f"http://127.0.0.1:{srv.server_address[1]}"
    finally:
        srv.shutdown()
        srv.server_close()


def none(r: Any) -> bool:
    """후보 0 의 응답 쪽: 증분 키 없음."""
    return delta(r) is None and "observation_delta" not in r.data


async def _effect(p: Any, want: List[str]) -> List[str]:
    """실제 효과 — 다른 출처 프레임의 제출은 메시지로 늦게 온다(최대 2초 기다린다)."""
    got: List[str] = await hits(p)
    for _ in range(40):
        if got == want:
            break
        await asyncio.sleep(0.05)
        got = await hits(p)
    return got


@pytest.mark.parametrize("submits", [True, False], ids=["submit", "nosubmit"])
@pytest.mark.parametrize("where", PROVABLE + UNPROVABLE)
@pytest.mark.parametrize("op, kw, mark", OPS, ids=["click", "check", "select-change", "select-same"])
async def test_document_action_form_scope_pairs(site, monkeypatch, op, kw, mark, where, submits):
    async with server(site, f"/{where}/{'yes' if submits else 'no'}", recipes=False) as (b, p):
        seen = spy_candidates(b, monkeypatch)
        a = await obs(b)
        r = await call(b, op, **kw, **arg(a, _NAMES[op]))
        want = [mark] + (["submit"] if submits else [])
        got = await _effect(p, want)
        assert r.success and got == want, (r.error_message, got)
        assert await p.is_visible("#extra")
        if submits or where in UNPROVABLE:
            # 제출 양성 또는 증명 불가 — 후보 0, 원래 응답(증분 없음)
            assert none(r) and seen == [], (where, wire(r))
        else:
            # 확정 음성 — 후보 1. 선택 표시가 바뀐 select 는 v3 문맥 생략(재관찰), 그 밖은 Extra 추가 증분.
            assert len(seen) == 1, (where, wire(r))
            if kw.get("value") == "M":
                assert v3.omitted(r), wire(r)
            else:
                assert [e["name"] for e in delta(r)["added"]] == ["Extra"], wire(r)


async def test_scope_scan_failure_omits_without_refusing(site, monkeypatch):
    """감시 리스너 설치·열거 실패 — 후보 0, 원래 응답(조작은 그대로 성공)."""
    from perception.observation_delta import SubmitWatch

    async def broken(self: Any, arm: bool = False) -> Any:
        return None

    monkeypatch.setattr(SubmitWatch, "scan", broken)
    async with server(site, "/plain/no", recipes=False) as (b, p):
        seen = spy_candidates(b, monkeypatch)
        a = await obs(b)
        r = await call(b, "click", **arg(a, "Preview"))
        assert r.success and await hits(p) == ["click"], r.error_message
        assert none(r) and seen == [] and r.reobserve_required is False, wire(r)


@pytest.mark.parametrize("submits", [True, False], ids=["submit", "nosubmit"])
@pytest.mark.parametrize("where", ["frame", "xframe"])
async def test_inaccessible_frame_form_is_unprovable(site, monkeypatch, where, submits):
    """접근할 수 없는 프레임(격리 world 를 만들 수 없음 — 프로세스 밖 프레임 등)에 폼 — 제출·무제출 모두 후보 0, 원래 응답."""
    from perception.observation_delta import SubmitWatch

    real = SubmitWatch._world

    async def refuse_child(self: Any, session: Any, frame_id: str) -> int:
        main = self.__dict__.setdefault("_test_main_frame", frame_id)  # 프레임 트리 순회는 최상위 프레임이 먼저
        if frame_id != main:
            raise RuntimeError("frame not accessible")
        return await real(self, session, frame_id)

    monkeypatch.setattr(SubmitWatch, "_world", refuse_child)
    async with server(site, f"/{where}/{'yes' if submits else 'no'}", recipes=False) as (b, p):
        seen = spy_candidates(b, monkeypatch)
        a = await obs(b)
        r = await call(b, "click", **arg(a, "Preview"))
        want = ["click"] + (["submit"] if submits else [])
        got = await _effect(p, want)
        assert r.success and got == want and await p.is_visible("#extra"), (r.error_message, got)
        assert none(r) and seen == [] and r.reobserve_required is False, wire(r)
