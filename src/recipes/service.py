"""레시피 서비스 — MCP 서버와 레시피 모듈을 잇는 얇은 층 (WS-38 단계 3~5).

* 기록: 서버 `_call_tool` 이 액션 직전 `pre()`(기록 시점 스냅숏, 한 번의 evaluate) · 직후 `post()` 를
  부른다. 성공 + 사후 확인 통과만 궤적에 넣고, 실패·치유·승인 재생·사람 조작·미지원 동작에서 끊는다.
* 관찰: `observe()` 가 observe_page 결과에 `data.recipes` 후보를 단다 — 레시피 없는 출처는 dict 조회
  하나로 끝(골격 계산 없음), 후보가 있을 때만 골격 1회.
* 자동 저장(WS-38b): 통과 단계를 현재 구간(Segment)에 쌓고, 2단계 이상이면 그 구간 전체를 레시피로 upsert
  (구간당 1개 — 자라면 같은 레시피 갱신, 같은 구조가 이미 있으면 합침). 구간이 처음 저장된 단계 결과에만
  `data.recipe_saved = {id, steps, params}`. 저장하면 안 되는 구간(비밀 단계 이후·민감 키 이동·원문 누출)은
  조용히 넘어간다(에이전트에게 오류 없음).
* 서버 도구 `browser_recipe {op: save|run|list|delete}` 처리.
"""

from __future__ import annotations

import logging
import time
from collections import deque
from pathlib import Path
from typing import Any, Callable, Deque, Dict, List, Optional

from recipes import keys
from recipes.recorder import NEUTRAL, Segment, Trajectory, entry_origin, make_entry
from recipes.replay import run_recipe
from recipes.store import ELEMENT_ACTIONS, MAX_STEPS, RECORDABLE, RecipeError, RecipeStore, \
    clean_text, compile_auto, compile_recipe

logger = logging.getLogger(__name__)

#: observe data.recipes 의 안내 한 줄.
HOW = "단계별로 하기 전에 browser_recipe run 먼저(통과한 흐름은 자동 저장됨) — 멈추면 그 지점부터 직접 진행"
#: 자동 저장 최소 단계 수(1단계짜리 구간은 저장하지 않는다).
AUTO_MIN_STEPS = 2
#: 관찰 후보 상한.
MAX_CANDIDATES = 5
#: 레시피 파일 이름(serve --profile 폴더 안).
FILE_NAME = "recipes.json"


class ServerHost:
    """재생(replay.ReplayHost)이 쓰는 서버 기능 — 기존 call_tool 경로를 그대로 쓴다."""

    def __init__(self, server: Any) -> None:
        self.server = server
        self._seq = 0

    def page(self) -> Any:
        return self.server._recipe_page()

    def epoch(self) -> int:
        return int(self.server._engine.epoch) if self.server._engine is not None else 0

    def register(self, found: Dict[str, Any]) -> str:
        from perception.engine import ElementHandle

        self._seq += 1
        element_id = f"@r{self._seq}"
        self.server._engine.register_external_handle(element_id, ElementHandle(
            element_id=element_id, epoch=self.epoch(), role=str(found.get("role") or ""),
            name=str(found.get("name") or ""), css_path=str(found["css"]), is_shadow=False,
            href=found.get("href")))
        return element_id

    async def dispatch(self, action: str, args: Dict[str, Any]) -> Any:
        from contracts import ActionType
        from interface.mcp_server import tool_name

        disp = self.server._dispatcher
        scope = getattr(disp, "heal_disabled_scope", None)
        if callable(scope):
            # 재생은 찾은 그 요소만 — 비슷한 요소로 바꿔 누르지 않는다. WS-57 R1: 이 재생 호출 문맥에만(같은
            # 디스패처를 쓰는 다른 동시 호출의 치유는 그대로, 안쪽 승인 호출이 끝나도 재생 중 금지는 유지).
            with scope():
                return await self.server.call_tool(tool_name(ActionType(action)), args)
        if disp is not None:
            disp.heal_disabled = True
        try:
            return await self.server.call_tool(tool_name(ActionType(action)), args)
        finally:
            if disp is not None:
                disp.heal_disabled = False

    async def observe(self) -> Dict[str, Any]:
        from contracts import ActionType
        from interface.mcp_server import envelope_dict, tool_name

        try:
            res = await self.server.call_tool(tool_name(ActionType.OBSERVE_PAGE), {})
        except Exception as exc:  # noqa: BLE001 - 관찰 실패로 중단 응답을 망치지 않는다
            return {"observation_error": clean_text(f"{type(exc).__name__}: {exc}")}
        env = envelope_dict(res)
        data = env.get("data") or {}
        out: Dict[str, Any] = {}
        if "observation" in data:
            out["observation"] = data["observation"]
        for k in ("injection_suspected", "truncated", "challenge"):
            if data.get(k) is not None:
                out[k] = data[k]
        if data.get("handoff") is not None:
            # WS-63 C R3: 확인 화면 중단 응답에 사람 인계 안내와 그 hint 문장도 보존(관찰 응답 그대로).
            out["handoff"] = data["handoff"]
            if data.get("hint"):
                out["hint"] = data["hint"]
        if not res.success:
            out["observation_error"] = clean_text(res.error_message or "")
        return out


