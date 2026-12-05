"""PII 정규식 마스킹 (PRD §5.3-1, §6.2).

아웃바운드 데이터와 로그·트레이스에서 민감정보를 자동 마스킹한다.

마스킹 대상 (PRD §6.2 민감정보 마스킹 범위):
* 비밀번호 인풋 값
* HTTP ``Authorization`` 헤더, ``Set-Cookie`` 헤더
* URL 쿼리스트링 내 Access Token
* 주민등록번호, 카드번호, 이메일, 전화번호 등 PII

원칙: **과다 마스킹이 과소 마스킹보다 안전하다.** 다만 일반 숫자열을
카드번호로 오인하지 않도록 Luhn 검증 등 최소한의 정밀도는 확보한다.
"""

from __future__ import annotations

import bisect
import datetime
import re
import unicodedata
from dataclasses import dataclass
from typing import Dict, List, Optional, Pattern, Tuple

MASK = "[REDACTED]"


def _luhn_valid(digits: str) -> bool:
    """Luhn 알고리즘으로 카드번호 유효성을 확인한다."""
    total = 0
    reverse = digits[::-1]
    for idx, ch in enumerate(reverse):
        n = int(ch)
        if idx % 2 == 1:
            n *= 2
            if n > 9:
                n -= 9
        total += n
    return total % 10 == 0


@dataclass(frozen=True)
class MaskRule:
    """단일 마스킹 규칙."""

    name: str
    pattern: Pattern[str]
    #: 치환 템플릿. 그룹 참조 가능 (예: r"\\1=" + MASK)
    replacement: str


#: 순서가 중요하다. 넓은 규칙이 좁은 규칙을 잡아먹지 않도록 배치한다.
#: 헤더 규칙은 `\S+`가 아니라 줄 끝까지 소비해야 한다. 토큰에 공백이
#: 포함되면(예: "Bearer xxx") 뒷부분이 마스킹되지 않고 남기 때문이다.
MASK_RULES: Tuple[MaskRule, ...] = (
    # --- HTTP 헤더 ---
    MaskRule(
        "authorization_header",
        re.compile(r"(?i)\b(authorization)\s*:\s*[^\r\n]+", re.M),
        r"\1: " + MASK,
    ),
    MaskRule(
        "set_cookie_header",
        re.compile(r"(?i)\b(set-cookie)\s*:\s*[^\r\n]+", re.M),
        r"\1: " + MASK,
    ),
    MaskRule(
        "cookie_header",
        re.compile(r"(?i)^(cookie)\s*:\s*[^\r\n]+", re.M),
        r"\1: " + MASK,
    ),
    # --- URL 쿼리스트링 토큰 ---
    MaskRule(
        "url_token_param",
        re.compile(
            r"(?i)\b(access_token|id_token|refresh_token|api_key|apikey|token|secret|password|passwd|pwd)"
            r"=([^&\s\"']+)"
        ),
        r"\1=" + MASK,
    ),
    # --- JSON/폼 필드 ---
    MaskRule(
        "json_secret_field",
        re.compile(
            r"(?i)([\"']?(?:password|passwd|pwd|secret|api_key|apikey|access_token|"
            r"refresh_token|authorization)[\"']?\s*[:=]\s*)[\"']?[^\s,\"'}\]]+[\"']?"
        ),
        r"\1" + MASK,
    ),
    # --- Bearer / JWT ---
    MaskRule(
        "bearer_token",
        re.compile(r"(?i)\bBearer\s+[A-Za-z0-9._~+/\-]+=*"),
        "Bearer " + MASK,
    ),
    MaskRule(
        "jwt",
        re.compile(r"\beyJ[A-Za-z0-9_-]{5,}\.[A-Za-z0-9_-]{5,}\.[A-Za-z0-9_-]{5,}\b"),
        MASK,
    ),
    # --- 한국 주민등록번호 (YYMMDD-NNNNNNN) ---
    MaskRule(
        "kr_rrn",
        re.compile(r"\b\d{6}[-\s]?[1-4]\d{6}\b"),
        MASK,
    ),
    # --- 이메일 ---
    MaskRule(
        "email",
        re.compile(r"\b[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}\b"),
        MASK,
    ),
    # --- 한국 휴대전화 ---
    MaskRule(
        "kr_phone",
        re.compile(r"\b01[016789][-\s]?\d{3,4}[-\s]?\d{4}\b"),
        MASK,
    ),
)

