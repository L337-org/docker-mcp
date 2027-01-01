import base64
import json
import random
import re
import secrets
import textwrap
import time
import uuid
from pathlib import Path

import pytest

from docker_mcp.redaction import rules, settings
from docker_mcp.redaction.settings import NameRules, parse_names
from docker_mcp.redaction.store import MAX_DISCOVERED_MATCH_LENGTH


@pytest.fixture(autouse=True)
def _default_names(monkeypatch):
    monkeypatch.setattr(settings, "_names", NameRules())


def _found(text: str) -> list[str]:
    return sorted({text[span.start : span.end] for span in rules.find(text)})


def _jwt(header: dict) -> str:
    def part(obj: dict) -> str:
        return base64.urlsafe_b64encode(json.dumps(obj).encode()).decode().rstrip("=")

    return f"{part(header)}.{part({'sub': 'someone', 'iat': 1700000000})}.{secrets.token_urlsafe(32)}"


# Token-shaped fixtures are built at run time from random characters, never written out whole: a
# realistic token in source is a secret as far as any scanner is concerned (SK.1.3), fake or not.
def _alnum(n: int) -> str:
    alphabet = "abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789"
    return "".join(secrets.choice(alphabet) for _ in range(n))


_PEM_KEY = "-----BEGIN RSA PRIVATE KEY-----\nMIIEow" + _alnum(40) + "\n-----END RSA PRIVATE KEY-----"
_GITHUB = "gh" + "p_" + _alnum(36)
_STRIPE = "sk_" + "live_" + _alnum(24)
_SLACK = "xox" + "b-" + "".join(secrets.choice("0123456789") for _ in range(12)) + "-" + _alnum(16)
_AWS_KEY_ID = "AK" + "IA" + "".join(secrets.choice("ABCDEFGHIJKLMNOPQRSTUVWXYZ234567") for _ in range(16))
# Distinct characters, so the entropy is exactly log2 of the length (4.32 bits at 20, 5.32 at 40) and
# always meets the rules' thresholds; a plain random draw falls under them by chance a few times in a
# hundred at these lengths, which is the rules' known behaviour, not something these tests examine.
_RANDOM_40 = "".join(
    secrets.SystemRandom().sample("abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789", 40)
)


@pytest.mark.parametrize(
    ("text", "secret"),
    [
        (f"key:\n{_PEM_KEY}\nend", _PEM_KEY),
        (f"token {_GITHUB} here", _GITHUB),
        (f"key {_STRIPE} x", _STRIPE),
        (f"slack {_SLACK} x", _SLACK),
        (f"aws {_AWS_KEY_ID} x", _AWS_KEY_ID),
        ("Authorization: Bearer abc.def-ghi_jkl", "abc.def-ghi_jkl"),
        ("authorization=Basic dXNlcjpwYXNz", "dXNlcjpwYXNz"),
        ("Proxy-Authorization: Negotiate YIIBhgYGKwYBBQUCoIIBejCCAXag", "YIIBhgYGKwYBBQUCoIIBejCCAXag"),
        ("Authorization: hunter", "hunter"),  # no type, and nothing after it
        ("authorization=hunter method=GET", "hunter"),  # a log's `name=value`, not a sentence
        ("authorization:hunter GET /", "hunter"),
        ("authorization=Abc123XYZtoken status=200", "Abc123XYZtoken"),  # not a type with its parameters
        ("Authorization: Qm9iOnBhc3N3b3Jk path=/v2", "Qm9iOnBhc3N3b3Jk"),
        ("Authorization: 'hunter'", "hunter"),
        ("Authorization: Bearer\n  abc.def-ghi", "abc.def-ghi"),
        ("curl -H 'Authorization: Bearer abc.def-ghi' http://x", "abc.def-ghi"),  # without the closing quote
        ("Authorization: Bearer ab'cd12", "ab'cd12"),
        ('curl -H "Authorization: Basic dXNlcjpwYXNzMQ=" -H "A: b"', "dXNlcjpwYXNzMQ="),
        ("X-Api-Key: plainkeyvalue", "plainkeyvalue"),
        ("Cookie: session=abc123; theme=dark", "session=abc123; theme=dark"),
        ("postgres://app:s3cretpw@db:5432/app", "s3cretpw"),
        ("Server=db;User Id=sa;Password=Pa55word!;", "Pa55word!"),
        (f"API_TOKEN={_RANDOM_40[:20]}", _RANDOM_40[:20]),
        (f'{{"client_secret": "{_RANDOM_40[:24]}"}}', _RANDOM_40[:24]),
        (f"blob {_RANDOM_40}", _RANDOM_40),
    ],
)
def test_each_rule_finds_its_credential(text, secret):
    assert secret in _found(text)


