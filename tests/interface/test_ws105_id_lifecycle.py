"""WS-105 (#321·#322, #325 공개 id 경로) — 관찰 id 수명: 누를 수 있는 id = 가장 최근 응답에 실린 id.

설계: `.hermes/plans/ws105-id-lifecycle.md` v2 확정 절, 리뷰 `ws105-evidence/review.md`(경로 전수표·실측).
판정은 응답의 성공 여부가 아니라 **실제 대상 효과**(페이지 title·기록 배열·체크 상태)로 한다. 합성 페이지·로컬 HTTP 만.

거부(효과 0): 응답에 없는 id(잘림·top-N 축소) · 이전 관찰에만 있던 id · 경쟁에서 진/취소된 관찰의 id · 다른 작업 공간의 같은
쌍 · 서버 재시작 전 id. clone 교체는 기준과 같은 결과(실노드 결속 #325 는 범위 밖 — 조정자 결정 C) + 재관찰 때 새 번호.
정상(거짓 실패 0): 현재 id · 같은 화면 재관찰 번호 유지 · 펼친 뒤 기존 번호 유지 · repeated 전용 id · 숨은 label(폐기 스캔 뒤) ·
overlay 구성원 · batch · 레시피 재생/실패 중단 · 치유 · 승인 흐름 · iframe/open·closed shadow/OOPIF · 동시 호출.
"""

from __future__ import annotations

import asyncio
import json
import re
import threading
from contextlib import asynccontextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Dict, List, Optional, Set
from urllib.parse import urlsplit

import pytest

from contracts import ActionType, ErrorCode
from interface.mcp_server import BrowserMCPServer, tool_name
from interface.server_envelope import envelope_json
from perception.repeated import repeated_ids

from test_run_cli import requires_chromium

import ws95_layer_pages as ws95

pytestmark = requires_chromium

#: 누르면 title·기록 배열에 남기고 자기 글자에 ' ok' 를 붙인다(사후조건이 효과로 보는 요소 상태 변화).
BUTTON = ('<button id=b{0} onclick="document.title=this.id;window.hits.push(this.id);this.textContent+=\' ok\'">'
          'Day{0:02}</button>')
HEAD = "<!doctype html><meta charset=utf-8><title>start</title><script>window.hits=[]</script>"
MENU = "".join(BUTTON.format(i) for i in range(12))
PAGES: Dict[str, str] = {
    "/simple": HEAD + MENU,
    "/many": HEAD + "".join(BUTTON.format(i) for i in range(64)),
    "/book": HEAD + "<button id=pick hidden onclick=\"document.title='picked';window.hits.push('pick');this.textContent='Chosen'\">Slot11</button>"
             "<button id=open onclick=\"pick.hidden=false;this.setAttribute('aria-expanded','true')\">Dates</button>"
             + MENU,
    "/hidden": HEAD + '<input type=checkbox id=c style="display:none"><label for=c>Notify</label>' + MENU,
    "/frame": HEAD + '<iframe src="/simple" id=f></iframe><button onclick="document.title=\'main\'">Main</button>',
    "/shadow": HEAD + "<div id=o></div><div id=z></div><script>"
               "o.attachShadow({mode:'open'}).innerHTML='<button onclick=\"document.title=\\'open\\';this.textContent=\\'o ok\\'\">OpenBtn</button>';"
               "z.attachShadow({mode:'closed'}).innerHTML='<button onclick=\"document.title=\\'closed\\';this.textContent=\\'c ok\\'\">ClosedBtn</button>'"
               "</script>",
    "/dialog": HEAD + MENU + "<dialog id=d><button id=inside onclick=\"document.title='inside';this.textContent='In ok'\">Inside</button></dialog>"
               "<script>d.showModal()</script>",
    "/hover": HEAD + "".join(f'<button id=h{i} onmouseover="document.title=this.id;this.setAttribute(\'data-h\',\'1\')">'
                             f'Hover{i:02}</button>' for i in range(12)),
    "/pay": HEAD + "<p id=out>wait</p><button id=pay onclick=\"window.hits.push('pay');out.textContent='paid';this.setAttribute('aria-pressed','true')\">주문 확정</button>"
            "<button id=open2 onclick=\"window.hits.push('open')\">열기</button>",
    # R1: 두 달 달력(묶음 표제 p.tit / 표제 없는 div.tit) · 같은 이름 형제 두 개(구성 추가 역전)
    "/hana_p": ws95.hana("p"),
    "/hana_div": ws95.hana("div"),
    "/pair": HEAD + "".join(f'<button id={i} onclick="document.title=this.id;window.hits.push(this.id);'
                            f'this.textContent+=\' ok\'">View</button>' for i in ("aa", "bb")),
}