#: 카드번호는 Luhn 검증이 필요해 별도 처리한다.
_CARD_CANDIDATE = re.compile(r"\b(?:\d[ -]?){13,19}\b")

#: 구조화 로그에서 키 이름만으로 민감 필드를 판정한다.
#: 값이 평범한 문자열이면 정규식으로 잡히지 않으므로 키 기반 방어가 필요하다.
#:
#: `set-cookie`/`cookie`가 포함된 이유 — 헤더 규칙은 `set-cookie: v`
#: 형태의 **문자열**만 매칭한다. 구조체가 `{"Set-Cookie": "session=..."}`
#: 처럼 키/값으로 분리돼 있으면 규칙이 걸리지 않아 세션 토큰이
#: 부분 마스킹만 된 채 남았다(PRD 5.3 규정 미준수, 실측 확인).
_SENSITIVE_KEY = re.compile(
    r"(?i)(password|passwd|pwd|secret|api[_-]?key|access[_-]?token|refresh[_-]?token"
    r"|id[_-]?token|authorization|auth[_-]?token|session[_-]?id|private[_-]?key"
    r"|client[_-]?secret|credential|set[_-]?cookie|cookie)"
)


def _mask_card_numbers(text: str) -> Tuple[str, int]:
    """Luhn을 통과하는 13~19자리 숫자열만 마스킹한다."""
    count = 0

    def _sub(match: re.Match) -> str:
        nonlocal count
        raw = match.group(0)
        digits = re.sub(r"[ -]", "", raw)
        if 13 <= len(digits) <= 19 and _luhn_valid(digits):
            count += 1
            return MASK
        return raw

    return _CARD_CANDIDATE.sub(_sub, text), count


@dataclass
class MaskingReport:
    """마스킹 결과 요약."""

    text: str
    hits: Dict[str, int]

    @property
    def total(self) -> int:
        return sum(self.hits.values())

    @property
    def masked(self) -> bool:
        return self.total > 0


# ------------------------------------------------------------------ WS-101 (#159) 추가 숫자 탐지
#
# 기존 규칙·Luhn 을 먼저 그대로 돌린 **결과**에 덧붙여만 가린다(기존에 가린 구간은 되돌리지 않음). 판정은 문자열
# 전체 NFKC 뷰에서 하고(전각 숫자·구분자 변형), 가림은 원문 span 에만 한다 — 정규화된 문자열로 원문을 바꾸지 않는다.
# 기존 비숫자 규칙에는 어떤 전처리도 하지 않는다.

