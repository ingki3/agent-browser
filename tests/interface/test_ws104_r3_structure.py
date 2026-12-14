"""WS-104 R3 결정 — 조작 중 폼·shadow·프레임 구조 변화가 있으면 증분을 생략한다(제출을 다 찾는 대신).

설계: `.hermes/plans/ws104-observation-delta.md` 'R3 결정' 절. 검증 보고 `report-verify-r2.md` P2(조작 중 열린 root·폼을 만들고
requestSubmit 한 뒤 패널을 닫으면 두 스캔 어디에도 잡히지 않아 증분이 나갔다)의 재현(`verify-r2/extra.py`)을 짝으로 고정한다.

* R2 extra 짝: 일반 문서의 조작(click·check_box·select 변경·select 같은 값) × {새 패널이 남음, 닫힘, 기존 패널 닫힘} ×
  {제출, 무제출}. 실제 효과(window.hits·Extra 표시)·후보 수(격리 후보 관찰 진입 수)·반환값(증분 없음, reobserve_required
  false — 원래 조작 결과)을 모두 단언한다.
* 구조 변화 각각 후보 0: 기존 요소에 attachShadow(열림·닫힘 × 남음·제거, 닫힌 root 안 제출 후 제거), 사용자 정의 요소 추가·
  제거·일시, 폼 없는 열린 root 추가, iframe·embed 일시 삽입, form 속성·form 의 action·method·target 변경.
* 정상 흐름은 후보 1 + 증분: 목록 노출(새 li·div 추가), 일반 div 제거(닫힌 root 확인 경로를 지나도 깨끗함), 텍스트·속성 변화.
  예약 모형 펼치기 등 v3 수용 시험은 `test_ws104_observation_delta.py` 그대로.
* 감시 설치 실패·결과 회수 실패·공개 확정 직전(마지막 대조 뒤) 구조 변화 — 모두 후보 없이(또는 후보를 버리고) 원래 응답.
"""

from __future__ import annotations

import asyncio
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any, Dict, List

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


def _component(where: str, submits: bool) -> str:
    """검증 R2 extra.py 모형: component() 가 새 패널(div)에 열린 root 와 폼을 만든다."""
    make = "const view=component();"
    before = make if where == "existing-remove" else ""
    during = make if where.startswith("late") else ""
    send = "view.f.requestSubmit();" if submits else ""
    close = "view.panel.remove();" if "remove" in where else ""
    return ("<script>function component(){const panel=document.createElement('div');document.body.appendChild(panel);"
            "const f=document.createElement('form');panel.attachShadow({mode:'open'}).appendChild(f);"
            "f.onsubmit=e=>{e.preventDefault();hits.push('submit')};return {panel,f}}"
            f"{before}function act(n){{hits.push(n);{during}{send}{close}extra.hidden=false;document.title=n}}</script>")


#: 구조 변화(무제출 — 제출 판별이 아니라 구조 감시만으로 생략돼야 한다). body 조각과 act 안 동작.
_STRUCT = {
    "attach-open-stay": ("<div id=host><span>t</span></div>", "host.attachShadow({mode:'open'});"),
    "attach-closed-stay": ("<div id=host><span>t</span></div>", "host.attachShadow({mode:'closed'});"),
    "attach-open-remove": ("<div id=host><span>t</span></div>", "host.attachShadow({mode:'open'});host.remove();"),
    "attach-closed-remove": ("<div id=host><span>t</span></div>", "host.attachShadow({mode:'closed'});host.remove();"),
    # 기존 요소의 닫힌 root 에 폼을 만들어 제출하고 요소를 제거 — 제출 감시가 볼 수 없는 경로(구조 감시만 잡는다)
    "attach-closed-submit": ("<section id=wrap><div id=host></div></section>",
                             "const r=host.attachShadow({mode:'closed'});const f=document.createElement('form');"
                             "r.appendChild(f);f.onsubmit=e=>{e.preventDefault();hits.push('submit')};f.requestSubmit();"
                             "wrap.remove();"),
    # 제거된 패널 안에서(분리된 뒤 다음 작업에서) 닫힌 root 호스트를 다시 떼어내도 놓치지 않는다
    "attach-closed-detach-later": ("<section id=wrap><div id=host></div></section>",
                                   "host.attachShadow({mode:'closed'});wrap.remove();"
                                   "setTimeout(()=>host.remove(),0);"),
    "custom-add": ("", "document.body.appendChild(document.createElement('x-widget'));"),
    "custom-remove": ("<x-panel id=xp><span>t</span></x-panel>", "xp.remove();"),
    "custom-transient": ("", "const x=document.createElement('x-widget');document.body.appendChild(x);x.remove();"),
    "root-noform": ("", "const h=document.createElement('div');document.body.appendChild(h);"
                        "h.attachShadow({mode:'open'}).appendChild(document.createElement('span'));"),
    "iframe-transient": ("", "const i=document.createElement('iframe');document.body.appendChild(i);i.remove();"),
    "embed-transient": ("", "const i=document.createElement('embed');document.body.appendChild(i);i.remove();"),
    "form-transient": ("", "const g=document.createElement('form');document.body.appendChild(g);g.remove();"),
    "form-attr": ("<form id=f2></form><input id=x aria-label=X>", "x.setAttribute('form','f2');"),
    "form-action": ("<form id=f2></form>", "f2.setAttribute('action','/elsewhere');"),
    "form-method": ("<form id=f2></form>", "f2.setAttribute('method','post');"),
    "form-target": ("<form id=f2></form>", "f2.setAttribute('target','_blank');"),
}