@pytest.mark.parametrize(
    ("header", "secret"),
    [
        ("ApiKey k3y-value", "k3y-value"),
        ("apikey hunter", "hunter"),
        ("Splunk 0a1b2c3d-1111-2222-3333-444455556666", "0a1b2c3d-1111-2222-3333-444455556666"),
        ("SSWS 00QCjAl4MlV", "00QCjAl4MlV"),
        ("Token token=k3yvalue", "token=k3yvalue"),
        ('Digest username="bob", realm="a b", response="6629fae4"', 'username="bob", realm="a b", response="6629fae4"'),
        ("AWS4-HMAC-SHA256 Credential=ID/eu, Signature=ab12", "Credential=ID/eu, Signature=ab12"),
        ("Splunk abcdefabcdef", "abcdefabcdef"),
        ("sso-key ABCdef123:xyz789", "ABCdef123:xyz789"),
        ("hmac 1a2b3c4d5e6f7a8b", "1a2b3c4d5e6f7a8b"),
    ],
)
def test_the_credential_after_a_known_type_of_authorization_is_found_and_not_the_type(header, secret):
    # Taking the type for the credential would leave the credential itself in clear.
    assert _found(f"Authorization: {header}") == [secret]


@pytest.mark.parametrize(
    ("first", "second"),
    [("Acme", "k3yvalue99"), ("AcmeKey", "abcdEFGH"), ("X-Acme", "id=ab, sig=cd"), ("AbcDefGhiJkl", "path=/v2")],
)
def test_an_unknown_type_is_replaced_with_what_follows_it_since_either_may_be_the_credential(first, second):
    assert _found(f"Authorization: {first} {second}") == sorted([first, second])


@pytest.mark.parametrize(
    ("text", "secret"),
    [
        ("authorization=AbcDefToken status=200", "AbcDefToken"),
        ("Authorization: Abc123XYZtoken abcdEFGH1 x", "Abc123XYZtoken"),
        ('curl -H "Authorization: Token abc1=" -H "A: b"', "abc1="),
    ],
)
def test_what_follows_a_credential_is_left_alone(text, secret):
    assert _found(text) == [secret]


_JSON_HEADERS = [
    ("Authorization", "Bearer {}"),
    ("authorization", "{}"),
    ("Proxy-Authorization", "ApiKey {}"),
    ("X-Api-Key", "{}"),
    ("X-Auth-Token", "{}"),
    ("Cookie", "{}"),
    ("Set-Cookie", "{}"),
]


@pytest.mark.parametrize(("name", "value"), _JSON_HEADERS)
@pytest.mark.parametrize(
    "write",
    [
        pytest.param(json.dumps, id="json"),
        pytest.param(lambda entry: json.dumps(entry, separators=(",", ":")), id="compact"),
        pytest.param(lambda entry: json.dumps(entry, indent=2), id="indented"),
        pytest.param(lambda entry: json.dumps({"log": json.dumps(entry)}), id="in a log line"),
        pytest.param(lambda entry: json.dumps([json.dumps({"log": json.dumps(entry)})]), id="in a log line in JSON"),
        pytest.param(lambda entry: json.dumps({name: [value] for name, value in entry.items()}), id="list"),
        pytest.param(repr, id="python"),
    ],
)
def test_a_header_in_json_is_found(name, value, write):
    # Exactly the credential, without the quote or the backslash after it, or it would not be known elsewhere.
    secret = ("session=" if "Cookie" in name else "") + _alnum(12) + "9"
    assert _found(write({name: value.format(secret), "Host": "x"})) == [secret]