#: 판정 뷰(NFKC 뒤)의 허용 수평 구분자. 연속 구분자는 숫자 사이 한 간격으로 본다. 줄바꿈·HTML(`<`·`>`)은 없다.
#: NFKC 가 전각 `－／．`·U+3000·U+00A0·U+2007·U+2009·U+202F 를 이 안의 글자로 바꾼다(U+2011 → U+2010).
_NUM_SEP = r"[ \t\-/.\u2010-\u2014\u2212]"
#: 값싼 1차 판정: 구분자를 끼고 숫자 10개 이상 — 새 규칙 최소 길이(전화·계좌 10). 없으면 위치표를 만들지 않는다.
_NUM_HINT = re.compile(r"[0-9](?:" + _NUM_SEP + r"*[0-9]){9}")
#: 숫자열 전체(최대 길이). 앞뒤가 숫자가 아니고 구분자를 낀 숫자 묶음을 끝까지 먹는다 — 일부만 자르지 않는다.
_NUM_RUN = re.compile(r"(?<![0-9])[0-9]+(?:" + _NUM_SEP + r"+[0-9]+)*")
_NUM_GROUP = re.compile(r"[0-9]+")
#: 판정 문맥은 같은 줄의 앞 20자(NFKC 뷰).
_CONTEXT_CHARS = 20
_ACCOUNT_WORD = re.compile(r"계좌|입금|송금|은행|예금주")
#: 명시적 PII 필드 — 더 가까이 있으면 정상 필드 예외를 이긴다.
_PII_FIELD = re.compile(r"계좌|입금|송금|은행|예금주|전화|연락처|휴대폰|핸드폰|주민|카드")
#: 명시적 정상 필드 — 신규 매치보다 더 가까이 있으면(그 사이에 PII 필드가 없으면) 가리지 않는다.
_PLAIN_FIELD = re.compile(r"주문(?:번호)?|운송장|송장|예약(?:번호)?|재고번호|가격|금액|일시|날짜")
#: 명시적 버전·소수·측정 필드 — 정상 필드와 같이 더 가까우면 신규 매치를 막는다(R2). 영문 낱말은 앞뒤가 영문자가
#: 아닐 때만(`server`·`TV` 의 일부가 아님). 숫자에 바로 붙은 `v3.2…` 는 단어 경계(R3)가 따로 막는다.
_MEASURE_FIELD = re.compile(
    r"버전|빌드|소수|측정|좌표|위도|경도|수치|값|(?<![A-Za-z])(?:version|ver|build|decimal|v)(?![A-Za-z])", re.I
)
#: 명시적 PII 표지(필드 이름). 날짜·시각·소수 **모양** 예외를 이기는 것은 이것뿐이다 — 입금·송금·은행·예금주는 거래 문맥
#: 낱말이라 날짜와 함께 흔히 쓰인다(`입금 2024-12-05 14:25`).
_PII_LABEL = re.compile(r"계좌|전화|연락처|휴대폰|핸드폰|주민|카드")
#: 정상 달력 날짜 + 시(뒤에 `:분`). 판정 뷰(NFKC)라 전각 `－／．` 도 여기 글자다. 숫자열 run 은 `:` 에서 끝난다.
_DATE_HOUR = re.compile(r"((?:19|20)[0-9]{2})[-/.][ \t]*([0-9]{1,2})[-/.][ \t]*([0-9]{1,2})\.?[ \t]+([0-9]{1,2})")
_MINUTE_AFTER = re.compile(r":[0-5][0-9]")
#: 소수 모양: 정수부(0 또는 앞자리 0 아님, 1–3자리) + 점 하나 + 긴 소수부(8자리 이상).
_DECIMAL = re.compile(r"(?:0|[1-9][0-9]{0,2})\.[0-9]{8,}")
#: 단어 경계(판정 뷰): 영문자·숫자·밑줄에 붙은 숫자열은 기존 `\b` 규칙처럼 잡지 않는다. 전각 영문은 NFKC 로 영문이 된다.
_WORD_CHAR = re.compile(r"[0-9A-Za-z_]")
_NON_ASCII = re.compile(r"[^\x00-\x7f]+")
_ASCII_CHAR = re.compile(r"[\x00-\x7f]")
#: 첫 글자가 starter(ccc=0)인데도 앞 글자와 정준 합성되는 글자(UCD 15 primary composite 의 둘째 요소). 위치표의 경계
#: 판정용 — 빠뜨려도 아래 검증(조각 NFKC 의 이어붙임 == 전체 NFKC)이 잡아 더 큰 조각으로 물러난다.
_COMPOSING_STARTERS = frozenset((
    0x09BE, 0x09D7, 0x0B3E, 0x0B56, 0x0B57, 0x0BBE, 0x0BD7, 0x0CC2, 0x0CD5, 0x0CD6, 0x0D3E, 0x0D57, 0x0DCF,
    0x0DDF, 0x102E, 0x1B35, 0x11127, 0x1133E, 0x11357, 0x114B0, 0x114BA, 0x114BD, 0x115AF, 0x11930,
))


def _starts_chunk(ch: str) -> bool:
    """이 글자 앞이 NFKC 경계(앞 글자와 합성·재배열되지 않음)인지. ASCII 는 늘 경계다."""
    if ch < "\x80":
        return True
    if unicodedata.combining(ch):
        return False
    first = unicodedata.normalize("NFKD", ch)[0]
    code = ord(first)
    if unicodedata.combining(first) or 0x1160 <= code <= 0x11FF or 0xD7B0 <= code <= 0xD7FF:
        return False  # 한글 중성·종성(호환 자모의 NFKD 포함)은 앞 초성과 합성된다
    return code not in _COMPOSING_STARTERS


