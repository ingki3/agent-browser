"""차단·캡차 화면 감지 (WS-22).

실측(2026-09-25):
* 네이버 쇼핑 헤드리스 → HTTP 418 + "쇼핑 서비스 접속이 일시적으로 제한되었습니다"
* 네이버 쇼핑 창 보임 → "보안 확인을 완료해 주세요"(영수증 캡차, HTTP 405 본문)
* 쿠팡 → Akamai "Access Denied … errors.edgesuite.net Reference #…"(403 또는 200 본문)

이런 화면에서 에이전트는 scroll/read_text를 7~9번 헛돌다 포기했다. 업계
표준대로 **멈추고 사람에게 넘긴다.** 이 모듈은 판정만 한다 — 캡차를 풀거나
우회하는 코드는 두지 않는다(네이버 약관도 외부 솔루션 캡차 우회를 금지).

판정 원칙(login_flow 의 캡차 판정과 같다):
* 보이는 텍스트·제목·**보이는** 알려진 요소만 본다. 입력값·쿠키는 읽지 않는다.
  예외(WS-93 R1): Bing 검색 입력칸(q) 값 하나만 읽는다 — 검색어에서 온 문장을 과제 판정에서 빼는 데만 쓴다.
* 숨은 캡차 요소는 캡차가 아니다(네이버 로그인 화면의 숨은 input#ncaptchaSplit).
* 긴 정상 페이지(본문 > LONG_PAGE_CHARS)에 단어만 섞인 경우는 NONE — 기사·문서에
  "Access Denied" 같은 말이 나올 수 있다.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from enum import Enum
from typing import Any, Awaitable, Callable, Optional
from urllib.parse import parse_qs, urlparse

#: 이보다 긴 본문에서는 문구 일치만으로 차단/캡차로 보지 않는다.
LONG_PAGE_CHARS = 3000
#: 차단 상태코드 + 이보다 짧은 본문이면 차단 화면으로 본다.
SHORT_BODY_CHARS = 800
#: 403 거부, 418 네이버, 429 과다 요청. 401 인증 만료는 공유 차단 판정에서 제외.
BLOCK_STATUSES = frozenset({403, 418, 429})


class ChallengeKind(str, Enum):
    NONE = "none"
    #: 사람이 풀 수 있는 보안 확인(캡차·체크박스·영수증 문제 등)
    CAPTCHA = "captcha"
    #: 거부 화면 — 풀 대상이 없다(사람이 창을 바꿔도 대개 소용없다)
    BLOCKED = "blocked"


@dataclass(frozen=True)
class Challenge:
    kind: ChallengeKind = ChallengeKind.NONE
    reason: str = ""
    vendor: str = ""

    @property
    def detected(self) -> bool:
        return self.kind is not ChallengeKind.NONE


NO_CHALLENGE = Challenge()

#: WS-110 C (#260): navigate 마감 안에 차단 확인을 마치지 못한 성공의 고정 안내.
UNCHECKED_HINT = "차단 확인 미완료 — 재관찰 전 진행 금지"


def challenge_unchecked(data: Any) -> bool:
    """이 응답(data)이 차단 확인을 마치지 못했는가 — challenge=None 이어도 '정상 화면'으로 기록하지 않는다."""
    return isinstance(data, dict) and UNCHECKED_HINT in str(data.get("hint") or "")

#: 보이는 요소만 센다. 값·쿠키는 읽지 않는다(텍스트·제목·요소 존재만 — 예외: Bing 검색칸 값, WS-93 R1).
_PROBE_JS = r"""
() => {
  const vis = el => {
    const r = el.getBoundingClientRect(), cs = getComputedStyle(el);
    return r.width > 0 && r.height > 0 && cs.visibility !== 'hidden'
      && cs.display !== 'none' && parseFloat(cs.opacity || '1') > 0;
  };
  // reCAPTCHA v3 배지는 보이지만 풀 대상이 아니다(점수형 — 사람이 할 일 없음).
  const isBadge = el => !!el.closest('.grecaptcha-badge')
    || /[?&]size=invisible/i.test(el.getAttribute('src') || '');
  const sel = "input[id*=captcha i], input[name*=captcha i], " +
    "iframe[src*=captcha i], iframe[src*=recaptcha i], iframe[src*=hcaptcha i], " +
    "iframe[src*='challenges.cloudflare.com'], " +
    "[class*=g-recaptcha], [class*=h-captcha], [class*=cf-turnstile]";
  let widget = '';
  for (const el of document.querySelectorAll(sel)) {
    if ((el.getAttribute('type') || '').toLowerCase() === 'hidden') continue;
    if (isBadge(el) || !vis(el)) continue;
    const s = ((el.getAttribute('src') || '') + ' ' + (el.className || '')).toLowerCase();
    widget = s.includes('hcaptcha') || s.includes('h-captcha') ? 'hcaptcha'
      : (s.includes('cloudflare') || s.includes('turnstile')) ? 'cloudflare'
      : s.includes('recaptcha') ? 'recaptcha' : 'generic';
    break;
  }
  const body = document.body ? (document.body.innerText || '') : '';
  // WS-93 R1: 두 쌍 규칙의 제외 판정에만 — Bing 결과 항목 존재와 검색 입력칸(q) 값(검색어)만 읽는다.
  const serp = !!document.querySelector('#b_results .b_algo, .b_algo');
  const qbox = document.querySelector('#sb_form_q, input[name=q], textarea[name=q]');
  const query = qbox ? String(qbox.value || '').slice(0, 500) : '';
  return {title: document.title || '', text: body.slice(0, 4000), len: body.length, widget,
          url: location.href, serp, query};
}
"""

# (문구, 벤더, 이유) — 소문자 비교.
_CAPTCHA_PHRASES = (
    ("보안 확인을 완료해 주세요", "naver", "네이버 보안 확인 화면"),
    ("just a moment", "cloudflare", "Cloudflare 브라우저 확인 화면"),
    ("verify you are human", "cloudflare", "Cloudflare 사람 확인 요구"),
    ("checking your browser", "cloudflare", "Cloudflare 브라우저 확인 화면"),
    # G마켓 검색 결과에서 만난 Cloudflare 확인 화면(2026-09-25 실측, HTTP 403). 감지
    # 시점 제목에 "Just a moment" 가 없어 "HTTP 403 + 짧은 본문" 으로만 잡혔다(이유에
    # 가변 길이가 들어가 강제 계속 키가 흔들림). 짧은 단어("봇 확인")는 FAQ·기사에도
    # 나오므로 안내문의 완결된 문장만 쓴다.
    ("간단한 봇 확인 절차가 진행되고 있습니다", "cloudflare", "Cloudflare 봇 확인 화면(한국어 안내)"),
)
_BLOCKED_PHRASES = (
    ("접속이 일시적으로 제한", "naver", "네이버 접속 일시 제한"),
    ("sorry, you have been blocked", "cloudflare", "Cloudflare 차단 화면"),
)

#: 사이트 고유 문구로 판정하는 벤더 → 그 벤더의 등록 도메인 (WS-30b). 문구만으로 벤더를 단정하지
#: 않는다 — 페이지 주소가 이 도메인(또는 하위 도메인)일 때만 vendor 를 채우고 아니면 generic.
#: Cloudflare·Akamai 는 앞단(CDN) 화면이라 어느 사이트 도메인에서나 나오므로 목록에 없다(도메인 무관).
SITE_VENDOR_DOMAINS = {
    "naver": ("naver.com",),
    "bing": ("bing.com",),
}

#: WS-93 (#270) 두 줄이 **함께** 있어야 캡차인 사이트 고유 화면: ((줄1, 줄2), 벤더, 이유) — 소문자 비교.
#: 한 줄만으로는 결제·가입 화면('One last step')에도 나오므로 둘 다 요구하고, 본문 ≤ SHORT_BODY_CHARS 이며 페이지
#: 주소가 그 벤더 도메인일 때만 판정한다(다른 도메인의 인용·미러는 NONE). 이 규칙만 공백(NBSP·줄바꿈)을 정규화한다.
_BING_REASON = "Bing 과제 화면(계속하려면 과제 해결 요구)"
_PAIR_CAPTCHA_PHRASES = (
    (("마지막 한 단계", "계속하려면 아래 과제 해결"), "bing", _BING_REASON),
    (("one last step", "please solve the challenge below to continue"), "bing", _BING_REASON),
)


def vendor_domain_matches(vendor: str, url: Optional[str]) -> bool:
    """vendor 를 이 url 에 대해 주장해도 되는가. 도메인 무관 벤더(CDN 등)는 항상 True."""
    domains = SITE_VENDOR_DOMAINS.get(vendor)
    if not domains:
        return True
    try:
        host = (urlparse(url or "").hostname or "").lower().rstrip(".")
    except ValueError:
        return False
    return any(host == d or host.endswith("." + d) for d in domains)


def _vendor_for(vendor: str, url: Optional[str]) -> str:
    return vendor if vendor_domain_matches(vendor, url) else "generic"


#: WS-110 E (#283-①): 사이트 고유 문구를 그 사이트 밖에서 만났을 때의 이유 — 사이트 이름을 쓰지 않는다(vendor 와 같은 기준).
_GENERIC_REASONS = {
    ChallengeKind.CAPTCHA: "보안 확인 화면",
    ChallengeKind.BLOCKED: "접속 일시 제한",
}


def _phrase_challenge(kind: ChallengeKind, vendor: str, reason: str, url: Optional[str]) -> Challenge:
    """단일 문구 규칙의 판정 — 사이트 고유 vendor 가 이 주소에서 generic 이면 이유도 일반 문구로(kind 는 그대로)."""
    shown = _vendor_for(vendor, url)
    return Challenge(kind, _GENERIC_REASONS[kind] if shown == "generic" else reason, shown)


def _flat(s: str) -> str:
    return " ".join(s.lower().split())


#: WS-93 R1: 짝이 맞는 따옴표 안 인용 구간(두 쌍 규칙에서만 뺀다). 짝이 안 맞으면 빼지 않는다.
_QUOTED = re.compile(r"\"[^\"]*\"|“[^”]*”|‘[^’]*’|「[^」]*」|'[^']*'")


def _pair_source_free(flat_title: str, flat_text: str, pair: tuple, url: Optional[str], query: str) -> bool:
    """WS-93 R1: 두 문장이 검색어·인용에서 온 것을 뺀 **보이는 본문**에 둘 다 남는가.

    출처(URL q·검색 입력칸 값·제목) 중 문장을 담은 것이 있으면 제목을 빼고 본문에서 그 출처 문자열을 지운 뒤 다시 본다.
    짝 맞는 따옴표 안 인용 구간도 뺀다(실제 과제 본문에는 따옴표가 없다).
    """
    try:
        qs = parse_qs(urlparse(url or "").query).get("q", [])
    except ValueError:
        qs = []
    sources = [_flat(s) for s in (*qs, query)] + [flat_title]
    hay = f"{flat_title} {flat_text}"
    if any(p in s for s in sources if s for p in pair):
        hay = flat_text
        for s in sorted({s for s in sources if s and any(p in s for p in pair)}, key=len, reverse=True):
            hay = hay.replace(s, " ")
    hay = _QUOTED.sub(" ", hay)
    return all(p in hay for p in pair)


def classify(title: str, text: str, length: int, widget: str,
             last_status: Optional[int] = None, *, url: Optional[str] = None,
             serp: Optional[bool] = None, query: Optional[str] = None) -> Challenge:
    """프로브 결과를 판정한다(순수 함수 — 브라우저 없이 시험 가능).

    url 은 페이지 주소 — 사이트 고유 문구의 vendor 는 주소가 그 사이트일 때만 채운다(WS-30b).
    serp·query 는 두 쌍 규칙(WS-93)에만 쓴다(R1): serp=True(Bing 결과 항목 있음)면 그 규칙을 건너뛰고, query(검색 입력칸
    값)·URL q·제목에서 온 문장은 뺀 본문으로 판정한다. 판독 실패(None)는 텍스트 규칙만.
    """
    if widget:
        vendor = "generic" if widget == "generic" else widget
        return Challenge(ChallengeKind.CAPTCHA, f"보이는 캡차 위젯({widget})", vendor)
    if length > LONG_PAGE_CHARS:
        return NO_CHALLENGE
    hay = f"{title}\n{text}".lower()
    for phrase, vendor, reason in _CAPTCHA_PHRASES:
        if phrase in hay:
            return _phrase_challenge(ChallengeKind.CAPTCHA, vendor, reason, url)
    if length <= SHORT_BODY_CHARS and serp is not True:
        flat = " ".join(hay.split())  # NBSP·줄바꿈 정규화(이 규칙만)
        for pair, vendor, reason in _PAIR_CAPTCHA_PHRASES:
            if (all(p in flat for p in pair) and vendor_domain_matches(vendor, url)
                    and _pair_source_free(_flat(title), _flat(text), pair, url, query or "")):
                return Challenge(ChallengeKind.CAPTCHA, reason, vendor)
    for phrase, vendor, reason in _BLOCKED_PHRASES:
        if phrase in hay:
            return _phrase_challenge(ChallengeKind.BLOCKED, vendor, reason, url)
    if "access denied" in hay and ("edgesuite" in hay or "reference #" in hay):
        return Challenge(ChallengeKind.BLOCKED, "Akamai 접근 거부(Access Denied)", "akamai")
    if last_status in BLOCK_STATUSES and length < SHORT_BODY_CHARS:
        return Challenge(ChallengeKind.BLOCKED,
                         f"HTTP {last_status} + 짧은 본문({length}자)", "generic")
    return NO_CHALLENGE


def _serp_fields(s: dict) -> dict:
    """WS-93 R1: 프로브의 결과 구조·검색칸 값. 모양이 틀리면 None(판독 실패 = 두 쌍 텍스트 규칙만, 엄격판도 거부하지 않음)."""
    serp, query = s.get("serp"), s.get("query")
    return {"serp": serp if isinstance(serp, bool) else None, "query": query if isinstance(query, str) else None}


#: WS-68 R1 (#140 B1): 격리 world 에서 그대로 평가할 엄격 판정 식 — 같은 프로브(_PROBE_JS)를 즉시 호출한다.
STRICT_PROBE_EXPRESSION = f"({_PROBE_JS.strip()})()"


async def detect_challenge_strict(page: Any, *, last_status: Optional[int] = None,
                                  isolated: Optional[Callable[[str], Awaitable[Any]]] = None) -> Optional[Challenge]:
    """detect_challenge 의 엄격판(WS-68, #140) — 같은 프로브·같은 규칙(classify), 판정 불가는 None.

    detect_challenge 는 읽기 실패를 NONE(막지 않음)으로 삼는다 — 관찰 흐름에는 맞지만 '이 화면을 저장해도
    되는가'처럼 통과가 곧 기록이 되는 판단에는 fail-open 이다. 여기서는 평가 예외·dict 아님·필드 모양이
    틀림을 모두 None 으로 돌려 부르는 쪽이 거부하게 한다.

    R1 (B1): 프로브는 **격리 world** 에서만 평가한다 — isolated(expression) 는 CDP 격리 world 평가기
    (Page.createIsolatedWorld + Runtime.evaluate contextId). 페이지 world(page.evaluate)는 페이지 JS 가
    querySelectorAll·innerText·prototype 을 바꿔 결과를 위조할 수 있어 쓰지 않는다. 평가기가 없으면 판정 불가.
    """
    if isolated is None:
        return None
    try:
        s = await isolated(STRICT_PROBE_EXPRESSION)
    except Exception:  # noqa: BLE001 - 판정 불가(격리 world 생성·평가 실패) — 부르는 쪽이 거부한다
        return None
    if not isinstance(s, dict):
        return None
    title, text, length, widget = s.get("title"), s.get("text"), s.get("len"), s.get("widget")
    if (not isinstance(title, str) or not isinstance(text, str) or not isinstance(widget, str)
            or not isinstance(length, int) or isinstance(length, bool) or length < 0):
        return None
    return classify(title, text, length, widget, last_status,
                    url=str(s.get("url") or getattr(page, "url", "") or ""), **_serp_fields(s))


async def detect_challenge(page: Any, *, last_status: Optional[int] = None) -> Challenge:
    """현재 화면이 차단/캡차인지 본다. 읽기 실패(전환 중 등)는 NONE."""
    try:
        s = await page.evaluate(_PROBE_JS)
    except Exception:  # noqa: BLE001 - 판정 불가면 막지 않는다(다음 스텝에 다시 본다)
        return NO_CHALLENGE
    if not isinstance(s, dict):
        return NO_CHALLENGE
    return classify(
        str(s.get("title") or ""),
        str(s.get("text") or ""),
        int(s.get("len") or 0),
        str(s.get("widget") or ""),
        last_status,
        url=str(s.get("url") or getattr(page, "url", "") or ""),
        **_serp_fields(s),
    )