@pytest.fixture(scope="module")
def site():
    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):  # noqa: N802
            path = urlsplit(self.path).path
            body = PAGES.get(path)
            if path == "/oopif":
                host = self.headers.get("Host", "")
                port = host.rsplit(":", 1)[-1]
                body = HEAD + f'<iframe id=x src="http://localhost:{port}/simple"></iframe><button>Top</button>'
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


@asynccontextmanager
async def server(site: str, path: str, root: Optional[Path] = None, **kw: Any):
    if root is not None:
        kw["handoff_root"] = root
    async with BrowserMCPServer(allowed_domains=("127.0.0.1", "localhost"), **kw) as b:
        await nav(b, site + path)
        yield b, b._dispatcher.ctx.page


async def call(b: BrowserMCPServer, action: str, **kw: Any):
    return await b.call_tool(tool_name(ActionType(action)), kw)


async def nav(b: BrowserMCPServer, url: str, **kw: Any):
    r = await call(b, "navigate", url=url, **kw)
    assert r.success, (url, r.error_code, r.error_message)
    return r


async def obs(b: BrowserMCPServer, **kw: Any):
    r = await call(b, "observe_page", **kw)
    assert r.success and "observation" in r.data, (r.error_code, r.error_message)
    return r


def wire(r: Any) -> Dict[str, Any]:
    return json.loads(envelope_json(r))


def els(r: Any) -> List[Dict[str, Any]]:
    return wire(r)["data"]["observation"]["elements"]


def ids(r: Any) -> Dict[str, str]:
    return {e["name"]: e["element_id"] for e in els(r)}


def shown(r: Any) -> Set[str]:
    data = wire(r)["data"]
    return {e["element_id"] for e in data["observation"]["elements"]} | repeated_ids(data.get("repeated"))


def arg(r: Any, name: str) -> Dict[str, Any]:
    return {"element_id": ids(r)[name], "epoch": r.snapshot_epoch}


async def hits(page: Any) -> List[str]:
    return await page.evaluate("window.hits")


def refused(r: Any) -> bool:
    """기존 실패 모양 + 재관찰 요구(거부). 원문(페이지 글자)은 문구에 없다."""
    return (not r.success) and r.reobserve_required and r.error_code is ErrorCode.TOCTOU_MISMATCH


def _id_number(eid: str) -> int:
    m = re.fullmatch(r"@e(\d+)", eid)
    assert m, eid
    return int(m.group(1))


# ------------------------------------------------------------------ 거부 · 효과 0


async def test_truncated_id_is_not_clickable(site):
    """64개 중 일부만 표시된(크기 상한) 응답 — 엔진이 만든 표시 밖 id 는 누를 수 없다(#322)."""
    async with server(site, "/many", max_result_chars=2000) as (b, p):
        seen = _spy_candidates(b)
        a = await obs(b, force_full_tree=True)
        visible = shown(a)
        hidden = sorted((k for k in seen[-1].values() if k not in visible), key=_id_number)
        assert hidden, "표시 밖 후보가 없다 — 잘림 조건 불성립"
        r = await call(b, "click", element_id=hidden[0], epoch=a.snapshot_epoch)
        assert refused(r), (r.error_code, r.error_message)
        assert await hits(p) == []
        # 대조: 표시된 id 는 눌린다(거짓 실패 0)
        first = els(a)[0]
        ok = await call(b, "click", element_id=first["element_id"], epoch=a.snapshot_epoch)
        assert ok.success and await hits(p) == [f"b{int(first['name'][3:])}"], (ok.error_message, await hits(p))


async def test_shrunk_top_n_previous_only_id_refused(site):
    """full 관찰에만 있던 id 는 top-N 축소 관찰 뒤 누를 수 없다(이전 관찰에만 있던 id)."""
    async with server(site, "/simple") as (b, p):
        a = await obs(b, force_full_tree=True)
        target = arg(a, "Day11")
        q = await obs(b, prune_top_n=2)
        assert target["element_id"] not in shown(q)
        r = await call(b, "click", **target)
        assert refused(r), (r.error_code, r.error_message)
        assert await hits(p) == []


async def test_error_message_is_fixed_and_carries_no_page_text(site):
    async with server(site, "/simple") as (b, p):
        a = await obs(b, force_full_tree=True)
        target = arg(a, "Day11")
        await obs(b, prune_top_n=2)
        r = await call(b, "click", **target)
        assert refused(r)
        from perception.public_ids import NOT_CURRENT_MESSAGE

        assert r.error_message == NOT_CURRENT_MESSAGE and "Day11" not in r.error_message
        assert target["element_id"] not in r.error_message


