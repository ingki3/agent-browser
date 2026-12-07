"""WS-101 R3 (#159 축소안): 전각 숫자 입력은 원문에서 한 번만 판정한다.

최종 출력의 정의:
* ``ascii(최종 출력) == base_mask(view)`` — view 는 전각 숫자 ０–９ 만 ASCII 로 바꾼 같은 길이 문장.
* hits 는 ``base_mask(view)`` 의 hits 와 같다.
* 가려지지 않은 글자는 원문 글자 그대로다(전각은 전각으로 남는다).

R2 는 기존 처리 결과를 다시 변환하는 2단 방식이라 아래 네 사례가 ASCII 오라클과 달랐다
(``.hermes/state/ws101/report-verify-r2.md`` B1·B2). 기대값은 base(0a74856) 를 ASCII 판에 돌린 값이다.

퍼즈 회귀의 기대값은 ``tests/security/data/ws101_r3_fuzz_oracle.json`` 에서 읽는다(base 코드는 시험에
없다). 생성기: ``.hermes/state/ws101/r3/gen_fuzz_oracle.py`` — 원천은 검증 R2 의 독립 퍼즈 corpus
``fresh-fuzz.jsonl`` 이고, R2 불일치 4,359행이 들어 있는 seed 는 전부 남겼다.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from security.masking import MASK, mask, mask_text

DATA = json.loads(
    (Path(__file__).parent / "data" / "ws101_r3_fuzz_oracle.json").read_text(encoding="utf-8")
)
FW = "".join(chr(0xFF10 + i) for i in range(10))
TO_FW = str.maketrans("0123456789", FW)
TO_ASCII = str.maketrans(FW, "0123456789")
ASCII_DIGITS = set("0123456789")


def _build_mixed(ascii_text: str, bits: str) -> str:
    out, k = [], 0
    for ch in ascii_text:
        if ch in ASCII_DIGITS:
            out.append(ch.translate(TO_FW) if bits[k] == "1" else ch)
            k += 1
        else:
            out.append(ch)
    return "".join(out)


def _variants(row: dict) -> dict[str, str]:
    a = row["ascii"]
    return {"ascii": a, "full": a.translate(TO_FW), "mixed": _build_mixed(a, row["mixed"])}


def _expected(row: dict) -> tuple[str, dict]:
    return row.get("expected", row["ascii"]), row.get("hits", {})


# ---------------------------------------------------------------- 검증 R2 의 네 사례 (B1·B2)


@pytest.mark.parametrize(
    "raw, expected, hits",
    [
        pytest.param(
            "Bearer abc１２３",
            f"Bearer {MASK}",
            {"bearer_token": 1},
            id="bearer_fullwidth_tail",
        ),
        pytest.param(
            "０１０ 7394 8261 4111 1111 1111 1111",
            f"{MASK} {MASK}",
            {"kr_phone": 1, "credit_card": 1},
            id="phone_then_adjacent_card",
        ),
        pytest.param(
            "v２.１３.５８９９ ０１０ ５９１１ ４５０２ ４８９８７９５７９４８５４９２９ 끝",
            f"v２.１３.５８９９ {MASK} {MASK}끝",
            {"kr_phone": 1, "credit_card": 1},
            id="version_and_card_candidate_overlap",
        ),
        pytest.param(
            "４７６３ ９０８２ ２４９６ ６７７３ eyJabc１２３.def１２３４５.ghi６７８９０",
            f"{MASK} {MASK}",
            {"jwt": 1, "credit_card": 1},
            id="card_then_jwt_whitespace",
        ),
    ],
)
def test_verify_r2_cases_match_ascii_oracle(raw, expected, hits):
    rep = mask_text(raw)
    assert rep.text == expected
    assert rep.hits == hits


# ---------------------------------------------------------------- 원문 글자 복원


def test_unmasked_glyphs_keep_original_width():
    """가려지지 않은 숫자는 원문 폭 그대로 — 전각은 전각, 반각은 반각."""
    s = "번호１2 ０１０-７３９４-８２６１ v２.1３ 카드 ４１１１ 1111 １１１１ 1111 끝９"
    rep = mask_text(s)
    assert rep.text == f"번호１2 {MASK} v２.1３ 카드 {MASK}끝９"
    assert rep.hits == {"kr_phone": 1, "credit_card": 1}


def test_template_group_keeps_original_glyphs():
    """치환 템플릿의 그룹(\\1)과 뒤 꼬리 글자도 원문 그대로 남는다.

    base 는 규칙을 순차 적용하므로 json_secret_field 가 앞선 ``[REDACTED]`` 의 ``[REDACTED`` 를 다시
    가려 ``]`` 가 하나 더 붙는다. ASCII 판과 같은 결과여야 한다(순차 적용 재현).
    """
    s = "ｘ authorization: Bearer x１２\n끝 ０１０-１２３４-５６７８ 다음１"
    rep = mask_text(s)
    assert rep.text == f"ｘ authorization: {MASK}]\n끝 {MASK} 다음１"
    assert rep.hits == {"authorization_header": 1, "json_secret_field": 1, "kr_phone": 1}


def test_hits_are_counted_on_the_view():
    """hits 는 원문이 아니라 판정 뷰 기준이다(원문만 보면 전각 번호를 못 센다)."""
    rep = mask_text("A ０１０-７３９４-８２６１ B 카드 ４１１１ １１１１ １１１１ １１１１ C")
    assert rep.hits == {"kr_phone": 1, "credit_card": 1}
    assert rep.text == f"A {MASK} B 카드 {MASK}C"


# ---------------------------------------------------------------- 독립 퍼즈 ASCII 오라클 회귀


def test_fuzz_oracle_fixture_shape():
    assert DATA["base_commit"] == "0a74856"
    assert DATA["source"].endswith("verify-r2/fresh-fuzz.jsonl")
    assert DATA["source_rows"] == 18000
    assert DATA["r2_mismatch_rows"] == 4359
    kept = sum(len(r.get("r2_mismatch", [])) for r in DATA["seeds"])
    assert kept == 4359, "R2 불일치 행은 전부 들어 있어야 한다"
    assert len(DATA["seeds"]) == DATA["seeds_kept"] >= 3000
    kinds = {k for r in DATA["seeds"] for k in r.get("hits", {})}
    assert {"credit_card", "kr_phone", "kr_rrn", "bearer_token", "jwt", "email"} <= kinds


@pytest.mark.parametrize("variant", ["ascii", "full", "mixed"])
def test_fuzz_matches_ascii_oracle(variant):
    bad = []
    for row in DATA["seeds"]:
        raw = _variants(row)[variant]
        exp_text, exp_hits = _expected(row)
        rep = mask_text(raw)
        if rep.text.translate(TO_ASCII) != exp_text or rep.hits != exp_hits:
            bad.append((row["seed"], raw, rep.text, exp_text, rep.hits, exp_hits))
        elif variant == "ascii" and rep.text != exp_text:
            bad.append((row["seed"], "ascii-bytes", rep.text, exp_text))
    assert not bad, f"{len(bad)}건 불일치, 첫 3건: {bad[:3]}"


def test_fuzz_r2_mismatch_rows_all_match():
    """R2 HEAD 에서 어긋난 4,359행을 하나씩 다시 잰다."""
    n = 0
    bad = []
    for row in DATA["seeds"]:
        vs = _variants(row)
        exp_text, exp_hits = _expected(row)
        for variant in row.get("r2_mismatch", []):
            n += 1
            rep = mask_text(vs[variant])
            if rep.text.translate(TO_ASCII) != exp_text or rep.hits != exp_hits:
                bad.append((row["seed"], variant))
    assert n == 4359
    assert not bad, f"{len(bad)}건 불일치: {bad[:10]}"


def test_fuzz_fullwidth_variant_never_leaves_ascii_digits():
    """전부 전각인 입력에서 출력에 ASCII 숫자가 생기면 원문 복원이 빠진 것이다."""
    bad = []
    for row in DATA["seeds"]:
        out = mask(row["ascii"].translate(TO_FW))
        if ASCII_DIGITS & set(out):
            bad.append((row["seed"], out))
    assert not bad, f"{len(bad)}건, 첫 3건: {bad[:3]}"


def test_fuzz_mixed_variant_keeps_digit_widths():
    """혼합 입력: 출력 숫자의 폭 배열은 입력 숫자 폭 배열의 부분열이어야 하고, 전각이 늘지 않는다."""
    bad = []
    for row in DATA["seeds"]:
        raw = _variants(row)["mixed"]
        out = mask(raw)
        in_w = [ch in FW for ch in raw if ch in FW or ch in ASCII_DIGITS]
        out_w = [ch in FW for ch in out if ch in FW or ch in ASCII_DIGITS]
        it = iter(in_w)
        if not all(any(w == x for x in it) for w in out_w):
            bad.append((row["seed"], raw, out))
    assert not bad, f"{len(bad)}건, 첫 3건: {bad[:3]}"