#: 정상 흐름(폼·shadow·프레임 구조 불변) — 후보 1 이고 증분이 붙는다.
_NORMAL = {
    "list-add": ("<ul id=l></ul>", "for(let i=0;i<3;i++){const li=document.createElement('li');li.textContent='row'+i;"
                                   "l.appendChild(li)}const d=document.createElement('div');d.textContent='more';"
                                   "document.body.appendChild(d);"),
    "div-remove": ("<div id=old><p><span>old</span></p></div>", "old.remove();"),
    "text-attr": ("<p id=t>before</p>", "t.textContent='after';t.setAttribute('class','on');"
                                        "t.setAttribute('data-x','1');"),
}


def _page(path: str) -> str:
    kind, _, rest = path.strip("/").partition("/")
    if kind == "extra":
        where, _, yes = rest.rpartition("/")
        return v3.HEAD + _CONTROLS + _component(where, yes == "yes") + v3.menu(6)
    table = _STRUCT if kind == "struct" else _NORMAL if kind == "normal" else None
    if table is None or rest not in table:
        raise KeyError(path)
    body, during = table[rest]
    script = f"<script>function act(n){{hits.push(n);{during}extra.hidden=false}}</script>"
    return v3.HEAD + _CONTROLS + body + script + v3.menu(6)


@pytest.fixture(scope="module")
def site():
    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):  # noqa: N802
            try:
                body = _page(self.path.split("?")[0])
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
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    try:
        yield f"http://127.0.0.1:{srv.server_address[1]}"
    finally:
        srv.shutdown()
        srv.server_close()


def original(r: Any) -> bool:
    """후보 0 의 반환값: 증분 키 없음, 재관찰 유도 없음(원래 조작 결과 그대로)."""
    return delta(r) is None and "observation_delta" not in r.data and r.reobserve_required is False


OPS = [
    ("click", {}, "click"),
    ("check_box", {"checked": True}, "check"),
    ("select_option", {"value": "M"}, "select"),   # 변경
    ("select_option", {"value": "S"}, "select"),   # 같은 값(onchange 는 실행된다)
]
_NAMES = {"click": "Preview", "check_box": "Notify", "select_option": "Size"}


async def _run(b: Any, p: Any, monkeypatch: Any, op: str = "click", kw: Any = None) -> tuple:
    seen = spy_candidates(b, monkeypatch)
    a = await obs(b)
    r = await call(b, op, **(kw or {}), **arg(a, _NAMES[op]))
    await asyncio.sleep(0.05)  # setTimeout(…,0) 효과까지
    return r, seen


# ------------------------------------------------------------------ R2 extra 짝(검증 재현)


@pytest.mark.parametrize("submits", [True, False], ids=["submit", "nosubmit"])
@pytest.mark.parametrize("where", ["late-stay", "late-remove", "existing-remove"])
@pytest.mark.parametrize("op, kw, mark", OPS, ids=["click", "check", "select-change", "select-same"])
async def test_component_form_during_action_pairs(site, monkeypatch, op, kw, mark, where, submits):
    async with server(site, f"/extra/{where}/{'yes' if submits else 'no'}", recipes=False) as (b, p):
        r, seen = await _run(b, p, monkeypatch, op, kw)
        want = [mark] + (["submit"] if submits else [])
        assert r.success and await hits(p) == want, (r.error_message, await hits(p))
        assert await p.is_visible("#extra")
        assert seen == [] and original(r), (where, wire(r))


# ------------------------------------------------------------------ 구조 변화 → 후보 0