async def _park_robots(b: BrowserMCPServer):
    """첫 관찰을 반환 직전 꼬리(robots 부착)에서 멈춘다 — 다른 호출이 그사이 끝나게(반환 역전)."""
    entered, release = asyncio.Event(), asyncio.Event()
    original = b._attach_robots

    async def park(result: Any) -> None:
        if not entered.is_set():
            entered.set()
            await release.wait()
        return await original(result)

    b._attach_robots = park
    return entered, release, original


def _spy_candidates(b: BrowserMCPServer) -> List[Dict[str, str]]:
    """디스패처가 만든 관찰 후보의 {이름: id}(응답에 실리기 전) — 경쟁에서 진 관찰이 무엇을 쥐었었는지 보는 용도."""
    seen: List[Dict[str, str]] = []
    disp = b._dispatcher
    real = disp._elementless_observe

    async def spy(action: Any, params: Any, page: Any) -> Any:
        res = await real(action, params, page)
        obs_ = res.data.get("observation") if isinstance(res.data, dict) else None
        if isinstance(obs_, dict):
            seen.append({e["name"]: e["element_id"] for e in obs_["elements"]})
        return res

    disp._elementless_observe = spy
    return seen


async def test_late_loser_observation_publishes_nothing(site):
    """#321: 먼저 시작해 늦게 반환한 관찰은 사용 가능한 id 를 주지 않는다 — 기존 오류 + 재관찰. 그 후보 id 는 거부."""
    async with server(site, "/simple") as (b, p):
        await obs(b)
        seen = _spy_candidates(b)
        entered, release, original = await _park_robots(b)
        pending = asyncio.create_task(obs_raw(b))
        await asyncio.wait_for(entered.wait(), 10)
        try:
            # 패자가 쥔 Day05 를 없애고 새 버튼을 넣는다 — 승자 응답에는 Day05 가 없다.
            await p.evaluate("b5.remove(); const n=document.createElement('button'); n.id='nw';"
                             "n.textContent='Fresh'; n.onclick=()=>{document.title='fresh';window.hits.push('nw')};"
                             "document.body.prepend(n)")
            q = await asyncio.wait_for(obs(b), 10)
        finally:
            release.set()
            b._attach_robots = original
        late = await asyncio.wait_for(pending, 10)
        assert not late.success and late.reobserve_required, (late.success, late.error_message)
        assert "observation" not in (late.data or {})
        loser_ids = seen[0]
        assert "Day05" in loser_ids and "Day05" not in ids(q)
        r = await call(b, "click", element_id=loser_ids["Day05"], epoch=q.snapshot_epoch)
        assert refused(r), (r.error_code, r.error_message)
        assert await hits(p) == []
        # 승자 id 는 그대로 쓸 수 있다(거짓 실패 0)
        ok = await call(b, "click", **arg(q, "Day03"))
        assert ok.success and await hits(p) == ["b3"], (ok.error_message, await hits(p))


async def obs_raw(b: BrowserMCPServer):
    return await call(b, "observe_page")


async def test_cancelled_observation_publishes_nothing(site):
    """취소된 관찰은 후보만 버린다 — 그 관찰만 본 새 요소 id 는 거부, 직전 공개 id 는 그대로 정상."""
    async with server(site, "/simple") as (b, p):
        a = await obs(b)
        seen = _spy_candidates(b)
        await p.evaluate("const n=document.createElement('button'); n.id='nw'; n.textContent='Fresh';"
                         "n.onclick=()=>{window.hits.push('nw')}; document.body.prepend(n)")
        entered, release, original = await _park_robots(b)
        pending = asyncio.create_task(obs_raw(b))
        await asyncio.wait_for(entered.wait(), 10)
        pending.cancel()
        release.set()
        b._attach_robots = original
        with pytest.raises(asyncio.CancelledError):
            await pending
        cand = seen[0]
        assert "Fresh" in cand
        r = await call(b, "click", element_id=cand["Fresh"], epoch=a.snapshot_epoch)
        assert refused(r), (r.error_code, r.error_message)
        assert await hits(p) == []
        ok = await call(b, "click", **arg(a, "Day03"))
        assert ok.success and await hits(p) == ["b3"], (ok.error_message, await hits(p))


async def test_other_workspace_same_pair_refused(site):
    """다른 작업 공간에서 epoch 가 같아도 그 쌍은 이 작업 공간의 대상을 누르지 않는다(번호는 서버 전체 비중복)."""
    async with server(site, "/simple") as (b, p):
        a = await obs(b)
        await nav(b, site + "/simple", workspace="second")
        q = await call(b, "observe_page", workspace="second")
        assert q.success
        assert not (set(ids(a).values()) & set(ids(q).values())), "작업 공간 간 같은 번호"
        r = await call(b, "click", workspace="second", **arg(a, "Day03"))
        assert not r.success and r.reobserve_required
        pages = [x for x in p.context.pages]
        assert [await x.evaluate("window.hits") for x in pages] == [[] for _ in pages]


