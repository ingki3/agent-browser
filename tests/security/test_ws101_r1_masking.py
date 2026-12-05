"""WS-101 R1 (#159) — 독립 검증 corpus 회귀 고정과 R1~R3·위치표 1회 생성.

검증(.hermes/state/ws101/report-verify.md)이 별도 합성 값·고정 seed 로 만든 corpus 를 같은 생성 규칙으로 다시 만든다
(corpus_verify.py · sibling_verify.py 와 같은 seed·순서 — 생성 결과가 검증 JSON 의 원문과 같음을 개발 중에 대조했다).

* 음성 1,640 = 독립 음성 1,280 + 영문 식별자 경계 360. 기준(v1.27.0 규칙 = `_mask_legacy`) 대비 신규 가림 0.
* 양성 672: 전화·주민·카드·계좌의 전각/혼합·수평 구분자 — 정확히 원문 번호 span 만 가린다.

고친 것:
* R1 — 정상 달력 날짜+시(뒤에 `:분`) 모양 run 은 신규 탐지에서 뺀다. 더 가까운 명시적 PII 표지가 이긴다.
* R2 — 더 가까운 버전·소수·측정 필드 문맥과 소수 모양(점 하나 + 긴 소수부)은 신규 탐지에서 뺀다. 점 일반은 빼지 않는다.
* R3 — 신규 전화·주민·카드·계좌도 영문자·숫자에 붙은 run 은 잡지 않는다(판정 뷰 = NFKC).
* 성능 — `_NormMap` 은 매치가 있을 때만, 한 호출에서 한 번만 만든다.
"""

from __future__ import annotations

import random
from collections import Counter

import pytest

from security import masking
from security.masking import MASK, mask, mask_text

# ------------------------------------------------------------------ 독립 corpus (검증 생성 규칙 그대로, 합성 값만)


def _wide(s: str) -> str:
    return "".join(chr(ord(c) + 0xFEE0) if 33 <= ord(c) <= 126 else c for c in s)


def _checksum(s: str) -> bool:
    digits = list(map(int, s[::-1]))
    return sum(n if i % 2 == 0 else (2 * n - 9 if n > 4 else 2 * n) for i, n in enumerate(digits)) % 10 == 0


def _build_independent():
    rnd = random.Random(86205)

    def card() -> str:
        s = "5" + "".join(str(rnd.randrange(10)) for _ in range(14))
        return next(s + str(i) for i in range(10) if _checksum(s + str(i)))

    positive = []
    for i in range(12):
        nums = {"phone": ["011", f"{620 + i:03}", f"{5070 + i:04}"], "rrn": ["850623", f"24681{i:02}"],
                "card": [card()], "account": ["620", f"{57013 + i:05}", "4820"]}
        nums["card"] = [nums["card"][0][j:j + 4] for j in range(0, 16, 4)]
        for kind, groups in nums.items():
            for sep in ("/", "．", "\u2014", "\u2009", "\t", " - ", "\u2212"):
                for fw in (False, True):
                    value = sep.join(groups)
                    value = _wide(value) if fw else value
                    prefix = {"phone": "연락처: ", "rrn": "주민: ", "card": "카드: ", "account": "계좌: "}[kind]
                    positive.append((kind, prefix, prefix + value))
    negative = []

    def add(kind: str, text: str) -> None:
        negative.append((kind, text))

    for i in range(40):
        y = 2025 + i % 2
        mo = 1 + i % 12
        d = 1 + i % 28
        hr = 10 + i % 10
        mi = i % 60
        dt = f"{y}-{mo:02}-{d:02} {hr:02}:{mi:02}"
        add("date", f"이번 일정은 {dt}에 시작합니다.")
        add("time", f"운영시간 {hr:02}:{mi:02}:30, 내일 다시 방문해 주세요.")
        add("price", f"결제 완료: {18000 + i * 170:,}원, 환율 {1300 + i}.25원입니다.")
        add("order", f"은행 입금 확인, 주문번호 {725300000000 + i}가 접수되었습니다.")
        add("shipping", f"송금 확인 후 배송 조회 운송장 {683920000000 + i}를 입력하세요.")
        add("reservation", f"예약 확인: 은행 방문 예약번호 {927640000000 + i}, 시간 {hr}:30.")
        add("url", f"http://127.0.0.1/receipt/{202500000000 + i}?order={733400000000 + i}")
        add("english", f"Payment confirmed; release channel build-{i} accepted.")
        add("bank_date", f"입금 {dt} 결제 완료, 영수증을 확인하세요.")
        add("bank_date", f"예약 확인: 은행 방문 {dt}에 가능합니다.")
        add("bank_date", f"송금 처리 {dt}:05 / 완료되었습니다.")
        add("bank_number", f"은행 금액 {7000000000 + i}원 / 결제 확인")
    for _ in range(400):
        version = (f"{rnd.randrange(1, 10)}.{rnd.randrange(1000, 10000)}.{rnd.randrange(1000, 10000)}"
                   f".{rnd.randrange(1000, 10000)}")
        add("version", f"앱 업데이트 버전 {version} 설치 완료.")
        decimal = f"{rnd.randrange(1, 10)}." + "".join(str(rnd.randrange(10)) for _ in range(14))
        add("decimal", f"측정 완료: 소수 {decimal}, 결과를 저장했습니다.")
    return positive, negative