class _NormMap:
    """NFKC 뷰의 위치 → 원문 span. 매치가 있을 때만 만든다.

    ASCII 글자 앞은 언제나 NFKC 경계다(ASCII 는 앞 글자와 합성되지 않고 재배열을 막는다). 그래서 원문을 약 4K 글자
    블록(끝을 다음 ASCII 글자 앞에 맞춤)으로 나눠 블록별 NFKC 길이만 C 속도로 세고, 매치가 걸린 블록에서만 세밀한
    위치표를 만든다. 블록 안은 [ASCII 구간(항등)] + [비ASCII 묶음(앞의 ASCII 한 글자 포함)] 으로 나눈다. 묶음이 이미
    NFKC 면 항등, 아니면 경계 글자마다 조각으로 나눠 각 조각의 NFKC 를 그 조각 원문 전체에 대응시킨다(확장 `㍿`→4글자·
    축약 조합형 한글→1글자). 조각 NFKC 의 이어붙임이 묶음 NFKC 와 다르면 묶음 하나로 물러난다(더 넓게 가림).
    """

    _BLOCK = 4096

    def __init__(self, text: str) -> None:
        self._text = text
        self._block_src: List[int] = []
        self._block_norm: List[int] = []
        self._fine: Dict[int, Tuple[List[int], List[Tuple[int, int, int, int, bool]]]] = {}
        src = norm = 0
        while src < len(text):
            end = src + self._BLOCK
            if end >= len(text):
                end = len(text)
            else:
                nxt = _ASCII_CHAR.search(text, end)
                end = nxt.start() if nxt else len(text)
            block = text[src:end]
            self._block_src.append(src)
            self._block_norm.append(norm)
            norm += len(block) if block.isascii() else len(unicodedata.normalize("NFKC", block))
            src = end
        self._block_src.append(len(text))

    def _segments(self, index: int) -> Tuple[List[int], List[Tuple[int, int, int, int, bool]]]:
        cached = self._fine.get(index)
        if cached is not None:
            return cached
        starts: List[int] = []
        segs: List[Tuple[int, int, int, int, bool]] = []  # (norm 시작, norm 끝, 원문 시작, 원문 끝, 항등)

        def add(norm_at: int, s0: int, s1: int, size: int, ident: bool) -> int:
            if size:
                starts.append(norm_at)
                segs.append((norm_at, norm_at + size, s0, s1, ident))
            return norm_at + size

        lo, hi = self._block_src[index], self._block_src[index + 1]
        text = self._text
        norm_at, src_at = self._block_norm[index], lo
        for m in _NON_ASCII.finditer(text, lo, hi):
            begin = m.start() - 1 if m.start() > lo else lo  # 앞 ASCII 한 글자 — 뒤 결합 부호와 합쳐질 수 있다
            if begin > src_at:
                norm_at = add(norm_at, src_at, begin, begin - src_at, True)
            piece = text[begin:m.end()]
            normed = unicodedata.normalize("NFKC", piece)
            if normed == piece:
                norm_at = add(norm_at, begin, m.end(), len(piece), True)
            else:
                cuts = [0] + [k for k in range(1, len(piece)) if _starts_chunk(piece[k])] + [len(piece)]
                chunks = [(cuts[k], cuts[k + 1]) for k in range(len(cuts) - 1)]
                parts = [unicodedata.normalize("NFKC", piece[a:b]) for a, b in chunks]
                if "".join(parts) != normed:
                    chunks, parts = [(0, len(piece))], [normed]
                for (a, b), part in zip(chunks, parts):
                    norm_at = add(norm_at, begin + a, begin + b, len(part), part == piece[a:b])
            src_at = m.end()
        add(norm_at, src_at, hi, hi - src_at, True)
        self._fine[index] = (starts, segs)
        return starts, segs

    def _seg(self, pos: int) -> Tuple[int, int, int, int, bool]:
        starts, segs = self._segments(bisect.bisect_right(self._block_norm, pos) - 1)
        return segs[bisect.bisect_right(starts, pos) - 1]

    def source(self, a: int, b: int) -> Tuple[int, int]:
        """NFKC 뷰 [a, b) 를 덮는 원문 [시작, 끝) — 조각 중간이면 그 조각 원문 전체."""
        first, last = self._seg(a), self._seg(b - 1)
        start = first[2] + (a - first[0]) if first[4] else first[2]
        end = last[2] + (b - last[0]) if last[4] else last[3]
        return start, end


