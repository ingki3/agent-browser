"""Egress 정책을 브라우저 진입점에 설치하는 공통 묶음 (WS-29b).

serve(MCP)·run(예시 에이전트)이 같은 정책을 쓰게 한다:
가드(EgressGuard) → 검증 프록시(EgressProxy) 시작 → 브라우저 실행 인자(프록시·QUIC 끔·
비프록시 WebRTC UDP 끔) → 컨텍스트에 route 가드 설치.

기본 정책: 루프백 허용(로컬 Mock·개발 서버), 사설·링크로컬·CGNAT·ULA 차단, 메타데이터·
미지정 주소 상시 차단. ``allow_private_network`` / ``block_loopback`` 은 운영자 옵션이다.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional, Sequence, Tuple, Union

from security.egress import EgressGuard, EgressPolicy
from security.egress_proxy import EgressProxy, chromium_proxy_args

logger = logging.getLogger(__name__)

#: user-chrome 시작 알림(사람이 보는 stderr 한 줄). 우리가 띄운 Chrome 에만 플래그를 줄 수 있다.
USER_CHROME_NOTICE = (
    "agent-browser: user-chrome — Egress 프록시는 우리가 띄운 Chrome 에만 적용됩니다. "
    "프록시는 다른 모드와 같이 자격 없는 127.0.0.1 무작위 포트입니다. "
    "이미 떠 있는 Chrome 에 붙는 경로는 Egress 정책 밖입니다(README 보안 절)."
)


def normalize_allowed_domains(value: Optional[Union[str, Sequence[str]]]) -> Optional[Tuple[str, ...]]:
    """허용 목록 설정의 단일 의미(WS-103 #316) — CLI·서버 API·runtime 이 함께 쓴다.

    None(생략) → None = open_sandbox. 그 밖은 모두 strict: 문자열 하나는 항목 하나(``tuple('ab')`` 처럼 글자로 쪼개지
    않는다), 각 항목은 앞뒤 공백을 뗀다. 공백·쉼표뿐인 항목은 버린다 — 그래서 ``[]``·``()``·``""``·``"  "``·``","``
    는 허용 0개(전부 차단)다. 쉼표가 든 항목을 여러 도메인으로 늘리지 않는다. 결과는 불변 튜플(구성 때 사본).
    """
    if value is None:
        return None
    items = (value,) if isinstance(value, str) else tuple(value)
    out = []
    for item in items:
        if not isinstance(item, str):
            raise TypeError("allowed_domains 항목은 문자열이어야 합니다")
        entry = item.strip()
        if entry.replace(",", "").strip():
            out.append(entry)
    return tuple(out)


@dataclass
class EgressRuntime:
    #: None = 미지정(open_sandbox). 명시 값(빈 목록 포함)은 strict — normalize_allowed_domains 참고.
    allowed_domains: Optional[Sequence[str]] = None
    allow_private_network: bool = False
    block_loopback: bool = False
    #: user-chrome 여부 표시(호출부 호환). WS-47 R3 부터 모든 브라우저 경로의 프록시가 자격 없음 —
    #: 동작 차이는 없다(Playwright 가 launch proxy 자격을 사이트 401 에도 보내던 누출을 없앰).
    tokenless: bool = False

    guard: EgressGuard = field(init=False)
    proxy: Optional[EgressProxy] = field(default=None, init=False)

    def __post_init__(self) -> None:
        domains = normalize_allowed_domains(self.allowed_domains)
        self.allowed_domains = domains
        self.guard = EgressGuard(
            allowed_domains=domains or (),
            policy=EgressPolicy.OPEN_SANDBOX if domains is None else EgressPolicy.STRICT,
            allow_loopback=not self.block_loopback,
            allow_private_network=self.allow_private_network,
        )

    async def start(self) -> "EgressRuntime":
        self.proxy = await EgressProxy(self.guard).start()
        return self

    async def close(self) -> None:
        proxy, self.proxy = self.proxy, None
        if proxy is not None:
            await proxy.close()

    # -- 브라우저 인자 ---------------------------------------------------------

    def _live_proxy(self) -> Any:
        """실제로 듣고 있는 프록시 — 아니면 RuntimeError(WS-34 R1 NB-2: 죽은 프록시로 브라우저를 띄우지 않는다).

        assert 가 아니라 예외: -O 로 꺼지지 않는다. 부르는 쪽(창 전환)은 이 예외로 fail-closed 한다.
        """
        proxy = self.proxy
        if proxy is None or not proxy.running:
            raise RuntimeError("검증 프록시가 실행 중이 아닙니다 — 브라우저를 열지 않습니다")
        return proxy

    def launch_kwargs(self) -> Dict[str, Any]:
        """chromium.launch(**) 에 더할 인자(Playwright 번들 Chromium)."""
        proxy = self._live_proxy()
        return {"proxy": proxy.playwright_proxy(), "args": chromium_proxy_args()}

    def chrome_args(self) -> List[str]:
        """우리가 Popen 으로 띄우는 Chrome(user-chrome) 명령줄 인자."""
        return self._live_proxy().chrome_args()

    async def install(self, context: Any) -> None:
        await self.guard.install(context)

    def summary(self) -> str:
        parts = ["loopback=" + ("blocked" if self.block_loopback else "allowed"),
                 "private=" + ("allowed" if self.allow_private_network else "blocked")]
        return "egress " + " ".join(parts)
