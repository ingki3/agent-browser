"""비밀값 입력 출처(origin) 규칙 (WS-103 #317).

비밀값(BoundSecrets·`--secrets` 저장소)을 입력해도 되는 곳을 **브라우저가 쓰는 출처 3요소**(scheme·host·유효 포트)로
판정한다. 페이지 주소 문자열이 아니라 실제 입력 노드가 속한 문서의 실효 출처(격리 world 의 ``self.origin`` — srcdoc·
about:blank 는 상속한 출처, data:·sandbox 는 ``"null"``)를 받는다(판독은 ``actions.dispatcher``).

설정 표기(명시 origin)는 엄격하게 받는다 — 브라우저와 다르게 읽힐 수 있는 표기는 설정 오류로 거부한다:
  - scheme 은 http·https 만. userinfo·경로(``/`` 포함)·쿼리·조각이 있으면 오류.
  - host 는 ASCII(국제화 도메인은 punycode ``xn--`` 로 적는다 — 파이썬 내장 IDNA 는 ``faß`` 를 ``fass`` 로 바꿔 브라우저와
    다르다), 끝의 점 금지(브라우저는 끝점을 보존해 다른 출처가 된다), 숫자로 끝나는 host 는 표준 4부분 10진 IPv4 만
    (``127.1``·``0x7f.0.0.1``·``017.0.0.1`` 같은 비표준 표기는 오류), IPv6 는 ``[...]`` 표기.
  - 포트는 1~65535 의 10진수(앞자리 0 금지). 없으면 scheme 기본(https 443, http 80).

판정에 쓰는 페이지 출처는 브라우저 직렬화 그대로다(이미 정규화됨). ``"null"``·http(s) 아님·해석 불가는 허용하지 않는다.
이 모듈의 오류 문구에는 설정 원문을 싣지 않는다(stderr 안내가 원문 없이 나가게).
"""

from __future__ import annotations

import ipaddress
import re
from typing import FrozenSet, Iterable, Optional, Tuple
from urllib.parse import urlsplit

#: (scheme, host, 유효 포트). host 는 소문자 ASCII, IPv6 는 괄호 없이 압축 표기.
Origin = Tuple[str, str, int]

DEFAULT_PORTS = {"https": 443, "http": 80}

_LABEL_RE = re.compile(r"^[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?$")
_NUMERIC_LAST_RE = re.compile(r"^(?:0x[0-9a-f]*|[0-9]+)$")
_ORIGIN_RE = re.compile(r"^(?P<scheme>[A-Za-z][A-Za-z0-9+.-]*)://(?P<authority>[^/?#]*)(?P<rest>.*)$", re.S)


class OriginError(ValueError):
    """설정 origin·도메인 표기 오류. 메시지에 원문을 싣지 않는다."""


def _ipv4_like(host: str) -> bool:
    """브라우저가 IPv4 로 해석하는 꼴(마지막 라벨이 숫자·0x 16진)인가 — WHATWG URL 규칙."""
    labels = host.split(".")
    if labels and labels[-1] == "" and len(labels) > 1:
        labels = labels[:-1]
    return bool(labels) and bool(_NUMERIC_LAST_RE.match(labels[-1]))


def normalize_host(raw: str, *, allow_trailing_dot: bool) -> str:
    """설정 host 를 비교용 표기로 — 모호하면 OriginError.

    allow_trailing_dot: 기존 도메인 레코드 규칙(끝점 제거)용. 명시 origin 은 False(끝점 = 다른 출처라 모호).
    """
    if not isinstance(raw, str):
        raise OriginError("host 가 문자열이 아닙니다")
    host = raw.strip()
    if not host:
        raise OriginError("host 가 비어 있습니다")
    if not host.isascii():
        raise OriginError("host 에 ASCII 가 아닌 글자가 있습니다 — 국제화 도메인은 punycode(xn--) 로 적으십시오")
    if host.startswith("[") or ":" in host:
        inner = host[1:-1] if host.startswith("[") and host.endswith("]") else None
        if inner is None:
            raise OriginError("IPv6 주소는 [ ] 로 감싸 적으십시오")
        try:
            return ipaddress.IPv6Address(inner).compressed
        except ValueError:
            raise OriginError("IPv6 주소 형식이 잘못됐습니다") from None
    host = host.lower()
    if host.endswith("."):
        if not allow_trailing_dot:
            raise OriginError("host 끝에 점(.)을 붙이지 마십시오 — 브라우저는 끝점이 있는 주소를 다른 출처로 봅니다")
        host = host.rstrip(".")
        if not host:
            raise OriginError("host 가 비어 있습니다")
    if _ipv4_like(host):
        try:
            addr = ipaddress.IPv4Address(host)
        except ValueError:
            raise OriginError("IPv4 주소는 표준 4부분 10진 표기(예: 192.0.2.1)만 받습니다") from None
        if str(addr) != host:
            raise OriginError("IPv4 주소는 표준 4부분 10진 표기(예: 192.0.2.1)만 받습니다")
        return host
    labels = host.split(".")
    if len(host) > 253 or not all(_LABEL_RE.match(label) for label in labels):
        raise OriginError("host 형식이 잘못됐습니다(영문 소문자·숫자·하이픈 라벨을 점으로 잇습니다)")
    return host