def _numeric_kind(digits: str, cuts: frozenset) -> Optional[str]:
    """숫자열 전체(구분자 제거)의 종류. 전화·주민은 기존 형태(구분자 위치)를, 카드는 Luhn 을 그대로 요구한다."""
    n = len(digits)
    if n in (10, 11) and digits[:2] == "01" and digits[2] in "016789" and cuts <= {3, n - 4}:
        return "kr_phone"
    if n == 13 and digits[6] in "1234" and cuts <= {6}:
        return "kr_rrn"
    if 13 <= n <= 19 and _luhn_valid(digits):
        return "credit_card"
    if 10 <= n <= 14:
        return "kr_account"
    return None


def _last_end(pattern: Pattern[str], prefix: str) -> int:
    end = -1
    for m in pattern.finditer(prefix):
        end = m.end()
    return end


def _context(norm: str, a: int, accepted: List[Tuple[int, int]]) -> str:
    """같은 줄의 앞 20자 — 이 호출에서 이미 가린 숫자열은 MASK 로 본다(다시 돌려도 같은 판정: 멱등)."""
    # 줄 시작은 창 안에서만 찾는다 — 문서 앞까지 rfind 하면 매치마다 입력 길이만큼 훑어 N×K 가 된다. 숫자열(가린 구간)
    # 에는 줄바꿈이 없으므로 가져온 조각 안의 마지막 줄바꿈에서 멈추면 같은 문맥이다.
    pieces: List[str] = []
    size, cur, i = 0, a, len(accepted) - 1
    while cur > 0 and size < _CONTEXT_CHARS:
        if i >= 0 and accepted[i][1] == cur:
            pieces.append(MASK)
            size += len(MASK)
            cur = accepted[i][0]
            i -= 1
            continue
        stop = accepted[i][1] if i >= 0 else 0
        take = norm[max(stop, cur - (_CONTEXT_CHARS - size)):cur]
        newline = max(take.rfind("\n"), take.rfind("\r"))
        if newline >= 0:
            pieces.append(take[newline + 1:])
            break
        pieces.append(take)
        size += len(take)
        cur -= len(take)
    return "".join(reversed(pieces))[-_CONTEXT_CHARS:]


def _is_date_hour(norm: str, a: int, b: int) -> bool:
    """숫자열 run [a, b) 전체가 정상 달력 날짜 + 시이고 바로 뒤에 `:분` 이 오는지(R1). 달력에 없는 날짜는 아니다."""
    m = _DATE_HOUR.fullmatch(norm, a, b)
    if m is None or _MINUTE_AFTER.match(norm, b) is None:
        return False
    year, month, day, hour = (int(g) for g in m.groups())
    if hour > 23:
        return False
    try:
        datetime.date(year, month, day)
    except ValueError:
        return False
    return True


def _plain_shape(norm: str, a: int, b: int) -> bool:
    """신규 탐지에서 빼는 정상 값 모양: 날짜+시각(R1)·소수(R2)."""
    return _is_date_hour(norm, a, b) or _DECIMAL.fullmatch(norm, a, b) is not None


