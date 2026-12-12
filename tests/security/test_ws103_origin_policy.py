"""WS-103 (#317) — 비밀값 입력 출처 규칙의 설정·판정 단위 시험 (브라우저 없음, 합성 값만).

- BoundSecrets: origins 생략 = https + 유효 포트 443 + 기존 점 경계 하위 도메인. origins 명시 = 그 목록만(정확한 scheme·
  host·유효 포트). IP 는 정확 일치만, 비표준 IPv4·모호한 표기·빈 목록·userinfo·경로·쿼리·조각은 설정 오류.
- 일반 SecretStore(--secrets): 파일 전체 소문자 ``origins=`` 메타행 또는 생성자·from_env 의 origins/any_origin 인자.
  정책 누락·충돌·형식 오류는 SecretsPolicyError(원문 없는 문구). 메타행은 치환 키가 아니다. 대문자 ORIGINS 는 예전대로 키.
"""
from __future__ import annotations

import os

import pytest

from security.credentials import BoundSecrets, Credential, CredentialError, CredentialStore, credential_allows_url
from security.secrets import SecretsError, SecretsPolicyError, SecretStore

SYN = "SynthSecretValue-103"


def bound(domain="login.test", origins=None):
    return BoundSecrets(Credential(domain=domain, username="synthetic-user", password=SYN, origins=origins))


# -- BoundSecrets 기본 규칙 ------------------------------------------------------------------------------


@pytest.mark.parametrize("origin", ["https://login.test", "https://accounts.login.test", "https://login.test:443",
                                    "https://a.b.login.test"])
def test_default_record_allows_https_443_and_subdomains(origin):
    assert bound().allowed_origin(origin) is True


@pytest.mark.parametrize("origin", [
    "http://login.test",                 # http(기본 레코드)
    "https://login.test:8443",           # 같은 host 다른 포트
    "http://login.test:443",
    "https://evil-login.test",           # 접미사 닮은 꼴
    "https://login.test.evil.io",
    "null",                              # 불투명(data:·sandbox)
    "",
    "file://",
    "https://xn--lgin-qqa.test",         # 다른 IDN
])
def test_default_record_refuses_other_scheme_port_or_host(origin):
    assert bound().allowed_origin(origin) is False


def test_default_allowed_for_url_compat():
    b = bound("naver.com")
    assert b.allowed_for("https://nid.naver.com/nidlogin.login")
    assert not b.allowed_for("http://nid.naver.com/nidlogin.login")
    assert not b.allowed_for("https://nid.naver.com:8443/")


def test_explicit_origins_replace_default():
    b = bound("login.test", origins=("http://login.test:8080", "https://sso.login.test:8443"))
    assert b.allowed_origin("http://login.test:8080")
    assert b.allowed_origin("https://sso.login.test:8443")
    assert not b.allowed_origin("https://login.test")          # 기본값을 대체한다
    assert not b.allowed_origin("http://login.test")           # 80 != 8080
    assert not b.allowed_origin("http://sub.login.test:8080")  # 명시 항목은 하위 도메인 확장 없음


def test_explicit_default_port_is_effective_port():
    b = bound("login.test", origins=("https://login.test:443",))
    assert b.allowed_origin("https://login.test")


def test_ip_record_exact_only():
    b = bound("127.0.0.1", origins=("http://127.0.0.1:8080",))
    assert b.allowed_origin("http://127.0.0.1:8080")
    assert not b.allowed_origin("http://127.0.0.1:8081")
    d = bound("192.0.2.1")
    assert d.allowed_origin("https://192.0.2.1")
    assert not d.allowed_origin("https://x.192.0.2.1")


@pytest.mark.parametrize("domain", ["127.1", "0x7f.0.0.1", "017.0.0.1", "2130706433", "1.2.3.04", "faß.test",
                                    "로그인.test", ""])
def test_nonstandard_ipv4_or_ambiguous_domain_is_config_error(domain):
    with pytest.raises(CredentialError) as exc:
        Credential(domain=domain, username="u", password=SYN)
    assert SYN not in str(exc.value)