async def test_restart_does_not_reissue_pairs(site, tmp_path):
    """서버 재시작 뒤 같은 (id, epoch) 쌍을 다른 대상에 주지 않는다 — 옛 쌍은 새 서버에서 효과 0."""
    root = tmp_path / "servers"
    async with server(site, "/simple", root=root) as (b, p):
        a = await obs(b)
        old = arg(a, "Day03")
        first_ids = set(ids(a).values())
    async with server(site, "/simple", root=root) as (b, p):
        q = await obs(b)
        assert not (first_ids & set(ids(q).values())), "재시작 뒤 같은 번호 재발급"
        assert q.snapshot_epoch == old["epoch"]
        r = await call(b, "click", **old)
        assert not r.success and r.reobserve_required, (r.error_code, r.error_message)
        assert await hits(p) == []


async def test_clone_replacement_same_as_base_and_renumbered(site):
    """#325 공개 id 경로의 실노드 결속은 이 WS 범위 밖(조정자 결정 C — 재렌더와 clone 을 페이지 쪽에서 구별할 수 없어 기준 동작
    유지). 재관찰 없이 옛 id 로 누르면 기준(e96189e)과 같은 결과(실측: 성공 응답 + clone 에 효과 — 재렌더 화면과 같은 처리). 다시
    관찰하면 clone 은 **새 번호**(같은 모양 다른 실노드 — 번호 유지 조건 밖)이고 그 id 로 정상 동작한다."""
    async with server(site, "/simple") as (b, p):
        a = await obs(b)
        await p.evaluate("const c=b3.cloneNode(true); c.onclick=()=>{document.title='clone';window.hits.push('clone');"
                         "c.textContent+=' ok'}; b3.replaceWith(c)")
        r = await call(b, "click", **arg(a, "Day03"))
        assert (r.success, r.error_code) == (True, None), (r.error_code, r.error_message)
        assert await hits(p) == ["clone"]  # 기준과 같은 효과(범위 밖 — 보고서 #325)
        await nav(b, site + "/simple")
        a = await obs(b)
        await p.evaluate("const c=b3.cloneNode(true); c.onclick=()=>{window.hits.push('clone');c.textContent+=' ok'};"
                         "b3.replaceWith(c)")
        q = await obs(b)
        assert ids(q)["Day03"] != ids(a)["Day03"] and ids(q)["Day04"] == ids(a)["Day04"]
        ok = await call(b, "click", **arg(q, "Day03"))
        assert ok.success and await hits(p) == ["clone"], (ok.error_message, await hits(p))


# ------------------------------------------------------------------ 정상 · 거짓 실패 0


async def test_current_ids_click_and_same_screen_keeps_numbers(site):
    async with server(site, "/simple") as (b, p):
        a = await obs(b)
        again = await obs(b)
        assert ids(a) == ids(again)
        assert all(re.fullmatch(r"@e\d+", v) for v in ids(a).values())
        r = await call(b, "click", **arg(a, "Day07"))  # 옛 응답(같은 번호)에서 복사한 id 도 허용
        assert r.success and await hits(p) == ["b7"]


async def test_expand_keeps_existing_numbers(site):
    """펼친 뒤 순위가 바뀌어도 기존 항목 번호는 유지(13개 중 10개 재번호의 해소). 새 항목만 새 번호."""
    async with server(site, "/book") as (b, p):
        a = await obs(b)
        first = await call(b, "click", **arg(a, "Dates"))
        assert first.success
        q = await obs(b)
        before, after = ids(a), ids(q)
        common = [n for n in before if n in after]
        assert len(common) >= 12, (before, after)
        assert all(before[n] == after[n] for n in common), [(n, before[n], after[n]) for n in common]
        assert "Slot11" in after and after["Slot11"] not in before.values()
        r = await call(b, "click", **arg(a, "Day03"))  # 펼치기 전 응답의 id
        assert r.success and await hits(p) == ["b3"], (r.error_message, await hits(p))
        r = await call(b, "click", **arg(q, "Slot11"))
        assert r.success and await hits(p) == ["b3", "pick"]


