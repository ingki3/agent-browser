"""WS-98 #167 — GROUP_CHANGED 의 detail 에 묶음 지문 원문을 싣지 않는다(WS-62 R17 방식: 바뀐 종류만 고정 어휘).

producer(actions.verification 의 GROUP_CHANGED)에서 detail = '묶음 구성 바뀜(종류: …)' — 종류는 group_changed.changed_kinds
(판정 실패 = unknown). 형제 sink 전부에서 원문 0: 승인 증표 거부 error_message·data.approval.detail, 정책/elicitation 재확인
(_oob_toctou), heal_disabled(재생·승인·batch) 조기 거부, 숨긴 체크박스 라벨 거부, batch step_result, StepTracer JSONL, run CLI
step_line. 일반 GROUP_CHANGED 거부 봉투(refusal_data)는 그대로다.

오라클은 제품 코드를 쓰지 않는다 — 허용 문구는 이 파일의 literal 어휘뿐이다. 값은 합성값(FloralCanary…).
"""

from __future__ import annotations

import json
import re
import unicodedata
from pathlib import Path
from typing import Any, Dict, List

import pytest

from contracts import ActionResult, ActionType, ErrorCode
from interface.mcp_server import BrowserMCPServer
from interface.server_envelope import envelope_dict

from test_run_cli import requires_chromium  # noqa: F401
from ws98_helpers import CANARY, call, serve

#: 독립 literal 어휘(제품 상수를 읽지 않는다).
KINDS_LITERAL = ("number", "text", "order", "added", "removed", "unknown")
DETAIL_RE = re.compile(r"^묶음 구성 바뀜\(종류: (?:number|text|order|added|removed|unknown)"
                       r"(?:, (?:number|text|order|added|removed|unknown))*\)$")
#: 합성 지문 낱말들(원문 조각) — 이 중 무엇도 나오면 안 된다.
FRAGMENTS = (CANARY, "Before", "After", "Month", "Canary", "Floral")


@pytest.fixture(scope="module")
def site():
    yield from serve()


def _leaks(blob: str) -> List[str]:
    nfkc = unicodedata.normalize("NFKC", blob)
    return [f for f in FRAGMENTS if f in blob or f in nfkc]


def _detail_in(text: str) -> str:
    m = re.search(r"묶음 구성 바뀜\(종류: [a-z, ]+\)", text or "")
    assert m is not None, text
    assert DETAIL_RE.match(m.group(0)), m.group(0)
    return m.group(0)


async def _pinned_target(s: Any, site: Any, path: str, name: str) -> Dict[str, Any]:
    assert (await call(s, ActionType.NAVIGATE, {"url": site.base + path})).success
    obs = await call(s, ActionType.OBSERVE_PAGE, {"force_full_tree": True, "prune_top_n": 1000})
    h = next(h for h in s._engine.handles.values() if h.name == name and h.group_path)  # noqa: SLF001
    return {"element_id": h.element_id, "epoch": obs.snapshot_epoch}


async def _change_group(s: Any) -> None:
    await s._dispatcher.ctx.page.evaluate(  # noqa: SLF001
        f"()=>{{for(const p of document.querySelectorAll('.panel p'))p.textContent='{CANARY}After'}}")


@requires_chromium
async def test_167_producer_detail_is_fixed_vocabulary(site):
    """approval_target_check(=verify_staleness GROUP_CHANGED detail) — 고정 문장, 원문 0. 판정(fresh=False)은 그대로."""
    async with BrowserMCPServer(recipes=False) as s:
        params = await _pinned_target(s, site, "/panels", "Pick")
        await _change_group(s)
        checked = await s._dispatcher.approval_target_check(params)  # noqa: SLF001
        assert checked["fresh"] is False and checked.get("group_changed") is True, checked
        assert DETAIL_RE.match(checked["detail"]), checked
        assert "text" in checked["detail"], checked
        assert _leaks(json.dumps(checked, ensure_ascii=False)) == [], checked
        # 정책/elicitation 재확인 sink(_oob_toctou)에 실제 producer 출력을 넣어도 원문 0.
        for via in ("elicitation", "policy"):
            env = envelope_dict(s._oob_toctou(ActionType.CLICK, checked["detail"], via=via))  # noqa: SLF001
            assert _leaks(json.dumps(env, ensure_ascii=False)) == [], env
            assert env["data"]["approval"]["detail"] == checked["detail"], env


@requires_chromium
async def test_167_heal_disabled_and_hidden_label_refusals(site, monkeypatch):
    """heal_disabled(재생·승인·batch 의 조기 거부)·숨긴 라벨 거부: error_message 에 고정 문장만, 기존 data 모양 그대로."""
    async with BrowserMCPServer(recipes=False) as s:
        params = await _pinned_target(s, site, "/panels", "Pick")
        await _change_group(s)
        with s._dispatcher.heal_disabled_scope():  # noqa: SLF001
            r = await call(s, ActionType.CLICK, params)
        env = envelope_dict(r)
        assert not r.success and r.data.get("heal_disabled") is True, env
        assert r.error_message.startswith("승인한 대상이 바뀜(") and r.error_message.endswith(") — 자가 치유하지 않음")
        _detail_in(r.error_message)
        assert _leaks(json.dumps(env, ensure_ascii=False)) == [], env

        params = await _pinned_target(s, site, "/panels", "Pick")
        await _change_group(s)
        monkeypatch.setattr(type(s._dispatcher), "_is_hidden_label", lambda self, h: True)  # noqa: SLF001
        r = await call(s, ActionType.CLICK, params)
        env = envelope_dict(r)
        assert not r.success and r.error_message.startswith("숨긴 체크박스의 라벨이 바뀜("), env
        _detail_in(r.error_message)
        assert _leaks(json.dumps(env, ensure_ascii=False)) == [], env