@pytest.mark.parametrize("origins", [
    (),                                   # 빈 목록
    ("https://user@login.test",),         # userinfo
    ("https://login.test/",),             # 경로
    ("https://login.test/path",),
    ("https://login.test?x=1",),          # 쿼리
    ("https://login.test#f",),            # 조각
    ("ftp://login.test",),                # scheme
    ("https://login.test.",),             # 끝점(브라우저는 다른 출처)
    ("https://faß.login.test",),          # 비 ASCII
    ("https://login.test:0443",),         # 앞자리 0 포트
    ("https://login.test:70000",),
    ("https://other.test",),              # 레코드 범위 밖
    ("https://login.test", "https://login.test:443"),  # 중복(유효 포트 같음)
    ("login.test",),                      # scheme 없음
])
def test_bad_explicit_origins_are_config_errors(origins):
    with pytest.raises(CredentialError) as exc:
        Credential(domain="login.test", username="u", password=SYN, origins=origins)
    msg = str(exc.value)
    assert SYN not in msg
    for raw in origins:
        assert raw not in msg  # 원문 없는 문구


def test_yaml_origins_field(tmp_path):
    p = tmp_path / "c.yaml"
    p.write_text("credentials:\n  - domain: login.test\n    username: u1\n    password: 'x1'\n"
                 "    origins: ['http://login.test:8080']\n  - domain: other.test\n    username: u2\n    password: 'x2'\n")
    p.chmod(0o600)
    store = CredentialStore.from_file(p)
    assert store.secrets_for("http://login.test:8080/").allowed_origin("http://login.test:8080")
    assert not store.secrets_for("https://login.test/").allowed_origin("https://login.test")
    assert store.secrets_for("https://other.test/").allowed_origin("https://other.test")


@pytest.mark.parametrize("body", ["    origins: []\n", "    origins: 'https://login.test'\n",
                                  "    origins: ['https://login.test/x']\n", "    origins: [1]\n"])
def test_yaml_bad_origins_rejected(tmp_path, body):
    p = tmp_path / "c.yaml"
    p.write_text("credentials:\n  - domain: login.test\n    username: u1\n    password: 'x1'\n" + body)
    p.chmod(0o600)
    with pytest.raises(CredentialError):
        CredentialStore.from_file(p)


def test_longest_record_selected_and_no_parent_fallback():
    store = CredentialStore([Credential(domain="login.test", username="u", password="p1"),
                             Credential(domain="sso.login.test", username="u", password="p2",
                                        origins=("https://sso.login.test:8443",))])
    child = store.secrets_for("https://sso.login.test/")
    assert child.domain == "sso.login.test"
    # 출처가 맞지 않아도 부모 레코드(login.test 기본 규칙이면 허용)로 대체하지 않는다.
    assert not child.allowed_origin("https://sso.login.test")


def test_login_flow_same_record_semantics():
    cred = Credential(domain="login.test", username="u", password=SYN)
    assert credential_allows_url(cred, "https://nid.login.test/x")
    assert not credential_allows_url(cred, "http://nid.login.test/x")
    assert not credential_allows_url(cred, "https://nid.login.test:8443/x")
    explicit = Credential(domain="login.test", username="u", password=SYN, origins=("http://login.test:8080",))
    assert credential_allows_url(explicit, "http://login.test:8080/form")
    assert not credential_allows_url(explicit, "https://login.test/form")


# -- 일반 SecretStore 정책 ---------------------------------------------------------------------------------


def write(tmp_path, text, mode=0o600):
    p = tmp_path / "s.env"
    p.write_text(text)
    p.chmod(mode)
    return p


def test_constructor_requires_policy():
    with pytest.raises(SecretsPolicyError) as exc:
        SecretStore({"X-KEY": SYN})
    assert SYN not in str(exc.value)
    assert "origins" in str(exc.value) and "any_origin" in str(exc.value)


def test_constructor_conflict_and_bad_values():
    with pytest.raises(SecretsPolicyError):
        SecretStore({"X-KEY": SYN}, origins=("https://a.test",), any_origin=True)
    for bad in ((), ("https://a.test/x",), ("https://a.test", "https://a.test:443"), ("http://127.1",)):
        with pytest.raises(SecretsPolicyError) as exc:
            SecretStore({"X-KEY": SYN}, origins=bad)
        assert all(raw not in str(exc.value) for raw in bad)