@pytest.mark.parametrize("case", list(_STRUCT))
async def test_structure_change_omits(site, monkeypatch, case):
    async with server(site, f"/struct/{case}", recipes=False) as (b, p):
        r, seen = await _run(b, p, monkeypatch)
        want = ["click"] + (["submit"] if case == "attach-closed-submit" else [])
        assert r.success and await hits(p) == want, (r.error_message, await hits(p))
        assert seen == [] and original(r), (case, wire(r))


# ------------------------------------------------------------------ 정상 흐름 → 후보 1 + 증분


@pytest.mark.parametrize("case", list(_NORMAL))
@pytest.mark.parametrize("op, kw, mark", OPS[:2], ids=["click", "check"])
async def test_normal_flow_keeps_delta(site, monkeypatch, case, op, kw, mark):
    async with server(site, f"/normal/{case}", recipes=False) as (b, p):
        r, seen = await _run(b, p, monkeypatch, op, kw)
        assert r.success and await hits(p) == [mark], (r.error_message, await hits(p))
        assert len(seen) == 1, (case, wire(r))
        assert [e["name"] for e in delta(r)["added"]] == ["Extra"], wire(r)


# ------------------------------------------------------------------ 감시 설치·회수 실패, 확정 직전 변화


async def test_structure_install_failure_omits(site, monkeypatch):
    """구조 감시(MutationObserver)를 설치하지 못하면 판정 불명 — 후보 0, 원래 응답(조작은 그대로)."""
    import perception.observation_delta as od

    monkeypatch.setattr(od, "_SCOPE_JS", od._SCOPE_JS.replace("new MutationObserver(", "new NoSuchObserver("))
    async with server(site, "/normal/text-attr", recipes=False) as (b, p):
        r, seen = await _run(b, p, monkeypatch)
        assert r.success and await hits(p) == ["click"], r.error_message
        assert seen == [] and original(r), wire(r)


async def test_structure_result_unreadable_omits(site, monkeypatch):
    """감시 결과를 회수할 수 없으면 판정 불명 — 후보 0, 원래 응답."""
    from perception.observation_delta import SubmitWatch

    async def unreadable(self: Any, gen: int, final: bool = False) -> Any:
        return None

    monkeypatch.setattr(SubmitWatch, "structure", unreadable)
    async with server(site, "/normal/text-attr", recipes=False) as (b, p):
        r, seen = await _run(b, p, monkeypatch)
        assert r.success and await hits(p) == ["click"], r.error_message
        assert seen == [] and original(r), wire(r)


async def test_structure_change_before_publish_drops_candidate(site, monkeypatch):
    """마지막 대조(후보 관찰 뒤) 다음, 공개 확정 전에 열린 root·폼이 생겼다 사라지면 — 후보를 버리고 원래 응답."""
    from interface.server_signals import SignalsMixin

    real = SignalsMixin._attach_observation_guidance
    state: Dict[str, Any] = {}

    async def late(self: Any, action: Any, arguments: Any, result: Any) -> Any:
        if action.value == "click" and "page" in state:
            await state["page"].evaluate(
                "(() => {const d=document.createElement('div');document.body.appendChild(d);"
                "d.attachShadow({mode:'open'}).appendChild(document.createElement('form'));d.remove();})()")
            await asyncio.sleep(0.2)  # 격리 world 감시의 알림이 도착할 때까지
        return await real(self, action, arguments, result)

    monkeypatch.setattr(SignalsMixin, "_attach_observation_guidance", late)
    async with server(site, "/normal/text-attr", recipes=False) as (b, p):
        state["page"] = p
        r, seen = await _run(b, p, monkeypatch)
        assert r.success and await hits(p) == ["click"], r.error_message
        assert len(seen) == 1 and original(r), wire(r)


async def test_structure_watch_rearmed_each_call(site, monkeypatch):
    """감시는 호출마다 새로 건다 — 앞 호출이 끝난 뒤(감시 구간 밖)의 구조 변화가 다음 호출(변화 없음)의 증분을 막지 않는다."""
    async with server(site, "/normal/text-attr", recipes=False) as (b, p):
        seen = spy_candidates(b, monkeypatch)
        a = await obs(b)
        r = await call(b, "click", **arg(a, "Preview"))
        assert r.success and len(seen) == 1 and [e["name"] for e in delta(r)["added"]] == ["Extra"], wire(r)
        await p.evaluate("document.body.appendChild(document.createElement('x-noise'))")  # 앞 호출의 감시 구간 뒤
        await asyncio.sleep(0.1)
        await p.evaluate("extra.hidden=true")
        a = await obs(b)
        r = await call(b, "click", **arg(a, "Preview"))
        assert r.success and len(seen) == 2 and [e["name"] for e in delta(r)["added"]] == ["Extra"], wire(r)
        assert await hits(p) == ["click", "click"]