def _build_sibling():
    rows = []
    for i in range(40):
        for form in (f"A011{620 + i:03}{5070 + i:04}Z", f"A011/{620 + i:03}/{5070 + i:04}Z", f"buildA850623.24681{i:02}Z"):
            for template in ("영문 식별자 {} 정상", "http://127.0.0.1/assets/{}.png", "Payment reference {} accepted"):
                rows.append(("sibling", template.format(form)))
    return rows


IND_POSITIVE, IND_NEGATIVE = _build_independent()
SIBLING = _build_sibling()
ALL_NEGATIVE = IND_NEGATIVE + SIBLING


def _legacy(text: str) -> str:
    """기준(v1.27.0) 규칙만 — 기존 규칙 + Luhn 카드."""
    return masking._mask_legacy(text)[0]  # noqa: SLF001


def _new_kind(text: str):
    """이 숫자열이 추가 탐지의 종류 판정까지는 가는지(조건 성립 확인용) — 문맥·모양·경계 판정 전."""
    import unicodedata

    norm = unicodedata.normalize("NFKC", text)
    kinds = []
    for m in masking._NUM_RUN.finditer(norm):  # noqa: SLF001
        groups = masking._NUM_GROUP.findall(m.group(0))  # noqa: SLF001
        digits = "".join(groups)
        if len(digits) < 10:
            continue
        cuts, at = set(), 0
        for g in groups[:-1]:
            at += len(g)
            cuts.add(at)
        kind = masking._numeric_kind(digits, frozenset(cuts))  # noqa: SLF001
        if kind:
            kinds.append(kind)
    return kinds


def test_independent_corpus_shape():
    assert len(IND_POSITIVE) == 672 and len({t for _, _, t in IND_POSITIVE}) == 672
    assert Counter(k for k, _, _ in IND_POSITIVE) == {"phone": 168, "rrn": 168, "card": 168, "account": 168}
    assert len(IND_NEGATIVE) == 1280 and len(SIBLING) == 360
    assert len(ALL_NEGATIVE) == 1640 and len({t for _, t in ALL_NEGATIVE}) == 1640
    # 조건 성립: 기준은 양성 672 중 48 만 가렸다(624 미탐이 #159).
    assert sum(_legacy(t) == p + MASK for _, p, t in IND_POSITIVE) == 48
    # 조건 성립: 결함 경로가 실제로 동작하는 입력이다 — 수정 전 556 의 원인 숫자열이 종류 판정까지 간다.
    by_kind = Counter(k for k, t in IND_NEGATIVE if "credit_card" in _new_kind(t))
    assert by_kind["version"] == 37 and by_kind["decimal"] == 39
    assert sum(1 for k, t in IND_NEGATIVE if k == "bank_date" and "kr_account" in _new_kind(t)) == 120
    assert sum(1 for _, t in SIBLING if _new_kind(t)) == 360


@pytest.mark.parametrize("kind,prefix,text", IND_POSITIVE, ids=[f"{k}-{i}" for i, (k, _, _) in enumerate(IND_POSITIVE)])
def test_independent_positive_exact_span(kind, prefix, text):
    assert mask(text) == prefix + MASK, (kind, text)


@pytest.mark.parametrize("kind,text", ALL_NEGATIVE, ids=[f"{k}-{i}" for i, (k, _) in enumerate(ALL_NEGATIVE)])
def test_independent_negative_no_new_mask(kind, text):
    assert mask(text) == _legacy(text), (kind, text)


def test_independent_census():
    new = Counter(k for k, t in ALL_NEGATIVE if mask(t) != _legacy(t))
    missed = Counter(k for k, p, t in IND_POSITIVE if mask(t) != p + MASK)
    assert new == Counter() and missed == Counter()


