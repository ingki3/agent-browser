"""WS-101 (#159) — 공유 가림(mask_text)이 전각 숫자·구분자 변형과 문맥 있는 계좌번호도 가린다.

확정(.hermes/plans/ws101-evidence/v2-confirmed.md #159): 기존 규칙·Luhn 을 먼저 그대로 돌리고, 추가 탐지만 문자열 전체
NFKC 판정 뷰에서 한다. 가림은 원문 span 에만. 계좌는 숫자열 전체 10–14자리 + 같은 줄 앞 20자 안의 계좌·입금·송금·
은행·예금주. 신규 매치는 더 가까운 정상 필드(주문·운송장·예약·재고번호·가격·금액·일시·날짜·송장)면 가리지 않고, 더
가까운 PII 필드가 그 예외를 이긴다. 숫자열 일부만 자르지 않고 줄바꿈·HTML 경계를 넘지 않는다.

corpus 는 리뷰 증거(masking_probe.py)와 같은 합성 값이다: 양성 4종 × 구분자 16 × 일반/전각 = 128회, 음성 264건.
"""

from __future__ import annotations

import unicodedata

import pytest

from interface.observability import StepRecord
from security import masking
from security.masking import MASK, _luhn_valid, mask, mask_text

# ------------------------------------------------------------------ corpus (합성 값만)

_SEPS = ["", "-", " ", "/", ".", " / ", "\u2010", "\u2011", "\u2013", "\u2212", "\u00a0", "\u202f", "\u3000",
         "\uff0f", "\uff0e", "\uff0d"]
_GROUPS = [("phone", ["010", "7394", "8261"]), ("rrn", ["900101", "1234567"]),
           ("card", ["4111", "1111", "1111", "1111"]), ("account", ["110", "347928", "615"])]


def _fw(s: str) -> str:
    return "".join(chr(ord(c) + 0xFEE0) if "!" <= c <= "~" else c for c in s)


def _positive():
    rows = []
    for kind, groups in _GROUPS:
        for sep in _SEPS:
            for wide in (False, True):
                number = sep.join(groups)
                number = _fw(number) if wide else number
                prefix = "계좌: " if kind == "account" else "연락처: "
                rows.append((kind, prefix, prefix + number))
    return rows


def _negative():
    rows = []
    for i in range(30):
        rows += [
            f"일정 {2020 + i}/12/05 14:25:36",
            f"가격 {12000 + i:,}원 / $ {300 + i}.95",
            f"은행 입금 주문번호 {820000000000 + i}",
            f"송금 안내 운송장 {830000000000 + i}",
            f"은행 예약번호 {840000000000 + i}",
            f"Bank transfer reference item-{i} version 3.14.159",
            f"http://127.0.0.1/bank?q=deposit&order={850000000000 + i}",
            f"예금주 안내 재고번호 {860000000000 + i}",
        ]
    for i in range(8):
        rows += [f"합성{i} 주문번호: 010/7000/{8000 + i}", f"합성{i} 예약번호: 900101.12345{60 + i}",
                 f"합성{i} 운송장: 4111.1111.1111.1111"]
    return rows


POSITIVE = _positive()
NEGATIVE = _negative()


def _legacy(text: str) -> str:
    """기준(v1.27.0) 규칙만 — 기존 규칙 + Luhn 카드."""
    return masking._mask_legacy(text)[0]  # noqa: SLF001


def test_corpus_shape():
    assert len(POSITIVE) == 128 and len({t for _, _, t in POSITIVE}) == 116
    assert len(NEGATIVE) == 264 and len(set(NEGATIVE)) == 264
    # 조건 성립: 기준은 양성 128 중 17 만 가렸다(이 사각이 #159) — 측정 대상이 실제로 동작하는 입력이다.
    assert sum(_legacy(t) != t for _, _, t in POSITIVE) == 17


# ------------------------------------------------------------------ 양성: 128회 전부, 원문 span 만 가림


