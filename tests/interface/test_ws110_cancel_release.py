"""WS-110 R1: navigate 를 어느 순간에 취소해도 이 호출이 건 리스너와 작업이 남지 않는다.

정리 중의 await 에서 취소되면 그 뒤 해제가 통째로 빠져, 취소된 호출의 기록기가 이후 이동까지 계속 모았다.
"""

from __future__ import annotations

import asyncio

import pytest

from actions import nav_receipt
from contracts import ActionType
from interface.mcp_server import BrowserMCPServer, tool_name

from test_mcp_challenge import requires_chromium
from ws110_site import Reply, serve

pytestmark = requires_chromium
PAGES = {"/ok": Reply("OK"), "/img": Reply("BODY<img src='/never'>"), "/never": Reply(hold=8)}


@pytest.fixture
def site():
    with serve(PAGES) as s:
        yield s


async def _nav(server, url, ms=400):
    return await server.call_tool(tool_name(ActionType.NAVIGATE), {"url": url, "wait_until": "load", "timeout_ms": ms})


def _state(page):
    impl, frame = page._impl_obj, page.main_frame._impl_obj._event_emitter  # noqa: SLF001
    return ([len(impl.listeners(e)) for e in ("request", "requestfailed", "response")] + [len(frame.listeners("navigated"))],
            {t for t in asyncio.all_tasks() if t is not asyncio.current_task() and "egress_proxy" not in repr(t)})  # 연결마다 도는 프록시 작업 제외


#: 취소 순간: load 도착 직후 / 겹친 판독 중 / 시간 초과 뒤 첫 판독 중 / 확인 판독 중 (숫자 = 몇 번째 판독).
@pytest.mark.parametrize("moment", ["load", 1, 2, 3])
async def test_cancelled_navigate_leaves_nothing_behind(site, monkeypatch, moment):
    made, real_init = [], nav_receipt.NavReceipt.__init__

    def tracked(self, page):
        real_init(self, page)
        made.append(self)

    monkeypatch.setattr(nav_receipt.NavReceipt, "__init__", tracked)
    async with BrowserMCPServer(recipes=False, headless_retry=False) as server:
        # 대기 중 취소하면 이 감시자의 리스너가 남는 것은 WS-110 이전부터 있던 별개 문제다 — 여기서는 뺀다.
        monkeypatch.setattr(server, "_watch_client_navigation", lambda action: None)
        await _nav(server, site("/ok"), 5000)
        assert (await _nav(server, site("/img"))).data["load_state"]
        page, disp = server._page, server._dispatcher  # noqa: SLF001
        await asyncio.sleep(0.1)
        before = _state(page)
        made.clear()
        for _ in range(3):
            reads, wait, read = [], page.wait_for_load_state, disp._main_ready_state  # noqa: SLF001
            reached = asyncio.Event()

            async def waited(*args, **kwargs):
                got = await wait(*args, **kwargs)
                reached.set()
                asyncio.get_running_loop().call_soon(asyncio.current_task().cancel)
                return got

            async def stuck(p):
                reads.append(1)
                if len(reads) == moment:
                    reached.set()
                    await asyncio.Event().wait()
                return await read(p)

            with monkeypatch.context() as m:
                if moment == "load":
                    m.setattr(page, "wait_for_load_state", waited)
                else:
                    m.setattr(disp, "_main_ready_state", stuck)
                    # 50ms 유예가 '멈춘 판독'을 먼저 끊지 않게 — 취소 순간을 고정하려는 시험 전제
                    m.setattr("actions.dispatcher._NAV_READ_GRACE_S", 3.0)
                call = asyncio.ensure_future(_nav(server, site("/ok" if moment == "load" else "/img")))
                await asyncio.wait_for(reached.wait(), 5)
                if moment != "load":
                    call.cancel()
                got = await asyncio.gather(call, return_exceptions=True)
                assert isinstance(got[0], asyncio.CancelledError), got
        await asyncio.sleep(0.1)
        listeners, tasks = _state(page)
        assert listeners == before[0]
        assert tasks <= before[1], tasks - before[1]
        assert len(made) == 3
        cancelled = tuple(made)

        def sizes():
            return [(len(r._starts), len(r._answered), len(r._commits)) for r in cancelled]  # noqa: SLF001

        kept = sizes()
        for _ in range(2):
            assert (await _nav(server, site("/ok"), 5000)).success
        assert len(made) == 5 and sizes() == kept  # 취소된 기록기는 이후 이동을 듣지 않는다
        assert _state(page)[0] == before[0]
