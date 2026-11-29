"""Playwright CDP 코어 및 BrowserContext 풀 (PRD §5.2, §3.4).

`contracts.BrowserCoreProtocol` 구현체.

책임:
* 프로파일별 독립 `BrowserContext` 격리 (세션/쿠키 유출 차단)
* 탭 수명주기 관리 및 탭별 태스크 격리
* 리소스 상한 강제 (탭 10개 / 컨텍스트 5개)
* 암호화된 `storageState` 주입 및 회수
* Direct CDP 세션 제공

동시성 주의: Playwright API는 스레드 안전하지 않다. 본 코어는 단일
asyncio 이벤트 루프 내에서만 사용해야 하며, 컨텍스트별 `asyncio.Lock`으로
동일 컨텍스트에 대한 동시 조작을 직렬화한다.
"""

from __future__ import annotations

import asyncio
import logging
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, List, Optional

from contracts import ErrorCode, thresholds

from browser.session_store import SessionStore
from browser.workspace import DEFAULT_WORKSPACE, PENDING_WORKSPACE, current_workspace

logger = logging.getLogger(__name__)

#: WS-97 (#293): 브라우저 언어(navigator.language·Intl·Accept-Language) 기본값. 사용자의 실제 언어라 위장이 아니다
#: (UA·webdriver 불변). serve/run --locale 로 바꾸고, none 이면 덮어쓰지 않는다(Chromium 기본 en-US, 머리 없음).
DEFAULT_LOCALE = "ko-KR"
#: BCP 47 꼴(언어 2~3자 + 선택 하위 태그 2~8자) — 머리 주입·명령줄 혼동을 막는 좁은 형식 검사.
_LOCALE_RE = re.compile(r"^[A-Za-z]{2,3}(?:-[A-Za-z0-9]{2,8}){0,3}$")


def parse_locale(raw: Any) -> Optional[str]:
    """--locale 값 검사: BCP 47 꼴이면 그 문자열, 'none'(대소문자 무시)이면 None, 그 밖은 ValueError."""
    if raw is None:
        return None
    text = str(raw)
    if text.lower() == "none":
        return None
    if not _LOCALE_RE.fullmatch(text):
        raise ValueError(f"locale 형식이 아닙니다(BCP 47 예: ko-KR, en-US, 또는 none): {text!r}")
    return text


class BrowserCoreError(RuntimeError):
    """브라우저 코어 처리 실패. 표준 에러 코드를 동반한다."""

    def __init__(self, code: ErrorCode, message: str) -> None:
        super().__init__(message)
        self.code = code


@dataclass
class ManagedTab:
    """코어가 추적하는 단일 탭."""

    tab_id: str
    page: Any  # playwright.async_api.Page
    profile_name: str
    #: WS-57: 이 탭의 주인 작업 공간. 탭 목록·활성 탭·닫기는 주인 작업 공간 안에서만 보인다.
    workspace: str = DEFAULT_WORKSPACE
    #: WS-83(#162): 이 탭을 연 탭(popup 이벤트의 opener). 팝업이 스스로 닫히면 활성을 여기로 돌린다. opener 가 먼저
    #: 닫히면 그 opener 의 opener 로 이어 붙인다(사슬). 팝업이 아닌 탭은 None.
    opener_tab_id: Optional[str] = None


@dataclass
class ManagedContext:
    """프로파일 단위로 격리된 BrowserContext."""

    profile_name: str
    context: Any  # playwright.async_api.BrowserContext
    lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    tabs: Dict[str, ManagedTab] = field(default_factory=dict)


#: 브라우저 방식 (WS-27). serve --browser 와 같은 이름.
BROWSER_MODES = ("headless", "human", "user-chrome")

#: Playwright(1.62) 가 기본으로 주는 --disable-features 목록. Chromium 은 --disable-features 가 여러 번
#: 오면 **마지막 것만** 쓴다(실측: chrome://version 변형 명령줄) — 우리 값을 따로 주면 이 목록이 되살아나므로
#: 합쳐서 한 번만 준다. Playwright 를 올리면 tests/browser/test_ws34_r1_background_network.py 가 차이를 잡는다.
_PLAYWRIGHT_DISABLED_FEATURES = (
    "AvoidUnnecessaryBeforeUnloadCheckSync", "BoundaryEventDispatchTracksNodeRemoval",
    "DestroyProfileOnBrowserClose", "DialMediaRouteProvider", "GlobalMediaControls", "HttpsUpgrades",
    "LensOverlay", "MediaRouter", "PaintHolding", "ThirdPartyStoragePartitioning",
    "BlockOriginHeaderModificationOnRedirect", "Translate", "AutoDeElevate", "OptimizationHints",
    "msForceBrowserSignIn", "msEdgeUpdateLaunchServicesPreferredVersion",
)
#: WS-34 R1 NB-1: 창 있는 Chromium 이 시작 직후 보내는 배경 요청을 끄는 기능(트래픽 주석으로 확정).
_BACKGROUND_OFF_FEATURES = (
    "NetworkTimeServiceQuerying",  # network_time_component: clients2.google.com/time
    "PreconnectToSearch", "PreconnectToSearchDesktop",  # www.google.com 사전 연결
    # aim_eligibility_fetch: www.google.com/async/folae (AI 모드 자격 조회)
    "AimEligibilityService", "AimEnabled", "AimServerEligibility",
    "AimEligibilityServiceStartWithProfile",
)
#: 끌 기능 스위치가 없는 브라우저 내부 Google 엔드포인트는 닿지 않는 루프백 포트로 둔다(discard 9).
_DEAD_ENDPOINT = "127.0.0.1:9"


