"""WS-105 시험 보조: 공개 번호 할당원만 결정적으로 고정한다(골든·바이트 비교 시험용).

서버 경로의 `@eN` 은 서버 전체 비중복 번호(상태 폴더 구간 예약)라, 같은 시험 안에서 서버를 둘 띄우거나 관찰을 거듭하면 번호가
기준(관찰마다 @e1 부터)과 달라진다. 바이트 비교·골든 시험은 **할당원만** 관찰마다 1 부터 세도록 고정해 나머지 표시(요약·참조 관계·
토큰·잘림·승인·순서)를 기준과 그대로 비교한다. 정규식 일괄 마스킹·골든 재생성 대신 쓴다. 번호 규칙 자체(비중복·유지·거부)는
`test_ws105_id_lifecycle.py` 가 따로 검증한다.
"""

from __future__ import annotations

from typing import Any


def pin_allocator(monkeypatch: Any) -> None:
    """IdSource.reuse_map(관찰마다 _build_result 가 한 번 부름)에서 할당원 카운터를 1 로 되돌리고 번호 유지를 끈다 — 관찰마다
    기준과 같은 @e1..@eN(번호 유지·미공개 번호 재사용을 켜 두면 되돌린 카운터와 유지 번호가 겹칠 수 있다)."""
    from perception import public_ids

    def reuse_map(self: Any, engine: Any) -> Any:
        self.allocator._next, self.allocator._end = 1, 1 << 60
        getattr(engine, "_spare", {}).clear()
        return {}

    monkeypatch.setattr(public_ids.IdSource, "reuse_map", reuse_map)
    monkeypatch.setattr(public_ids.PublicPerceptionEngine, "_pending_reuse", lambda self, shown: {})