async def test_hidden_label_checkbox_after_discarded_scan(site):
    """숨은 체크박스 label — 다른 관찰 후보의 스캔(폐기)이 공개 관찰의 핀을 지우지 않는다(후보별 슬롯)."""
    from actions.dispatcher import ActionDispatcher, DispatchContext
    from perception.engine import PerceptionEngine

    async with server(site, "/hidden") as (b, p):
        a = await obs(b)
        assert a.data.get("hidden_controls")
        target = arg(a, "Notify")
        temp = ActionDispatcher(DispatchContext(page=p, engine=PerceptionEngine(), cdp=b._dispatcher.ctx.cdp))
        cand = await temp._elementless_observe(ActionType.OBSERVE_PAGE, {}, p)
        assert cand.data.get("hidden_controls")
        r = await call(b, "check_box", checked=True, **target)
        assert r.success, (r.error_code, r.error_message)
        assert await p.is_checked("#c")


async def test_hidden_label_checkbox_after_loser_scan(site):
    """같은 작업 공간의 경쟁 관찰(패자)이 스캔을 했어도 승자의 label id 는 그대로 동작한다."""
    async with server(site, "/hidden") as (b, p):
        entered, release, original = await _park_robots(b)
        pending = asyncio.create_task(obs_raw(b))
        await asyncio.wait_for(entered.wait(), 10)
        try:
            # 패자가 본 대상 하나를 없앤다 — 패자 표시 id 가 모두 승자 표에 있으면(같은 화면) 역전이어도 패자가 아니다
            await p.evaluate("b5.remove()")
            q = await asyncio.wait_for(obs(b), 10)
        finally:
            release.set()
            b._attach_robots = original
        late = await pending
        assert not late.success
        r = await call(b, "check_box", checked=True, **arg(q, "Notify"))
        assert r.success, (r.error_code, r.error_message)
        assert await p.is_checked("#c")


async def test_overlay_member_and_nonce_slots(site):
    """overlay 구성원 id 는 눌린다. 같은 열린 dialog 에서 재감지해도 이전 nonce 의 구성원 판독이 살아 있다(슬롯)."""
    from perception.overlay import members_expr

    async with server(site, "/dialog") as (b, p):
        a = await obs(b)
        assert "Inside" in ids(a), ids(a)
        d = b._dispatcher
        active = d.__dict__.get("_overlay_nonce")
        assert active, "공개 관찰의 overlay nonce 가 확정되지 않음"
        expr = members_expr(active, ["dialog button"])
        before = await d._doc_isolated_eval(expr)
        for _ in range(9):  # 폐기되는 재감지(다른 후보) 여러 번 — 활성 슬롯은 남는다
            again = await d._overlay_detect()
            assert again["nonce"] != active
        assert await d._doc_isolated_eval(expr) == before == [True]
        r = await call(b, "click", **arg(a, "Inside"))
        assert r.success and await p.title() == "inside", (r.error_message, await p.title())


async def test_batch_full_resolution_and_steps(site):
    """batch: 내부 full 해석으로 표시 밖 대상도 단계에서 누르고, 최종 응답에 실린 id 만 공개된다."""
    async with server(site, "/many", max_result_chars=2000) as (b, p):
        seen = _spy_candidates(b)
        out = await b.call_server_tool("browser_batch", {"steps": [
            {"action": "click", "target": {"role": "button", "name": "Day40"}}]})
        assert out["success"], out
        assert await hits(p) == ["b40"]
        final = out["data"]["observation"]["elements"]
        assert final
        eid = final[0]["element_id"]
        r = await call(b, "click", element_id=eid, epoch=out["snapshot_epoch"] if "snapshot_epoch" in out
                       else b._engine.epoch)
        assert r.success, (r.error_code, r.error_message)
        # 내부 해석 관찰의 표시 밖 id 는 공개되지 않았다
        engine = b._engine
        visible = {e["element_id"] for e in final} | repeated_ids(out["data"].get("repeated"))
        others = sorted({k for cand in seen for k in cand.values()} - visible, key=_id_number)
        assert others, "내부 full 해석 관찰의 표시 밖 id 가 없다 — 조건 불성립"
        before = list(await hits(p))
        rr = await call(b, "click", element_id=others[0], epoch=engine.epoch)
        assert refused(rr) and await hits(p) == before