def test_constructor_policies():
    one = SecretStore({"X-KEY": SYN}, origins=("https://a.test", "http://127.0.0.1:8080"))
    assert one.origin_bound and one.allowed_origin("https://a.test") and one.allowed_origin("http://127.0.0.1:8080")
    assert not one.allowed_origin("https://sub.a.test")    # 일반 저장소 origins 는 정확 일치
    assert not one.allowed_origin("http://127.0.0.1:8081")
    assert not one.allowed_origin("null")
    anyo = SecretStore({"X-KEY": SYN}, any_origin=True)
    assert not anyo.origin_bound and anyo.allowed_origin("null")
    single = SecretStore({"X-KEY": SYN}, origins="https://a.test")  # 문자열 하나 = 항목 하나
    assert single.allowed_origin("https://a.test")


def test_from_file_meta_line(tmp_path):
    p = write(tmp_path, f"# c\norigins=https://one.test,https://two.test:8443\nX-KEY={SYN}\nORIGINS=keep-as-key\n")
    store = SecretStore.from_file(p)
    assert store.origin_bound
    assert store.allowed_origin("https://one.test") and store.allowed_origin("https://two.test:8443")
    assert not store.allowed_origin("https://two.test")
    assert not store.is_key("origins")             # 메타행은 치환 키가 아니다
    assert store.resolve("ORIGINS").value == "keep-as-key"  # 대문자 키 의미는 그대로
    assert len(store) == 2


@pytest.mark.parametrize("text", [
    f"X-KEY={SYN}\n",                                                # 누락
    f"origins=\nX-KEY={SYN}\n",                                      # 빈 값
    f"origins=https://a.test\norigins=https://b.test\nX-KEY={SYN}\n",  # 행 중복
    f"origins=https://a.test,https://a.test:443\nX-KEY={SYN}\n",     # 항목 중복
    f"origins=https://a.test,\nX-KEY={SYN}\n",                       # 빈 항목
    f"origins=https://a.test/login\nX-KEY={SYN}\n",                  # 경로
    f"origins=a.test\nX-KEY={SYN}\n",                                # 형식
    f"Origins=https://a.test\nX-KEY={SYN}\n",                        # 모호한 대소문자
])
def test_from_file_policy_errors_without_raw_text(tmp_path, text):
    p = write(tmp_path, text)
    with pytest.raises(SecretsPolicyError) as exc:
        SecretStore.from_file(p)
    msg = str(exc.value)
    assert SYN not in msg and "a.test" not in msg and "b.test" not in msg
    assert "origins=" in msg  # 고치는 법


def test_from_file_any_origin_and_conflict(tmp_path):
    plain = write(tmp_path, f"X-KEY={SYN}\n")
    store = SecretStore.from_file(plain, any_origin=True)
    assert not store.origin_bound and store.resolve("X-KEY").resolved
    meta = write(tmp_path, f"origins=https://a.test\nX-KEY={SYN}\n")
    with pytest.raises(SecretsPolicyError) as exc:
        SecretStore.from_file(meta, any_origin=True)
    assert "--secrets-any-origin" in str(exc.value)


def test_from_file_existing_errors_preserved(tmp_path):
    with pytest.raises(SecretsError) as missing:
        SecretStore.from_file(tmp_path / "none.env")
    assert not isinstance(missing.value, SecretsPolicyError)
    loose = write(tmp_path, f"origins=https://a.test\nX-KEY={SYN}\n", mode=0o644)
    with pytest.raises(SecretsError) as perm:
        SecretStore.from_file(loose)
    assert "권한" in str(perm.value) and not isinstance(perm.value, SecretsPolicyError)


def test_from_env_policy(monkeypatch):
    monkeypatch.setenv("WS103_SYN_X-KEY", SYN)
    with pytest.raises(SecretsPolicyError):
        SecretStore.from_env(prefix="WS103_SYN_")
    store = SecretStore.from_env(prefix="WS103_SYN_", origins=("https://a.test",))
    assert store.is_key("X-KEY") and store.allowed_origin("https://a.test")
    assert not SecretStore.from_env(prefix="WS103_SYN_", any_origin=True).origin_bound
    assert os.environ.get("WS103_SYN_X-KEY") == SYN


def test_repr_has_no_values():
    s = SecretStore({"X-KEY": SYN}, origins=("https://a.test",))
    assert SYN not in repr(s)
    assert SYN not in repr(bound())