def background_network_off_args() -> List[str]:
    """브라우저 자체의 Google 배경 접속을 끄는 Chromium 실행 인자(WS-34 R1 NB-1).

    * 계정 일관성(Dice) 조정기 ListAccounts → --gaia-url 을 닿지 않는 루프백으로(브라우저 로그인 연동만
      꺼짐 — 웹 페이지의 Google 로그인은 일반 쿠키로 그대로 동작).
    * GCM checkin·MCS(android.clients.google.com·mtalk.google.com:5228) → GCM 엔드포인트를 루프백으로.
    * 네트워크 시각·검색 사전 연결·AI 모드 자격 조회 → 기능 끔.
    위장·자동화 숨김 성격의 인자는 없다(배경 네트워크만).
    """
    feats = ",".join(_PLAYWRIGHT_DISABLED_FEATURES + _BACKGROUND_OFF_FEATURES)
    return [
        f"--disable-features={feats}",
        f"--gaia-url=http://{_DEAD_ENDPOINT}",
        f"--gcm-checkin-url=http://{_DEAD_ENDPOINT}/checkin",
        f"--gcm-registration-url=http://{_DEAD_ENDPOINT}/register",
        f"--gcm-mcs-endpoint=https://{_DEAD_ENDPOINT}",
    ]