async def test_recipe_replay_and_failure_stop(site):
    """레시피 재생(내부 @rN)은 정상 동작하고, 실패로 멈춘 응답에 실린 관찰 id 는 공개돼 누를 수 있다."""
    async with server(site, "/simple") as (b, p):
        a = await obs(b)
        assert (await call(b, "click", **arg(a, "Day01"))).success
        recipes = (await b.call_server_tool("browser_recipe", {"op": "list"}))["data"]["recipes"]
        assert recipes
        await nav(b, site + "/simple")
        run = await b.call_server_tool("browser_recipe", {"op": "run", "id": recipes[0]["id"]})
        assert run["success"], run
        assert await hits(p) == ["b1"]
        # 실패 중단: 재생이 다시 연 화면에 대상이 없다(서버가 주는 /simple 에서 Day01 을 뺀다)
        await nav(b, site + "/simple")
        original = PAGES["/simple"]
        PAGES["/simple"] = HEAD + BUTTON.format(4)  # Day01 없음 — 재생 단계가 대상을 찾지 못한다
        try:
            stop = await b.call_server_tool("browser_recipe", {"op": "run", "id": recipes[0]["id"]})
        finally:
            PAGES["/simple"] = original
        assert not stop["success"], stop
        observed = stop["data"].get("observation") or {}
        elements = observed.get("elements") or []
        assert elements, stop
        day = next(e for e in elements if e["name"] == "Day04")
        r = await call(b, "click", element_id=day["element_id"], epoch=b._engine.epoch)
        assert r.success and await hits(p) == ["b4"], (r.error_message, await hits(p))


async def test_heal_still_works_for_public_id(site):
    """치유: 순서가 밀려 css 가 다른 요소를 가리켜도 읽기 액션(hover)은 같은 이름 대상으로 치유된다(기존 규칙)."""
    async with server(site, "/hover") as (b, p):
        a = await obs(b)
        await p.evaluate("const n=document.createElement('button'); n.textContent='New'; document.body.prepend(n);"
                         "h9.remove(); const m=document.createElement('button');"
                         "m.textContent='Hover09'; m.onmouseover=()=>{document.title='h9';m.textContent='Hovered'};"
                         "document.body.append(m)")
        r = await call(b, "hover", **arg(a, "Hover09"))
        assert r.success and r.healed, (r.error_code, r.error_message, await p.title(), r.healed, r.data)
        assert await p.title() == "h9"


async def test_approval_flow_normal_and_recheck(site):
    """승인 흐름: 정상 accept 는 실행. 대기 중 새 공개 관찰이 그 id 를 빼면 accept 뒤 재검사로 거부(효과 0)."""
    from interface.server_elicit import CURRENT_ELICITOR

    class Gate:
        def __init__(self) -> None:
            self.asked, self.go = asyncio.Event(), asyncio.Event()

        def supported(self) -> bool:
            return True

        async def ask(self, message: str, timeout_s: float) -> str:
            self.asked.set()
            await self.go.wait()
            return "accept"

    async def approved_click(b: BrowserMCPServer, target: Dict[str, Any], gate: Gate):
        tok = CURRENT_ELICITOR.set(gate)
        try:
            return await call(b, "click", **target)
        finally:
            CURRENT_ELICITOR.reset(tok)

    async with server(site, "/pay", recipes=False) as (b, p):
        a = await obs(b)
        gate = Gate()
        task = asyncio.create_task(approved_click(b, arg(a, "주문 확정"), gate))
        await asyncio.wait_for(gate.asked.wait(), 15)
        gate.go.set()
        r = await asyncio.wait_for(task, 20)
        assert r.success, (r.error_code, r.error_message)
        assert await hits(p) == ["pay"]

        await nav(b, site + "/pay")
        a = await obs(b)
        gate = Gate()
        task = asyncio.create_task(approved_click(b, arg(a, "주문 확정"), gate))
        await asyncio.wait_for(gate.asked.wait(), 15)
        await p.evaluate("const c=pay.cloneNode(true); pay.replaceWith(c)")  # 같은 모양 새 노드 → 새 번호
        q = await obs(b)
        assert ids(a)["주문 확정"] not in shown(q) and "주문 확정" in ids(q)
        gate.go.set()
        r = await asyncio.wait_for(task, 20)
        assert not r.success and r.reobserve_required, (r.error_code, r.error_message)
        assert await hits(p) == []


async def test_iframe_switch_frame(site):
    async with server(site, "/frame") as (b, p):
        await obs(b)
        sw = await call(b, "switch_frame", frame_selector="#f")
        assert sw.success, sw.error_message
        q = await obs(b)
        r = await call(b, "click", **arg(q, "Day03"))
        assert r.success, (r.error_code, r.error_message)
        assert await b._dispatcher.ctx.page.title() == "b3"


async def test_open_and_closed_shadow(site):
    async with server(site, "/shadow") as (b, p):
        a = await obs(b)
        names = ids(a)
        assert "OpenBtn" in names and "ClosedBtn" in names, names
        r = await call(b, "click", **arg(a, "OpenBtn"))
        assert r.success and await p.title() == "open", (r.error_message, await p.title())
        q = await obs(b)
        assert ids(q)["ClosedBtn"] in shown(q)
        # closed shadow 는 기준(e96189e)에서도 Playwright 로케이터가 닿지 않아 실행 실패(기존 한계) — 공개 id 거부가 아님을 본다.
        from perception.public_ids import NOT_CURRENT_MESSAGE

        r = await call(b, "click", **arg(q, "ClosedBtn"))
        assert r.error_message != NOT_CURRENT_MESSAGE, r.error_message


