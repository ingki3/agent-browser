"""WS-101 R2 (#159 축소안): 전각 숫자 ０–９ 만 ASCII 로 본 판정 뷰에 기존 규칙을 적용한다.

오라클: 전각 숫자 문장 s_fw 의 가림 결과를, 전각 숫자를 ASCII 로 되돌려 비교하면
base(0a74856) 가 ascii(s_fw) 에 낸 결과와 같아야 한다(가린 위치·개수·hits).

기대값은 base 코드를 여기서 복제하지 않고 고정 파일
``tests/security/data/ws101_fullwidth_oracle.json`` 에서 읽는다. 생성 방법은
``.hermes/state/ws101/report-dev-r2.md`` 와 파일의 ``generator`` 필드에 있다.

범위 밖(#307): 전각 하이픈·``/``·기타 구분자 변형, 계좌번호, NFKC 전체, 문맥 예외.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from security.masking import MASK, mask, mask_text

ORACLE = json.loads(
    (Path(__file__).parent / "data" / "ws101_fullwidth_oracle.json").read_text(encoding="utf-8")
)
FW = "".join(chr(0xFF10 + i) for i in range(10))
TO_FW = str.maketrans("0123456789", FW)
TO_ASCII = str.maketrans(FW, "0123456789")
BASE_KEYS = {
    "authorization_header", "set_cookie_header", "cookie_header", "url_token_param",
    "json_secret_field", "bearer_token", "jwt", "kr_rrn", "email", "kr_phone", "credit_card",
}


def _mask_positions(text: str) -> list[int]:
    out, i = [], text.find(MASK)
    while i >= 0:
        out.append(i)
        i = text.find(MASK, i + len(MASK))
    return out


def _expected(row: dict) -> tuple[str, dict]:
    return row.get("expected", row["ascii"]), row.get("hits", {})


# ---------------------------------------------------------------- 오라클 시험


def test_oracle_corpus_is_the_past_corpus():
    """지난 corpus(dev·verify·verify-r1·ws101-evidence)를 모두 썼는지 고정한다."""
    sources = ORACLE["sources"]
    assert ORACLE["base_commit"] == "0a74856"
    assert any(k.startswith(".hermes/verify/ws101/verify/") for k in sources)
    assert any(k.startswith(".hermes/verify/ws101/verify-r1/") for k in sources)
    assert any(k.startswith(".hermes/plans/ws101-evidence/") for k in sources)
    assert len(ORACLE["rows"]) == 5967
    # 가림이 실제로 일어나는 표본이 있어야 오라클이 무언가를 잰다(규칙 4).
    masked = [r for r in ORACLE["rows"] if "expected" in r]
    assert len(masked) == 106
    kinds = {k for r in masked for k in r["hits"]}
    assert {"credit_card", "kr_phone", "kr_rrn"} <= kinds


def test_oracle_fullwidth_matches_base_ascii():
    """모든 문장의 전각판이 ASCII 판 base 결과와 위치·개수·hits 까지 같다."""
    bad = []
    for row in ORACLE["rows"]:
        s_fw = row["ascii"].translate(TO_FW)
        exp_text, exp_hits = _expected(row)
        rep = mask_text(s_fw)
        got = rep.text.translate(TO_ASCII)
        if (
            got != exp_text
            or _mask_positions(got) != _mask_positions(exp_text)
            or rep.hits != exp_hits
        ):
            bad.append((row["ascii"], got, exp_text, rep.hits, exp_hits))
    assert not bad, f"{len(bad)}건 불일치, 첫 5건: {bad[:5]}"


def test_oracle_fullwidth_masks_where_base_ascii_masks():
    """양성 106건: 전각판도 같은 개수만큼 가린다(변환이 꺼지면 0이 된다)."""
    n_expected = n_got = 0
    for row in ORACLE["rows"]:
        if "expected" not in row:
            continue
        n_expected += row["expected"].count(MASK)
        n_got += mask(row["ascii"].translate(TO_FW)).count(MASK)
    assert n_expected > 0
    assert n_got == n_expected


# ---------------------------------------------------------------- 바이트 동일


def test_ascii_inputs_byte_identical_to_base():
    bad = []
    for row in ORACLE["rows"]:
        exp_text, exp_hits = _expected(row)
        rep = mask_text(row["ascii"])
        if rep.text != exp_text or rep.hits != exp_hits:
            bad.append(row["ascii"])
    assert not bad, bad[:5]


@pytest.mark.parametrize("case", ORACLE["identity"], ids=lambda c: c["input"][:24] or "empty")
def test_no_fullwidth_digit_inputs_byte_identical_to_base(case):
    """한글·이모지·전각 영문·다른 유니코드 숫자: 수정 전 출력과 바이트 동일."""
    assert not any(ch in FW for ch in case["input"])
    rep = mask_text(case["input"])
    assert rep.text.encode("utf-8") == case["expected"].encode("utf-8")
    assert rep.hits == case["hits"]


# ---------------------------------------------------------------- 혼합·멱등


@pytest.mark.parametrize("case", ORACLE["mixed"], ids=lambda c: c["input"][:24])
def test_mixed_inputs_match_base_ascii(case):
    rep = mask_text(case["input"])
    assert rep.text.translate(TO_ASCII) == case["expected_ascii"]
    assert rep.hits == case["hits"]
    assert set(rep.hits) <= BASE_KEYS


def test_half_and_fullwidth_in_one_number():
    rep = mask_text("010-７３９４-8261")
    assert rep.text == MASK
    assert rep.hits == {"kr_phone": 1}


def test_ascii_and_fullwidth_numbers_in_one_sentence():
    rep = mask_text("A 010-7394-8261 B ０１０-７３９４-８２６１ C")
    assert rep.text == f"A {MASK} B {MASK} C"
    assert rep.hits == {"kr_phone": 2}


def test_mask_keeps_surrounding_fullwidth_bytes_in_place():
    """가린 span 밖의 전각 숫자·문자는 원문 그대로 남는다(위치 보존)."""
    s = "번호１ ０１０-７３９４-８２６１ 끝２"
    assert mask(s) == f"번호１ {MASK} 끝２"


@pytest.mark.parametrize("case", ORACLE["mixed"], ids=lambda c: c["input"][:24])
def test_idempotent_on_masked_output(case):
    once = mask(case["input"])
    assert mask(once) == once


def test_luhn_still_applies_to_fullwidth_card():
    assert mask("카드 ４１１１ １１１１ １１１１ １１１１ 끝") == f"카드 {MASK}끝"
    assert mask("카드 ４１１１ １１１１ １１１１ １１１２ 끝") == "카드 ４１１１ １１１１ １１１１ １１１２ 끝"


def test_word_boundary_still_applies_to_fullwidth_phone():
    for s in ("x０１０-７３９４-８２６１", "０１０-７３９４-８２６１９", "a８５０６２３-２４６８１００"):
        assert mask(s) == s


# ---------------------------------------------------------------- 범위 밖 (#307)


@pytest.mark.parametrize(
    "s",
    [
        "연락처: ０１０－７３９４－８２６１",  # 전각 하이픈 U+FF0D
        "연락처: ０１０／７３９４／８２６１",  # 전각 슬래시
        "연락처: 010/7394/8261",              # ASCII 슬래시
        "연락처: ０１０/７３９４/８２６１",
    ],
)
def test_out_of_scope_separator_variants_stay_unmasked(s):
    """범위 밖(#307): 구분자 변형은 이번 변경이 가리지 않는다. #307 에서 다룬다."""
    assert mask(s) == s