class _Slot:
    """WS-98 R1: 궤적 기록의 실행 순서 자리 — 직렬화 구간 안에서 받고, 채워지면(ready) 앞 자리가 모두 채워진 뒤 순서대로 실행."""

    __slots__ = ("fn", "ready", "args")

    def __init__(self, fn: Optional[Callable[[], None]] = None, ready: bool = False, args: Any = None) -> None:
        self.fn = fn
        self.ready = ready
        self.args = args


_NOT_DRAINING = object()


class RecipeService:
    def __init__(self, server: Any) -> None:
        self.server = server
        self.trajectory = Trajectory()
        self.segment = Segment()
        #: WS-98 R1: 실행 순서 자리 대기열 — 비어 있으면(미룬 기록 없음) 기록은 기존처럼 즉시.
        self._order: Deque[_Slot] = deque()
        #: WS-98 R2: 대기열을 비우는 동안 자동 저장 안내를 받을 결과 — 지금 자리를 확정하는(아직 반환하지 않은) 호출의 결과.
        #: _NOT_DRAINING 이면 기존처럼 기록한 그 결과에 붙인다.
        self._notice_to: Any = _NOT_DRAINING
        #: 자동 저장 기록 비용(초) — 지연 측정용(최근 값만).
        self.autosave_cost: List[float] = []
        self.running = False
        self._store: Optional[RecipeStore] = None
        self.host = ServerHost(server)

    # -- 저장소 -------------------------------------------------------------

    @property
    def store(self) -> RecipeStore:
        if self._store is None:
            path: Optional[Path] = None
            if self.server.profile is not None:
                folder = self.server.acquire_profile()
                if folder is not None:
                    path = Path(folder) / FILE_NAME
            self._store = RecipeStore(path)
            for w in self._store.warnings:
                logger.warning("레시피: %s", w)
        return self._store

    def close(self) -> None:
        self._end_segment()  # 미뤄 둔 구간 판(기존 레시피의 앞부분)을 저장
        if self._store is not None:
            self._store.close()  # 미뤄 둔 자동 저장·실행 통계 마지막 쓰기

    # -- 기록 ---------------------------------------------------------------

    def reset(self, why: str) -> None:
        self._ordered(lambda: self._reset_now(why))

    def _reset_now(self, why: str) -> None:
        self.trajectory.reset(why)
        self._end_segment()

    # -- WS-98 R1: 실행 순서 자리 ---------------------------------------------
    # Enter·navigate 의 성공 기록은 public return 직전 최종 판정 뒤에 확정된다(직렬화 밖). 그 사이 같은 작업 공간의 뒤 호출이
    # 먼저 기록되면 궤적이 실행 순서와 뒤집힌다 — 미룬 기록은 직렬화 구간 안(실행 순서)에서 자리를 받고, 그 뒤의 기록·끊기는
    # 앞 자리가 채워질 때까지 그 순서대로 줄을 선다. 락·await 없음(동기) — 관찰 재진입 교착 없음.

    def _ordered(self, fn: Callable[[], None]) -> None:
        if not self._order:
            fn()  # 미룬 기록 없음 — 기존과 같다
            return
        self._order.append(_Slot(fn, True))

    def reserve_post(self, action: Any, params: Dict[str, Any], pre: Optional[Dict[str, Any]],
                     used_approval: bool) -> Optional[_Slot]:
        """post 를 최종 결과로 미룬다 — 지금(실행 순서) 자리를 받는다. 기록하지 않을 호출이면 None(기존 post 의 조기 반환과 같다)."""
        if self.running or action.value in NEUTRAL or pre is None:
            return None
        slot = _Slot(args=(action, params, pre, used_approval, self._key_sensitive(action)))
        self._order.append(slot)
        return slot

    def settle_post(self, slot: _Slot, result: Any) -> None:
        """미룬 자리를 최종 결과로 채운다(실패면 기존 post 처럼 궤적을 끊는다). result=None 이면 제외(판정 전에 끝난 호출)."""
        if slot.ready:
            return
        if result is not None:
            action, params, pre, used_approval, sensitive = slot.args
            slot.fn = lambda: self._record(action, params, pre, result, used_approval, sensitive)
        slot.ready = True
        self._drain(result)

    def _drain(self, live: Any) -> None:
        # R2: 줄 선 뒤 자리의 결과는 이미 반환됐다 — 이 동안 저장 안내는 아직 반환하지 않은 live(지금 확정하는 호출)에만.
        error: Optional[BaseException] = None
        outer, self._notice_to = self._notice_to, live
        try:
            while self._order and self._order[0].ready:
                slot = self._order.popleft()
                if slot.fn is None:
                    continue
                try:
                    slot.fn()
                except Exception as exc:  # noqa: BLE001 - 뒤 자리도 마저 실행하고 첫 예외를 그대로 올린다
                    error = error or exc
        finally:
            self._notice_to = outer
        if error is not None:
            raise error

    def _key_sensitive(self, action: Any) -> bool:
        return action.value == "press_key" and bool(getattr(self.server._dispatcher, "last_key_sensitive", False))

    async def pre(self, action: Any, params: Dict[str, Any]) -> Optional[Dict[str, Any]]:
        """액션 직전 기록 스냅숏. 기록하지 않는 동작이면 None(필요하면 궤적을 끊는다)."""
        if self.running:
            return None
        a = action.value
        if a in NEUTRAL:
            return None
        if a not in RECORDABLE:
            self.reset(f"unsupported:{a}")
            return None
        page = self.server._recipe_page()
        if page is None:
            self.reset("no_page_or_frame")
            return None
        css: Optional[str] = None
        if a in ELEMENT_ACTIONS:
            eid = params.get("element_id")
            engine = self.server._engine
            handle = engine.get_handle(eid) if (eid and engine is not None) else None
            css = str(getattr(handle, "css_path", "") or "") if handle is not None else ""
            if handle is None or getattr(handle, "is_shadow", False) or not css:
                self.reset("unsupported_target")
                return None
        try:
            snap = await keys.snapshot(page, css)
        except Exception:  # noqa: BLE001 - 기록 실패가 액션을 막지 않는다
            logger.debug("레시피 기록 스냅숏 실패", exc_info=True)
            self.reset("snapshot_failed")
            return None
        if css and not snap.get("target"):
            self.reset("target_unreadable")
            return None
        return snap

    def post(self, action: Any, params: Dict[str, Any], pre: Optional[Dict[str, Any]], result: Any,
             used_approval: bool) -> None:
        if self.running or action.value in NEUTRAL or pre is None:
            return
        sensitive = self._key_sensitive(action)
        self._ordered(lambda: self._record(action, params, pre, result, used_approval, sensitive))

    def _record(self, action: Any, params: Dict[str, Any], pre: Dict[str, Any], result: Any, used_approval: bool,
                sensitive: bool) -> None:
        if used_approval:
            self._reset_now("approval_replay")
            return
        if not result.success or result.healed:
            self._reset_now("failed" if not result.success else "healed")
            return
        data = result.data or {}
        a = action.value
        toggled = data.get("hidden_control")
        if a == "click" and isinstance(toggled, dict) and isinstance(toggled.get("checked_after"), bool):
            # WS-84 (#227, 리뷰 B5b): 숨긴 체크박스 짝 라벨 click(토글)은 결과 상태 설정 check_box{checked: 뒤 상태} 로
            # 기록한다 — 재생 때 이미 그 상태면 풀지 않는다(멱등). 기록 click 의 신호 종류(토글 변화)는 재생 check_box 에서
            # 나오지 않을 수 있어(이미 그 상태 = 무입력 성공) 기대 신호는 비운다 — check_box 성공 자체가 상태 확인이다.
            a = "check_box"
            params = {"checked": toggled["checked_after"]}
        else:
            toggled = None
        if data.get("egress"):
            # 이동이 egress 에 막혔다 — 오류 페이지 주소가 결과에 늦게 반영되면(click 이 먼저 끝남, CI 실측) nav 가
            # "none" 으로 보여 단계가 궤적에 들어갔다. 막힌 이동은 주소와 무관하게 기록하지 않는다.
            self._reset_now("nav_error")
            return
        if a in ELEMENT_ACTIONS and not data.get("signals"):
            self._reset_now("no_postcondition")
            return
        secret = data.get("secret_resolved") is not None
        if sensitive:
            # WS-78 T1 B1: 민감 칸(키 전·키 뒤 password)으로 간 키는 비밀 단계 — 구간을 끊고(segment stuck) 저장·이름에
            # 그 키 글자를 남기지 않는다. 메모리 궤적에도 키 글자를 싣지 않는다.
            secret = True
            params = {k: v for k, v in params.items() if k != "key"}
        entry = make_entry(a, params, pre, str(result.current_url or ""), data, secret)
        if toggled is not None:
            entry["expect"]["signals"] = []
        if entry["expect"]["nav"] == "error":
            self._reset_now("nav_error")  # R1 NB-3: 오류 페이지(차단·실패)로 간 단계는 기록하지 않는다
            return
        self.trajectory.add(entry)
        self.segment_add(entry, result)

    # -- 자동 저장(WS-38b) ----------------------------------------------------

    def _end_segment(self) -> None:
        seg, self.segment = self.segment, Segment()
        pending, seg.pending = seg.pending, None
        if pending is None:
            return
        try:  # 구간이 기존 레시피의 앞부분에서 끝났다 — 이제 그 판을 저장한다
            self.store.save_auto(pending, replace=seg.rid if seg.owned else None)
        except Exception:  # noqa: BLE001 - 자동 저장 실패는 조용히
            logger.debug("레시피 자동 저장 실패(구간 끝)", exc_info=True)

    def segment_add(self, entry: Dict[str, Any], result: Any) -> None:
        """통과 단계 하나를 현재 구간에 넣고, 2단계 이상이면 구간 전체를 자동 저장(upsert)한다."""
        seg = self.segment
        if seg.starts_new(entry, MAX_STEPS):
            self._end_segment()
            seg = self.segment
            seg.origin = entry_origin(entry)
        if seg.stuck:
            return
        if entry.get("secret") or (entry.get("desc") or {}).get("secret"):
            seg.stuck = True  # 비밀 단계에서 끊는다 — 이 단계와 이후(다음 구간 전까지)는 저장하지 않는다
            return
        seg.entries.append(entry)
        if len(seg.entries) < AUTO_MIN_STEPS:
            return
        started = time.perf_counter()
        try:
            rec = compile_auto(seg.entries)
            mine = seg.rid if seg.owned else None
            if self.store.extended_by(rec, exclude=mine):
                # 같은 흐름의 더 긴 레시피가 이미 있다 — 임시 짧은 판을 만들지 않고 구간 끝까지 미룬다
                # (반복할 때마다 짧은 판이 생겼다 지워지며 상한에서 다른 레시피를 밀어내지 않게).
                seg.pending = rec
                return
            seg.pending = None
            out = self.store.save_auto(rec, replace=mine)
        except RecipeError as exc:
            # 민감 키 이동·원문 누출 등 — 조용히(에이전트에게 오류 없이) 이 구간을 그만 저장한다.
            logger.debug("레시피 자동 저장 안 함: %s", exc)
            seg.stuck = True
            return
        except Exception:  # noqa: BLE001 - 자동 저장 실패가 액션 결과를 망치지 않는다
            logger.debug("레시피 자동 저장 실패", exc_info=True)
            seg.stuck = True
            return
        finally:
            self.autosave_cost = (self.autosave_cost + [time.perf_counter() - started])[-1000:]
        seg.rid = out["id"]
        seg.owned = not out["merged"]
        if not seg.announced:
            if self._notice_to is not _NOT_DRAINING:
                # WS-98 R2: 대기열을 비우는 중 — 반환된 결과는 바꾸지 않고 아직 반환하지 않은 응답(지금 확정하는 호출, 최종
                # 실패여도)에 싣는다. 그런 응답이 없으면(판정 전 예외·취소로 끝남) 알리지 않은 채로 두어 이 구간의 다음 저장이 알린다.
                result = self._notice_to
                if result is None:
                    return
            seg.announced = True
            data = getattr(result, "data", None)
            if isinstance(data, dict):
                data["recipe_saved"] = {"id": out["id"], "steps": out["steps"], "params": out["params"]}

    # -- 관찰 후보 -----------------------------------------------------------

    async def observe(self, result: Any) -> None:
        if self.running or not result.success:
            return
        page = self.server._recipe_page()
        if page is None:
            return
        url = str(getattr(page, "url", "") or "")
        origin = keys.origin_of(url)
        store = self.store
        if not origin or not store.has_origin(origin):
            return  # 레시피 없는 출처: 추가 비용 0
        cands = store.candidates(origin, keys.url_pattern(url))
        if not cands:
            return
        try:
            skel = (await keys.snapshot(page, None))["skel"]
        except Exception as exc:  # noqa: BLE001
            logger.debug("레시피 후보 골격 계산 실패 — 후보 없이 진행 (%s)", type(exc).__name__)  # WS-48: 흐름 불변, 진단용
            return
        out: List[Dict[str, Any]] = []
        for rec in cands:
            first = rec["steps"][0]
            if first["action"] != "navigate" and not any(v.get("skel") == skel for v in first["variants"]):
                continue
            out.append({"id": rec["id"], "name": rec["name"], "steps": len(rec["steps"]),
                        "params": list(rec.get("params") or []), "auto": bool(rec.get("auto")),
                        "ok": int(rec["stats"].get("ok") or 0)})
            if len(out) >= MAX_CANDIDATES:
                break
        if out:
            result.data["recipes"] = {"how": HOW, "candidates": out}

    # -- 서버 도구 -----------------------------------------------------------

    @staticmethod
    def _error(message: str) -> Dict[str, Any]:
        from contracts import ErrorCode

        return {"success": False, "error_code": ErrorCode.FEATURE_NOT_IMPLEMENTED.value,
                "error_message": clean_text(message, 300)}

    async def tool(self, args: Dict[str, Any]) -> Dict[str, Any]:
        op = str(args.get("op") or "")
        try:
            if op == "save":
                return self._save(args)
            if op == "list":
                return self._list()
            if op == "delete":
                rid = str(args.get("id") or "")
                if not self.store.delete(rid):
                    return self._error(f"레시피 {rid!r} 가 없습니다.")
                return {"success": True, "data": {"deleted": rid}}
            if op == "run":
                return await self._run(args)
        except RecipeError as exc:
            return self._error(str(exc))
        return self._error("op 는 save|run|list|delete|remember_page|pages|forget_page 중 하나입니다.")

    def _save(self, args: Dict[str, Any]) -> Dict[str, Any]:
        try:
            last_n = int(args.get("last_n") or 0)
        except (TypeError, ValueError):
            last_n = 0
        if not 1 <= last_n <= MAX_STEPS:
            raise RecipeError(f"last_n 은 1~{MAX_STEPS} 입니다.")
        entries = self.trajectory.last(last_n)
        if not entries:
            have = len(self.trajectory.entries)
            raise RecipeError(
                f"성공하고 사후 확인을 통과한 최근 단계가 {have}개뿐입니다(last_n={last_n}). "
                "실패·치유·승인 재생·사람 조작·미지원 동작에서 기록이 끊깁니다.")
        params = args.get("params") or {}
        pins = args.get("pins") or {}
        if not isinstance(params, dict) or not isinstance(pins, dict):
            raise RecipeError("params·pins 는 객체여야 합니다.")
        dropped: List[str] = []
        rec = compile_recipe(args.get("name"), entries, params=params, pins=pins, dropped=dropped)
        saved = self.store.save(rec)
        data: Dict[str, Any] = {
            "recipe": {"id": saved["id"], "name": saved["name"], "steps": saved["steps"],
                       "params": rec["params"], "merged": saved["merged"],
                       "targets": [((s["variants"] or [{}])[-1].get("target") or {}).get("kind")
                                   for s in rec["steps"]]},
            "persisted": saved["persisted"],
        }
        if dropped:
            # R1 NB-2: 치환 안 된 쿼리 값은 저장하지 않는다(키만) — 재생 때 값이 필요하면 params 로.
            keys_ = sorted(set(dropped))[:10]
            data["dropped_query_values"] = {
                "keys": keys_,
                "hint": "이동 URL 의 이 쿼리 값은 저장하지 않았습니다(빈 값으로 재생). 값이 필요하면 "
                        "params 로 지정해 다시 save 하세요(토큰·세션·이메일 등 민감 값은 params 도 거부).",
            }
        if self.store.warnings:
            data["warnings"] = [clean_text(w, 200) for w in self.store.warnings[-3:]]
        return {"success": True, "data": data}

    def _list(self) -> Dict[str, Any]:
        out = []
        for rec in self.store.list():
            st = rec["stats"]
            out.append({"id": rec["id"], "name": rec["name"], "origin": rec["origin"],
                        "steps": len(rec["steps"]), "params": list(rec.get("params") or []),
                        "auto": bool(rec.get("auto")), "runs": st.get("runs", 0), "ok": st.get("ok", 0),
                        "disabled": bool(st.get("disabled"))})
        return {"success": True, "data": {
            "recipes": out, "storage": "profile" if self.store.persistent else "memory"}}

    async def _run(self, args: Dict[str, Any]) -> Dict[str, Any]:
        from interface.mcp_server import envelope_dict

        if not self.server.started:
            await self.server.start()
        params = args.get("params") or {}
        if not isinstance(params, dict):
            raise RecipeError("params 는 객체여야 합니다.")
        self.running = True
        try:
            return await run_recipe(self.host, self.store, str(args.get("id") or ""), params,
                                    encode=envelope_dict)
        finally:
            self.running = False
            self.reset("replay")  # 재생한 단계는 궤적에 넣지 않는다