async def test_oopif_switch_frame(site):
    """다른 사이트 iframe(OOPIF — Chromium 사이트 격리) 안 관찰·클릭. 상위 문서 요소가 섞이지 않는다."""
    async with server(site, "/oopif") as (b, p):
        await obs(b)
        sw = await call(b, "switch_frame", frame_selector="#x")
        assert sw.success, sw.error_message
        q = await obs(b)
        assert "Top" not in ids(q), ids(q)
        r = await call(b, "click", **arg(q, "Day05"))
        assert r.success, (r.error_code, r.error_message)
        assert await b._dispatcher.ctx.page.title() == "b5"


async def test_concurrent_same_and_other_workspace(site):
    """같은 작업 공간 동시 2호출(관찰+클릭)·다른 작업 공간 동시 2호출 — 엉뚱한 대상 효과 0, 정상 효과 그대로."""
    async with server(site, "/simple") as (b, p):
        a = await obs(b)
        await nav(b, site + "/simple", workspace="w2")
        a2 = await call(b, "observe_page", workspace="w2")
        page2 = b._workspace_runtime("w2").page
        r1, r2 = await asyncio.gather(call(b, "click", **arg(a, "Day02")), obs_raw(b))
        assert r1.success and r2.success
        assert await hits(p) == ["b2"]
        x, y = await asyncio.gather(call(b, "click", **arg(a, "Day04")),
                                    call(b, "click", workspace="w2", **arg(a2, "Day06")))
        assert x.success and y.success, (x.error_message, y.error_message)
        assert await hits(p) == ["b2", "b4"] and await page2.evaluate("window.hits") == ["b6"]
        o1, o2 = await asyncio.gather(obs_raw(b), call(b, "observe_page", workspace="w2"))
        assert o1.success and o2.success
        assert not (set(ids(o1).values()) & set(ids(o2).values()))
        z = await call(b, "click", **arg(o1, "Day08"))
        assert z.success and await hits(p) == ["b2", "b4", "b8"]
        # 같은 작업 공간 같은 화면 관찰 둘(늦게 끝난 쪽이 역전이어도 같은 대상·같은 번호) — 둘 다 성공, 둘의 id 모두 동작
        s1, s2 = await asyncio.gather(obs_raw(b), obs_raw(b))
        assert s1.success and s2.success, (s1.error_message, s2.error_message)
        assert ids(s1) == ids(s2)
        for q, name, hit in ((s1, "Day09", "b9"), (s2, "Day10", "b10")):
            r = await call(b, "click", **arg(q, name))
            assert r.success, (r.error_code, r.error_message)
        assert await hits(p) == ["b2", "b4", "b8", "b9", "b10"]


# ------------------------------------------------------------------ R1(검증 FAIL): 묶음 신원 · 같은 화면 역전 · 구성 추가 역전


def _members(r: Any) -> List[Dict[str, Any]]:
    """응답의 repeated 구성원 (묶음 표제, 구성원) 목록."""
    data = wire(r)["data"]
    return [(g.get("group"), m) for g in (data.get("repeated") or {}).get("groups", []) for m in g["members"]]


def _foot(page: Any) -> Any:
    return page.inner_text("#cal .foot .d")


async def _open_calendar(b: BrowserMCPServer, p: Any) -> None:
    assert (await call(b, "click", selector="#d1")).success
    await p.wait_for_selector("#cal .foot .d")