class BrowserCore:
    """Playwright 기반 브라우저 수명주기 관리자."""

    def __init__(
        self,
        *,
        headless: bool = True,
        session_store: Optional[SessionStore] = None,
        max_contexts: int = thresholds.MAX_ACTIVE_CONTEXTS,
        max_tabs: int = thresholds.MAX_TABS_PER_SESSION,
        viewport_width: int = thresholds.VIEWPORT_WIDTH,
        viewport_height: int = thresholds.VIEWPORT_HEIGHT,
        human_like: bool = False,
        browser_mode: str = "headless",
        chrome_profile: Optional[Path] = None,
        keep_open: bool = False,
        egress: Any = None,
        persistent_profile: Optional[Path] = None,
        locale: Optional[str] = DEFAULT_LOCALE,
    ) -> None:
        """
        locale (WS-97 #293): 모든 Playwright 컨텍스트(기본·영속·on-demand 다시 열기·human)에 같은 값을 준다.
        None 이면 넘기지 않는다(기존 headless 동작). user-chrome(connect_over_cdp)은 사용자 브라우저라 쓰지 않는다.

        persistent_profile (WS-32): 영속 프로필 폴더(serve --profile, browser.serve_profile).
        주면 chromium.launch 대신 launch_persistent_context(그 폴더) 로 연다 — 쿠키·로컬
        저장소·IndexedDB 가 폴더에 남아 다음 실행에서도 로그인이 유지된다. launch 인자(egress
        프록시·QUIC 끔·WebRTC 정책)와 context 옵션(viewport/locale)은 기존과 같은 것을 한 번에
        넘긴다. 컨텍스트는 1개(영속 컨텍스트 채택), 저장 세션 주입은 지원하지 않는다.
        open_persistent()/close_persistent() 로 같은 프로필을 닫고 다시 열 수 있다(WS-34 기반).
        user-chrome 과는 함께 쓸 수 없다(그 방식은 이미 전용 Chrome 프로필을 쓴다).

        egress (WS-29b): security.egress_runtime.EgressRuntime(시작된 것). 주면 브라우저를
        검증 프록시에 묶어 띄운다(Playwright Chromium: launch(proxy=, args=), user-chrome:
        Chrome 명령줄 인자). None 이면 기존 동작(프록시 없음).

        human_like=True 이면 사람이 쓰는 브라우저와 같은 기본값을 쓴다(위장 없음):
          - viewport 고정 대신 no_viewport (창 크기 = 실제 창, screen 위장 없음)
          - locale 은 human_like 와 무관하게 locale 인자 값(기본 ko-KR — Accept-Language·navigator.languages)
        UA 변경·navigator.webdriver 숨기기 같은 위장은 하지 않는다.
        headless 여부는 바꾸지 않는다 — 창 보이는 브라우저가 필요하면 호출자가
        headless=False 를 함께 줘야 한다.

        browser_mode (WS-27):
          - "headless": 기존 동작(headless/human_like 인자 그대로).
          - "human": headless=False + human_like=True (창 보임, 위장 없음).
          - "user-chrome": 설치된 Chrome 을 자동화 플래그 없이 전용 프로필
            (chrome_profile, 기본 user_chrome.DEFAULT_PROFILE_DIR)로 띄워
            connect_over_cdp 로 붙고, 그 기본 컨텍스트를 채택한다(쿠키·로그인 유지).
            컨텍스트는 1개만, 저장 세션 주입은 지원하지 않는다. keep_open=True 면
            close() 때 띄운 Chrome 을 남긴다.
        """
        if browser_mode not in BROWSER_MODES:
            raise ValueError(
                f"알 수 없는 브라우저 방식: {browser_mode!r} (가능: {', '.join(BROWSER_MODES)})"
            )
        if browser_mode == "human":
            headless, human_like = False, True
        if persistent_profile is not None and browser_mode == "user-chrome":
            raise ValueError(
                "영속 프로필(--profile)은 user-chrome 방식과 함께 쓸 수 없습니다 — user-chrome 은 "
                "이미 전용 Chrome 프로필(--chrome-profile)을 씁니다."
            )
        self.locale = parse_locale(locale)
        self.persistent_profile = Path(persistent_profile) if persistent_profile else None
        self.browser_mode = browser_mode
        self.chrome_profile = chrome_profile
        self.keep_open = keep_open
        self.egress = egress
        self.headless = headless
        self.human_like = human_like
        self.session_store = session_store or SessionStore()
        self.max_contexts = max_contexts
        self.max_tabs = max_tabs
        self.viewport = {"width": viewport_width, "height": viewport_height}

        self._playwright: Any = None
        self._browser: Any = None
        self._contexts: Dict[str, ManagedContext] = {}
        self._tab_index: Dict[str, ManagedTab] = {}
        #: WS-57: 작업 공간 → 활성 탭 id. `_active_tab_id` 는 현재 작업 공간(ContextVar)의 값이다.
        self._active_by_ws: Dict[str, Optional[str]] = {}
        self._tab_counter = 0
        #: WS-57 R1(R4): new_tab 이 새 페이지를 기다리는 중인 수 — 그 사이 context 'page' 이벤트로 먼저 들어온 탭은
        #: 아직 주인이 정해지지 않은 탭(PENDING_WORKSPACE, 어느 작업 공간 목록에도 안 보임)이고 new_tab(부른 쪽)·
        #: opener 의 'popup' 이벤트(연 탭의 주인)가 주인을 정한다 — 남의 새 탭이 잠깐 기본 작업 공간 탭으로 세지 않게.
        self._creating_tabs = 0
        #: user-chrome: 우리가 띄운 Chrome(UserChrome)과 아직 탭으로 채택하지 않은 첫 페이지
        self._user_chrome: Any = None
        self._adoptable_page: Any = None
        #: 영속 프로필 모드(WS-32): launch_persistent_context 가 돌려준 컨텍스트
        self._persistent: Any = None
        #: WS-50: 열어 둔 영속 컨텍스트가 밖에서 닫혔다(브라우저 종료·마지막 탭 닫힘·프로세스 죽음).
        self._persistent_closed = False
        #: WS-50: 관리 탭이 0개가 된 마지막 원인이 close_tab(=부르는 쪽, 에이전트)이었다. 다른 경로로
        #: 탭이 사라지거나(사람·사이트 JS) 새 탭이 등록되면 False — 시간 창이 아닌 결정적 표시.
        self._emptied_by_close_tab = False
        #: WS-77 B1: 관리 탭에서 뺀 페이지(서버가 띄운 사람용 제어 창) — 어느 탭 목록·상한·창 감시에도 넣지 않는다.
        #: 페이지 동일성으로 판정한다(targetId 로 찾은 그 페이지만 — 같은 순간 생긴 남의 팝업은 그대로 탭이 된다).
        self._excluded_pages: List[Any] = []

    @property
    def is_user_chrome(self) -> bool:
        return self.browser_mode == "user-chrome"

    @property
    def is_persistent(self) -> bool:
        return self.persistent_profile is not None

    # -- 수명주기 -----------------------------------------------------------

    async def start(self) -> "BrowserCore":
        if self.is_user_chrome:
            return await self._start_user_chrome()

        from playwright.async_api import async_playwright

        self._playwright = await async_playwright().start()
        if self.is_persistent:
            try:
                await self.open_persistent()
            except BaseException:
                await self._playwright.stop()
                self._playwright = None
                raise
            return self
        self._browser = await self._playwright.chromium.launch(**self._launch_kwargs())
        return self

    def _launch_kwargs(self) -> Dict[str, Any]:
        """chromium.launch / launch_persistent_context 공통 실행 인자(headless + egress, 영속이면 배경 접속 끔)."""
        launch_kw: Dict[str, Any] = {"headless": self.headless}
        if self.egress is not None:
            launch_kw.update(self.egress.launch_kwargs())
        if self.is_persistent:
            # R1 NB-1: 영속 프로필(일반 프로필로 열림 — 계정 조정기·GCM 이 돎)로 띄우는 모든 경로
            # (on-demand headless·창, human --profile, headless --profile)에 공통.
            launch_kw["args"] = list(launch_kw.get("args") or []) + background_network_off_args()
        return launch_kw

    async def open_persistent(self, *, headless: Optional[bool] = None) -> Any:
        """영속 프로필 폴더로 브라우저+컨텍스트를 연다 — 다시 열 수 있는 단위(WS-32/WS-34).

        headless 를 주면 그 값으로 바꿔 연다(같은 프로필을 headless ↔ 창 있는 브라우저로).
        launch 인자(egress 프록시·플래그)와 context 옵션을 기존 launch+new_context 경로와 같게
        넘긴다. 컨텍스트 채택·route·이벤트 연결은 new_context(profile) 가 한다(부르는 쪽 몫).
        """
        if not self.is_persistent:
            raise RuntimeError("영속 프로필 모드가 아닙니다(persistent_profile 없음).")
        if self._persistent is not None:
            raise RuntimeError("영속 컨텍스트가 이미 열려 있습니다 — close_persistent() 먼저.")
        if self._playwright is None:
            raise RuntimeError("playwright 가 시작되지 않았습니다 — start() 먼저.")
        if headless is not None:
            self.headless = bool(headless)
        kw = self._launch_kwargs()
        kw.update(self._context_options())
        try:
            ctx = await self._playwright.chromium.launch_persistent_context(
                str(self.persistent_profile), **kw
            )
        except Exception as exc:  # noqa: BLE001
            from browser.serve_profile import safe_reason

            # R1 NB-3: Playwright 오류에는 실행 명령(--user-data-dir=<프로필 경로>)이 담긴다 —
            # 예외 종류·첫 줄만, 경로는 지운다(원 예외 연쇄도 끊는다: traceback 로 새지 않게).
            raise BrowserCoreError(
                ErrorCode.PAGE_CRASHED,
                f"영속 프로필 브라우저를 열지 못했습니다: {safe_reason(exc)}",
            ) from None
        self._persistent = ctx
        self._persistent_closed = False
        self._emptied_by_close_tab = False
        on = getattr(ctx, "on", None)
        if callable(on):
            def _closed(*_a: Any) -> None:
                if self._persistent is ctx:
                    self._persistent_closed = True

            on("close", _closed)
        return self._persistent

    @property
    def persistent_closed(self) -> bool:
        """WS-50: 열어 둔 영속 컨텍스트가 밖에서 닫혔는가(close_persistent 로 닫은 것은 아님)."""
        return self._persistent is not None and self._persistent_closed

    @property
    def tabs_emptied_by_close_tab(self) -> bool:
        """WS-50: 지금 관리 탭이 0개이고, 그렇게 만든 마지막 제거가 close_tab 이었는가."""
        return self._emptied_by_close_tab and not self._tab_index

    async def close_persistent(self) -> None:
        """영속 컨텍스트(=브라우저)를 닫는다. 쿠키를 디스크에 남기려면 닫아야 한다.

        탭·컨텍스트 기록을 비운다. playwright 는 그대로 둔다(open_persistent 로 다시 열 수 있게).
        """
        ctx, self._persistent = self._persistent, None
        self._persistent_closed = False
        self._emptied_by_close_tab = False
        self._contexts.clear()
        self._tab_index.clear()
        self._active_by_ws.clear()
        self._adoptable_page = None
        self._excluded_pages.clear()
        if ctx is not None:
            try:
                await ctx.close()
            except Exception as exc:  # noqa: BLE001
                # 사람이 창의 마지막 탭을 닫으면 Chromium 이 영속 컨텍스트를 스스로 닫는다 — 그 직후의 close() 는
                # TargetClosedError. 목표(닫힘)는 이미 이뤘으므로 실패가 아니다(CI 실측: 창 X 뒤 headless 복귀가
                # state=failed 로 끝나던 경합). 그 밖의 오류는 그대로 올린다.
                if type(exc).__name__ != "TargetClosedError":
                    raise

    async def _start_user_chrome(self) -> "BrowserCore":
        """전용 프로필 Chrome 을 띄우고 CDP(127.0.0.1)로 붙는다.

        순서: 평소 프로필 가드 → Chrome 실행 → playwright 시작 → connect_over_cdp.
        가드에 걸리면 프로세스도 playwright 도 만들지 않는다. 실행 뒤 어느 단계든
        실패하면 띄운 Chrome 을 keep_open 과 무관하게 정리한다(고아 Chrome 방지).
        """
        from browser import user_chrome

        profile = self.chrome_profile or user_chrome.DEFAULT_PROFILE_DIR
        user_chrome._guard_profile(Path(profile))  # ValueError: 평소 프로필
        if self.egress is not None:
            uc = await user_chrome.launch_user_chrome(
                profile_dir=profile, extra_args=self.egress.chrome_args()
            )
        else:
            uc = await user_chrome.launch_user_chrome(profile_dir=profile)
        try:
            from playwright.async_api import async_playwright

            self._playwright = await async_playwright().start()
            self._browser = await self._playwright.chromium.connect_over_cdp(uc.endpoint)
        except BaseException:
            try:
                uc.close()
            finally:
                if self._playwright is not None:
                    try:
                        await self._playwright.stop()
                    except Exception:  # noqa: BLE001
                        logger.debug("playwright 정리 실패", exc_info=True)
                    self._playwright = None
                self._browser = None
            raise
        self._user_chrome = uc
        return self

    async def close(self) -> None:
        if self.is_persistent:
            try:
                await self.close_persistent()
            except Exception as exc:  # noqa: BLE001
                from browser.serve_profile import safe_reason

                # R1 NB-3: 예외 문자열에 프로필 경로가 들어 있을 수 있다 — 종류·짧은 이유만.
                logger.warning("영속 컨텍스트 종료 실패: %s", safe_reason(exc))
        for managed in list(self._contexts.values()):
            if self.is_user_chrome:
                # 채택한 기본 컨텍스트를 닫으면 Chrome 창이 통째로 사라진다 — 닫지 않는다.
                continue
            try:
                await managed.context.close()
            except Exception as exc:  # noqa: BLE001
                logger.debug("컨텍스트 종료 실패 (%s): %s", managed.profile_name, exc)
        self._contexts.clear()
        self._tab_index.clear()
        self._active_by_ws.clear()
        self._adoptable_page = None
        self._excluded_pages.clear()

        if self._browser:
            try:
                # connect_over_cdp 로 붙은 브라우저는 close() 가 연결만 끊는다.
                await self._browser.close()
            except Exception as exc:  # noqa: BLE001
                if not self.is_user_chrome:
                    raise
                logger.debug("CDP 연결 종료 실패: %s", exc)
            self._browser = None
        if self._playwright:
            await self._playwright.stop()
            self._playwright = None
        if self._user_chrome is not None:
            uc, self._user_chrome = self._user_chrome, None
            if not self.keep_open:
                uc.close()

    async def __aenter__(self) -> "BrowserCore":
        return await self.start()

    async def __aexit__(self, *exc) -> None:  # noqa: ANN002
        await self.close()

    # -- 컨텍스트 (BrowserCoreProtocol) --------------------------------------

    def _context_options(self) -> Dict[str, Any]:
        opts: Dict[str, Any] = {"no_viewport": True} if self.human_like else {"viewport": dict(self.viewport)}
        if self.locale is not None:
            # WS-97 (#293): human_like 와 무관하게 같은 값(기본·영속·on-demand 다시 열기 모두 이 함수를 거친다).
            opts.update({"locale": self.locale})
        return opts

    async def new_context(self, profile_name: str) -> Any:
        """프로파일 전용 격리 컨텍스트를 생성한다.

        동일 프로파일을 재요청하면 기존 컨텍스트를 반환한다(중복 생성 방지).
        """
        if self._browser is None and self._persistent is None:
            raise BrowserCoreError(
                ErrorCode.PAGE_CRASHED, "브라우저가 시작되지 않았습니다. start()를 먼저 호출하십시오."
            )

        existing = self._contexts.get(profile_name)
        if existing:
            return existing.context

        if self.is_user_chrome:
            return self._adopt_default_context(profile_name)
        if self.is_persistent:
            return self._adopt_default_context(profile_name, self._persistent)

        if len(self._contexts) >= self.max_contexts:
            raise BrowserCoreError(
                ErrorCode.TAB_LIMIT_EXCEEDED,
                f"활성 컨텍스트 상한({self.max_contexts})을 초과했습니다.",
            )

        context = await self._browser.new_context(**self._context_options())
        self._contexts[profile_name] = ManagedContext(
            profile_name=profile_name, context=context
        )
        self._watch_context_pages(profile_name, context)
        logger.debug("컨텍스트 생성: %s", profile_name)
        return context

    async def new_context_with_session(
        self, profile_name: str, passphrase: str
    ) -> Any:
        """저장된 암호화 storageState를 주입해 컨텍스트를 생성한다."""
        if self.is_persistent:
            raise BrowserCoreError(
                ErrorCode.FEATURE_NOT_IMPLEMENTED,
                "영속 프로필 방식은 저장 세션 주입을 지원하지 않습니다 — 프로필 폴더 자체가 "
                "세션 저장소입니다(한 번 로그인하면 유지됩니다).",
            )
        if self._browser is None:
            raise BrowserCoreError(ErrorCode.PAGE_CRASHED, "브라우저가 시작되지 않았습니다.")
        if self.is_user_chrome:
            raise BrowserCoreError(
                ErrorCode.FEATURE_NOT_IMPLEMENTED,
                "user-chrome 방식은 저장 세션 주입을 지원하지 않습니다 — 전용 Chrome 프로필 "
                "자체가 세션 저장소입니다(그 창에서 한 번 로그인하면 유지됩니다).",
            )
        if len(self._contexts) >= self.max_contexts:
            raise BrowserCoreError(
                ErrorCode.TAB_LIMIT_EXCEEDED,
                f"활성 컨텍스트 상한({self.max_contexts})을 초과했습니다.",
            )

        storage_state = self.session_store.load(profile_name, passphrase)
        context = await self._browser.new_context(
            **self._context_options(), storage_state=storage_state
        )
        self._contexts[profile_name] = ManagedContext(
            profile_name=profile_name, context=context
        )
        self._watch_context_pages(profile_name, context)
        return context

    def _adopt_default_context(self, profile_name: str, context: Any = None) -> Any:
        """user-chrome: 연결된 Chrome 의 기본 컨텍스트를 profile_name 으로 채택한다.

        새 incognito 컨텍스트를 만들면 전용 프로필의 쿠키·로그인을 못 쓴다 — 그래서
        browser.contexts[0] 을 쓴다. 한 Chrome 에 기본 컨텍스트는 하나라 컨텍스트도
        1개만 허용한다(두 번째 프로필 요청은 오류). 이미 열린 about:blank 페이지는
        첫 new_tab 이 새 탭 대신 채택한다(빈 탭이 창에 남지 않게).
        """
        kind = "영속 프로필" if context is not None else "user-chrome"
        if self._contexts:
            held = next(iter(self._contexts))
            raise BrowserCoreError(
                ErrorCode.TAB_LIMIT_EXCEEDED,
                f"{kind} 방식은 컨텍스트를 1개만 씁니다(사용 중: {held!r}, "
                f"요청: {profile_name!r}).",
            )
        if context is None:
            contexts = list(getattr(self._browser, "contexts", None) or [])
            if not contexts:
                raise BrowserCoreError(
                    ErrorCode.PAGE_CRASHED, "연결된 Chrome 에 기본 컨텍스트가 없습니다."
                )
            context = contexts[0]
        self._contexts[profile_name] = ManagedContext(
            profile_name=profile_name, context=context
        )
        self._watch_context_pages(profile_name, context)
        pages = list(getattr(context, "pages", None) or [])
        if len(pages) == 1 and getattr(pages[0], "url", "") == "about:blank":
            self._adoptable_page = pages[0]
        logger.debug("user-chrome 기본 컨텍스트 채택: %s", profile_name)
        return context

    def _take_adoptable_page(self) -> Any:
        page, self._adoptable_page = self._adoptable_page, None
        if page is None:
            return None
        is_closed = getattr(page, "is_closed", None)
        try:
            if callable(is_closed) and is_closed():
                return None
        except Exception:  # noqa: BLE001
            return None
        return page

    async def save_session(self, profile_name: str, passphrase: str) -> str:
        """현재 컨텍스트의 storageState를 암호화 저장한다."""
        managed = self._contexts.get(profile_name)
        if managed is None:
            raise BrowserCoreError(
                ErrorCode.TAB_NOT_FOUND, f"컨텍스트를 찾을 수 없습니다: {profile_name}"
            )
        state = await managed.context.storage_state()
        path = self.session_store.save(profile_name, state, passphrase)
        return str(path)

    # -- 탭 -----------------------------------------------------------------

    def _watch_context_pages(self, profile_name: str, context: Any) -> None:
        """컨텍스트에서 새로 생긴 페이지(팝업 포함)를 관리 탭으로 등록한다 (WS-26b).

        target=_blank·window.open 팝업은 코어를 거치지 않고 생겨 tabs() 에 없었다
        (검증 NB-3). context 'page' 이벤트는 new_page() 로 만든 페이지에도 오므로
        같은 페이지는 한 번만 등록한다(_register_page 가 페이지 동일성으로 확인).
        팝업은 활성 탭을 바꾸지 않는다 — 옮기는 것은 부르는 쪽(tab_control switch) 몫.
        """
        on = getattr(context, "on", None)
        if not callable(on):
            return

        def _on_page(page: Any) -> None:
            try:
                # WS-57: 이벤트 문맥의 작업 공간은 믿을 수 없다(Playwright 연결 태스크의 문맥) — 일단 기본 작업
                # 공간으로 두고, new_tab(부른 쪽)·opener 의 'popup' 이벤트(연 탭의 주인)가 바로잡는다.
                # WS-57 R1: new_tab 이 새 페이지를 기다리는 중이면 주인 미정(어느 작업 공간에도 안 보임)으로.
                owner = PENDING_WORKSPACE if self._creating_tabs else DEFAULT_WORKSPACE
                self._register_page(profile_name, page, popup=True, owner=owner)
            except Exception:  # noqa: BLE001 - 등록 실패로 브라우저 이벤트 처리를 막지 않는다
                logger.warning("새 페이지 탭 등록 실패", exc_info=True)

        on("page", _on_page)

    def _find_tab_by_page(self, page: Any) -> Optional[ManagedTab]:
        for tab in self._tab_index.values():
            if tab.page is page:
                return tab
        return None

    def _register_page(
        self, profile_name: str, page: Any, *, popup: bool, owner: Optional[str] = None
    ) -> Optional[ManagedTab]:
        """page 를 관리 탭으로 등록한다. 이미 등록돼 있으면 그 탭을 돌려준다.

        popup=True(이벤트 경로)이면 탭 상한을 넘을 때 등록하지 않고 로그만 남긴다
        (예외를 던지면 Playwright 이벤트 처리 중이라 받을 사람이 없다).
        """
        existing = self._find_tab_by_page(page)
        if existing is not None:
            return existing
        if self.is_excluded(page):
            return None  # WS-77 B1: 서버 전용 제어 창 — 에이전트 탭이 아니다
        managed = self._contexts.get(profile_name)
        if managed is None:
            return None
        if len(self._tab_index) >= self.max_tabs:
            if popup:
                logger.warning(
                    "세션 탭 상한(%d)이라 새 페이지를 탭으로 등록하지 않습니다: %s",
                    self.max_tabs,
                    getattr(page, "url", ""),
                )
                return None
            raise BrowserCoreError(
                ErrorCode.TAB_LIMIT_EXCEEDED,
                f"세션 탭 상한({self.max_tabs})을 초과했습니다.",
            )

        self._emptied_by_close_tab = False
        self._tab_counter += 1
        tab_id = f"tab-{self._tab_counter}"
        tab = ManagedTab(tab_id=tab_id, page=page, profile_name=profile_name,
                         workspace=owner if owner is not None else current_workspace())
        managed.tabs[tab_id] = tab
        self._tab_index[tab_id] = tab
        try:
            page.on("close", lambda _p=None, _id=tab_id: self._on_page_closed(_id))
        except Exception:  # noqa: BLE001 - 가짜 페이지
            pass
        try:
            # WS-57: 이 탭이 연 팝업은 이 탭의 작업 공간 소유(주인을 그때 읽는다 — new_tab 이 바꿀 수 있다).
            page.on("popup", lambda popup_page, _t=tab: self._adopt_popup(_t, popup_page))
        except Exception:  # noqa: BLE001 - 가짜 페이지
            pass
        return tab

    def _adopt_popup(self, opener: ManagedTab, page: Any) -> None:
        """opener 가 연 팝업을 opener 의 작업 공간 탭으로(아직 등록 전이면 등록한다)."""
        try:
            tab = self._find_tab_by_page(page) or self._register_page(
                opener.profile_name, page, popup=True, owner=opener.workspace)
            if tab is not None:
                tab.workspace = opener.workspace
                if tab.tab_id != opener.tab_id and opener.tab_id in self._tab_index:
                    tab.opener_tab_id = opener.tab_id  # WS-83: 닫힘 때 돌아갈 곳(코어 내부 기록, 계약 무관)
        except Exception:  # noqa: BLE001 - 이벤트 처리 중 — 받을 사람이 없다
            logger.warning("팝업 탭 주인 지정 실패", exc_info=True)

    def _forget_tab(self, tab_id: str) -> Optional[ManagedTab]:
        """탭 목록에서 뺀다. 활성 탭이었으면 살아 있는 같은 작업 공간 opener 로(WS-83), 없으면 남은 첫 탭으로
        (close_tab 과 같은 규칙). 이 탭이 연 팝업들의 opener 는 이 탭의 opener 로 이어 붙인다(사슬 유지)."""
        tab = self._tab_index.pop(tab_id, None)
        if tab is None:
            return None
        managed = self._contexts.get(tab.profile_name)
        if managed:
            managed.tabs.pop(tab_id, None)
        for child in self._tab_index.values():
            if child.opener_tab_id == tab_id:
                child.opener_tab_id = tab.opener_tab_id
        owner = tab.workspace
        if self._active_by_ws.get(owner) == tab_id:
            opener = self._tab_index.get(tab.opener_tab_id or "")
            if opener is not None and opener.workspace == owner and not self.is_excluded(opener.page):
                self._active_by_ws[owner] = opener.tab_id
            else:
                # 같은 작업 공간의 남은 첫 탭으로 — 다른 작업 공간의 탭으로 새지 않는다(WS-57).
                self._active_by_ws[owner] = next(
                    (tid for tid, t in self._tab_index.items() if t.workspace == owner), None)
        return tab

    def related_tabs(self, tab_id: Optional[str]) -> List[ManagedTab]:
        """WS-83(B6): tab_id 와 opener 관계인 같은 작업 공간 탭 — 그 탭이 연 팝업과 그 탭의 opener 만(같은 작업 공간의 다른
        탭으로 넓히지 않는다). 서버 제어 창(제외 페이지)은 빠진다."""
        me = self.get_tab(tab_id)
        if me is None:
            return []
        return [t for t in self._tab_index.values()
                if t is not me and t.workspace == me.workspace and not self.is_excluded(t.page)
                and (t.opener_tab_id == me.tab_id or t.tab_id == me.opener_tab_id)]

    def _on_page_closed(self, tab_id: str) -> None:
        """페이지가 (사이트 JS·사용자·close_tab 등으로) 닫히면 탭 목록에서 뺀다."""
        if self._forget_tab(tab_id) is not None:
            # close_tab 이 아닌 경로(사람·사이트 JS)로 탭이 사라졌다 — 에이전트 닫기 표시를 지운다.
            self._emptied_by_close_tab = False

    def exclude_page(self, page: Any) -> None:
        """WS-77 B1: page 를 관리 탭에서 영구히 뺀다(서버가 띄운 사람용 제어 창). 이미 'page' 사건으로 탭이 됐으면
        목록에서 지운다(관리 탭이 0개가 됐다는 '에이전트 닫기' 표시는 건드리지 않는다). 부르는 쪽이 도구 호출을
        멈춘 구간(관문+drain) 안에서 부른다 — 그 사이 에이전트가 이 탭을 볼 틈이 없게."""
        if page is None:
            raise ValueError("page 가 필요합니다")
        if not self.is_excluded(page):
            self._excluded_pages.append(page)
        tab = self._find_tab_by_page(page)
        if tab is not None:
            self._forget_tab(tab.tab_id)

    def is_excluded(self, page: Any) -> bool:
        return any(p is page for p in self._excluded_pages)

    async def new_tab(self, profile_name: str, url: Optional[str] = None) -> ManagedTab:
        if self.persistent_closed:
            # WS-50: 죽은 영속 컨텍스트가 _contexts 에 남아 '컨텍스트를 1개만' 으로 오해되던 오류 대신.
            raise BrowserCoreError(
                ErrorCode.PAGE_CRASHED,
                "브라우저(영속 컨텍스트)가 닫혔습니다 — 브라우저를 다시 열어야 합니다.",
            )
        managed = self._contexts.get(profile_name)
        if managed is None:
            await self.new_context(profile_name)
            managed = self._contexts[profile_name]

        if len(self._tab_index) >= self.max_tabs:
            raise BrowserCoreError(
                ErrorCode.TAB_LIMIT_EXCEEDED,
                f"세션 탭 상한({self.max_tabs})을 초과했습니다.",
            )

        async with managed.lock:
            adopt = self.is_user_chrome or self.is_persistent
            page = self._take_adoptable_page() if adopt else None
            if page is None:
                self._creating_tabs += 1
                try:
                    page = await managed.context.new_page()
                finally:
                    self._creating_tabs -= 1
                    if not self._creating_tabs:
                        # 기다리는 동안 들어온 새 페이지는 예전처럼 기본 작업 공간으로(await 없이 아래에서 이 호출의
                        # 페이지는 부른 쪽 주인으로 바뀐다) — 팝업이면 opener 의 'popup' 이벤트가 그 주인으로 바꾼다.
                        for other in self._tab_index.values():
                            if other.workspace == PENDING_WORKSPACE:
                                other.workspace = DEFAULT_WORKSPACE

        # context 'page' 이벤트가 먼저 등록했으면 그 탭을 그대로 쓴다(이중 등록 없음).
        tab = self._register_page(profile_name, page, popup=False)
        assert tab is not None
        # WS-57: 'page' 이벤트가 먼저 (기본 작업 공간으로) 등록했어도 부른 쪽 작업 공간의 탭이다.
        tab.workspace = current_workspace()
        prev_active = self._active_tab_id  # WS-98 (#172): 이 작업 공간의 이전 활성 탭(이동 실패 시 되돌릴 곳)
        self._active_tab_id = tab.tab_id

        if url:
            try:
                await page.goto(url, wait_until="domcontentloaded")
            except Exception:
                # WS-98 (#172): 이 호출이 만든 그 탭만 정리하고 이전 활성으로 되돌린 뒤 기존 예외를 그대로 낸다.
                await self.discard_new_tab(tab.tab_id, prev_active)
                raise
        return tab

    async def discard_new_tab(self, tab_id: str, prev_active: Optional[str]) -> None:
        """WS-98 (#172): 실패한 새 탭 되돌림 — 그 탭(tab_id)만 닫고 이전 활성 탭으로. 닫기가 실패해도 활성은 이전으로(finally).

        되돌릴 이전 탭이 없거나 이미 사라졌으면 닫지 않는다(작업 공간의 마지막 탭을 닫아 브라우저가 꺼지지 않게 — 기존 동작).
        """
        prev = self.get_tab(prev_active) if prev_active and prev_active != tab_id else None
        try:
            if prev is not None and self.get_tab(tab_id) is not None:
                await self.close_tab(tab_id)
        except Exception:  # noqa: BLE001 — 닫기 실패: 목록에서는 이미 뺐다(close_tab 이 먼저 잊는다), 활성만 되돌린다
            logger.warning("실패한 새 탭 닫기 실패: %s", tab_id, exc_info=True)
        finally:
            if prev is not None and self.get_tab(prev.tab_id) is not None:
                self._active_tab_id = prev.tab_id

    async def get_active_page(self, tab_id: Optional[str] = None) -> Any:
        """활성 탭(또는 지정 탭)의 Page를 반환한다 (BrowserCoreProtocol)."""
        target_id = tab_id or self._active_tab_id
        if target_id is None:
            raise BrowserCoreError(ErrorCode.TAB_NOT_FOUND, "활성 탭이 없습니다.")
        tab = self.get_tab(target_id)
        if tab is None:
            raise BrowserCoreError(
                ErrorCode.TAB_NOT_FOUND, f"탭을 찾을 수 없습니다: {target_id}"
            )
        return tab.page

    async def close_tab(self, tab_id: str) -> None:
        tab = self._forget_tab(tab_id) if self.get_tab(tab_id) is not None else None
        if tab is None:
            raise BrowserCoreError(
                ErrorCode.TAB_NOT_FOUND, f"탭을 찾을 수 없습니다: {tab_id}"
            )
        # WS-50: 부르는 쪽(에이전트)이 마지막 탭을 닫았다는 결정적 표시 — 창 감시가 사람의 창 닫기로 오판하지 않게.
        self._emptied_by_close_tab = not self._tab_index
        await tab.page.close()

    def switch_tab(self, tab_id: str) -> None:
        if self.get_tab(tab_id) is None:
            raise BrowserCoreError(
                ErrorCode.TAB_NOT_FOUND, f"탭을 찾을 수 없습니다: {tab_id}"
            )
        self._active_tab_id = tab_id

    def set_active_tab(self, tab_id: str) -> None:
        """switch_tab 별칭. 디스패처 tab_control 이 이 이름으로 부른다."""
        self.switch_tab(tab_id)

    def list_tabs(self) -> Dict[str, str]:
        """tab_id → profile_name 매핑을 반환한다(현재 작업 공간의 탭만)."""
        return {tab.tab_id: tab.profile_name for tab in self.tabs()}

    def get_tab(self, tab_id: Optional[str]) -> Optional["ManagedTab"]:
        """tab_id로 관리 탭을 조회한다. 없거나 다른 작업 공간의 탭이면 None(WS-57)."""
        if not tab_id:
            return None
        tab = self._tab_index.get(tab_id)
        if tab is None or tab.workspace != current_workspace():
            return None
        return tab

    def tab_for_page(self, page: Any) -> Optional["ManagedTab"]:
        """Page 로 관리 탭을 조회한다. 등록되지 않았으면 None."""
        return self._find_tab_by_page(page)

    def tabs(self) -> List["ManagedTab"]:
        """생성 순서대로 관리 탭 목록을 반환한다(현재 작업 공간의 탭만, WS-57)."""
        ws = current_workspace()
        return [t for t in self._tab_index.values() if t.workspace == ws]

    # -- 작업 공간(WS-57) ----------------------------------------------------

    def all_tabs(self) -> List["ManagedTab"]:
        """모든 작업 공간의 관리 탭(창 전환 복원·창 감시처럼 브라우저 전체를 보는 곳만 쓴다)."""
        return list(self._tab_index.values())

    def tab_workspace(self, tab_id: str) -> Optional[str]:
        tab = self._tab_index.get(tab_id)
        return tab.workspace if tab is not None else None

    def foreign_tab_count(self) -> int:
        """다른 작업 공간의 탭 수(목록에는 개수만 알린다 — 주소는 비노출)."""
        ws = current_workspace()
        return sum(1 for t in self._tab_index.values() if t.workspace != ws)

    def workspace_page_count(self, pages: Any) -> int:
        """pages(컨텍스트의 Page 들) 중 현재 작업 공간 몫의 수 — 다른 작업 공간·주인 미정 탭은 빼고, 관리 탭이
        아닌 Page 는 센다(예전 len(context.pages) 와 같은 기준). 클릭 사후조건의 '새 탭' 신호가 남의 탭 생성을 내
        효과로 세지 않게(WS-57 R1 R4)."""
        ws = current_workspace()
        n = 0
        for page in pages:
            if self.is_excluded(page):
                continue  # WS-77: 서버 제어 창은 누구의 탭도 아니다
            tab = self._find_tab_by_page(page)
            if tab is None or tab.workspace == ws:
                n += 1
        return n

    def workspace_active_tab(self, workspace: str) -> Optional[str]:
        return self._active_by_ws.get(workspace)

    def set_workspace_active_tab(self, workspace: str, tab_id: Optional[str]) -> None:
        """창 전환 복원용: 그 작업 공간의 활성 탭을 정한다(탭 주인이 그 작업 공간이어야 한다)."""
        if tab_id is not None and self.tab_workspace(tab_id) != workspace:
            raise BrowserCoreError(ErrorCode.TAB_NOT_FOUND, f"탭을 찾을 수 없습니다: {tab_id}")
        self._active_by_ws[workspace] = tab_id

    @property
    def active_profile(self) -> Optional[str]:
        """활성 탭이 속한 프로파일 이름."""
        tab = self.get_tab(self._active_tab_id)
        return tab.profile_name if tab else None

    # -- CDP ----------------------------------------------------------------

    async def new_cdp_session(self, tab_id: Optional[str] = None) -> Any:
        """지정 탭에 대한 Direct CDP 세션을 연다."""
        target_id = tab_id or self._active_tab_id
        if target_id is None:
            raise BrowserCoreError(ErrorCode.TAB_NOT_FOUND, "활성 탭이 없습니다.")
        tab = self.get_tab(target_id)
        if tab is None:
            raise BrowserCoreError(
                ErrorCode.TAB_NOT_FOUND, f"탭을 찾을 수 없습니다: {target_id}"
            )
        managed = self._contexts[tab.profile_name]
        return await managed.context.new_cdp_session(tab.page)

    # -- 상태 조회 -----------------------------------------------------------

    @property
    def context_count(self) -> int:
        return len(self._contexts)

    @property
    def tab_count(self) -> int:
        return len(self._tab_index)

    @property
    def active_tab_id(self) -> Optional[str]:
        return self._active_tab_id

    @property
    def _active_tab_id(self) -> Optional[str]:
        """현재 작업 공간의 활성 탭 id(WS-57 — 예전의 단일 속성 자리)."""
        return self._active_by_ws.get(current_workspace())

    @_active_tab_id.setter
    def _active_tab_id(self, tab_id: Optional[str]) -> None:
        self._active_by_ws[current_workspace()] = tab_id

    def context_for(self, profile_name: str) -> Optional[Any]:
        managed = self._contexts.get(profile_name)
        return managed.context if managed else None