def test_parameters_in_json_are_found_whole():
    text = json.dumps({"Authorization": 'Digest username="bob", response="6629fae4"', "Host": "x"})
    assert _found(text) == [r"username=\"bob\", response=\"6629fae4\""]


@pytest.mark.parametrize(
    "text",
    [
        '{"authorization": null}',
        '{"authorization": true, "x-api-key": false}',
        '{"authorization": {"enabled": true}}',
        '{"cookie": "connect.sid"}',  # the name of one, in an application's settings
    ],
)
def test_a_setting_named_after_a_header_is_left_alone(text):
    assert _found(text) == []


def test_a_backslash_or_a_quote_inside_a_header_value_is_part_of_it():
    assert _found(r"Authorization: Bearer ab\cd12\'ef") == [r"ab\cd12\'ef"]
    assert _found("curl -H 'X-Api-Key: ab'cd12' http://x") == ["ab'cd12"]


def test_every_header_in_a_text_is_looked_at():
    text = "Authorization: Bearer one1\nauthorization: denied by policy\nAuthorization: Basic two2"
    assert _found(text) == ["one1", "two2"]
    # Each on one line, where the second could be read as parameters of the first, or as its credential.
    assert "two2" in _found("Authorization: One Proxy-Authorization=Basic two2")
    assert "two2" in _found("Authorization: Digest a=one1, authorization=Basic two2")
    assert "two2" in _found("Authorization: One Proxy-Authorization:BasicAuth two2 Authorization: Basic two2")


@pytest.mark.parametrize(
    "text",
    [
        # What BuildKit says when a build may not pull its base image.
        "pull access denied for x, repository does not exist or may require authorization: server message: "
        "insufficient_scope: authorization failed",
        "authorization: Denied by policy",
        "Authorization: Forbidden resource",
        "authorization: HTTP 401",
        "authorization: denied: no such user",
    ],
)
def test_a_sentence_about_authorization_is_left_alone(text):
    assert _found(text) == []


@pytest.mark.parametrize("text", ["via", "expired.", "name is empty", "Name is EMPTY, sorry", "hunter"])
def test_ordinary_words_are_recognised(text):
    assert rules.is_plain_words(text)


@pytest.mark.parametrize(
    "text",
    ["", " ", "...", "hunter2", "correct-horse", "xKdPqLmZ", "HunterTwo", "abcdefghijklmnopqrstuvwxyz", "3600", "p*w"],
)
def test_anything_that_may_be_made_up_is_not_ordinary_words(text):
    assert not rules.is_plain_words(text)


def test_a_jwt_is_found_only_with_a_real_header():
    real = _jwt({"alg": "HS256", "typ": "JWT"})
    assert real in _found(f"token={real}")
    fake = _jwt({"not": "a header"})
    assert fake not in _found(f"value {fake}")


def test_a_certificate_is_public_and_left_alone():
    cert = "-----BEGIN CERTIFICATE-----\nMIIBszCC\n-----END CERTIFICATE-----"
    assert _found(cert) == []


@pytest.mark.parametrize(
    "text",
    [
        "sha256:" + "a3f5" * 16,  # a digest: hex is never matched by the generic rule
        str(uuid.uuid4()),
        "/var/lib/docker/overlay2/" + "Zq8xT2mR9vLk4WnB7yHc3PdF6sJg1QaE",  # a path
        "https://registry.example.com/v2/Zq8xT2mR9vLk4WnB7yHc3PdF6sJg1QaE5uXo0Itb",
        "a" * 64,  # long but low entropy
        "API_TOKEN=short",  # under the assignment rule's length
        "API_TOKEN=aaaaaaaaaaaaaaaa",  # long enough, no entropy
        "SORT_ORDER=Zq8xT2mR9vLk4WnB",  # not a credential name
    ],
)
def test_what_is_not_a_credential_is_left_alone(text):
    assert _found(text) == []