def _mask_numeric_variants(text: str) -> Tuple[str, Dict[str, int]]:
    """WS-101 (#159): 기존 규칙이 놓친 전각·구분자 변형 전화·주민·카드와 문맥 있는 계좌를 원문 span 에서 가린다."""
    norm = text if text.isascii() else unicodedata.normalize("NFKC", text)
    if _NUM_HINT.search(norm) is None:
        return text, {}
    accepted: List[Tuple[int, int]] = []
    kinds: List[str] = []
    for m in _NUM_RUN.finditer(norm):
        run = m.group(0)
        groups = _NUM_GROUP.findall(run)
        digits = "".join(groups)
        if len(digits) < 10:
            continue
        cuts, at = set(), 0
        for g in groups[:-1]:
            at += len(g)
            cuts.add(at)
        kind = _numeric_kind(digits, frozenset(cuts))
        if kind is None:
            continue
        a, b = m.span()
        if (a and _WORD_CHAR.match(norm, a - 1)) or _WORD_CHAR.match(norm, b):
            continue  # 영문자·숫자에 붙은 숫자열(식별자·URL 경로) — 기존 규칙의 단어 경계와 같게(R3)
        prefix = _context(norm, a, accepted)
        plain = max(_last_end(_PLAIN_FIELD, prefix), _last_end(_MEASURE_FIELD, prefix))
        if plain > _last_end(_PII_FIELD, prefix):
            continue  # 더 가까운 명시적 정상·버전·측정 필드(주문번호·운송장·날짜·버전·소수 …) — 신규 매치만 양보
        if _plain_shape(norm, a, b) and _last_end(_PII_LABEL, prefix) <= plain:
            continue  # 날짜+시각·소수 모양 — 더 가까운 명시적 PII 표지(계좌·전화·카드 …)가 없으면 신규 매치만 양보
        if kind == "kr_account" and _ACCOUNT_WORD.search(prefix) is None:
            continue
        accepted.append((a, b))
        kinds.append(kind)
    if not accepted:
        return text, {}
    if norm is text or norm == text:
        spans = accepted
    else:
        source_map = _NormMap(text)  # 매치가 있을 때만, 이 호출에서 한 번만 만든다(매치마다 만들면 N×K)
        spans = [source_map.source(a, b) for a, b in accepted]
    out: List[str] = []
    hits: Dict[str, int] = {}
    pos = 0
    for (start, end), kind in zip(spans, kinds):
        start = max(start, pos)  # 한 원문 조각이 두 매치에 걸치면 합친다
        if end <= pos:
            continue
        out.append(text[pos:start])
        out.append(MASK)
        pos = end
        hits[kind] = hits.get(kind, 0) + 1
    out.append(text[pos:])
    return "".join(out), hits


def _mask_legacy(text: str) -> Tuple[str, Dict[str, int]]:
    """기존(v1.27.0) 규칙과 Luhn 카드 — 순서·결과 그대로."""
    hits: Dict[str, int] = {}
    result = text

    for rule in MASK_RULES:
        result, n = rule.pattern.subn(rule.replacement, result)
        if n:
            hits[rule.name] = hits.get(rule.name, 0) + n

    result, card_hits = _mask_card_numbers(result)
    if card_hits:
        hits["credit_card"] = card_hits
    return result, hits


def mask_text(text: str) -> MaskingReport:
    """문자열에서 민감정보를 마스킹한다."""
    if not text:
        return MaskingReport(text=text, hits={})

    result, hits = _mask_legacy(text)
    result, extra = _mask_numeric_variants(result)
    for name, n in extra.items():
        hits[name] = hits.get(name, 0) + n

    return MaskingReport(text=result, hits=hits)


def mask(text: str) -> str:
    """마스킹된 문자열만 반환하는 단축 함수."""
    return mask_text(text).text


def mask_mapping(data: Dict[str, object]) -> Dict[str, object]:
    """딕셔너리를 재귀적으로 마스킹한다 (로그 구조체용).

    문자열 값뿐 아니라 **키 이름이 민감 필드인 경우 값 자체를 마스킹**한다.
    `{"password": "hunter2"}` 처럼 값만 보면 평범한 문자열이라
    정규식으로는 잡히지 않기 때문이다.
    """
    masked: Dict[str, object] = {}
    for key, value in data.items():
        if isinstance(key, str) and _SENSITIVE_KEY.fullmatch(key.strip()):
            masked[key] = MASK
        elif isinstance(value, str):
            masked[key] = mask(value)
        elif isinstance(value, dict):
            masked[key] = mask_mapping(value)  # type: ignore[arg-type]
        elif isinstance(value, list):
            masked[key] = [
                mask(v) if isinstance(v, str)
                else mask_mapping(v) if isinstance(v, dict)
                else v
                for v in value
            ]
        else:
            masked[key] = value
    return masked


def find_leaks(text: str) -> List[str]:
    """마스킹 없이 남은 민감정보 종류를 반환한다 (검증용)."""
    report = mask_text(text)
    return sorted(report.hits.keys())