@pytest.mark.parametrize("kind,prefix,text", POSITIVE, ids=[f"{k}-{i}" for i, (k, _, _) in enumerate(POSITIVE)])
def test_positive_masked_exactly_on_source_span(kind, prefix, text):
    out = mask_text(text)
    assert out.text == prefix + MASK, (kind, text, out.text)  # 앞 문구는 원문 그대로, 번호 전체(구분자 포함)만 가림
    assert out.masked


# ------------------------------------------------------------------ 음성: 264건, 기준 대비 신규 가림 0


@pytest.mark.parametrize("text", NEGATIVE)
def test_negative_no_new_mask(text):
    assert mask(text) == _legacy(text) == text


def test_negative_census_zero():
    assert sum(mask(t) != _legacy(t) for t in NEGATIVE) == 0


# ------------------------------------------------------------------ 계좌 문맥: 낱말 5개 × 거리, 같은 줄 앞 20자


@pytest.mark.parametrize("word", ["계좌", "입금", "송금", "은행", "예금주"])
@pytest.mark.parametrize("gap,masked", [(0, True), (4, True), (8, True), (12, True), (20, False), (30, False),
                                        (40, False)])
def test_account_context_window(word, gap, masked):
    text = word + ": " + "가" * gap + " 110-347928-615"
    out = mask(text)
    if masked:
        assert out == word + ": " + "가" * gap + " " + MASK
    else:
        assert out == text


@pytest.mark.parametrize("text,expected", [
    # 더 가까운 정상 필드가 신규 매치를 막는다
    ("입금 주문번호 110347928615", None),
    ("은행 금액 1103479286", None),
    ("송금 일시 2024-12-05 14:25", None),
    # 더 가까운 명시적 PII 필드는 그 예외를 이긴다
    ("주문번호 확인 후 입금 110-347928-615", "주문번호 확인 후 입금 " + MASK),
    ("예약 연락처 ０１０／７３９４／８２６１", "예약 연락처 " + MASK),
    ("주문 카드 ４１１１　１１１１　１１１１　１１１１", "주문 카드 " + MASK),
    # 계좌 낱말 없이 계좌 모양만 — 가리지 않음
    ("참조 110-347928-615", None),
])
def test_closer_field_context(text, expected):
    assert mask(text) == (text if expected is None else expected)


# ------------------------------------------------------------------ 경계: 일부만 자르지 않음·줄바꿈/HTML 을 넘지 않음


@pytest.mark.parametrize("text", [
    "계좌: 110-347928-615-77777",        # 숫자열 전체 17자리 — 앞 12자리만 잘라 계좌로 잡지 않는다
    "계좌: 110347928615777",              # 구분자 없는 15자리 — 앞 10~14자리만 잘라 잡지 않는다
    "참조: ０１０７３９９８２６１９９",      # 전각 13자리 — 앞 11자리만 잘라 전화로 잡지 않는다
])
def test_no_partial_digit_run(text):
    digits = "".join(unicodedata.normalize("NFKC", c) for c in text if unicodedata.normalize("NFKC", c).isdigit())
    assert not _luhn_valid(digits)
    assert mask(text) == _legacy(text) == text


@pytest.mark.parametrize("text", [
    "계좌: 110\n347928-615",
    "계좌: 110<b>347928</b>615",
    "계좌\n110-347928-615",
    "연락처 ０１０<span>７３９４</span>８２６１",
    "계좌: 110-347-928",                 # 9자리
    "계좌: 110-347928-61500-1",          # 14자리 초과(15)
])
def test_boundaries_not_crossed(text):
    digits = "".join(unicodedata.normalize("NFKC", c) for c in text if unicodedata.normalize("NFKC", c).isdigit())
    assert not _luhn_valid(digits) or len(digits) < 13
    assert mask(text) == _legacy(text) == text


def test_existing_newline_mask_not_restored():
    # 기존 전화 규칙([-\s]?)은 줄바꿈을 넘어 가렸다 — 새 규칙이 그 구간을 되돌리지 않는다.
    text = "전화 010\n7394\n8261"
    assert _legacy(text) == "전화 " + MASK
    assert mask(text) == "전화 " + MASK