@pytest.mark.parametrize("mode", ["retain", "copy"])
async def test_group_identity_change_issues_new_number(site, mode):
    """P1: 한 달 보기(묶음 없음) → 두 달 보기(첫 표제도 바뀜). 묶음 밖이던 25일이 새 달 묶음의 구성원이 되면 공개 응답의
    의미(묶음 표제)가 달라졌으므로 옛 번호를 잇지 않는다 — 같은 실노드(retain)든, 표지를 옮긴 clone(copy)이든. 옛 번호는 거부·효과 0."""
    async with server(site, "/hana_p") as (b, p):
        await _open_calendar(b, p)
        await p.evaluate("document.querySelectorAll('.month')[1].style.display='none'")
        a = await obs(b, force_full_tree=True)
        eid = ids(a)["25"]
        assert all(m["id"] != eid for _, m in _members(a)), "조건: 한 달 보기에서 25일은 묶음 밖"
        await p.evaluate("""mode => {
          const a = Array.from(document.querySelectorAll('.month')[0].querySelectorAll('a')).find(el => el.textContent === '25');
          if (mode === 'copy') {
            const t = window[Symbol.for('agent-browser.public-ids')];
            const c = a.cloneNode(true); if (t) t.w.set(c, t.w.get(a)); a.replaceWith(c);
          }
          document.querySelector('.tit').textContent = '2027년 1월';
          document.querySelectorAll('.month')[1].style.display = '';
        }""", mode)
        q = await obs(b, force_full_tree=True)
        days = [(g, m["id"]) for g, m in _members(q) if m["name"] == "25"]
        assert ("2027년 1월" in [g for g, _ in days]), days
        assert eid not in [i for _, i in days], ("묶음 신원이 바뀐 대상에 옛 번호", days)
        assert eid not in shown(q)
        before = await _foot(p)
        r = await call(b, "click", element_id=eid, epoch=a.snapshot_epoch)
        assert refused(r), (r.error_code, r.error_message)
        assert await _foot(p) == before
        # 대조: 새 번호는 정상으로 눌린다(거짓 실패 0)
        new = next(i for g, i in days if g == "2027년 1월")
        ok = await call(b, "click", element_id=new, epoch=q.snapshot_epoch)
        assert ok.success and await _foot(p) == "2027년 1월 25", (ok.error_message, await _foot(p))


async def test_stable_group_keeps_numbers_on_reobserve(site):
    """P2 기반: 같은 화면 재관찰 — 묶음(repeated 전용 구성원 포함) 번호가 그대로다."""
    async with server(site, "/hana_div") as (b, p):
        await _open_calendar(b, p)
        a = await obs(b)
        q = await obs(b)
        first = {m["id"] for _, m in _members(a)}
        assert first - {e["element_id"] for e in els(a)}, "조건: repeated 전용 구성원이 있어야 한다"
        assert _members(a) == _members(q)
        assert shown(a) == shown(q)


def _december_25(r: Any) -> str:
    return next(m["id"] for g in wire(r)["data"]["repeated"]["groups"] if len(g["members"]) == 31
                for m in g["members"] if m["name"] == "25")


async def test_same_screen_reversed_observations_both_succeed(site):
    """P2: DOM 변경 없이 같은 작업 공간 관찰 둘이 역전돼도 둘 다 성공, 같은 번호가 같은 대상(repeated 전용 구성원 포함)."""
    async with server(site, "/hana_div") as (b, p):
        await _open_calendar(b, p)
        await obs(b)
        seen = _spy_candidates(b)
        entered, release, original = await _park_robots(b)
        pending = asyncio.create_task(obs_raw(b))
        await asyncio.wait_for(entered.wait(), 10)
        try:
            q = await asyncio.wait_for(obs(b), 10)
        finally:
            release.set()
            b._attach_robots = original
        late = await asyncio.wait_for(pending, 10)
        assert late.success, (late.error_code, late.error_message)
        assert _december_25(late) == _december_25(q)
        assert shown(late) == shown(q)
        assert len(seen) == 2
        r = await call(b, "click", element_id=_december_25(late), epoch=late.snapshot_epoch)
        assert r.success, (r.error_code, r.error_message)
        assert await _foot(p) == "2026년 12월 25", await _foot(p)


async def test_added_only_reversal_loser_does_not_evict_winner(site):
    """P3: 먼저 시작한 관찰(View 둘)이 늦게 끝났는데 그사이 New 가 더해진 화면을 승자가 발행 — 구성이 다르면(부분집합이어도) 늦은
    쪽이 패자. 패자는 사용 가능한 id 를 주지 않고, 승자 표를 밀어내지 않는다(승자의 New 클릭 정상)."""
    async with server(site, "/pair") as (b, p):
        await obs(b)
        entered, release, original = await _park_robots(b)
        pending = asyncio.create_task(obs_raw(b))
        await asyncio.wait_for(entered.wait(), 10)
        try:
            await p.evaluate("const c=aa.cloneNode(true); c.id='cc'; c.textContent='New'; document.body.append(c)")
            q = await asyncio.wait_for(obs(b), 10)
        finally:
            release.set()
            b._attach_robots = original
        late = await asyncio.wait_for(pending, 10)
        assert not late.success and late.reobserve_required, (late.success, late.error_message)
        assert late.error_code is ErrorCode.TOCTOU_MISMATCH and "observation" not in (late.data or {})
        r = await call(b, "click", **arg(q, "New"))
        assert r.success, (r.error_code, r.error_message)
        assert await p.title() == "cc"