@requires_chromium
async def test_167_ordinary_group_refusal_unchanged(site):
    """일반 GROUP_CHANGED 거부(R17 refusal_data)는 기존 모양 그대로 — 원문 0."""
    async with BrowserMCPServer(recipes=False) as s:
        params = await _pinned_target(s, site, "/panels", "Pick")
        await _change_group(s)
        r = await call(s, ActionType.CLICK, params)
        assert r.error_code is ErrorCode.TOCTOU_MISMATCH and set(r.data) >= {"group_changed", "hint"}, r.data
        assert r.error_message.startswith("Staleness 검증 실패(묶음 바뀜) — 치유하지 않음: "), r.error_message
        assert _leaks(json.dumps(envelope_dict(r), ensure_ascii=False)) == []


@requires_chromium
async def test_167_public_approval_refusal_and_downstream(site, tmp_path, monkeypatch):
    """실제 승인 발급 → 사람 승인 → 묶음 변경 → 승인 증표 호출 거부: error_message·data.approval.detail 원문 0(base RED).
    같은 실제 결과를 StepTracer JSONL·run CLI step_line 에 넣어도 원문 0."""
    from interface import handoff
    from ws29_helpers import srv_approve

    monkeypatch.setattr(handoff, "_stdin_is_tty", lambda: False)
    async with BrowserMCPServer(recipes=False, handoff_root=tmp_path / "handoff") as s:
        s._human_can_see = lambda: True  # noqa: SLF001
        s.banners = []
        original = s._set_banner  # noqa: SLF001

        async def banner(text: Any) -> Any:
            s.banners.append(text)
            return await original(text)

        s._set_banner = banner  # noqa: SLF001
        params = await _pinned_target(s, site, "/approval", "결제하기")
        first = await call(s, ActionType.CLICK, params)
        aid = first.data["approval"]["approval_id"]
        await srv_approve(s, aid)
        await _change_group(s)
        r = await call(s, ActionType.CLICK, dict(params, approval_id=aid))
        env = envelope_dict(r)
        assert not r.success and r.error_code is ErrorCode.TOCTOU_MISMATCH, env
        assert _leaks(json.dumps(env, ensure_ascii=False)) == [], env
        assert DETAIL_RE.match(env["data"]["approval"]["detail"]), env["data"]
        _detail_in(r.error_message)

    from agent.loop import StepOutcome
    from agent.policy import Decision
    from interface.observability import StepTracer
    from interface.run_cli import step_line

    out = tmp_path / "steps.jsonl"
    tracer = StepTracer(output_path=out)
    tracer.record(ActionResult(**env))
    assert _leaks(out.read_text(encoding="utf-8")) == []
    line = step_line(StepOutcome(step=1, decision=Decision(action="click"), result=ActionResult(**env)))
    assert _leaks(line) == [], line


@requires_chromium
async def test_167_batch_step_result_has_no_fingerprint(site):
    """browser_batch(치유 끔) — 묶음이 바뀐 대상의 단계 결과(step_result)·batch.detail 원문 0."""
    async with BrowserMCPServer(recipes=False) as s:
        await _pinned_target(s, site, "/panels", "Pick")
        changed = {"done": False}
        # 단계 해석 관찰 뒤·실행 직전에 묶음을 바꾼다(해석은 바뀌기 전 관찰의 핸들을 쓴다).
        orig_dispatch = s._dispatcher.dispatch  # noqa: SLF001

        async def dispatch(action: Any, params: Dict[str, Any]) -> Any:
            if action is ActionType.CLICK and not changed["done"]:
                changed["done"] = True
                await _change_group(s)
            return await orig_dispatch(action, params)

        s._dispatcher.dispatch = dispatch  # noqa: SLF001
        out = await s.call_server_tool("browser_batch", {"steps": [
            {"action": "click", "target": {"role": "button", "name": "Pick", "group": "Month 10"}}]})
        assert changed["done"], out
        blob = json.dumps(out, ensure_ascii=False)
        step = out["data"].get("step_result") or {}
        assert step.get("success") is False, blob[:600]
        # 지문 원문 0 — 'Month 10' 은 에이전트가 넘긴 묶음 이름(입력 반향)이라 별도로 뺀다.
        assert [f for f in _leaks(blob.replace("Month 10", "")) if f != "Month"] == [], blob[:800]


def test_167_source_has_no_pin_display_detail():
    """producer 소스에 원문 표시(pin_display)·why 반향 detail 이 남지 않는다."""
    src = (Path(__file__).resolve().parents[2] / "src" / "actions" / "verification.py").read_text(encoding="utf-8")
    assert "pin_display(" not in src
    assert "묶음 확인 실패({" not in src
