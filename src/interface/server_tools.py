"""BrowserMCPServer 의 도구 라우팅: call_tool·_call_tool·서버 도구·레시피 도구·오류 결과.

WS-48: interface/mcp_server.py 에서 동작 무변경으로 옮겼다. 이름은 mcp_server 가 재수출한다.
"""

from __future__ import annotations

import asyncio
import logging
from contextlib import AsyncExitStack
from typing import Any, Dict, List, Optional

from contracts import ACTION_INPUT_MAP, ActionResult, ActionType, ErrorCode
from interface.server_common import _wait_timeout, undeclared_args_message
from interface.server_schema import (CHALLENGE_CHECK_ACTIONS, RECIPE_TOOL, SERVER_TOOLS, TOOL_PREFIX, YOUTUBE_TOOL,
                                      action_from_tool, declared_args, undeclared_keys)
from interface.server_envelope import _TRUNC_HINT_EXTRACT_LAYER, cap_result_size, envelope_json, settle_returned_chars
from interface.server_workspace import WorkspaceNameError, pop_workspace_arg

logger = logging.getLogger("interface.mcp_server")


class ToolsMixin:
    """BrowserMCPServer 의 도구 라우팅: call_tool·_call_tool·서버 도구·레시피 도구·오류 결과 (WS-48 믹스인 — 상태는 BrowserMCPServer.__init__)."""

    #: WS-49 YouTube 검색 — 할당량 추정 장부(첫 호출 때 만듦)와 **테스트 전용** API 주소(루프백 Mock).
    #: 운영에서는 None → interface.youtube_search.API_BASE(www.googleapis.com 고정). 환경변수·CLI 로 바꾸는 길은 없다.
    _youtube_ledger: Any = None
    _youtube_api_base: Optional[str] = None
    #: WS-52 R2: the passive reads a running settle tail survives (only as the sole call in flight).
    _TAIL_PASSIVE_ACTIONS = frozenset({ActionType.OBSERVE_PAGE, ActionType.EXTRACT, ActionType.TAKE_SCREENSHOT,
                                       ActionType.WAIT_FOR})
    #: WS-75: 가린 사본(③)을 만든 뒤 레지스트리 version 이 바뀌었을 때 원본에서 다시 만드는 최대 횟수(첫 시도 포함).
    _MASK_ATTEMPTS = 3
    #: WS-104(#313): 조작 응답 증분 관찰(serve --observe-delta). 기본 꺼짐 — 호출 입구(_route_tool_call)에서 한 번 고르고, 꺼지면
    #: 증분 함수·리스너·판정 기록·후보·await 를 하나도 타지 않는다.
    observe_delta = False
    #: 증분 대상 조작(v4 확정): 실제 id 경로의 click(element_id)·check_box·select_option. 기준 소비도 이 셋만.
    _DELTA_ACTIONS = frozenset({ActionType.CLICK, ActionType.CHECK_BOX, ActionType.SELECT_OPTION})

    def tool_entry(self, name: str) -> Any:
        """WS-52 도구 시작 장벽 — 모든 도구 진입점이 await 전에 동기적으로 든다(with).

        R2: 모든 호출(액션·서버 도구·레시피·YouTube, 중첩 포함)은 진행 중인 다른 호출을 '겹침'으로 표시하고
        재시도 장부 꼬리를 영구 중단한다(세대 번호를 올려 진행 중 쿠키 읽기도 합치기 직전에 버린다).
        예외는 수동 읽기(observe_page·extract·take_screenshot·wait_for)가 유일한 진행 호출일 때뿐 — scroll·hover 는
        페이지 스크립트를 깨울 수 있어 중단한다.
        """
        from contextlib import nullcontext

        retry = getattr(self, "_headless_retry", None)
        if retry is None:
            return nullcontext()  # no retry memory → no tail to close (bare test servers)
        return retry.tool_call(read_only=action_from_tool(name) in self._TAIL_PASSIVE_ACTIONS)

    async def _retry_settled(self) -> None:
        """WS-52 R3: the tail this call just ended is torn down (init script removed) before the
        call acts — a document it opens never gets the cookie-write observer."""
        retry = getattr(self, "_headless_retry", None)
        if retry is not None:
            await retry.settled()

    async def call_server_tool(self, name: str, arguments: Dict[str, Any]) -> Dict[str, Any]:
        """계약 밖 서버 도구(WS-29). 결과는 dict(JSON 응답).

        WS-51: 응답의 페이지/탭 주소(window.tabs[].url·탭 알림·레시피 단계 결과 …)는 비밀 값을 가린 새 dict 로
        돌려준다(security.public_url). 서버 내부 상태(last_tabs 등)는 원문 그대로 둔다.
        """
        from security.public_url import public_payload

        with self.tool_entry(name):
            try:
                # WS-57: 작업 공간 인자(계약 밖) — 레시피만 쓰고, 조작권 도구는 브라우저 전체 단위라 무시한다.
                arguments, workspace = pop_workspace_arg(arguments)
            except WorkspaceNameError as exc:
                return {"success": False, "error_code": ErrorCode.TAB_NOT_FOUND.value, "error_message": str(exc)}
            with self._call_scope(workspace):
                await self._retry_settled()
                return public_payload(await self._server_tool_payload(name, arguments))

    async def _server_tool_payload(self, name: str, arguments: Dict[str, Any]) -> Dict[str, Any]:
        """call_server_tool 본문(가리기 전 원문 응답)."""
        args = dict(arguments or {})
        if name not in SERVER_TOOLS:
            return {"success": False, "error_code": ErrorCode.FEATURE_NOT_IMPLEMENTED.value,
                    "error_message": f"알 수 없는 툴: {name}"}
        extra = undeclared_keys(name, args)
        if extra:
            # WS-95b(#278): 서버 도구도 액션 도구와 같은 규칙·같은 문장(도구 본문을 실행하지 않는다).
            return {"success": False, "error_code": ErrorCode.FEATURE_NOT_IMPLEMENTED.value,
                    "error_message": undeclared_args_message(extra, declared_args(name) or ())}
        if name == RECIPE_TOOL:
            # WS-57 R2(B1): 레시피 재생은 이 작업 공간의 액션 여러 개 — 단계 사이에 같은 작업 공간의 다른 호출이 끼지 않게
            # 재생 전체를 직렬화 구간으로(안쪽 call_tool 은 같은 흐름이라 다시 잡지 않는다).
            async with self._dispatch_serial():
                if self._started:
                    await self._ensure_workspace()
                from perception.public_ids import internal_scope

                # WS-105: 재생 단계·중단 관찰은 내부 문맥 — 끝난 뒤 응답에 실린 관찰만 공개한다.
                with internal_scope() as scope:
                    payload = await self._recipe_tool(args)
                self._publish_internal(scope, payload)
                return payload
        if name == f"{TOOL_PREFIX}batch":
            # WS-73: 묶음 실행은 이 작업 공간의 액션 여러 개 — 레시피 재생과 같은 모양으로 묶음 전체를 직렬화 구간 안에서
            # (단계 사이에 같은 작업 공간의 다른 호출이 끼지 않음; 안쪽 call_tool 은 같은 흐름이라 다시 잡지 않는다).
            # approval_wait 폴백보다 앞(NB1), --no-recipes 와 무관.
            async with self._dispatch_serial():
                from perception.public_ids import internal_scope

                # WS-105: full 해석 관찰·단계는 내부 문맥 — refit·통째 생략까지 끝난 최종 응답의 관찰만 공개한다.
                with internal_scope() as scope:
                    payload = await self._batch_tool(args)
                self._publish_internal(scope, payload)
                return payload
        if name == YOUTUBE_TOOL:
            return await self._youtube_tool(args)
        if not self.hub.opened:
            self.open_handoff()
        if not self.hub.opened:
            return {"success": False, "error_code": ErrorCode.FEATURE_NOT_IMPLEMENTED.value,
                    "error_message": "사람 인계 통로(상태 디렉터리)를 열 수 없습니다 — 서버 stderr 참조."}
        await self._poll_handoff()
        short = name[len(TOOL_PREFIX):]
        if short == "control_status":
            await self._await_handoff_end()  # WS-77 후속: 감시 태스크가 처리 중인 반납·만료는 기록된 뒤에 보여 준다
            data: Dict[str, Any] = {"control": self.hub.status()}
            data["control"].pop("window", None)
            if self.profile is not None:
                data["profile"] = self._profile_info()
            if self._window is not None:
                data["window"] = self._window.info()
            if self._tab_notice is not None:
                data["tab_closed_by_human"] = self._tab_notice
            sites = self._manual_list()
            if not sites.empty:
                # WS-64: 목록은 읽기만(사람이 CLI 로 바꾼다) — 대기 중인 사람 인계도 함께.
                data["manual_sites"] = sites.texts()
            pending = self._manual_pending_view()
            if pending is not None:
                data["manual_handoff"] = pending
            handoff_view = await self._handoff_view_async()  # WS-77 B7: 요청·조작권·막 끝난 인계가 있을 때만
            if handoff_view is not None:
                data["human_handoff"] = handoff_view
            return {"success": True, "data": data}
        if short == "control_request":
            result = await self._control_request(args)
            result.setdefault("data", {}).setdefault("login_hint", self._login_hint())
            return result
        timeout = _wait_timeout(args.get("timeout_s"))
        if short == "control_wait":
            return await self._control_wait(timeout)
        return await self._approval_wait(str(args.get("approval_id") or ""), timeout)

    async def _recipe_tool(self, args: Dict[str, Any]) -> Dict[str, Any]:
        """browser_recipe(WS-38). 응답 data 도 IPI 신호 경로를 거친다(레시피 이름·중단 사유·관찰)."""
        if self._recipes is None:
            return {"success": False, "error_code": ErrorCode.FEATURE_NOT_IMPLEMENTED.value,
                    "error_message": "레시피가 꺼져 있습니다(serve --no-recipes)."}
        saved = getattr(self, "_saved_pages", None)
        from recipes.saved_pages import OPS as SAVED_PAGE_OPS

        if saved is not None and str(args.get("op") or "") in SAVED_PAGE_OPS:
            payload = await saved.tool(args)  # WS-61 도착 페이지 기억(WS-68: 지금 화면 엄격 재판정 — async)
        else:
            payload = await self._recipes.tool(args)
        data = payload.get("data")
        if isinstance(data, dict) and "injection_suspected" not in data:
            from security.injection_signal import injection_signal

            signal = injection_signal(data, None, 10 * self.max_result_chars)
            if signal is not None:
                data["injection_suspected"] = signal
        return payload

    async def _youtube_tool(self, args: Dict[str, Any]) -> Dict[str, Any]:
        """browser_youtube_search(WS-49). 브라우저·사람 인계 통로 없이 동작한다.

        Egress: 서버가 이미 시작했으면 그 가드·검증 프록시를, 아니면 같은 운영자 정책(allowlist·사설망·루프백)
        으로 이 호출만의 프록시를 띄워 지난다(robots 조회와 같은 방식). 할당량 장부는 서버 프로세스 단위이고
        `--profile` 로 프로필을 잡은 뒤에는 그 폴더 파일(0600)에도 남는다.
        """
        from interface import youtube_search as yt

        try:
            return await self._youtube_call(args, yt)
        except Exception as exc:  # noqa: BLE001 - 서버 도구 경계의 마지막 안전망(예외 문구는 키·외부 원문을 담을 수 있다)
            logger.warning("browser_youtube_search 처리 중 예상하지 못한 오류 (%s)", type(exc).__name__)
            return yt.internal_error_result(self._youtube_ledger)

    async def _youtube_call(self, args: Dict[str, Any], yt: Any) -> Dict[str, Any]:
        from pathlib import Path

        QuotaLedger, youtube_search, API_BASE = yt.QuotaLedger, yt.youtube_search, yt.API_BASE
        lock = getattr(self, "_profile_lock", None)
        path = (Path(lock.path) / "youtube_quota.json"
                if self.profile is not None and lock is not None and getattr(lock, "held", False) else None)
        if self._youtube_ledger is None:
            self._youtube_ledger = QuotaLedger(path=path)
        elif path is not None and self._youtube_ledger.path != path:
            self._youtube_ledger.path = path  # 메모리 추정치와 파일 기록 중 큰 쪽을 이어 간다
        runtime = None
        guard, proxy = self._egress, self._egress_proxy
        if guard is None or proxy is None or not getattr(proxy, "running", False):
            from security.egress_runtime import EgressRuntime

            runtime = await EgressRuntime(
                allowed_domains=self.allowed_domains,
                allow_private_network=self.allow_private_network,
                block_loopback=self.block_loopback,
            ).start()
            guard, proxy = runtime.guard, runtime.proxy
        try:
            return await youtube_search(args, guard=guard, proxy=proxy, ledger=self._youtube_ledger,
                                        api_base=self._youtube_api_base or API_BASE,
                                        max_result_chars=self.max_result_chars)
        finally:
            if runtime is not None:
                await runtime.close()

    def _recipe_page(self) -> Any:
        """레시피 기록·재생 대상 페이지. 프레임 안이면 None(지원하지 않음)."""
        ctx = getattr(self._dispatcher, "ctx", None)
        if ctx is None or getattr(ctx, "root_page", None) is not None:
            return None
        return getattr(ctx, "page", None)

    async def call_tool(self, name: str, arguments: Dict[str, Any]) -> ActionResult:
        """MCP 툴 호출을 디스패처로 라우팅한다(_call_tool). 화면 캡처는 확인 코드 표시와 직렬화한다.

        WS-29 R2 (d): 캡처를 시작한 뒤 확인 코드 오버레이가 한 번이라도 켜졌으면(세대 번호가 바뀜)
        캡처 결과를 버리고 거부한다 — 코드 표시 쪽의 기다림(b)이 없어도 막히는 겹 방어.
        """
        # WS-52 R1: anything that may change the page (login included) closes the settle tail
        # synchronously, before the first await (tool_entry).
        with self.tool_entry(name):
            try:
                # WS-57: 작업 공간 인자(계약 밖 서버 메타) — 계약 입력 검증 전에 떼어 낸다.
                arguments, workspace = pop_workspace_arg(arguments)
            except WorkspaceNameError as exc:
                return self._workspace_error(action_from_tool(name) or ActionType.OBSERVE_PAGE, exc)
            with self._call_scope(workspace):
                await self._retry_settled()
                from perception.public_ids import call_depth

                # WS-105: 최외곽 외부 호출이면 공개 id 발행 자리를 연다(중첩·서버 도구 안쪽 호출은 열지 않는다).
                with call_depth():
                    return await self._route_tool_call(name, arguments)

    async def _route_tool_call(self, name: str, arguments: Dict[str, Any]) -> ActionResult:
        from interface.on_demand import SWITCH_WAIT_S

        # WS-104 v4: 입구 한 번의 분기 — 꺼짐(기본)은 증분 처리기 없이 기존 경로. 아래 증분 자리는 이 지역 값만 본다.
        delta_on = self.observe_delta is True

        capture: Dict[str, Any] = {}
        # WS-95b R1(검증 B1): 선언 밖 키 거부는 부작용 없는 순수 검증으로 **준비 앞**에 — 브라우저 시작·작업 공간 탭·
        # on-demand 창 관문/전환·직접 조작 사이트 미리 창(sticky·기존 문서 재이동)이 일어나기 전에 돌려준다.
        refused_early = await self._undeclared_refusal(name, arguments, capture)
        if refused_early is None:
            if self._window is None and not await self._await_gate(SWITCH_WAIT_S):
                early = self._error_result(action_from_tool(name) or ActionType.OBSERVE_PAGE,
                                           ErrorCode.TIMEOUT, "로그인 창을 준비 중입니다; 잠시 뒤 다시 호출하세요.")
                self._note_saved_pages(action_from_tool(name), arguments, early)
                return early
            if self._window is not None:
                # WS-34: 창 전환과 겹치지 않게 — 전환 중이면 기다리고, 실패 상태면 headless 로 다시 연다.
                blocked = await self._on_demand_enter(action_from_tool(name) or ActionType.OBSERVE_PAGE)
                if blocked is not None:
                    self._note_saved_pages(action_from_tool(name), arguments, blocked)
                    return blocked
                # WS-64 R2-2: 목록 사이트로 가는 이동(navigate·새 탭)은 실행 전에 창을 미리 연다(sticky). 진행 중 호출로
                # 등록하기 전이어야 한다(전환은 진행 중 호출이 끝나길 기다린다).
                await self._manual_pre_switch(action_from_tool(name), arguments)
        # 관문 검사와 등록 사이에 await 없음 — 전환은 등록된 호출이 끝나길 기다린다(_drain_calls).
        self._inflight += 1
        navigation_scope = AsyncExitStack()
        navigation_token = self._navigation_scope.set(navigation_scope)
        # WS-98: 이 호출이 소유하는 판정 자리(Enter 리스너·navigate 대상·create 되돌림·미룬 레시피 기록) — finally 에서 정리.
        from actions.dispatcher import CALL_OWNER

        owner: Dict[str, Any] = {}
        owner_token = CALL_OWNER.set(owner)
        try:
            if refused_early is not None:
                result = refused_early
            elif self._window is not None and action_from_tool(name) is ActionType.WAIT_FOR:
                result = await self._call_wait_tool(name, arguments, capture)
            elif delta_on:
                result = await self._call_tool(name, arguments, capture, True)
            else:
                result = await self._call_tool(name, arguments, capture)
            if capture and capture["gen"] != self._pixel_gen:
                return self._pixels_refused(ActionType.TAKE_SCREENSHOT)
            action = action_from_tool(name)
            # WS-61 R4: 조작권·HITL·검증 거부 같은 조기 반환을 포함한 모든 결과 경로에서 pending 초기화·소비.
            self._note_saved_pages(action, arguments, result)
            if action is ActionType.TAB_CONTROL and result.success and "tabs" in result.data:
                self._note_other_workspaces(result)  # WS-57: 다른 작업 공간 탭은 개수만
            from security.manual_sites import is_manual_handoff

            if result.error_code is ErrorCode.HITL_UNATTENDED_BLOCKED and not is_manual_handoff(result.data):
                # WS-64: 직접 조작할 사이트 인계에는 로그인 안내를 붙이지 않는다(로그인 문제가 아니다).
                result.data["login_hint"] = self._login_hint()
            if action is not None:
                await self._attach_observation_guidance(action, arguments or {}, result)
            if action in {ActionType.NAVIGATE, ActionType.OBSERVE_PAGE}:
                await self._attach_robots(result)
            if action in CHALLENGE_CHECK_ACTIONS and "document" not in result.data:
                await self._attach_block_hint(result)
            # WS-98 (#257·#259): public return 직전 **동기** 최종 판정 — 이 뒤로 await 가 없다(가림·크기 맞춤은 동기). 서버 꼬리
            # (관찰 안내·robots·차단 안내) 중에 커밋된 오류 문서·빈 문서까지 본다. 미룬 레시피 기록은 이 판정 뒤에만.
            result = self._public_final(action, result, owner)
            # WS-63 C R2: 최종 응답 기준 — robots 금지가 실렸으면 인계 안내를 뺀다(부착 순서 무관).
            from interface.server_signals import settle_handoff

            settle_handoff(result.data)
            # WS-36: 결과에 실린 웹 유래 텍스트(관찰 요소 이름·제목, 추출 텍스트·속성, 다이얼로그
            # 문구, 차단 결과의 대상 이름·오류 문구 …)에 주입 문구가 있으면 data.injection_suspected
            # 신호를 붙인다 — 차단·수정하지 않는다. 모든 반환 경로(HITL 차단 등 조기 반환 포함)를
            # 덮으려고 여기서 한 번 한다. 자르기 전에 붙여 신호까지 크기 상한 안에 들게 한다.
            from security.injection_signal import attach_injection_signal

            # 검사 입력 상한 = 결과 크기 상한의 10배(WS-36 R1 NB2) — 자르기가 앞쪽을 남기므로 돌려주는
            # 부분은 늘 검사 범위 안이다.
            scan_chars = 10 * self.max_result_chars
            # WS-61 R2: 창/복구 보고는 자르기 뒤에 붙는다 — 그 크기를 먼저 빼 둔 상한으로 후보 제거·자르기를 판단해
            # 보고까지 붙인 최종 직렬화 크기가 상한을 넘지 않게 한다(보고가 없으면 0 — 기존과 같은 바이트).
            max_chars = self.max_result_chars - self._window_notice_chars(result)
            from interface.server_batch import batch_internal
            from security import secret_registry
            from security.public_url import content_masked, content_view, register_url_fields

            # WS-75 ①: 결과 객체의 주소 칸(내용 경로 밖)을 크기 자르기 **전에** 직접 순회해 등록한다 — 가린 사본(③)이
            # 같은 응답의 주소 비밀까지 알고 만들어지게(직렬화 때만 등록하면 자른 뒤에야 알게 된다).
            register_url_fields({name: getattr(result, name) for name in type(result).model_fields})
            sink = batch_internal()
            if sink is not None:
                # WS-78 T3(#200): 묶음 응답 관찰 — 바깥 묶음 봉투(batch·step_result·next)가 쓸 만큼 실효 예산을 미리 줄인다.
                max_chars -= int(sink.get("reserve") or 0)
            if sink is not None and action is ActionType.OBSERVE_PAGE and result.success:
                # WS-73: 묶음의 대상 해석은 자르기 전 전체 후보로 센다(같은 관찰의 id·role·이름 — 핸들은 엔진에).
                obs = result.data.get("observation") if isinstance(result.data, dict) else None
                if isinstance(obs, dict) and isinstance(obs.get("elements"), list):
                    sink["elements"] = [{"element_id": e.get("element_id"), "role": e.get("role"),
                                         "name": e.get("name")} for e in obs["elements"] if isinstance(e, dict)]
            # WS-75 ③~⑤: 내용 경로(관찰 요소·요약·반복 묶음·extract 항목)를 지금 레지스트리로 **한 번** 가린 사본으로 바꾼 뒤
            # 크기 맞춤(④)을 그 사본 위에서 한다 — 글자 자르기는 늘 가린 글자를 자른다(B1), 반복 직렬화는 다시 훑지 않는다(B2).
            # 사본을 만든 뒤 version 이 바뀌면(새 값 등록) **자르기 전 원본에서** ③부터 다시(NB-h).
            # WS-94(#272, B3): extract_all 항목의 열린 레이어 소속(디스패처 속성, 응답 키 아님) — 크기 맞춤의 재배치에만 쓴다.
            layers = self._extract_layers_of(action, result)
            original = result.data
            # WS-104: 증분 후보가 있으면 원본 + 증분에서 가림·IPI·크기 맞춤을 한다(꺼짐이면 source 는 원본 그대로).
            delta = self._delta_take(action, result) if delta_on else None
            source = original if delta is None else delta.payload(original, scan_chars)
            withheld = False
            version = secret_registry.version()
            for _ in range(self._MASK_ATTEMPTS):
                version = secret_registry.version()
                result.data = content_view(source)
                with content_masked(version):
                    self._fit_result(result, action, max_chars, scan_chars, attach_injection_signal, layers=layers)
                if secret_registry.version() == version:
                    break
            with content_masked(version):
                self._attach_window_notices(result)
                settle_returned_chars(result)
            if secret_registry.version() != version:
                # R4 S1: 그래도 바뀜 — 마지막 재시도도 **자르기 전 원본에서** 지금 레지스트리로 가린 뒤 자른다(자른 사본에
                # 가림을 덧대면 서버가 자른 등록 값 앞부분이 남는다). 이미 실은 창 보고(data.window)는 옮겨 싣는다.
                window = result.data.get("window") if isinstance(result.data, dict) else None
                version = secret_registry.version()
                result.data = content_view(source)
                with content_masked(version):
                    self._refit(result, action, max_chars, scan_chars, attach_injection_signal, window, layers=layers)
                if secret_registry.version() != version:
                    # 끝까지 흔들림(fail-closed — 누출보다 생략): 내용 칸의 페이지 글자를 고정 문구로 바꾼 원본에서 자른다.
                    from security.public_url import content_withheld

                    withheld = True
                    result.data = content_withheld(source)
                    self._refit(result, action, max_chars, scan_chars, attach_injection_signal, window, layers=layers)
            if self._window is not None:
                self._note_tabs()  # WS-50: 브라우저가 꺼지면 복원할 마지막 탭 URL
            if sink is not None and "reserve" in sink:
                # WS-78 R1 R2: 묶음 응답 크기 맞춤용 — 관찰을 다시 실행하지 않고 **이 원본**(자르기 전)에서 더 작은
                # 예산으로 다시 맞춘다(가림 → 크기 맞춤 순서·WS-74 요약 재구성·WS-68 max_chars/limit 경로 그대로).
                sink["refit"] = self._batch_refitter(result, original, action, max_chars + int(sink.get("reserve") or 0),
                                                     scan_chars, layers=layers)
            # WS-105: 실패할 수 있는 정리(이동 범위 닫기)를 마친 **뒤** 동기 구간에서 발행 — 이 뒤로 await 가 없다.
            await navigation_scope.aclose()
            if delta is not None:
                # WS-104 R4: 직전 재확인 — 이것이 마지막 await 이고, 아래 동기 확정까지 다른 await 가 없다.
                await self._delta_recheck(delta)
                # WS-104: publish_if_current — 최종 직렬화 크기·세대·문서·판정 감시가 맞을 때만 확정, 아니면 증분 없는 원본으로.
                result = self._delta_publish(delta, result, original, action, max_chars, scan_chars, layers, withheld)
            if delta_on:
                return self._delta_publish_observation(action, result)
            return self._publish_observation(action, result)
        finally:
            try:
                # Same lifetime as the recursive first retry, including MCP postprocessing.
                await navigation_scope.aclose()
            finally:
                from actions.dispatcher import release_call_owner

                pending = owner.pop("recipe_post", None)
                if pending is not None:
                    try:  # WS-98 R1: 최종 판정 전에 끝난 호출 — 자리 제외(뒤 기록이 막히지 않게)
                        pending[0].settle_post(pending[1], None)
                    except Exception:  # noqa: BLE001 - 기록 실패가 정리(리스너 해제·등록 해제)를 막지 않는다
                        logger.debug("레시피 자리 정리 중 기록 실패", exc_info=True)
                release_call_owner(owner)  # WS-98: 이 호출이 건 Enter 리스너는 모든 출구에서 뗀다
                CALL_OWNER.reset(owner_token)
                self._navigation_scope.reset(navigation_token)
                self._inflight -= 1
                if capture:
                    self._captures_inflight -= 1

    # -- WS-105: 공개 관찰 id 수명 ------------------------------------------------------------------

    def _public_table(self) -> Any:
        """현재 작업 공간의 공개 id 상태(활성 표·dispatch 순번)."""
        from interface.server_workspace import current_workspace
        from perception.public_ids import WorkspaceIds

        tables = self.__dict__.setdefault("_public_tables", {})
        name = current_workspace()
        table = tables.get(name)
        if table is None:
            table = tables[name] = WorkspaceIds()
        return table

    def _bind_public_ids(self) -> None:
        """현재 작업 공간 엔진에 서버 전체 공개 번호 공급원을 붙인다(한 번). 예약 파일은 서버 상태 폴더(사람 인계와 같은 곳)."""
        engine = self._engine
        if engine is None or getattr(engine, "id_source", None) is not None or not hasattr(engine, "id_source"):
            return
        from pathlib import Path

        from perception.public_ids import IdAllocator, IdSource

        allocator = self.__dict__.get("_id_allocator")
        if allocator is None:
            root = getattr(getattr(self, "hub", None), "root", None)
            allocator = self.__dict__["_id_allocator"] = IdAllocator(Path(root) if root is not None else None)
        engine.id_source = IdSource(allocator, self._public_table())

    def _public_tick(self, action: Any) -> None:
        """dispatch 순번을 올리고, 관찰이면 그 순번을 발행 자리(외부) 또는 내부 문맥에 적는다."""
        from perception.public_ids import external_holder, internal_holder

        self._bind_public_ids()
        table = self._public_table()
        table.seq += 1
        if action is ActionType.OBSERVE_PAGE:
            holder = internal_holder() or external_holder()
            if holder is not None:
                holder["seq"] = table.seq

    def _public_id_refusal(self, action: Any, params: Dict[str, Any]) -> Optional[ActionResult]:
        """외부 최외곽 호출의 element_id 가 이 작업 공간의 가장 최근 공개 관찰 응답에 없으면 기존 실패 모양(E_TOCTOU_MISMATCH)
        + 재관찰. epoch 가 다르면 여기서 판정하지 않는다 — 기존 epoch 불일치 거부가 같은 모양으로 돌려준다. 문구는 고정
        (id·페이지 글자 없음)."""
        from perception.public_ids import NOT_CURRENT_MESSAGE, PUBLIC_PREFIX, external_holder, outermost

        if external_holder() is None or not outermost():
            return None
        eid = params.get("element_id") or params.get("trigger_element_id")
        engine = self._engine
        # 공개 번호를 쓰는 서버 엔진만(테스트 가짜 엔진·바인딩 전은 기존 경로), 공개 접두 @e 만 — @r(레시피 내부)·@s(시각
        # 폴백 — MCP 응답이 만들지 않는다)는 기존 경로 그대로.
        if not isinstance(eid, str) or not eid.startswith(PUBLIC_PREFIX) or engine is None \
                or getattr(engine, "id_source", None) is None:
            return None
        claimed = params.get("epoch")
        try:
            if claimed is not None and int(claimed) != engine.epoch:
                return None
        except (TypeError, ValueError):
            return None
        if self._public_table().allows(engine, eid) and engine.get_handle(eid) is not None:
            return None
        refused = self._error_result(action, ErrorCode.TOCTOU_MISMATCH, NOT_CURRENT_MESSAGE)
        refused.reobserve_required = True
        refused.retry_safe = True
        if self._recipes is not None:
            self._recipes.reset("failed")  # 기준에서 같은 id 가 실행 실패로 궤적을 끊던 것과 같게(실패에서 끊김)
        return refused

    def _publish_observation(self, action: Any, result: ActionResult) -> ActionResult:
        """최외곽 외부 관찰의 발행(동기 — 이 함수 안에 await 없음, 같은 이벤트 루프의 다른 발행과 겹치지 않는다).

        세대 = 관찰 dispatch 순번. 이 관찰보다 **뒤에 dispatch 한 관찰이 이미 활성 표를 바꿨으면**(역전) 이 관찰의 표시 id 가
        모두 그 활성 표에 같은 번호로 있을 때만(같은 대상 — 번호는 대상에만 묶이고 재사용하지 않는다) 이 응답의 표시 id 로
        교체하고, 아니면 패자 — 사용 가능한 id 없이 기존 오류 + 재관찰. 사이에 관찰 아닌 호출만 있었으면 그대로 교체한다
        (그 호출은 활성 표를 바꾸지 않는다; 이동으로 epoch 가 바뀌었으면 교체하지 않고 기존 epoch 거부가 맡는다)."""
        from perception.public_ids import LOST_RACE_MESSAGE, external_holder, outermost, visible_ids

        holder = external_holder()
        if holder is None or not outermost() or action is not ActionType.OBSERVE_PAGE or holder.get("seq") is None:
            return result
        if not result.success:
            return result  # 실패 관찰: 후보만 버린다(활성 표·핀 그대로)
        table = self._public_table()
        engine = self._engine
        owner = holder.get("pins_owner")
        seq = int(holder["seq"])
        visible = visible_ids(result.data) or frozenset()
        obs = result.data.get("observation") if isinstance(result.data, dict) else None
        observed_epoch = obs.get("snapshot_epoch") if isinstance(obs, dict) else None
        if engine is not None and observed_epoch is not None and observed_epoch != getattr(engine, "epoch", None):
            return result  # 그 뒤 이동(epoch 증가) — 이 응답 id 는 기존 epoch 불일치 거부로 막힌다(표 교체 없음)
        reversed_ = seq < table.published_seq
        if engine is None or (owner is not None and owner is not self._dispatcher) or (
                reversed_ and not self._same_as_active(table, engine, visible)):
            lost = self._error_result(ActionType.OBSERVE_PAGE, ErrorCode.TOCTOU_MISMATCH, LOST_RACE_MESSAGE)
            lost.reobserve_required = True
            lost.retry_safe = True
            return lost
        self._publish_view(table, engine, visible, seq)
        if owner is not None and not reversed_:
            owner.commit_observe_pins(holder.get("pins"))  # 역전(같은 대상)이면 승자가 확정한 핀을 그대로 둔다
        return result

    @staticmethod
    def _same_as_active(table: Any, engine: Any, visible: Any) -> bool:
        """역전 관찰이 지금 활성 표와 같은 화면인가 — 표시 id 집합이 **양방향으로 일치**하고(같은 번호 = 같은 대상, 번호는 대상·
        묶음 신원에만 묶이고 재사용하지 않는다) 엔진 핸들도 있다. 한쪽에만 있는 id 가 있으면(추가·제거된 구성) 다른 화면 — 패자.
        R1: 부분집합만 보면 항목이 추가되기만 한 화면에서 늦은 쪽이 승자 표를 작은 표로 밀어냈다."""
        view = table.current(engine)
        return view is not None and frozenset(visible) == view.ids and \
            all(engine.get_handle(eid) is not None for eid in visible)

    @staticmethod
    def _publish_view(table: Any, engine: Any, visible: Any, seq: Optional[int] = None) -> None:
        """활성 표 교체 + 엔진 핸들을 공개 id 로만 남긴다(보이지 않는 살아 있는 id 0). 이 관찰보다 뒤에 dispatch 한 진행 중
        후보의 핸들은 남긴다 — 그 후보가 발행하면 자기 표로 정리되고, 패자가 되면 다음 발행이 지운다."""
        view = table.publish(engine, visible, seq)
        retain = getattr(engine, "retain_only", None)
        if callable(retain):
            retain(view.ids, upto_seq=max(int(seq or 0), table.published_seq) if seq is not None else None)

    def _publish_internal(self, scope: Dict[str, Any], payload: Any) -> None:
        """서버 도구(batch·레시피·기억한 페이지)가 끝났을 때: 안쪽에서 관찰했으면 최종 응답에 실린 관찰의 표시 id 로 교체
        (실리지 않았으면 빈 표 — 보여 주지 않은 id 는 누를 수 없다). 관찰하지 않았으면 교체하지 않는다."""
        from perception.public_ids import visible_ids

        seq = scope.get("seq")
        table = self._public_table()
        engine = self._engine
        if seq is None or engine is None or seq != table.seq:
            return
        data = payload.get("data") if isinstance(payload, dict) else None
        self._publish_view(table, engine, visible_ids(data) or frozenset(), seq)

    # -- WS-104: 조작 응답 증분 관찰(--observe-delta) ------------------------------------------------------

    @staticmethod
    def _delta_page_closed(page: Any) -> bool:
        try:
            return bool(page.is_closed())
        except Exception:  # noqa: BLE001
            return True

    def _delta_watch(self, page: Any) -> Any:
        """페이지의 최상위 문서 감시자(한 번 붙이고 떼지 않는다). 못 붙이면 None(증분 없음)."""
        from perception.observation_delta import DocWatch

        watches = self.__dict__.setdefault("_delta_watches", {})
        watch = watches.get(id(page))
        if watch is None or watch.page is not page:
            if len(watches) > 64:
                for key in [k for k, w in watches.items() if self._delta_page_closed(w.page)]:
                    watches.pop(key, None)
            try:
                watch = watches[id(page)] = DocWatch(page)
            except Exception:  # noqa: BLE001 - 가짜 페이지 등
                return None
        return watch

    def _delta_before(self, action: Any, params: Dict[str, Any]) -> Optional[tuple]:
        """조작 전(직렬 구간, dispatch 순번을 올린 직후). 외부 최외곽 호출만.

        * observe_page: 수집 **전** 감시를 붙이고 시작 수·주소·옵션을 발행 자리에 둔다(기준은 발행 때 만든다).
        * click·check_box·select_option: 기준을 소비한다(바로 다음 dispatch 한 번에만 잇는다 — 대상 자격과 따로). 기준 없음·다른
          순번이면 None(기존 응답 그대로), 기준 뒤 주소·문서·탭·문맥이 바뀌었으면 기준 자리 None(자격이 확정되면 생략 표시).
          반환: (발행 자리, 기준 또는 None, 조작 순번)."""
        from perception.public_ids import external_holder, outermost

        holder = external_holder()
        if holder is None or not outermost():
            return None
        if action is ActionType.OBSERVE_PAGE:
            holder["delta_obs"] = self._delta_observe_start(params)
            return None
        if action not in self._DELTA_ACTIONS:
            return None
        table = self._public_table()
        base, table.delta = table.delta, None
        if base is None or base.seq + 1 != table.seq:
            return None
        return holder, (base if self._delta_same_doc(base) else None), table.seq

    def _delta_target(self, action: Any, params: Dict[str, Any]) -> Any:
        """v4 대상: 실제 id 경로(공개 @e id — selector·좌표 없음)의 click·check_box·select_option, 최상위 문서. 대상이면 그 핸들."""
        from perception.public_ids import PUBLIC_PREFIX

        if action not in self._DELTA_ACTIONS or params.get("selector") or params.get("x") is not None \
                or params.get("y") is not None:
            return None
        eid = params.get("element_id")
        ctx = getattr(self._dispatcher, "ctx", None)
        engine = self._engine
        if not isinstance(eid, str) or not eid.startswith(PUBLIC_PREFIX) or ctx is None or engine is None \
                or getattr(ctx, "root_page", None) is not None:
            return None
        handle = engine.get_handle(eid)
        return handle if handle is not None and getattr(handle, "css_path", "") else None

    def _delta_observe_start(self, params: Dict[str, Any]) -> Any:
        ctx = getattr(self._dispatcher, "ctx", None)
        page = getattr(ctx, "page", None)
        if ctx is None or page is None or getattr(ctx, "root_page", None) is not None or params.get("tab_id"):
            return None  # 프레임 안·탭 지정 관찰은 기준으로 쓰지 않는다
        watch = self._delta_watch(page)
        if watch is None:
            return None
        from perception.observation_delta import ObserveStart

        opts = (("prune_top_n", params.get("prune_top_n", 20)), ("force_full_tree", bool(params.get("force_full_tree"))))
        return ObserveStart(watch, watch.count, page.url, page, opts)

    def _delta_same_doc(self, base: Any) -> bool:
        """기준 때와 같은 활성 문서인가 — 엔진·디스패처·epoch·활성 문맥(최상위·같은 탭)·전체 URL·감시 수(이동·팝업·닫힘)."""
        ctx = getattr(self._dispatcher, "ctx", None)
        engine = self._engine
        page = base.page
        return (ctx is not None and getattr(ctx, "root_page", None) is None and ctx.page is page
                and self._dispatcher is base.dispatcher and engine is base.engine
                and getattr(engine, "epoch", None) == base.epoch and base.watch.count == base.count
                and not self._delta_page_closed(page) and page.url == base.url)

    def _delta_note_observe(self, holder: Dict[str, Any], table: Any, engine: Any, seq: int, reversed_: bool,
                            visible: Any) -> None:
        """외부 관찰을 발행했다 — 그 최종 표시 뷰(원본 data 를 표시 id 로 제한)를 다음 증분의 기준으로(역전·잘림·프레임이면 없음)."""
        from perception.observation_delta import Baseline, project

        table.delta = None
        start = holder.get("delta_obs")
        if reversed_ or start is None or start.raw is None:
            return
        view = project(start.raw, visible=frozenset(visible))
        if view.trimmed:
            return
        table.delta = Baseline(view=view, published=table.view, seq=seq, engine=engine, dispatcher=self._dispatcher,
                               page=start.page, epoch=engine.epoch, watch=start.watch, count=start.count,
                               url=start.url, opts=start.opts)

    def _delta_publish_observation(self, action: Any, result: ActionResult) -> ActionResult:
        """켜짐: 기존 발행(_publish_observation 그대로) 뒤, 이 외부 관찰이 활성 표를 바꿨으면 다음 증분의 기준을 둔다."""
        from perception.public_ids import external_holder, outermost, visible_ids

        holder = external_holder()
        if holder is None or not outermost() or action is not ActionType.OBSERVE_PAGE or holder.get("seq") is None:
            return self._publish_observation(action, result)
        table = self._public_table()
        view, published = table.view, table.published_seq
        out = self._publish_observation(action, result)
        if out is result and result.success and table.view is not view:
            seq = int(holder["seq"])
            self._delta_note_observe(holder, table, self._engine, seq, seq < published,
                                     visible_ids(result.data) or frozenset())
        return out

    async def _delta_gated(self, name: str, arguments: Dict[str, Any], action: ActionType, params: Dict[str, Any],
                           approval_id: Any) -> ActionResult:
        """켜짐 전용 실행 처리기(_call_tool 이 입구 값으로 고른다). 기존 manual → HITL → 실행 순서·인자·fence 를 그대로 두고,
        앞(관문 전)에 기준 소비·판정 기록 준비, 뒤(fence 종료 뒤)에 격리 후보를 붙인다 — 관문과 입력 사이에 await 를 더하지 않는다."""
        pre = self._delta_before(action, params)
        manual = await self._manual_site_gate(action, params)
        if manual is not None:
            return manual
        verdict = await self._delta_verdict(pre, action, params)
        self._pending_gate_basis = None
        self._used_approval = None
        self._approval_via = None
        self._approval_pin = None
        await self._gate_fence_begin(action, params)
        try:
            blocked = await self._check_hitl(action, params, approval_id=approval_id)
            if blocked is not None:
                await self._drop_approval_pin()
                return blocked
            if verdict is not None:
                # 실제 승인 증표 소비·저장 정책·elicitation 수락(이 호출에서 정해진 서버 값 — 요청 인자·설정으로 추정하지 않는다)
                verdict.approved = self._used_approval is not None or self._approval_via is not None
            result = await self._run_gated_action(name, arguments, action, params)
            if verdict is not None and action is ActionType.CLICK:
                bound = self._dispatcher.__dict__.get("_fence_bound")  # 게이트 묶음이 대조하고 실제로 누른 노드
                verdict.executed = tuple(bound[1]) if isinstance(bound, tuple) and len(bound) == 2 else None
        finally:
            self._gate_fence_end()
        await self._delta_prepare(pre, verdict, action, params, result)
        return result

    async def _delta_verdict(self, pre: Optional[tuple], action: Any, params: Dict[str, Any]) -> Any:
        """관문 전(입력 전): 대상이면 이 호출의 판정 기록(Verdict)을 CALL_OWNER 에 두고 감시·실행 노드 성격 판독을 시작한다.
        기준이 소비되지 않았거나(기준 없음 — 응답 불변) 대상이 아니면 None — 아무것도 읽지 않는다."""
        if pre is None:
            return None
        handle = self._delta_target(action, params)
        from actions.dispatcher import CALL_OWNER

        owner = CALL_OWNER.get()
        if handle is None or owner is None:
            return None
        from perception.observation_delta import HitlTap, SubmitWatch, Verdict

        if self._hitl is not None and not isinstance(self._hitl, HitlTap):
            self._hitl = HitlTap(self._hitl)  # 켜진 서버만 — 판정 입력·결과는 그대로, 호출의 기록에 더하기만
        page = self._dispatcher.ctx.page
        watch = self._delta_watch(page)
        verdict = Verdict(watch=watch, navs=watch.navs if watch is not None else -1)
        owner[Verdict] = verdict
        if watch is None:
            return verdict
        subs = self.__dict__.setdefault("_delta_submits", {})
        sub = subs.get(id(page))
        if sub is None or sub.page is not page:
            for key in [k for k, w in subs.items() if self._delta_page_closed(w.page)]:
                subs.pop(key, None)
            sub = subs[id(page)] = SubmitWatch(page)
        verdict.submit = sub
        # R2: 문서(window) + 모든 열린 shadow root(중첩 포함)에 감시를 두고, 닫힌 root·열거 실패가 없을 때만 범위 확정.
        # R3: 같은 열거에서 구조 감시(폼·shadow·프레임 구조 변화)를 새 세대로 건다 — 못 걸면 범위 미확정.
        if await sub.ensure(watch.count) and await sub.scan(arm=True) is not None:
            verdict.submit_mark = sub.count
            verdict.gen = sub.gen
            verdict.scoped = True
        verdict.nature, verdict.node = await self._delta_nature(handle)
        return verdict

    async def _delta_nature(self, handle: Any) -> tuple:
        """실행 노드·연결 control 의 성격((submit, 민감, shadow 안), (frameId, backendNodeId)) — 게이트 격리 판독과 같은 결속(css +
        상자). 못 읽으면 (None, None)."""
        from perception.observation_delta import NATURE_FN

        disp = self._dispatcher
        css = getattr(handle, "css_path", "") or ""
        try:
            locator = disp._locator_for(handle)
            if not css or await locator.count() == 0:
                return None, None
            need_box = bool(getattr(handle, "is_shadow", False) and handle.name) \
                or await disp.ctx.page.locator(css).count() != 1
            info, ident = await disp._iso_on_target(css, locator, need_box, NATURE_FN, want_backend=True)
        except Exception:  # noqa: BLE001 - 판정 불명
            return None, None
        if not isinstance(info, dict) or ident[3] or not all(isinstance(info.get(k), bool) for k in ("s", "p", "h")):
            return None, None
        return (info["s"], info["p"], info["h"]), (str(ident[1]), int(ident[2]))

    async def _delta_qualified(self, verdict: Any, action: Any, params: Dict[str, Any], result: ActionResult) -> bool:
        """실행 뒤 자격: 성공·치유 아님·팝업 아님, 승인 경로 확정 음성, 실행 노드 성격(제출·민감·shadow 안) 확정 음성이고 실제 실행 노드와
        같은 노드, 입력 전부터 지금까지 submit 이벤트·문서 이동 요청 0(감시 범위: 문서 + 모든 열린 shadow root — 새 root·닫힌 root
        없음), 조작 뒤 포커스가 가림 대상 아님. 하나라도 불명이면 False."""
        if not result.success or result.healed or result.popup_tab_id:
            return False
        signals = result.data.get("signals") if isinstance(result.data, dict) else None
        if isinstance(signals, list) and "navigation_started" in signals:
            return False
        if not verdict.approvals_negative() or verdict.nature != (False, False, False) or not verdict.clean():
            return False
        if action is ActionType.CLICK:
            if verdict.executed is None or verdict.executed != verdict.node:
                return False
        else:
            handle = self._delta_target(action, params)
            nature, node = await self._delta_nature(handle) if handle is not None else (None, None)
            if nature != (False, False, False) or node != verdict.node:
                return False
        if await verdict.submit.focus_sensitive() is not False:
            return False
        # R2: 입력 뒤 감시 범위 다시 대조(조작 중 새로 붙은 root·닫힌 root면 증명 불가). R3: 구조 변화도 함께 회수
        return await verdict.rescan() and verdict.clean()

    async def _delta_prepare(self, pre: Optional[tuple], verdict: Any, action: Any, params: Dict[str, Any],
                             result: ActionResult) -> None:
        """fence 종료 뒤(직렬 구간 안, 최대 한 번): 자격이 확정 음성일 때만 격리 후보 관찰. 결과는 발행 자리(holder["delta"])에만 —
        후보(Candidate) 또는 판정 기록(Verdict — 생략: 재관찰 유도). 자격 미달·불명이면 아무것도 두지 않는다(원래 응답)."""
        if pre is None or verdict is None:
            return
        holder, base, seq = pre
        if not await self._delta_qualified(verdict, action, params, result):
            return  # 대상 밖·승인·제출·민감·불명 — 기존 응답 그대로(기준은 이미 소비)
        from perception.observation_delta import Candidate, compute_delta, project

        table = self._public_table()
        holder["delta"] = verdict
        if base is None or table.seq != seq or not self._delta_same_doc(base):
            return
        try:
            observed, twin, pins = await self._delta_candidate(base)
        except Exception:  # noqa: BLE001 - 후보 실패는 증분 생략(조작 결과는 그대로)
            logger.debug("증분 후보 관찰 실패", exc_info=True)
            return
        if table.seq != seq or not self._delta_same_doc(base) or not observed.success:
            return
        if not await verdict.rescan(final=True) or not verdict.clean():
            return  # R2·R3: 공개 확정 전 마지막 대조 — 범위를 잃었으면 판정 기록이 깨끗하지 않아 원래 응답 그대로
        view = project(observed.data)
        delta, _why = compute_delta(base.view, view)
        if delta is None:
            return
        holder["delta"] = Candidate(base=base, seq=seq, view=view, delta=delta, engine=twin, pins=pins, verdict=verdict)

    async def _delta_candidate(self, base: Any) -> tuple:
        """격리 후보 관찰: 엔진 사본(핸들 객체까지)과 디스패처 얕은 사본(핀·문맥 사본)에서 관찰 본문만 돈다 — call_tool 재귀·
        dispatch(OBSERVE_PAGE) 를 쓰지 않는다(순번·발행 자리·레시피·기억한 페이지 불변). 반환: (결과, 엔진 사본, 후보 핀)."""
        import copy

        from actions.dispatcher import _OBSERVE_PIN_KEYS

        disp = self._dispatcher
        twin_engine = base.engine.candidate_copy()
        twin = copy.copy(disp)
        twin.ctx = copy.copy(disp.ctx)
        twin.ctx.engine = twin_engine
        observed = await type(disp)._observe_body(twin, ActionType.OBSERVE_PAGE, dict(base.opts), twin.ctx.page)
        pins = {k: twin.__dict__[k] for k in _OBSERVE_PIN_KEYS if k in twin.__dict__}
        return observed, twin_engine, pins

    def _delta_take(self, action: Any, result: ActionResult) -> Any:
        """꼬리가 끝난 뒤(가림·크기 맞춤 전): 관찰이면 원본을 기준용으로 남기고, 조작이면 준비한 후보를 꺼낸다. 생략 표시(판정
        기록)면 원래 조작 결과에 reobserve_required=true(기존 true 는 내리지 않는다) — 그새 제출·이동이 보였으면 원래 응답 그대로.
        실패로 바뀐 결과는 기존 그대로."""
        from perception.observation_delta import Candidate
        from perception.public_ids import external_holder

        holder = external_holder()
        if holder is None:
            return None
        if action is ActionType.OBSERVE_PAGE:
            start = holder.get("delta_obs")
            if start is not None:
                start.raw = result.data
            return None
        got = holder.pop("delta", None)
        if got is None or not result.success:
            return None
        if not isinstance(got, Candidate):
            if got.clean():
                result.reobserve_required = True
            return None
        return got

    async def _delta_recheck(self, cand: Any) -> None:
        """R4 직전 재확인(ON·후보가 있을 때만, 동기 확정 바로 앞): 후보 관찰 뒤 꼬리(관찰 안내·robots·차단 안내·가림·크기 맞춤·이동
        범위 닫기) 동안의 변화를 한 번 더 회수한다 — 열린 root 재열거(새 root = 감시 밖 제출 가능)·닫힌 root pierce 확인·구조 감시
        회수(SubmitWatch.scan + structure). dirty·회수 실패면 판정 기록의 범위를 잃어(clean() False) 확정이 후보를 버린다. 판정 구간은
        입력 직전 ~ 후보 관찰 완료이고, 이 재확인은 그 뒤의 틈을 줄일 뿐 없애지 못한다(재확인 뒤 ~ 확정 사이 페이지 자체 동작)."""
        try:
            await cand.verdict.rescan(final=True)
        except Exception:  # noqa: BLE001 - 회수 실패 = 판정 불명(후보 버림, 조작 결과는 그대로)
            cand.verdict.scoped = False

    def _delta_publish(self, cand: Any, result: ActionResult, original: Any, action: Any, max_chars: int,
                       scan_chars: int, layers: Any, withheld: bool) -> ActionResult:
        """publish_if_current(동기 — 이 안에 await 없음): 조작 순번·기준 발행 객체·엔진/디스패처·epoch·문서가 그대로이고, 입력 전부터
        지금까지 submit 이벤트·문서 이동 요청이 없고, 가림(내용 생략 아님)·최종 직렬화 크기(증분 ≤ 4,000자, 봉투 ≤ 설정 상한)가
        맞을 때만 핸들·핀·표·다음 기준을 교체한다. 아니면 증분 없는 원본에서 다시 맞춘다 — 제출·이동이 보였으면 원래 응답 그대로,
        그 밖은 reobserve_required=true(후보 전용 등록·신호 0)."""
        import json

        from interface.server_envelope import envelope_dict
        from perception.observation_delta import DELTA_KEY, Baseline, fits, published_ids

        if not cand.verdict.clean():
            return self._delta_drop(result, original, action, max_chars, scan_chars, layers, reobserve=False)
        table = self._public_table()
        base = cand.base
        ok = (result.success and not withheld and table.seq == cand.seq and table.view is base.published
              and table.delta is None and self._delta_same_doc(base) and isinstance(result.data, dict)
              and DELTA_KEY in result.data)
        if ok:
            wire = envelope_dict(result)
            part = wire.get("data", {}).get(DELTA_KEY)
            ok = part is not None and fits(len(json.dumps(part, ensure_ascii=False, separators=(",", ":"))),
                                           len(json.dumps(wire, ensure_ascii=False, separators=(",", ":"))),
                                           self.max_result_chars)
        if not ok:
            return self._delta_drop(result, original, action, max_chars, scan_chars, layers)
        engine = self._engine
        engine.adopt_candidate(cand.engine)
        self._dispatcher.commit_observe_pins(cand.pins)
        self._publish_view(table, engine, published_ids(cand.delta), cand.seq)
        table.delta = Baseline(view=cand.view, published=table.view, seq=cand.seq, engine=engine,
                               dispatcher=self._dispatcher, page=base.page, epoch=base.epoch, watch=base.watch,
                               count=base.count, url=base.url, opts=base.opts)
        return result

    def _delta_drop(self, result: ActionResult, original: Any, action: Any, max_chars: int, scan_chars: int,
                    layers: Any, reobserve: bool = True) -> ActionResult:
        """증분을 뺀 원래 조작 결과로 되돌린다 — 같은 가림·IPI·크기 맞춤 순서를 원본에서 다시(DOM 재판독 없음), 이미 실은 창
        보고는 옮겨 싣는다. 성공 결과면 reobserve_required=true(reobserve=False — 제출·이동 양성 — 면 원래 값 그대로)."""
        from security import secret_registry
        from security.injection_signal import attach_injection_signal
        from security.public_url import content_masked, content_view, content_withheld

        window = result.data.get("window") if isinstance(result.data, dict) else None
        if result.success and reobserve:
            result.reobserve_required = True
        for _ in range(self._MASK_ATTEMPTS):
            version = secret_registry.version()
            result.data = content_view(original)
            with content_masked(version):
                self._refit(result, action, max_chars, scan_chars, attach_injection_signal, window, layers=layers)
            if secret_registry.version() == version:
                return result
        result.data = content_withheld(original)
        self._refit(result, action, max_chars, scan_chars, attach_injection_signal, window, layers=layers)
        return result

    def _extract_layers_of(self, action: Any, result: ActionResult) -> Optional[List[bool]]:
        """WS-94(B3): 이 extract 결과 항목의 열린 레이어 소속(디스패처가 1회 넘김, 항목 목록이 같을 때만). 그 외 None."""
        if action is not ActionType.EXTRACT:
            return None
        take = getattr(self._dispatcher, "take_extract_layers", None)
        if not callable(take):
            return None
        marks = take(result.data.get("items") if isinstance(result.data, dict) else None)
        return marks if result.success else None

    def _layers_first(self, result: ActionResult, layers: List[bool], max_chars: int, scan_chars: int,
                      attach_injection_signal: Any) -> Optional[str]:
        """WS-94(B3): 봉투(주입 신호 포함)가 상한을 넘을 때만 열린 레이어 안 항목을 앞으로 — 가린 사본 위 새 목록(원본 불변).
        주입 신호 **앞**에서 하므로 신호의 where 번호는 옮긴 뒤 항목을 가리킨다. 옮겼으면 그때 쓸 hint, 아니면 None."""
        from actions.extract_visible import layer_first_order

        items = result.data.get("items") if isinstance(result.data, dict) else None
        if not result.success or not isinstance(items, list) or len(items) != len(layers):
            return None
        order = layer_first_order(layers)
        if order is None:
            return None
        if len(envelope_json(result)) <= max_chars:
            probe = result.model_copy(update={"data": dict(result.data)})
            attach_injection_signal(probe, max_scan_chars=scan_chars)
            if len(envelope_json(probe)) <= max_chars:
                return None
        result.data["items"] = [items[i] for i in order]
        return _TRUNC_HINT_EXTRACT_LAYER

    def _fit_result(self, result: ActionResult, action: Any, max_chars: int, scan_chars: int,
                    attach_injection_signal: Any, layers: Optional[List[bool]] = None) -> None:
        """크기 맞춤(WS-75 ④ — 가린 사본 위에서): saved_pages → 반복 묶음 → (WS-94 레이어 먼저) → 주입 신호 → 항목 경계 자르기."""
        if action is ActionType.OBSERVE_PAGE and "saved_pages" in result.data:
            from recipes.saved_pages import fit_saved_pages

            # WS-61: 기억한 페이지 후보가 크기 상한에서 페이지 요소를 밀어내지 않게 — 넘으면 후보를 뺀다.
            # R3: 주입 신호까지 붙인 최종 크기로 잰다(신호는 후보를 뺀 뒤 원본에 다시 계산).
            fit_saved_pages(result, max_chars,
                            finalize=lambda r: attach_injection_signal(r, max_scan_chars=scan_chars))
        if action is ActionType.OBSERVE_PAGE and "select_options" in result.data:
            from perception.select_options import fit_select_options

            # WS-80: select 선택지는 saved_pages 다음·반복 묶음 앞 — 요소보다 먼저 줄인다(잘릴 요소의 항목은 지우고, 그래도
            # 넘으면 뒤 항목부터 통째로 뺀다).
            fit_select_options(result, max_chars,
                               finalize=lambda r: attach_injection_signal(r, max_scan_chars=scan_chars),
                               limit=self.max_result_chars)
        if action is ActionType.OBSERVE_PAGE and "hidden_controls" in result.data:
            from perception.hidden_controls import fit_hidden_controls

            # WS-81: 숨긴 control 블록·추가 라벨 요소는 select 선택지 다음·반복 묶음 앞 — 원래 요소보다 먼저 줄인다.
            fit_hidden_controls(result, max_chars,
                                finalize=lambda r: attach_injection_signal(r, max_scan_chars=scan_chars),
                                limit=self.max_result_chars)
        if action is ActionType.OBSERVE_PAGE and "repeated" in result.data:
            from perception.repeated import fit_repeated

            # WS-62: 반복 묶음은 saved_pages 다음(먼저 saved_pages 를 뺀다). 요소를 다 잘라도 최종(주입 신호 포함)이
            # 상한을 넘을 때만 우선순위 낮은 묶음부터 통째로 뺀다 — 묶음은 조작 정확성용이라 요소보다 먼저 유지.
            fit_repeated(result, max_chars,
                         finalize=lambda r: attach_injection_signal(r, max_scan_chars=scan_chars),
                         limit=self.max_result_chars)

        layer_hint = None
        if action is ActionType.EXTRACT and layers:
            # WS-94(#272): 열린 레이어(모달·달력) 안 항목을 먼저 — 넘을 때만, 주입 신호 앞(where 번호 = 옮긴 뒤 항목).
            layer_hint = self._layers_first(result, layers, max_chars, scan_chars, attach_injection_signal)
        attach_injection_signal(result, max_scan_chars=scan_chars)
        # WS-30b: 큰 페이지 결과가 클라이언트 도구 결과 한도를 넘지 않게 항목 경계에서 자른다.
        # WS-68(#140): hint 에는 설정 상한과 실효 예산을 둘 다, returned_chars 는 창 보고까지 붙인 최종 봉투 기준.
        if layer_hint is not None:
            cap_result_size(result, max_chars, limit=self.max_result_chars, extract_hint=layer_hint)
        else:
            cap_result_size(result, max_chars, limit=self.max_result_chars)
        if action is ActionType.OBSERVE_PAGE and "select_options" in result.data:
            from perception.select_options import drop_orphans, element_ids

            # WS-80: 요소를 자른 뒤 elements 밖 element_id 를 가리키는 항목이 남지 않게(WS-74 불변식) — 지웠으면 길이 다시.
            if drop_orphans(result.data, element_ids(result)):
                settle_returned_chars(result)
        if action is ActionType.OBSERVE_PAGE and "hidden_controls" in result.data:
            from perception import hidden_controls as hc

            # WS-81: 요소를 자른 뒤 elements 밖 element_id(라벨·행 링크)를 가리키는 항목이 남지 않게 — 지웠으면 길이 다시.
            if hc.drop_orphans(result.data, hc.element_ids(result.data)):
                settle_returned_chars(result)
        if action is ActionType.OBSERVE_PAGE and result.success and isinstance(result.data, dict):
            release = getattr(self._dispatcher, "release_layer_extras", None)
            if release is not None:
                from perception.repeated import repeated_ids

                # WS-95a(#275, 리뷰 B2): 크기 맞춤 뒤 응답 묶음에 남지 않은 레이어 추가 구성원 id 는 등록 해제 — 보이지 않는
                # 살아 있는 id 0(다시 맞추면 더 해제만 한다).
                obs = result.data.get("observation")
                els = obs.get("elements") if isinstance(obs, dict) else None
                shown = {e.get("element_id") for e in els if isinstance(e, dict)} if isinstance(els, list) else set()
                release(shown | repeated_ids(result.data.get("repeated")))

    def _refit(self, result: ActionResult, action: Any, max_chars: int, scan_chars: int,
               attach_injection_signal: Any, window: Any, layers: Optional[List[bool]] = None) -> None:
        """R4 S1 마지막 재시도: 원본에서 새로 만든 사본을 크기 맞춤하고, 이미 소비한 창 보고를 옮겨 싣고 길이를 맞춘다."""
        self._fit_result(result, action, max_chars, scan_chars, attach_injection_signal, layers=layers)
        if window is not None and isinstance(result.data, dict):
            result.data["window"] = window
        settle_returned_chars(result)

    def _batch_refitter(self, result: ActionResult, original: Any, action: Any, base_chars: int,
                        scan_chars: int, layers: Optional[List[bool]] = None) -> Any:
        """WS-78 R1 R2: 묶음 응답 관찰을 **다시 실행하지 않고** 같은 원본(자르기 전 data)에서 더 작은 예산으로 다시 맞추는
        함수 refit(reserve) -> ActionResult. 첫 맞춤과 같은 순서(가린 사본 → 크기 맞춤, version 이 흔들리면 원본에서 다시,
        끝까지 흔들리면 내용 생략)이고, 이미 소비한 창 보고(data.window)는 옮겨 싣는다. 결과 객체는 바꾸지 않는다."""
        from security import secret_registry
        from security.injection_signal import attach_injection_signal
        from security.public_url import content_masked, content_view, content_withheld

        window = result.data.get("window") if isinstance(result.data, dict) else None

        def refit(reserve: int) -> ActionResult:
            trial = result.model_copy()
            max_chars = base_chars - max(0, int(reserve))
            for _ in range(self._MASK_ATTEMPTS):
                version = secret_registry.version()
                trial.data = content_view(original)
                with content_masked(version):
                    self._refit(trial, action, max_chars, scan_chars, attach_injection_signal, window, layers=layers)
                if secret_registry.version() == version:
                    return trial
            trial.data = content_withheld(original)
            self._refit(trial, action, max_chars, scan_chars, attach_injection_signal, window, layers=layers)
            return trial

        return refit

    def _attach_window_notices(self, result: ActionResult) -> None:
        """아직 알리지 않은 창 전환·복구 보고를 결과에 싣는다(1회 소비)."""
        if self._window is not None and (self._window_unreported or self._recovered_notice):
            # WS-50: 꺼진 브라우저 복구는 '창 전환 실패 뒤 복구' 와 다른 알림(browser_recovered)으로 싣는다.
            browser_recovered = self._recovered_notice == self._BROWSER_RECOVERED
            if browser_recovered:
                self._recovered_notice = False
            self._attach_window_report(result)
            if browser_recovered:
                self._mark_browser_recovered(result)

    def _window_notice_chars(self, result: ActionResult) -> int:
        """_attach_window_notices 가 늘릴 봉투 글자 수(WS-61 R2) — 사본에 붙여 재고, 보고 상태는 소비하지 않는다."""
        if self._window is None or not (self._window_unreported or self._recovered_notice):
            return 0
        from interface.server_envelope import envelope_json

        trial = result.model_copy(deep=True)
        before = len(envelope_json(trial))
        state = (self._window_unreported, self._recovered_notice)
        try:
            self._attach_window_notices(trial)
        finally:
            self._window_unreported, self._recovered_notice = state
        return max(0, len(envelope_json(trial)) - before)

    async def _call_wait_tool(self, name: str, arguments: Dict[str, Any],
                              capture: Dict[str, Any]) -> ActionResult:
        """on-demand 의 wait_for — 창 전환이 시작되면 대기를 끝내고 E_TIMEOUT 으로 돌려준다(R1 NB-5).

        wait_for 의 timeout_ms 는 상한이 없어 전환이 진행 중 호출을 기다리는 상한(DRAIN_TIMEOUT_S)보다 길 수
        있다 — 긴 대기 때문에 사람 호출(control_request)이 실패하지 않게, 전환(_drain_calls)이 이 대기를
        취소한다. 바깥 취소(클라이언트 취소·종료)는 그대로 올린다.
        """
        task = asyncio.get_running_loop().create_task(self._call_tool(name, arguments, capture))
        self._wait_calls.add(task)
        try:
            try:
                await asyncio.wait({task})
            except asyncio.CancelledError:
                task.cancel()
                raise
            if task.cancelled():
                w = self._window
                return self._error_result(
                    ActionType.WAIT_FOR, ErrorCode.TIMEOUT,
                    "브라우저 창 전환(사람 호출 등) 때문에 대기를 멈췄습니다 — 전환 뒤 다시 관찰하고 "
                    "필요하면 다시 기다리세요.",
                    data={"window": w.info() if w is not None else {}},
                )
            return task.result()
        finally:
            self._wait_calls.discard(task)

    async def _call_tool(self, name: str, arguments: Dict[str, Any],
                         capture: Dict[str, Any], delta_on: bool = False) -> ActionResult:
        """MCP 툴 호출을 디스패처로 라우팅한다.

        실패는 예외가 아니라 `ActionResult`로 반환해 클라이언트가
        구조화된 정보를 받도록 한다.
        """
        action = action_from_tool(name)
        if action is None:
            return self._error_result(
                ActionType.OBSERVE_PAGE,
                ErrorCode.FEATURE_NOT_IMPLEMENTED,
                f"알 수 없는 툴: {name}",
            )

        if not self._started:
            await self.start()
        await self._ensure_workspace()  # WS-57: 기본 외 작업 공간은 자기 탭·엔진·디스패처

        params: Dict[str, Any] = dict(arguments or {})
        # WS-29: 승인 증표 id 는 계약 밖 인자 — 계약 입력 검증 전에 떼어 낸다.
        approval_id = params.pop("approval_id", None)
        refused = await self._refuse_before_validation(action, params, capture)
        if refused is not None:
            return refused
        checked = self._validated_params(action, params)
        if isinstance(checked, ActionResult):
            return checked
        params = checked

        # WS-57 R2(B1): 같은 작업 공간의 게이트·디스패치는 한 번에 하나 — 디스패처가 호출 임시 상태(_dialogs·_nav_info·
        # _opened_pages·_top_attribution)를 인스턴스에 두고 dispatch 입구에서 초기화하므로, 겹치면 남의 alert·이동이 내
        # 효과로 읽혔다. 다른 작업 공간끼리는 동시. 조작권·확인 코드 거부는 위에서 기다리지 않고 바로 돌려준다
        # (캡처는 이미 등록돼 코드 표시가 기다린다). 기다렸다면 그사이 사람이 조작권을 잡았을 수 있어 다시 본다.
        serial = self._dispatch_serial()
        async with serial:
            if serial.waited:
                if self.hub.opened:
                    await self._poll_handoff()
                refused = self._control_refusal(action, params)
                if refused is not None:
                    return refused
            self._observation_state()
            # WS-105: 이 작업 공간의 dispatch 순번(관찰 뒤 다른 호출이 있었는지)과 공개 id 검사 — 검증·별칭 정규화 뒤, manual·
            # HITL 앞(같은 해석 뷰). 최외곽 외부 호출만 검사한다(batch·재생·치유는 내부 문맥).
            self._public_tick(action)
            refused = self._public_id_refusal(action, params)
            if refused is not None:
                return refused
            if delta_on:
                # WS-104 v4: 켜짐 전용 처리기(입구에서 고른 값) — 아래 기존 manual → HITL → 실행 순서를 그대로 따른다.
                return await self._delta_gated(name, arguments, action, params, approval_id)
            # WS-64: 직접 조작할 사이트 — 사람 조작 거부·입력 검증 뒤, HITL 앞(승인 증표를 소비하지 않고 elicitation 을
            # 띄우지 않는다). 레시피 재생·작업 공간·attach 도 모두 이 경로를 지난다.
            manual = await self._manual_site_gate(action, params)
            if manual is not None:
                return manual

            # HITL 게이트: 고위험 액션은 모드에 따라 차단하거나 승인을 요구한다.
            self._pending_gate_basis = None
            self._used_approval = None
            self._approval_via = None
            self._approval_pin = None
            # WS-56 R4(WS-56 R2 B4·R3 B6 를 이 구간으로 통일): 승인 증표·정책·elicitation 으로 연 호출과 일반 호출 모두
            # 재확인 → 실제 입력 → 효과 판정을 이 작업 공간 직렬화 구간 안에서 한다(서버 단위 별도 락 없음). 사람 응답
            # 대기(elicitation)만 구간 밖 — _out_of_band 가 잠시 놓았다가(_SerialPause) 응답 뒤 다시 잡고 재판정한다.
            # WS-85 R1 (검증 B2·B3): 게이트가 판정한 문서·노드를 실제 입력에 묶는다(판정 시작 때 문서를 잡는다).
            await self._gate_fence_begin(action, params)
            try:
                blocked = await self._check_hitl(action, params, approval_id=approval_id)
                if blocked is not None:
                    await self._drop_approval_pin()
                    return blocked
                return await self._run_gated_action(name, arguments, action, params)
            finally:
                self._gate_fence_end()

    async def _undeclared_refusal(self, name: str, arguments: Dict[str, Any],
                                  capture: Dict[str, Any]) -> Optional[ActionResult]:
        """WS-95b(#278) 선언 밖 키 거부 — 준비 부작용 없는 검증(브라우저 시작·작업 공간 탭·창 관문/전환·이동 없음).

        계약 모델은 모르는 키를 조용히 버린다 — 오타·옛 이름(scroll amount 등)이 기본값으로 실행되지 않게 거부한다(고정
        문장 + 허용 키, 이름 반향은 ^[a-z_]{1,32}$ 만). 서버 경계 키(approval_id·to_main·workspace)는 선언 키로 친다.
        R1(검증 B1): 선언 밖 키가 있으면 기존 순서 그대로 — 조작권(사람)·확인 코드 캡처 거부 > 계약 입력 검증 오류(ws39
        '입력 검증 실패') > 선언 밖 거부 — 를 준비 **앞**에서 끝낸다(인계 통로 폴링은 이미 열린 통로일 때만, 브라우저를
        띄우지 않는다). 선언 밖 키가 없으면 None — 모든 검사는 기존 자리(_call_tool)에서 그대로 한다.
        """
        action = action_from_tool(name)
        if action is None:
            return None
        params: Dict[str, Any] = dict(arguments or {})
        params.pop("approval_id", None)
        extra = undeclared_keys(name, list(params))
        if not extra:
            return None
        refused = await self._refuse_before_validation(action, params, capture)
        if refused is not None:
            return refused
        checked = self._validated_params(action, params)
        if isinstance(checked, ActionResult):
            return checked
        return self._error_result(action, ErrorCode.FEATURE_NOT_IMPLEMENTED,
                                  undeclared_args_message(extra, declared_args(name) or ()))

    async def _refuse_before_validation(self, action: ActionType, params: Dict[str, Any],
                                        capture: Dict[str, Any]) -> Optional[ActionResult]:
        """조작권(사람)·확인 코드 표시 중 화면 캡처 거부. 통과한 스크린샷은 캡처로 등록한다."""
        # WS-29: 사람이 조작권을 가진 동안(또는 비밀 입력 요청 중) 에이전트 액션 거부.
        if self.hub.opened:
            await self._poll_handoff()
        refused = self._control_refusal(action, params)
        if refused is not None:
            return refused
        if action is ActionType.TAKE_SCREENSHOT:
            if self._pixels_blocked():
                # WS-29 R1: 사람용 확인 코드가 창 오버레이에 떠 있다(또는 띄울 예정). headed 창에서는
                # 오버레이가 스크린샷에 찍히므로(실측) 그동안 화면 픽셀(일반·전체·SoM)을 주지 않는다.
                return self._pixels_refused(action)
            # WS-29 R2: 이 캡처를 등록한다(검사와 등록 사이에 await 없음). 코드 표시는 등록된 캡처가
            # 끝나길 기다리고, call_tool 은 반환 직전 세대 번호로 캡처 도중 오버레이가 켜졌는지 본다.
            self._captures_inflight += 1
            capture["gen"] = self._pixel_gen
        return None

    def _control_refusal(self, action: ActionType, params: Dict[str, Any]) -> Optional[ActionResult]:
        """사람이 조작권을 가진 동안(또는 비밀 입력 요청 중) 에이전트 액션 거부 결과. 막지 않으면 None."""
        control = self.hub.control_blocks(action, params)
        if control is None:
            return None
        if self._recipes is not None:
            self._recipes.reset("human_control")
        what = "관찰을 포함한 모든 액션" if control["secret_wanted"] else "조작 액션"
        data: Dict[str, Any] = {"control": control}
        view = self._handoff_view(self._live_activity_sync())  # WS-77 B7: 만료 시각·사용자 안내 고정 문구
        if view is not None:
            data["human_handoff"] = view
        return self._error_result(
            action,
            ErrorCode.HITL_UNATTENDED_BLOCKED,
            f"사람이 브라우저를 다루는 중이라 {what}을 거부했습니다({control['reason']}). "
            "browser_control_wait 로 반납을 기다린 뒤 다시 관찰하세요.",
            data=data,
        )

    def _validated_params(self, action: ActionType, params: Dict[str, Any]) -> Any:
        """계약 입력 검증 + 디스패처 키 정규화. 반환: 검증된 params(dict) 또는 실패 ActionResult."""
        # 입력 검증: 계약 모델로 파싱해 잘못된 인자를 조기 차단한다.
        model = ACTION_INPUT_MAP.get(action)
        to_main = False
        if action is ActionType.SWITCH_FRAME and "to_main" in params:
            # WS-30 추가 B: 디스패처의 메인 복귀(to_main)는 계약(동결)에 없는 키라 검증에서
            # 버려지고 '정확히 하나' 검증에 걸려 MCP 로는 복귀할 수 없었다 — 경계 특례.
            to_main = bool(params.pop("to_main"))
            if to_main and any(params.get(k) for k in ("frame_selector", "shadow_root_selector")):
                return self._error_result(
                    action,
                    ErrorCode.FRAME_NOT_FOUND,
                    "to_main 과 frame_selector/shadow_root_selector 는 함께 지정할 수 없습니다.",
                )
        if to_main:
            params = {"to_main": True}
        elif model is not None:
            try:
                validated = model(**params)
                params = validated.model_dump(exclude_none=True)
            except Exception as exc:  # noqa: BLE001 - Pydantic ValidationError 등
                return self._error_result(
                    action,
                    ErrorCode.ELEMENT_NOT_FOUND
                    if "element_id" in str(exc)
                    else ErrorCode.INVALID_URL,
                    f"입력 검증 실패: {exc}",
                )
        # WS-30 항목 2: 계약 키(trigger_element_id 등)를 디스패처 키로 — 게이트도 같은 키를 본다.
        from actions.dispatcher import normalize_action_params

        return normalize_action_params(action, params)

    def _note_saved_pages(self, action: Optional[ActionType], arguments: Dict[str, Any], result: ActionResult) -> None:
        """WS-61: 외부 navigate/observe 결과마다(성공·거부 무관) uses pending 초기화·소비 + 관찰 후보 부착.

        uses 는 navigate 1회당 첫 observe 에서 최대 +1. 헤드리스 재시도의 내부 호출(_retry_recipe_boundary)은 건너뛴다
        — 바깥 navigate 의 최종 결과(재시도 결과 포함)로 한 번만 판정한다.
        """
        from interface.server_batch import batch_internal

        saved = getattr(self, "_saved_pages", None)
        if saved is None or self._retry_recipe_boundary.get() or batch_internal() is not None:
            # WS-73: 묶음(browser_batch)이 만든 내부 관찰은 uses 를 소비하지 않는다.
            return
        if action is ActionType.NAVIGATE:
            saved.note_navigate(dict(arguments or {}), result)
        elif action is ActionType.OBSERVE_PAGE:
            saved.observe(result)

    async def _run_gated_action(self, name: str, arguments: Dict[str, Any], action: ActionType,
                                params: Dict[str, Any]) -> ActionResult:
        """게이트를 통과한 액션 실행 → 신호 부착 → 헤드리스 재시도 → 레시피 기록."""
        # WS-38: 레시피 궤적 기록용 스냅숏(기록하는 동작만, 한 번의 evaluate).
        retry_boundary = action is ActionType.NAVIGATE and self._retry_recipe_boundary.get()
        prefetch = getattr(self._dispatcher, "prefetch_key_judge", None)
        if action is ActionType.PRESS_KEY and self._recipes is not None and callable(prefetch):
            # WS-78 R1 R3: 키 전 민감 판정을 바로 아래 기존 평가(레시피 기록 스냅숏)와 겹쳐 돌린다 — 추가 대기 없음.
            prefetch()
        recipe_pre = await self._recipes.pre(action, params) if self._recipes is not None and not retry_boundary else None
        # 누적 수로 이번 호출의 신규분을 센다(기록은 상한 deque 라 길이로는 못 센다, WS-29b R1).
        blocks_before = self._egress.blocked_total if self._egress is not None else 0
        upstream_before = self._egress.upstream_total if self._egress is not None else 0
        # WS-38 R1 NB-3: 클릭한 링크의 주소(실행 전 핸들) — 클릭으로 나간 이동의 차단을 알아보는 데 쓴다.
        target_href = self._handle_href(params)
        # WS-83(B2): 이 호출의 탭(호출 전 최상위 Page) — 차단 기록 귀속 후보(호출 뒤 탭·연 팝업과 함께).
        self._call_state()["call_top_before"] = self._call_top_page()
        # WS-83(B1): wait_until=commit 은 '커밋 즉시 반환' 의미라 뒤이은 스크립트 이동을 기다리지 않는다(동기 확인만).
        self._call_state()["client_nav_watch"] = (self._watch_client_navigation(action)
                                                  if params.get("wait_until") != "commit" else None)
        used, self._used_approval = self._used_approval, None
        # WS-56: 정책·elicitation 으로 연 호출도 승인한 그 요소만 — 치유 끔, 결과에 via·outcome.
        via, self._approval_via = self._approval_via, None
        # WS-58 R1 B2: 입력 대상 문서(활성 frame)의 주소를 실행 전에 잡는다 — 디스패처가 비밀 치환을 허용한 문서.
        input_url = (self._agent_input_url() if action is ActionType.TYPE_TEXT and hasattr(self, "_agent_input_url")
                     else "")
        # WS-78 R1 R3: 일반 칸 press_key 의 키 뒤 확인(디스패처가 맡긴 Task)은 아래 기존 차단 판정과 겹쳐 돌린다 —
        # 레시피 기록(last_key_sensitive)·크기 맞춤(가림) 전에 끝난다.
        from actions.dispatcher import KEY_AFTER_DEFER

        key_after: List[Any] = []
        defer_token = KEY_AFTER_DEFER.set(key_after) if action is ActionType.PRESS_KEY else None
        try:
            # WS-91: 앞 호출의 Enter 마감이 이번 호출의 차단 판정을 자르지 않게(디스패치가 일어나지 않는 출구 포함).
            self._dispatcher.last_input_deadline = None
            # WS-97 B/02: 앞 click 의 늦은 효과 꼬리 상한도 이번 호출에 남지 않게(디스패치가 일어나지 않는 출구 포함).
            self._dispatcher.last_late_deadline = None
        except Exception:  # noqa: BLE001 — 가짜 디스패처
            pass
        try:
            result, remembered = await self._dispatch_with_approval(action, params, used, heal_off=via is not None)
        finally:
            if defer_token is not None:
                KEY_AFTER_DEFER.reset(defer_token)
            drop = getattr(self._dispatcher, "drop_key_prefetch", None)
            if action is ActionType.PRESS_KEY and callable(drop):
                drop()  # 쓰이지 않은 미리 판정(디스패치가 키까지 가지 않음)은 버린다
        try:
            return await self._finish_gated_action(name, arguments, action, params, result, remembered, key_after,
                                                   recipe_pre, retry_boundary, blocks_before, upstream_before,
                                                   target_href, used, via, input_url)
        finally:
            self._unwatch_client_navigation(self._call_state().pop("client_nav_watch", None))  # 예외 출구(WS-83)
            if key_after:
                await asyncio.gather(*key_after, return_exceptions=True)  # 이른 예외 출구에서도 확인을 마친다

    async def _finish_gated_action(self, name: str, arguments: Dict[str, Any], action: ActionType,
                                   params: Dict[str, Any], result: ActionResult, remembered: Any,
                                   key_after: List[Any], recipe_pre: Any, retry_boundary: bool, blocks_before: int,
                                   upstream_before: int, target_href: Any, used: Any, via: Any,
                                   input_url: str) -> ActionResult:
        """_run_gated_action 의 디스패치 뒤 부분(신호 부착 → 헤드리스 재시도 → 레시피 기록)."""
        if (action is ActionType.TYPE_TEXT and result.success and result.data.get("secret_resolved") is True
                and hasattr(self, "_record_login")):
            # WS-58: 자격증명 채우기(디스패처가 키를 값으로 치환해 입력함)는 도구가 아는 로그인 사건.
            from browser.login_ledger import SOURCE_LOGIN_FLOW

            self._record_login(input_url or self._agent_input_url() or self._agent_page_url(), SOURCE_LOGIN_FLOW)
        if used is not None:
            self._attach_approval_outcome(used, result)
        elif via is not None:
            self._attach_via_outcome(via, result)
        notice, self._tab_closed_notice = self._tab_closed_notice, None
        if result.data.get("tab_closed") is not None:
            ctx = getattr(self._dispatcher, "ctx", None)
            page = getattr(self, "_page", None)
            from actions.dispatcher import _page_closed

            if ctx is not None and (page is None or _page_closed(page)):
                self._page, self._cdp = ctx.page, ctx.cdp  # 호출 중 복구(디스패처) — 서버 핸들도 살아 있는 탭으로
        if notice is not None and "tab_closed" not in result.data:
            # WS-83(B4 iii): 이번 호출 직전 복구 — 닫힌 활성 탭에서 옮긴 사실을 한 번 알린다(탭 id 만).
            from actions.dispatcher import TAB_CLOSED_HINT

            result.data["tab_closed"] = notice
            hint = str(result.data.get("hint") or "")
            if TAB_CLOSED_HINT not in hint:
                result.data["hint"] = (hint + " " + TAB_CLOSED_HINT).strip()
        await self._await_blocked_document(action, blocks_before, self._call_state().pop("client_nav_watch", None),
                                           result.success, params.get("url"))
        await self._await_popup_block(action, blocks_before, target_href)
        await self._await_relation_block(action, blocks_before, result)
        result = self._attach_egress_block(action, params, result, blocks_before, target_href=target_href,
                                           call_pages=self._call_pages(result))
        result = self._attach_upstream_failure(action, params, result, upstream_before)
        result = self._relation_error_failure(action, result, upstream_before)
        from actions.dispatcher import CALL_OWNER

        owner = CALL_OWNER.get()
        if (owner is not None and "create" in owner and action is ActionType.TAB_CONTROL and not result.success
                and result.error_code is ErrorCode.NAVIGATE_TIMEOUT):
            # WS-98 (#172): 새 탭에서 판정한 귀속 프록시 실패 — 그 판정을 유지한 채 이 호출이 만든 탭을 되돌린다(직렬화 안).
            rollback = getattr(self._dispatcher, "rollback_create", None)
            if callable(rollback):
                result = await rollback(result)
        if self._pending_gate_basis is not None:
            result.data.setdefault("gate_basis", self._pending_gate_basis)
            self._pending_gate_basis = None
        if action in CHALLENGE_CHECK_ACTIONS and "document" not in result.data:
            if key_after:
                pending, key_after[:] = list(key_after), []
                await asyncio.gather(self._attach_challenge(result), *pending)
            else:
                await self._attach_challenge(result)
        if key_after:
            pending, key_after[:] = list(key_after), []
            await asyncio.gather(*pending)
        if action is ActionType.PRESS_KEY:
            take = getattr(self._dispatcher, "take_after_enter", None)
            after_enter = take() if callable(take) else None
            if isinstance(after_enter, dict) and "after_enter" not in result.data:
                # WS-91 (#246): 미룬 키 뒤 확인(press_key Enter)이 정한 Enter 뒤 상태 — 고정 어휘·숫자만.
                result.data["after_enter"] = dict(after_enter)
        # WS-98 R1 (G1): nav_settle=False type_text Enter 는 여기까지가 기존 실패 계열(E_TIMEOUT)이 걸리는 구간 — 그 안에서 본
        # 귀속 프록시 실패(서버 꼬리가 먼저 봤든 지금 보든)는 새 E_NAVIGATE_TIMEOUT 이 아니라 enter_tail_final 의 기존 모양으로.
        window = owner is not None and self._ws98_enter_tail_window(action)
        if window and result.success:
            result = self._attach_upstream_failure(action, params, result, upstream_before)  # 구간 안: egress 만 싣는다
        forced = owner.get("tail_upstream") if window and owner is not None else None
        final = getattr(self._dispatcher, "enter_tail_final", None)
        if callable(final):
            # WS-91 R1 B2 (#253): 반환 직전 동기 확인 — 이 뒤로 이벤트를 받는 await 가 없다(레시피 기록·응답 가림은 동기).
            # 서버 꼬리(차단 판정 등) 중 Enter 이동이 실패·오류 문서였으면 기준 실패 계열, egress 판정은 기존 그대로 다시.
            checked = final(result, force=True) if forced is not None and result.success else final(result)
            if checked is not result and isinstance(checked, ActionResult):
                result = self._attach_egress_block(action, params, checked, blocks_before, target_href=target_href,
                                                   call_pages=self._call_pages(checked))
        if owner is not None:
            owner["tail_done"] = True  # 이 뒤(바깥 꼬리 포함)의 새 판정은 기준이 성공으로 내던 결과에만
            if forced is not None and result.success:
                # 기존 모양으로 바꾸지 못했다(리스너·기대값 없음) — 거짓 성공 대신 새 판정 모양 그대로.
                result = self._attach_nav_failure(action, params,
                                                  self._ws98_upstream_failed(action, forced[0], forced[1]))
        if owner is not None and owner.get("watch") is not None:
            # WS-98 (#257): 이 호출의 Enter — 오류 문서·문서 요청 실패면 기존 navigate 실패 모양(이미 실패한 결과는 그대로).
            # public return 직전에 한 번 더 본다(그때 쓸 귀속 판정 입력·승인 결과 갱신 정보를 남긴다).
            owner["upstream"] = (params, upstream_before)
            owner["egress_before"] = (blocks_before, target_href)
            owner["approval_used"] = (used, via)
            result = self._enter_error_recheck(action, params, result, owner, blocks_before, target_href)
        self._attach_remembered_identity(remembered, result)
        if action is ActionType.NAVIGATE and "document" not in result.data:
            retried = await self._retry_headless_navigation(name, arguments, params, result)
            if retried is not None:
                result = retried  # original pre-snapshot + final result form one recipe boundary
        if self._recipes is not None and not retry_boundary:
            # WS-38: 성공 + 사후 확인 통과만 궤적에(승인 재생·실패·치유는 끊음), 관찰에는 후보.
            if action is ActionType.NAVIGATE and result.data.get("challenge") is not None:
                self._recipes.reset("navigation_blocked")
            elif result.data.get("tab_closed") is not None or result.data.get("tabs_changed"):
                # WS-83: 효과가 이 탭 밖(닫힘·opener 관계 탭 이동)이라 재생 사후 확인이 볼 수 없다 — 궤적을 끊는다.
                self._recipes.reset("tab_changed")
            elif owner is not None and (owner.get("watch") is not None or owner.get("nav") is not None):
                # WS-98 (#257·#259): Enter·navigate 의 성공 기록은 public return 직전 최종 판정 뒤에만 확정한다(_public_final).
                # R1: 자리는 지금(직렬화 안 — 실행 순서) 받는다. 뒤 호출의 기록·끊기는 이 자리가 채워질 때까지 그 순서로 선다.
                slot = self._recipes.reserve_post(action, params, recipe_pre, used is not None or via is not None)
                if slot is not None:
                    stale = owner.get("recipe_post")
                    if stale is not None:
                        stale[0].settle_post(stale[1], None)  # 같은 호출의 앞 자리(있을 수 없음) — 줄이 막히지 않게 제외
                    owner["recipe_post"] = (self._recipes, slot, list(result.data))
            else:
                self._recipes.post(action, params, recipe_pre, result, used is not None or via is not None)
            from interface.server_batch import batch_internal

            if action is ActionType.OBSERVE_PAGE and batch_internal() is None:
                await self._recipes.observe(result)  # WS-73: 묶음 내부 관찰은 레시피 후보를 계산하지 않는다
        # (WS-61 uses·관찰 후보는 _route_tool_call 의 _note_saved_pages — 조기 반환 경로까지 덮는다.)
        # (WS-36: 크기 상한은 call_tool 에서 — 주입 신호를 붙인 뒤 자른다.)
        return result

    async def _dispatch_with_approval(self, action: ActionType, params: Dict[str, Any],
                                      used: Optional[str], heal_off: bool = False) -> tuple:
        """디스패처 실행(승인 증표·정책·elicitation 호출이면 치유 끔). 반환: (결과, 기억된 이름 재시도 시도 또는 None)."""
        no_heal = used is not None or heal_off
        # NB-1: 승인한 그 요소만 — 자가 치유(유사 이름 대체)를 이 호출 동안 끈다. WS-56 R1 B2: 호출 문맥 단위
        # (heal_disabled_scope) — 같은 디스패처의 다른 동시 호출이 끝나며 이 호출의 금지를 풀지 않는다.
        # B1: 사람 승인 때 잡은 그 노드에만 동작(pinned_scope) — 같은 css 의 새 노드로 바뀌면 디스패처가 거부.
        heal_guard = self._heal_guard(no_heal)
        pin = self._approval_pin if no_heal else None
        pin_guard = self._pin_guard(pin)
        try:
            with heal_guard, pin_guard:
                scope = self._navigation_scope.get()
                remembered = (await scope.enter_async_context(self._present_remembered_navigation(action, params))
                              if scope is not None else None)
                result = await self._pdf.dispatch(self._dispatcher, action, params, self._egress,
                                                 self._egress_proxy, self._robots, self.max_result_chars)
        except BaseException:
            if used is not None:
                self.hub.set_outcome(used, "outcome_unknown")
            raise
        finally:
            await self._drop_approval_pin()
        return result, remembered

    def _heal_guard(self, on: bool) -> Any:
        """승인 호출 동안 자가 치유 끄기(호출 문맥 단위, WS-57 R1 R2 와 같은 모양). 디스패처가 scope 를 모르면 예전 방식."""
        import contextlib

        disp = self._dispatcher
        if not on or disp is None:
            return contextlib.nullcontext()
        scope = getattr(disp, "heal_disabled_scope", None)
        if callable(scope):
            return scope()

        @contextlib.contextmanager
        def legacy() -> Any:
            disp.heal_disabled = True
            try:
                yield
            finally:
                disp.heal_disabled = False

        return legacy()

    def _pin_guard(self, pin: Any) -> Any:
        """승인 때 잡은 노드로 디스패처 실행을 묶는다(WS-56 R1 B1). 잡은 노드가 없거나 디스패처가 모르면 그대로."""
        import contextlib

        scope = getattr(self._dispatcher, "pinned_scope", None)
        if pin is None or not callable(scope):
            return contextlib.nullcontext()
        return scope(pin)

    # -- WS-98: 거짓 성공 최종 판정 ------------------------------------------------------

    def _enter_error_recheck(self, action: ActionType, params: Dict[str, Any], result: ActionResult,
                             owner: Dict[str, Any], blocks_before: int, target_href: Any) -> ActionResult:
        """WS-98 (#257): 이 호출이 소유한 Enter 리스너로 성공 결과를 동기 재판정 — 바뀌면 egress 판정(기존 enter_tail_final 과
        같은 순서)을 다시 하고 승인 증표·정책 결과(outcome)를 지금 결과로 갱신한다."""
        final = getattr(self._dispatcher, "enter_error_final", None)
        watch = owner.get("watch")
        if not callable(final) or watch is None or not result.success:
            return result
        checked = final(result, watch)
        if checked is result:
            return result
        checked = self._attach_egress_block(action, params, checked, blocks_before, target_href=target_href,
                                            call_pages=self._call_pages(checked))
        self._reattach_outcome(owner, checked)
        return checked

    def _reattach_outcome(self, owner: Dict[str, Any], result: ActionResult) -> None:
        """WS-98: 결과가 성공→실패로 바뀌었다 — 승인 증표·정책 실행 결과(outcome)도 지금 결과로(이미 붙인 succeeded 를 덮는다)."""
        used, via = owner.get("approval_used") or (None, None)
        if used is not None:
            self._attach_approval_outcome(used, result)
        elif via is not None:
            self._attach_via_outcome(via, result)

    def _public_final(self, action: Optional[ActionType], result: ActionResult, owner: Dict[str, Any]) -> ActionResult:
        """WS-98 (#257·#259): public return 직전 **동기** 최종 판정(이 뒤로 await 없음) + 미룬 레시피 기록 확정.

        * Enter: 이 호출의 리스너로 오류 문서·문서 요청 실패, 그리고 귀속 프록시 502(navigate 와 같은 판정)를 다시 본다.
        * navigate: 그 요청의 대상 탭 최종 주소가 요청하지 않은 about:blank 면 기존 이동 실패 모양.
        * 미룬 레시피 기록은 최종 결과로(실패면 기존처럼 궤적을 끊는다). 기록이 붙이는 키(recipe_saved)는 원래 자리(서버 꼬리가
          붙인 키 앞)로 — 판정이 바뀌지 않은 응답은 기존과 같은 바이트다.
        """
        if action is None or not owner:
            return result
        if owner.get("watch") is not None and result.success:
            upstream = owner.get("upstream")
            blocks_before, target_href = owner.get("egress_before") or (0, None)
            result = self._enter_error_recheck(action, upstream[0] if upstream else {}, result, owner, blocks_before,
                                               target_href)
            if result.success and upstream is not None:
                checked = self._attach_upstream_failure(action, upstream[0], result, upstream[1])
                if checked is not result:
                    self._reattach_outcome(owner, checked)
                result = checked
        nav = owner.get("nav")
        if nav is not None and action is ActionType.NAVIGATE and result.success:
            final = getattr(self._dispatcher, "unrequested_blank_final", None)
            if callable(final):
                checked = final(result, nav[0], nav[1])
                if checked is not result:
                    checked = self._attach_nav_failure(action, {"url": nav[0]}, checked)
                    self._reattach_outcome(owner, checked)
                result = checked
        post = owner.pop("recipe_post", None)
        if post is not None:
            recipes, slot, keys_at_post = post
            data = result.data if isinstance(result.data, dict) else {}
            outer_keys = [k for k in data if k not in keys_at_post]
            recipes.settle_post(slot, result)  # R1: 실행 순서 자리에 최종 결과로(앞 자리가 남았으면 그 뒤에 순서대로)
            data = result.data if isinstance(result.data, dict) else {}
            added = [k for k in data if k not in keys_at_post and k not in outer_keys]
            if added and outer_keys:
                result.data = {**{k: v for k, v in data.items() if k not in added and k not in outer_keys},
                               **{k: data[k] for k in added}, **{k: data[k] for k in outer_keys}}
        return result

    def _error_result(
        self,
        action: ActionType,
        code: ErrorCode,
        message: str,
        data: Optional[Dict[str, Any]] = None,
    ) -> ActionResult:
        return ActionResult(
            success=False,
            action=action,
            current_url=self._page.url if self._page else "",
            snapshot_epoch=self._engine.epoch if self._engine else 0,
            # 유일한 탭이 닫히면 활성 탭이 None 이다(R3 NB-2) — 계약은 str.
            tab_id=(self._core.active_tab_id if self._core else "") or "",
            healed=False,
            reobserve_required=False,
            retry_safe=True,
            error_code=code,
            error_message=message,
            data=data or {},
        )