def is_ip(host: str) -> bool:
    try:
        ipaddress.ip_address(host)
    except ValueError:
        return False
    return True


def parse_config_origin(raw: str) -> Origin:
    """설정에 적힌 명시 origin(`https://host[:port]`) — 모호하거나 형식이 틀리면 OriginError."""
    if not isinstance(raw, str):
        raise OriginError("origin 이 문자열이 아닙니다")
    text = raw.strip()
    m = _ORIGIN_RE.match(text)
    if not m:
        raise OriginError("origin 은 https://host[:port] 꼴로 적습니다")
    scheme = m.group("scheme").lower()
    if scheme not in DEFAULT_PORTS:
        raise OriginError("origin 의 scheme 은 http 나 https 만 받습니다")
    if m.group("rest"):
        raise OriginError("origin 에 경로·쿼리·조각(/ ? #)을 붙이지 마십시오 — https://host[:port] 까지만 적습니다")
    authority = m.group("authority")
    if "@" in authority:
        raise OriginError("origin 에 사용자 정보(@)를 넣지 마십시오")
    if authority.startswith("["):
        end = authority.find("]")
        if end < 0:
            raise OriginError("IPv6 주소는 [ ] 로 감싸 적으십시오")
        host_part, port_part = authority[: end + 1], authority[end + 1:]
    else:
        host_part, sep, port = authority.partition(":")
        port_part = sep + port
    if port_part:
        if not port_part.startswith(":") or not port_part[1:].isdigit() or not port_part[1:].isascii():
            raise OriginError("origin 의 포트는 :숫자 꼴로 적습니다")
        digits = port_part[1:]
        if digits.startswith("0") or not 1 <= int(digits) <= 65535:
            raise OriginError("origin 의 포트는 1~65535 (앞자리 0 없이) 입니다")
        port_no = int(digits)
    else:
        port_no = DEFAULT_PORTS[scheme]
    host = normalize_host(host_part, allow_trailing_dot=False)
    return scheme, host, port_no


def parse_origin_list(items: Iterable[str]) -> FrozenSet[Origin]:
    """명시 origin 목록 — 빈 목록·중복·형식 오류는 OriginError(몇 번째 항목인지만 알린다)."""
    if isinstance(items, str):
        items = [items]
    out = []
    for i, item in enumerate(items, 1):
        try:
            parsed = parse_config_origin(item)
        except OriginError as exc:
            raise OriginError(f"{i}번째 origin: {exc}") from None
        if parsed in out:
            raise OriginError(f"{i}번째 origin 이 앞 항목과 중복됩니다")
        out.append(parsed)
    if not out:
        raise OriginError("origin 목록이 비어 있습니다")
    return frozenset(out)


def parse_page_origin(serialized: object) -> Optional[Origin]:
    """브라우저가 직렬화한 실효 출처(``self.origin``) → 3요소. 불투명(``"null"``)·http(s) 아님·해석 불가는 None."""
    if not isinstance(serialized, str) or not serialized or serialized == "null":
        return None
    try:
        parts = urlsplit(serialized)
        port = parts.port
    except ValueError:
        return None
    scheme = (parts.scheme or "").lower()
    if scheme not in DEFAULT_PORTS or parts.username or parts.password or parts.path or parts.query \
            or parts.fragment:
        return None
    host = parts.hostname or ""
    if not host:
        return None
    if ":" in host:
        try:
            host = ipaddress.IPv6Address(host).compressed
        except ValueError:
            return None
    return scheme, host.lower(), port if port is not None else DEFAULT_PORTS[scheme]


def url_origin(url: str) -> Optional[Origin]:
    """http(s) 주소 문자열의 출처(경로 무시) — 주소로만 판정하는 직접 입력 경로(login_flow)·호환 API 용."""
    try:
        parts = urlsplit(url or "")
        port = parts.port
    except ValueError:
        return None
    scheme = (parts.scheme or "").lower()
    host = parts.hostname or ""
    if scheme not in DEFAULT_PORTS or not host:
        return None
    if ":" in host:
        try:
            host = ipaddress.IPv6Address(host).compressed
        except ValueError:
            return None
    return scheme, host.lower(), port if port is not None else DEFAULT_PORTS[scheme]


def default_rule_allows(domain: str, origin: Optional[Origin]) -> bool:
    """기본 레코드 규칙: https + 유효 포트 443 + host 가 domain 이거나 점 경계 하위 도메인(IP 는 정확 일치만).

    페이지 host 의 끝점은 기존 도메인 규칙대로 떼고 비교한다."""
    if origin is None:
        return False
    scheme, host, port = origin
    if scheme != "https" or port != 443:
        return False
    host = host.rstrip(".")
    if not host or not domain:
        return False
    if is_ip(host) or is_ip(domain):
        return host == domain
    return host == domain or host.endswith("." + domain)


def host_in_scope(host: str, domain: str) -> bool:
    """명시 origin 의 host 가 레코드 도메인 범위(자신 또는 점 경계 하위, IP 는 정확 일치)인가."""
    if is_ip(host) or is_ip(domain):
        return host == domain
    return host == domain or host.endswith("." + domain)