def _b64(n: int) -> str:
    return base64.b64encode(secrets.token_bytes(n)).decode()


@pytest.mark.parametrize(
    "text",
    [
        f"SSH_PUBLIC_KEY=ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAI{_b64(32)[:43]} deploy@ci",
        f"authorized: ssh-rsa AAAAB3NzaC1yc2E{_b64(256)} user@host",
        f"ecdsa-sha2-nistp256 AAAAE2VjZHNhLXNoYTItbmlzdHAyNTY{_b64(80)}",
        "-----BEGIN PUBLIC KEY-----\n" + "\n".join(textwrap.wrap(_b64(270), 64)) + "\n-----END PUBLIC KEY-----",
        "-----BEGIN CERTIFICATE-----\n" + "\n".join(textwrap.wrap(_b64(700), 64)) + "\n-----END CERTIFICATE-----",
    ],
)
def test_a_public_key_is_left_alone(text):
    # Public keys look random but are public; the PEM rule still catches a private key.
    assert _found(text) == []


def test_a_random_run_beside_a_public_key_is_still_found():
    secret = _b64(40)
    text = f"ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAI{_b64(32)[:43]} me\ntoken {secret}"
    assert _found(text) == [secret]


@pytest.mark.parametrize(
    ("text", "secret"),
    [
        ("app --password hunter2 --verbose", "hunter2"),  # a word-like password: the flag says what it is
        ("app --password=hunter2", "hunter2"),
        ("app --api-key 'two words'", "two words"),
        ('app --token="t0k3n"', "t0k3n"),
        ("mysql -p --secret s", "s"),
        ("psql --db-password letmein", "letmein"),
    ],
)
def test_the_value_after_a_credential_named_flag_is_found(text, secret):
    assert secret in _found(text)


@pytest.mark.parametrize("text", ["app --name hunter2", "app --password --verbose", "app --log-level debug"])
def test_a_flag_that_is_not_a_credential_or_has_no_value_is_left_alone(text):
    assert _found(text) == []


def test_the_names_setting_extends_the_flag_and_assignment_rules(monkeypatch):
    monkeypatch.setattr(settings, "_names", parse_names("UPSTREAM_*"))
    assert "wordlike" in _found("tool --upstream-url wordlike")


@pytest.mark.parametrize("seed", range(20))
def test_wrapped_base64_lines_are_one_credential(seed):
    blob = base64.b64encode(random.Random(seed).randbytes(600)).decode()  # noqa: S311 - reproducible data
    wrapped = "\n".join(textwrap.wrap(blob, 76))
    spans = rules.find(f"cert:\n{wrapped}\ndone")
    generic = [span for span in spans if span.end - span.start > 76]
    assert len(generic) == 1
    assert generic[0].end - generic[0].start == len(wrapped)


def test_a_run_longer_than_the_match_limit_is_left_alone():
    blob = base64.b64encode(secrets.token_bytes(MAX_DISCOVERED_MATCH_LENGTH)).decode()
    assert len(blob) > MAX_DISCOVERED_MATCH_LENGTH
    assert _found(f"data {blob} end") == []


def test_redaction_md_lists_exactly_the_public_fields():
    text = (Path(__file__).parent.parent / "REDACTION.md").read_text(encoding="utf-8")
    section = text.split("## Fields the rules leave alone", 1)[1].split("\n## ", 1)[0]
    assert set(re.findall(r"`([A-Za-z]+)`", section)) == rules.PUBLIC_FIELDS


def test_random_base64_containing_slashes_is_not_mistaken_for_a_path():
    # Random base64 holds `//` about one time in five at 800 characters, so `//` cannot mean "a path".
    token = "Zq8xT2mR9vLk//4WnB7yHc3PdF6sJg1QaE5uXo0Itb"
    assert token in _found(f"blob {token}")
    rooted = "/Zq8xT2mR9vLk//4WnB7+yHc3PdF6sJg1QaE5uXo0Itb"
    assert rooted in _found(f"blob {rooted}")  # rooted, but a `+` says it is not a path