# ------------------------------------------------------------------ R1 — 날짜+시각


@pytest.mark.parametrize("text", [
    "입금 2024-12-05 14:25",
    "입금 2024/12/05 14:25",
    "입금 2024.12.05 14:25:36",
    "송금 2024. 12. 05. 09:05 완료",
    "은행 방문 2024-02-29 23:59",                      # 윤년
    "입금 ２０２４－１２－０５　１４：２５",              # 전각 날짜·구분자·콜론
    "입금 ２０２４／１２／０５ １４:２５",
    "예금주 확인 2024-12-05\u00a014:25",
])
def test_r1_date_time_not_new_masked(text):
    assert _new_kind(text)  # 조건 성립: 날짜+시 run 이 종류 판정(계좌 10자리)까지 간다
    assert mask(text) == _legacy(text) == text


@pytest.mark.parametrize("text", [
    "입금 2024-13-05 14:25",   # 월 13
    "입금 2024-12-32 14:25",   # 일 32
    "입금 2023-02-29 14:25",   # 평년 2/29
    "입금 2024-12-05 24:25",   # 시 24
    "입금 2024-12-05 14 이후",  # 뒤에 :분 없음 — 날짜+시각 모양이 아니다
    "입금 2024-12-05 14:75",   # 분 75
])
def test_r1_non_calendar_not_excluded(text):
    assert mask(text) != text  # 날짜·시각이 아닌 값은 예외로 빼지 않는다(계좌 문맥이면 가린다)


@pytest.mark.parametrize("text,expected", [
    ("계좌 2024-12-05 14:25", "계좌 " + MASK + ":25"),
    ("입금 계좌: 2024-12-05 14:25", "입금 계좌: " + MASK + ":25"),
    ("날짜 확인 계좌 2024-12-05 14:25", "날짜 확인 계좌 " + MASK + ":25"),
    ("계좌 날짜 2024-12-05 14:25", None),  # 정상 필드가 더 가깝다
])
def test_r1_closer_pii_label_wins(text, expected):
    assert mask(text) == (text if expected is None else expected)


# ------------------------------------------------------------------ R2 — 버전·소수·측정


def _luhn_decimal(int_part: str, frac_len: int, seed: int) -> str:
    rnd = random.Random(seed)
    for _ in range(100_000):
        frac = "".join(str(rnd.randrange(10)) for _ in range(frac_len))
        # 소수부만으로는 Luhn 이 아니게(기존 카드 규칙이 소수부만 따로 가리는 경우는 이 시험의 대상이 아니다)
        if masking._luhn_valid(int_part + frac) and not masking._luhn_valid(frac):  # noqa: SLF001
            return f"{int_part}.{frac}"
    raise AssertionError((int_part, frac_len))


_CARD_DOTTED = "4111.1111.1111.1111"


@pytest.mark.parametrize("word", ["버전", "빌드", "소수", "측정", "좌표", "위도", "경도", "수치", "값", "version", "Version",
                                  "ver", "v", "build", "decimal"])
def test_r2_measure_field_wins_over_new_card(word):
    text = f"{word} {_CARD_DOTTED} 확인"
    assert _new_kind(text) == ["credit_card"]  # 조건 성립
    assert mask(text) == _legacy(text) == text
    # 더 가까운 명시적 PII 필드가 그 예외를 이긴다
    assert mask(f"{word} 카드 {_CARD_DOTTED}") == f"{word} 카드 {MASK}"


@pytest.mark.parametrize("text", [
    "결과 " + _luhn_decimal("6", 14, 1) + " 저장",
    "결과 " + _luhn_decimal("7", 15, 2) + " 저장",
    "출력 " + _luhn_decimal("43", 12, 3),
    "출력 " + _luhn_decimal("314", 10, 4) + "!",
])
def test_r2_decimal_shape_not_new_masked(text):
    assert _new_kind(text) == ["credit_card"]  # 조건 성립: 문맥 낱말 없이 모양만으로 카드 판정까지 간다
    assert mask(text) == _legacy(text) == text