def test_digit_run_glued_to_existing_mask_kept():
    text = "연락처 010-7394-8261 그리고 계좌 110 347928 615"
    assert mask(text) == "연락처 " + MASK + " 그리고 계좌 " + MASK


# ------------------------------------------------------------------ 원문 보존: 확장·축약 Unicode 와 정확한 위치


@pytest.mark.parametrize("raw,expected", [
    ("🙂 ㍿ 連絡 ０１０／７３９４／８２６１ ㍻ tail", "🙂 ㍿ 連絡 " + MASK + " ㍻ tail"),
    ("㍿㍿㍿ 계좌 １１０－３４７９２８－６１５ 끝", "㍿㍿㍿ 계좌 " + MASK + " 끝"),
    # 축약: 조합형 한글(초성+중성+종성)과 결합 부호 — NFKC 로 줄어도 원문 위치가 어긋나지 않는다
    ("\u1100\u1161\u11a8 e\u0301 계좌 110 347928 615 끝", "\u1100\u1161\u11a8 e\u0301 계좌 " + MASK + " 끝"),
    ("\u110b\u1167\u11ab\u1105\u1161\u11a8\u110e\u1165 ０１０－７３９４－８２６１ ﬁ", "\u110b\u1167\u11ab\u1105\u1161\u11a8\u110e\u1165 " + MASK + " ﬁ"),
    # 확장: 위첨자·원문자 숫자도 판정 뷰에서는 숫자 — 그 원문 글자 전체만 가린다
    ("계좌 ¹¹⁰-347928-615 끝", "계좌 " + MASK + " 끝"),
    ("ＡＢＣ 계좌 110-347928-615 ＸＹＺ", "ＡＢＣ 계좌 " + MASK + " ＸＹＺ"),
    ("예금주 ㈜합성 ⑴ 110 347928 615", "예금주 ㈜합성 ⑴ " + MASK),
])
def test_source_preserved_around_mask(raw, expected):
    assert mask(raw) == expected


@pytest.mark.parametrize("raw", [
    "Authorization: Synthetic *** Beta",
    "Cookie:\nSyntheticValue",
    "pwⅾ=SyntheticAlpha",                # NFKC 로 pwd= 가 되지만 기존 비숫자 규칙에 전처리를 하지 않는다
    "ｐａｓｓｗｏｒｄ＝SyntheticAlpha",
    "ＡＢＣ　ＤＥＦ ① ② ③",
])
def test_non_numeric_rules_not_preprocessed(raw):
    assert mask(raw) == _legacy(raw)


# ------------------------------------------------------------------ 멱등


_IDEMPOTENT = [t for _, _, t in POSITIVE] + NEGATIVE + [
    "계좌: 1234567890123, 1234567890",
    "계좌:  110-347928-615,  1234567890",
    "계좌 110-347928-615 / 입금 220-447928-715 / 송금 330-547928-815 / 은행 440-647928-915",
    "🙂 ㍿ 連絡 ０１０／７３９４／８２６１ ㍻ tail",
    "전화 010\n7394\n8261",
]


@pytest.mark.parametrize("text", _IDEMPOTENT)
def test_idempotent(text):
    once = mask(text)
    assert mask(once) == once


def test_context_sees_earlier_masks_in_same_call():
    # 앞 20자 판정은 이 호출에서 먼저 가린 숫자열을 MASK 로 본다 — 두 번째 호출의 입력과 같은 문맥이라 멱등이다.
    text = "계좌:  110-347928-615,  1234567890"
    assert len("계좌:  110-347928-615,  ") > 20  # 조건 성립: 원문으로 세면 '계좌'가 20자 밖
    assert mask(text) == "계좌:  " + MASK + ",  " + MASK


# ------------------------------------------------------------------ 무매치 긴 입력: 위치표를 만들지 않는다