def test_the_rest_of_a_path_after_a_dot_in_a_folder_name_is_left_alone():
    rest = "CQxDOG/tmp5/test_an_archive_from_a_file_ho0/upload"
    assert _found(f"the file '/private/tmp/units.{rest}.tar' holds a marker") == []
    # Only a path makes it one: on its own, or after a dot that ends a word, it is still judged by its look.
    assert _found(f"value {rest}") == [rest]
    assert _found(f"done.{rest}") == [rest]
    assert _found(f"/srv/sam@{rest}") == [rest]


def test_a_real_path_with_a_random_looking_segment_is_left_alone():
    assert _found("/var/lib/docker/overlay2/Zq8xT2mR9vLk4WnB7yHc3PdF6sJg1QaE/diff") == []


@pytest.mark.parametrize(
    "make",
    [
        pytest.param(secrets.token_urlsafe, id="base64url"),
        pytest.param(secrets.token_hex, id="hex"),
        pytest.param(lambda n: "a.b-c_d" * n, id="dotted"),
        pytest.param(lambda n: "authorization: " * n, id="headers"),
        pytest.param(lambda n: "x " + "authorization:-" * n, id="headers in a value"),
        pytest.param(lambda n: "a=authorization:" * n, id="headers in an assignment"),
        pytest.param(lambda n: "authorization: server " * n, id="headers in sentences"),
        pytest.param(lambda n: "Authorization: X a=" + '"authorization:X a=' * n, id="headers in quotes"),
        pytest.param(lambda n: "Authorization: X " + "a=b, " * n, id="parameters"),
        pytest.param(lambda n: "Authorization: X" + " " * n, id="spaces"),
        pytest.param(lambda n: "Authorization: Bearer " + "'" * n, id="quotes"),
        pytest.param(lambda n: "Authorization: Bearer " + "\\" * n, id="backslashes"),
        pytest.param(lambda n: '"authorization' + "\\" * n, id="backslashes after a name"),
        pytest.param(lambda n: '"cookie":"' * n, id="cookies in json"),
        pytest.param(lambda n: "'cookie':\"" + "a=" * n, id="a cookie in json"),
    ],
)
def test_the_rules_take_linear_time_on_long_runs(make):
    # A pattern retried from every position in a run is quadratic in its length: ten times the input would
    # take about a hundred times as long.  Comparing two sizes rather than asserting a wall-clock bound
    # keeps this independent of how fast the runner is.
    def timed(n: int) -> float:
        text = make(n)
        started = time.perf_counter()
        rules.find(text)
        return time.perf_counter() - started

    timed(1_000)  # warm up
    small, large = min(timed(10_000) for _ in range(3)), min(timed(100_000) for _ in range(3))
    assert large < small * 30, f"10x the input took {large / small:.0f}x as long"


def test_a_credential_name_after_a_digit_is_still_found():
    value = _RANDOM_40[:20]
    assert value in _found(f"2FA_SECRET={value}")


def test_an_excluded_flag_name_stops_the_flag_rule_taking_its_value(monkeypatch):
    # `--token-ttl 3600` matches `*TOKEN*`, and the value would then be replaced wherever it stands alone;
    # REDACTION.md gives the exclusion as the remedy, so it has to reach the flag rule.
    assert _found("app --token-ttl 3600") == ["3600"]
    monkeypatch.setattr(settings, "_names", parse_names("!TOKEN_TTL"))
    assert _found("app --token-ttl 3600") == []


def test_punctuation_alone_is_not_a_credential():
    # How a shell quotes the quotes round a flag's value.
    assert _found("sh -c 'app --password '\"'\"'[REDACTED:x]'\"'\"''") == []
    assert _found("--password '***'") == []
    assert _found("--password 'p*1'") == ["p*1"]