@pytest.mark.parametrize("text,expected", [
    # 점 일반은 빼지 않는다 — 점 구분 카드·전화·주민은 여전히 가린다
    (f"결제 {_CARD_DOTTED} 승인", f"결제 {MASK} 승인"),
    ("문의 010.7394.8261", "문의 " + MASK),
    ("문의 010.73948261", "문의 " + MASK),          # 정수부가 0 으로 시작 — 소수 모양이 아니다
    ("본인 900101.1234567", "본인 " + MASK),        # 정수부 6자리 — 소수 모양이 아니다
    # 소수 모양이어도 더 가까운 PII 표지가 이긴다
    ("카드 " + _luhn_decimal("6", 14, 1), "카드 " + MASK),
    ("계좌 110.347928615", "계좌 " + MASK),
    ("입금 110.347928615", "입금 110.347928615"),  # 거래 문맥 낱말은 표지가 아니다 — 소수 모양 양보
])
def test_r2_dots_not_blanket_excluded(text, expected):
    assert mask(text) == expected


@pytest.mark.parametrize("text", ["server 4111.1111.1111.1111", "TV 4111.1111.1111.1111"])
def test_r2_english_word_inside_other_word_is_not_field(text):
    assert mask(text) == text.split(" ")[0] + " " + MASK


# ------------------------------------------------------------------ R3 — 단어 경계


@pytest.mark.parametrize("text", [
    "영문 식별자 A0116205070Z 정상",
    "http://127.0.0.1/assets/A0116205070Z.png",
    "Payment reference A011/620/5070Z accepted",
    "buildA850623.2468100Z",
    "영문 Ａ０１１６２０５０７０Ｚ 정상",            # 전각 영문도 영문
    "id_0116205070 끝",
    "x4111.1111.1111.1111",
    "4111.1111.1111.1111y",
    "계좌 A110347928615",
    "계좌 110-347928-615Q",
    "계좌 ｂ１１０－３４７９２８－６１５",
])
def test_r3_word_boundary_kept(text):
    assert _new_kind(text)  # 조건 성립
    assert mask(text) == _legacy(text) == text


@pytest.mark.parametrize("text,expected", [
    ("연락처 ０１１６２０５０７０로 전화", "연락처 " + MASK + "로 전화"),   # 한글 조사는 영문자·숫자가 아니다
    ("(011/620/5070)", "(" + MASK + ")"),
    ("계좌 110-347928-615.", "계좌 " + MASK + "."),
    ("계좌 A-110-347928-615", "계좌 A-" + MASK),
])
def test_r3_non_word_neighbours_still_masked(text, expected):
    assert mask(text) == expected


# ------------------------------------------------------------------ 성능 — 위치표는 한 호출에 한 번


def _spy_builds(monkeypatch):
    built = []
    real = masking._NormMap  # noqa: SLF001

    class Spy(real):  # type: ignore[misc, valid-type]
        def __init__(self, text: str) -> None:
            built.append(len(text))
            super().__init__(text)

    monkeypatch.setattr(masking, "_NormMap", Spy)
    return built


@pytest.mark.parametrize("count", [1, 25, 100, 400])
def test_position_map_built_once_per_call(monkeypatch, count):
    built = _spy_builds(monkeypatch)
    line = "가" * 200 + " 계좌 ６２０－５７０１３－４８２０ 끝\n"
    text = line * count
    out = mask_text(text)
    assert out.text == ("가" * 200 + " 계좌 " + MASK + " 끝\n") * count
    assert out.hits == {"kr_account": count}
    assert built == [len(text)]


def test_position_map_not_built_without_match_or_for_ascii(monkeypatch):
    built = _spy_builds(monkeypatch)
    assert mask("가" * 5000 + " 입금 ２０２４－１２－０５ １４：２５").endswith("１４：２５")
    assert mask(("계좌 620-57013-4820 끝\n") * 50) == ("계좌 " + MASK + " 끝\n") * 50  # ASCII: 뷰 = 원문
    assert built == []


def test_context_scans_only_its_window():
    # 매치마다 문서 앞까지 줄 시작을 찾으면(rfind) 입력 길이 × 매치 수가 된다 — 판정 창 근처만 본다.
    scanned = []

    class Probe(str):
        def rfind(self, sub, start=None, end=None):  # type: ignore[override]
            lo = 0 if start is None else start
            hi = len(self) if end is None else end
            scanned.append(hi - lo)
            return super().rfind(sub, *(x for x in (start, end) if x is not None))

    norm = Probe("가" * 100_000 + " 계좌 620-57013-4820")
    a = len(norm) - len("620-57013-4820")
    assert masking._context(norm, a, []) == "가" * 16 + " 계좌 "  # noqa: SLF001
    assert all(n <= 64 for n in scanned), scanned
    # 줄바꿈은 여전히 문맥을 끊는다
    assert masking._context("계좌\n 620-57013-4820", 4, []) == " "  # noqa: SLF001