def test_no_position_map_without_match(monkeypatch):
    built = []
    real = masking._NormMap  # noqa: SLF001

    class Spy(real):  # type: ignore[misc, valid-type]
        def __init__(self, text: str) -> None:
            built.append(len(text))
            super().__init__(text)

    monkeypatch.setattr(masking, "_NormMap", Spy)
    long_ascii = "ordinary-text " * 15000
    long_korean = "일반 문장과 숫자 12 345 " * 8000 + "일정 2024/12/05 14:25:36 "
    long_wide = "전각 ＡＢＣ　테스트 " * 15000
    for text in (long_ascii, long_korean, long_wide):
        assert len(text) > 100_000
        assert mask(text) == text
    assert built == []
    # 조건 성립: 매치가 있으면 위치표를 만든다(원문에 확장 문자가 있을 때)
    assert mask(long_wide + " 계좌 １１０－３４７９２８－６１５") == long_wide + " 계좌 " + MASK
    assert built == [len(long_wide) + len(" 계좌 １１０－３４７９２８－６１５")]


# ------------------------------------------------------------------ 위치표 성질: 문자열 전체 NFKC 와 원문 조각 경계


_POOL = (list("0123456789 -/.ab\n<>") + ["０", "１", "９", "－", "／", "　", "\u00a0", "\u2011", "㍿", "①", "⑴", "¹",
                                            "ﬁ", "\u0301", "\u0323", "e", "\u1100", "\u1161", "\u11a8", "가", "ㅏ",
                                            "\u0b47", "\u0b3e", "\u0dd9", "\u0dcf", "Ａ", "😀", "計"])


@pytest.mark.parametrize("seed", range(40))
def test_norm_map_matches_whole_string_nfkc(seed):
    import random

    rnd = random.Random(seed)
    text = "".join(rnd.choice(_POOL) for _ in range(rnd.choice([50, 900, 9000])))
    norm = unicodedata.normalize("NFKC", text)
    nm = masking._NormMap(text)  # noqa: SLF001
    for a in range(0, len(norm), max(1, len(norm) // 400)):
        s, e = nm.source(a, a + 1)
        head, upto = unicodedata.normalize("NFKC", text[:s]), unicodedata.normalize("NFKC", text[:e])
        # 원문 조각 [s, e) 의 앞뒤가 문자열 전체 NFKC 의 경계와 정확히 맞고, 그 조각이 뷰 위치 a 를 덮는다
        assert norm.startswith(head) and norm.startswith(upto), (seed, a)
        assert len(head) <= a < len(upto), (seed, a, s, e)


def test_match_across_position_map_block_edge():
    filler = "가" * 4090
    text = filler + " 연락처 ０１０-7394-８２６１ 끝"
    assert text.index("-") > 4096 > text.index("０")  # 조건 성립: 블록 경계(4096 뒤 첫 ASCII)가 번호 안에 걸린다
    assert mask(text) == filler + " 연락처 " + MASK + " 끝"


def test_position_map_block_edge_never_splits_composition():
    # 4096 자리에 조합형 초성+중성이 걸친다 — 블록 끝을 다음 ASCII 앞으로 맞추지 않으면 NFKC 길이가 어긋난다.
    head = "가" * 4095 + "\u1100\u1161"
    text = head + " 계좌 １１０－３４７９２８－６１５ 끝"
    assert len(unicodedata.normalize("NFKC", head)) == 4096  # 조건 성립: 두 자모가 한 글자로 합성
    assert mask(text) == head + " 계좌 " + MASK + " 끝"


# ------------------------------------------------------------------ 소비 경로: 공유 facade(StepTracer)만


def test_step_tracer_consumes_shared_mask():
    summary = "연락처 ０１０－７３９４－８２６１ / 계좌 110 347928 615"
    rec = StepRecord("synthetic", 1, "observe_page", 1, True, 0, observation_summary=summary)
    assert rec.to_masked_dict()["observation_summary"] == "연락처 " + MASK + " / 계좌 " + MASK


def test_not_wired_into_public_text():
    from security import public_text

    text = "연락처 ０１０－７３９４－８２６１"
    assert public_text(text) == text  # public_url·일반 로그 경로에는 새로 연결하지 않는다(범위 밖)
