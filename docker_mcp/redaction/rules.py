"""Shape rules: finding credentials the server was never told about, by their form and their context.

Each rule returns the spans of text it judges to be a credential.  A span found here is a discovered
value: it is redacted, and stored within the discovered limits so its other forms are matched from then
on, unless it is only ordinary words (`is_plain_words`).  Every rule is a row in `_RULES`, so adding one
is a row plus its cases in tests/test_redaction_rules.py; the public field names and the flag pattern are tables too.

REDACTION.md describes each rule for users; `_RULES` below is the list.
"""

import base64
import binascii
import json
import math
import re
from collections import Counter
from collections.abc import Callable, Iterator
from dataclasses import dataclass
from typing import Any

from docker_mcp.redaction import settings
from docker_mcp.redaction.store import MAX_DISCOVERED_MATCH_LENGTH

# Docker's own public fields whose values look random but are not secret.  The shape rules never
# replace the value of one of these; known values are still matched in them.  Kept short on purpose: a
# field listed here is never redacted by a rule even if a credential ends up in it.  REDACTION.md lists
# it, and a test keeps the two in step.
PUBLIC_FIELDS = frozenset({"TrustRoot", "CertIssuerPublicKey", "CertIssuerSubject", "SandboxKey"})

_GENERIC_MIN_LENGTH = 32
_GENERIC_MIN_ENTROPY = 4.5
_ASSIGNMENT_MIN_LENGTH = 8
_ASSIGNMENT_MIN_ENTROPY = 4.0


@dataclass(frozen=True)
class Span:
    """A credential found in text.

    Attributes:
        start: index of its first character.
        end: index one past its last character.
    """

    start: int
    end: int


def entropy(text: str) -> float:
    """Shannon entropy per character.

    Args:
        text: the string

    Returns:
        float: bits per character; 0 for an empty string
    """
    if not text:
        return 0.0
    counts = Counter(text)
    length = len(text)
    return -sum(n / length * math.log2(n / length) for n in counts.values())


def _group_spans(pattern: re.Pattern[str], group: int | str = 1) -> Callable[[str], Iterator[Span]]:
    def find(text: str) -> Iterator[Span]:
        for match in pattern.finditer(text):
            if match.group(group):
                yield Span(match.start(group), match.end(group))

    return find


# --- known formats ---------------------------------------------------------------------------------

_PEM = re.compile(
    r"-----BEGIN ((?:[A-Z0-9]+ )*PRIVATE KEY(?: BLOCK)?)-----.*?-----END \1-----",
    re.DOTALL,
)
_GITHUB = re.compile(r"\b((?:gh[pousr]_[A-Za-z0-9]{36,255})|(?:github_pat_[A-Za-z0-9_]{22,255}))\b")
_STRIPE = re.compile(r"\b((?:sk|rk|pk)_(?:live|test)_[A-Za-z0-9]{16,}|whsec_[A-Za-z0-9]{16,})\b")
_SLACK = re.compile(r"\b(xox[abposr]-[A-Za-z0-9-]{10,}|xapp-[A-Za-z0-9-]{10,})\b")
_AWS_KEY_ID = re.compile(r"\b((?:AKIA|ASIA|AGPA|AIDA|AROA|ANPA|ANVA|AIPA)[A-Z0-9]{16})\b")
_JWT = re.compile(r"\b(eyJ[A-Za-z0-9_-]{4,}\.eyJ[A-Za-z0-9_-]{4,}\.[A-Za-z0-9_-]{8,})")


def _pem(text: str) -> Iterator[Span]:
    for match in _PEM.finditer(text):
        yield Span(match.start(), match.end())


def _jwt(text: str) -> Iterator[Span]:
    for match in _JWT.finditer(text):
        header = match.group(1).split(".", 1)[0]
        try:
            decoded = json.loads(base64.urlsafe_b64decode(header + "=" * (-len(header) % 4)))
        except ValueError, binascii.Error:
            continue
        if isinstance(decoded, dict) and "alg" in decoded:
            yield Span(match.start(1), match.end(1))


# --- ordinary words ---------------------------------------------------------------------------------

# A word as prose writes one: one case throughout, or a capital first, and no longer than words are.
_PLAIN_WORD = r"(?:[A-Z]?[a-z]{1,20}|[A-Z]{1,20})(?![A-Za-z])"
_PLAIN_WORDS = re.compile(rf"\s*+(?:{_PLAIN_WORD}[.,:;!?]*+\s*+)++")


def is_plain_words(text: str) -> bool:
    """Whether what a rule found in text is only ordinary words, which may be prose and not a credential.

    The rules go by what stands before a value, and a sentence can have the same there: `Using --password via the
    CLI is insecure`.  Such a find is replaced where it is but not looked for elsewhere, or one message would take
    `via` out of everything the host sends from then on.

    Args:
        text: what was found

    Returns:
        bool: True when every word is at most 20 letters, all of one case or with only the first a capital; each may
            have punctuation after it
    """
    return _PLAIN_WORDS.fullmatch(text) is not None


# --- context: headers, URLs, connection strings ---------------------------------------------------

# A quote as JSON or Python prints one, with the backslashes it has where that is itself inside a string.
_QUOTE = r"\\*[\"']"


def _header(name: str) -> str:
    """A pattern for a header up to its value: as sent, as an assignment, or as an entry in JSON.

    Args:
        name: a pattern for its name

    Returns:
        str: the pattern; its `separator` group is the colon or the equals sign
    """
    # In JSON the value has to be quoted too, or `"authorization": null` would give a credential of `null`.
    return (
        rf"(?i)\b{name}(?P<quoted>{_QUOTE})?\s*(?P<separator>[:=])\s*"
        rf"(?(quoted)(?:\[\s*)?{_QUOTE}|[\"']?)"
    )


_AUTH_HEADER = re.compile(_header("(?:proxy-)?authorization"))
# A second header on the line is not part of the value of the first.
_NOT_AUTH_HEADER = r"(?!(?i:(?:proxy-)?authorization)\b)"
# A single quote is part of a value unless it closes the string the value is in, and a backslash unless it is there for
# the quote after it.
_CLOSING_QUOTE = r"(?:\"|'(?=[\s\",;)\]}]|$))"
_HEADER_CHARACTER = rf"(?:[^\s\"',;\\]|\\++(?!{_CLOSING_QUOTE})|(?!{_CLOSING_QUOTE})')"
_HEADER_TOKEN = rf"{_HEADER_CHARACTER}+"
# `name=value, name="value"`, taken whole, since which of them is the secret differs from type to type.  A closing
# quote has to end its value, so that one round the whole header is not read as opening a value after base64's `=`.
_AUTH_QUOTED = r"(?:\"[^\"\r\n]*+\"(?=[\s,]|$)|\\++\"[^\"\r\n]*+\"(?=[\s,]|$|\\*\"))"
_AUTH_PARAMETER = rf"{_NOT_AUTH_HEADER}[\w-]++=(?:{_AUTH_QUOTED}|{_HEADER_CHARACTER}*+)"
_AUTH_PARAMETERS = rf"{_AUTH_PARAMETER}(?:[ \t]*+,[ \t]*+{_AUTH_PARAMETER})*+"
# The types in use, by what follows each: one token, or parameters.  A type that is not here still has what follows it
# replaced where that looks like a credential, but so is the type, since it may be the credential itself.
_AUTH_TOKEN_TYPES = (
    "basic", "bearer", "negotiate", "ntlm", "dpop", "gnap", "api-?key", "privatetoken", "aws", "sharedkey(?:lite)?",
    "sso-key", "geniekey", "splunk", "ssws",
)  # fmt: skip
_AUTH_PARAMETER_TYPES = (
    "digest", "token", "oauth", "hawk", "hmac", "hoba", "signature", "vapid", "googlelogin", r"aws4-[\w-]++",
    r"scram-[\w-]++",
)  # fmt: skip
_AUTH_KNOWN_TYPE = re.compile(
    rf"(?i)(?:(?:{'|'.join(_AUTH_TOKEN_TYPES)})\s+(?P<token>{_HEADER_TOKEN})"
    rf"|(?:{'|'.join(_AUTH_PARAMETER_TYPES)})\s+(?P<parameters>{_AUTH_PARAMETERS}|{_HEADER_TOKEN}))"
)
# Letters and hyphens with a capital among them, then parameters or something of a key's length that has a digit or
# changes case part way through.
_AUTH_OTHER_TYPE = re.compile(
    rf"(?P<type>(?=[A-Za-z-]*[A-Z])[A-Za-z][A-Za-z-]*+)[ \t]+"
    rf"(?P<value>{_AUTH_PARAMETERS}|{_NOT_AUTH_HEADER}(?=[^\s\"',;]*(?:\d|[a-z][A-Z])){_HEADER_CHARACTER}{{8,}})"
)
_AUTH_NO_TYPE = re.compile(rf"(?P<value>{_HEADER_TOKEN})")
_PROSE = re.compile(rf"{_PLAIN_WORD}[.,:;]?[ \t]+\S")


def _authorization_value(text: str, header: re.Match[str]) -> re.Match[str] | None:
    at = header.end()
    if known := _AUTH_KNOWN_TYPE.match(text, at):
        return known
    if header.group("separator") == ":":
        if other := _AUTH_OTHER_TYPE.match(text, at):
            return other
        # BuildKit says `... or may require authorization: server message: insufficient_scope`.
        if text[at - 1].isspace() and _PROSE.match(text, at):
            return None
    return _AUTH_NO_TYPE.match(text, at)


def _authorization(text: str) -> Iterator[Span]:
    at = 0
    while header := _AUTH_HEADER.search(text, at):
        value = _authorization_value(text, header)
        # On from the end of the value, not of the header: a value can be full of more headers, and each would have
        # the rest of it scanned again.
        at = header.end() if value is None else value.end()
        if value is not None:
            # Every named group in these patterns is something to replace.
            for group, found in value.groupdict().items():
                if found:
                    yield Span(value.start(group), value.end(group))


_API_KEY_HEADER = re.compile(rf"{_header('x-(?:api|auth|access)-(?:key|token)')}(?P<value>{_HEADER_TOKEN})")
_COOKIE = re.compile(r"(?i)\b(?:set-)?cookie\s*[:=]\s*\"?([^\r\n\"]+)")
# In JSON the value ends at its quote, and has to have a `=`: `"cookie": "connect.sid"` only names one.
_JSON_COOKIE = re.compile(
    rf"(?i)\b(?:set-)?cookie{_QUOTE}\s*:\s*(?:\[\s*)?\\*(?P<quote>[\"'])"
    r"(?=[^\"'\r\n]*=)(?P<value>(?:[^\"'\r\n\\]|\\++(?![\"'])|(?!(?P=quote))[\"'])+)"
)
# A pattern that opens with a repeated class must neither start inside a run of that class nor backtrack
# out of it, or a long run of base64 or hex is scanned again from every position: quadratic in its length.
# So each starts only where the run begins (the look-behind) and repeats possessively (`*+`), which finds
# the same matches here because the class cannot contain the character that must follow it.
_URL_USERINFO = re.compile(r"(?<![a-z0-9+.-])[a-z][a-z0-9+.-]*+://[^/\s:@]++:([^@\s/]+)@", re.IGNORECASE)
_CONNECTION_PASSWORD = re.compile(r"(?i)\b(?:password|pwd)\s*=\s*([^;'\"\s]+)")

# --- credential-named assignments and command-line flags -------------------------------------------

# The name is the whole run, so a leading digit stays part of it (`2FA_SECRET`); the credential-name
# globs match a word anywhere in it, so that is still a credential name.
_ASSIGNMENT = re.compile(
    r"(?<![A-Za-z0-9_.-])(?P<name>[A-Za-z0-9_.-]++)[\"']?\s*(?:=|:)\s*[\"']?(?P<value>[^\s\"',;}\]]+)",
)
# Only the flag itself is matched, so scanning never consumes the next flag (`-p --secret x` must see
# `--secret`); its value is read from where the flag ends.
_FLAG = re.compile(r"(?<![\w-])--?(?P<name>[A-Za-z][A-Za-z0-9-]*)(?:=|[ \t]+)")
_FLAG_VALUE = re.compile(r"\"(?P<dq>[^\"]*)\"|'(?P<sq>[^']*)'|(?P<bare>[^\s\"']+)")


def _is_credential_name(name: str) -> bool:
    normalised = name.upper().replace("-", "_").replace(".", "_")
    return settings.names().matches(normalised)


def _assignments(text: str) -> Iterator[Span]:
    for match in _ASSIGNMENT.finditer(text):
        value = match.group("value")
        if (
            _is_credential_name(match.group("name"))
            and len(value) >= _ASSIGNMENT_MIN_LENGTH
            and entropy(value) >= _ASSIGNMENT_MIN_ENTROPY
        ):
            yield Span(match.start("value"), match.end("value"))


_BARE_FLAG = re.compile(r"--?(?P<name>[A-Za-z][A-Za-z0-9-]*)")

# An absolute POSIX path, or one under the home directory: path characters only, so a value with spaces or
# shell punctuation, which a path rarely has and a password often does, still counts as a credential.
_ABSOLUTE_PATH = re.compile(r"~?/[\w.@+-]+(?:/[\w.@+-]*)*")


def is_absolute_path(value: str) -> bool:
    """Whether a value under a credential name or flag is a path, which says where a credential is.

    `SSL_CERT_FILE`, `POSTGRES_PASSWORD_FILE=/run/secrets/db`, `--tlscert /certs/cert.pem`: none is a
    credential, and a value taken as one is replaced wherever it appears, so the path would be lost from
    mounts, commands and logs too.  Used by the harvest and by the flag rule alike.

    Args:
        value: the value

    Returns:
        bool: True for an absolute path made only of path characters
    """
    return _ABSOLUTE_PATH.fullmatch(value) is not None


# Where Docker keeps names that people and drivers chose, each with its value.  Docker's own field names are not
# judged so: `SecretName` and `TokenTTL` say what a field is about, not that it holds a credential.
NAMED_VALUES = frozenset({"Labels", "Annotations", "Options", "DriverOpts", "labels", "options"})
_SWITCH_WORDS = frozenset({"true", "false"})


def is_credential_entry(name: Any, value: Any) -> bool:
    """Whether a label or a driver option holds a credential, going by its name.

    The value is taken whatever it looks like, as one after a flag is.  It is then replaced wherever it appears, so
    one that only switches something on, or says where a credential is, is left alone.

    Args:
        name: the label or option
        value: its value

    Returns:
        bool: True when the whole value is to be replaced
    """
    return (
        isinstance(name, str)
        and isinstance(value, str)
        and any(character.isalnum() for character in value)
        and value.lower() not in _SWITCH_WORDS
        and not is_absolute_path(value)
        and _is_credential_name(name)
    )


def is_credential_flag(element: str) -> bool:
    """Whether one element of an exec-form command is a credential-named flag with no value of its own.

    Docker reports `Cmd`, `Args` and `Entrypoint` as lists, so `["app", "--password", "s3cret"]` puts
    the flag and its value in separate strings; the redactor uses this to treat the next element as the
    value, which the text rule alone cannot see.

    Args:
        element: one string from a list

    Returns:
        bool: True for a bare `--password`-style flag
    """
    match = _BARE_FLAG.fullmatch(element)
    return match is not None and _is_credential_name(match.group("name"))


def _flags(text: str) -> Iterator[Span]:
    # Unlike an assignment, a value after a credential-named flag is taken whatever its shape: the flag
    # says what it is, and a word-like password on a command line is exactly the miss this closes.
    for match in _FLAG.finditer(text):
        if not _is_credential_name(match.group("name")):
            continue
        value = _FLAG_VALUE.match(text, match.end())
        if value is None:
            continue
        group = next(name for name in ("dq", "sq", "bare") if value.group(name) is not None)
        if group == "bare" and value.group(group).startswith("-"):
            continue  # the next flag, not a value
        if is_absolute_path(value.group(group)):
            continue  # `--password-file /run/secrets/db` names where the credential is
        if value.group(group):
            yield Span(value.start(group), value.end(group))


# --- generic: long random runs ----------------------------------------------------------------------

_RUN = re.compile(r"[A-Za-z0-9+/_-]{4,}={0,2}")
_HEX = re.compile(r"[0-9A-Fa-f]+")
_LINE_BREAK = re.compile(r"\r?\n")
# How far back from a run to look for the `://` that would make it part of a URL.
_URL_LOOKBACK = 2048
# The shortest line width `base64`-style wrapping uses (PEM uses 64, coreutils `base64` 76).
_MIN_WRAP_WIDTH = 60


def _runs(text: str) -> Iterator[tuple[int, int, str]]:
    """Runs of base64 characters, with lines wrapped by a base64 encoder joined into one run.

    Wrapped output is lines of one width followed by one shorter final line, so a run continues onto the
    next line only while every line so far has the same width of at least `_MIN_WRAP_WIDTH`, and the
    first shorter line ends it.  Without the joining, each line of a wrapped blob would be a separate
    value, and a large blob would fill the store with hundreds of them.

    Args:
        text: the text to search

    Yields:
        tuple: start, end, and the run's characters with the line breaks removed
    """
    position = 0
    while (match := _RUN.search(text, position)) is not None:
        start, end, joined = match.start(), match.end(), match.group()
        width = end - start
        while width >= _MIN_WRAP_WIDTH and len(joined) % width == 0:
            gap = _LINE_BREAK.match(text, end)
            following = _RUN.match(text, gap.end()) if gap else None
            if following is None or following.end() - following.start() > width:
                break
            end, joined = following.end(), joined + following.group()
            if following.end() - following.start() < width:
                break  # the shorter final line
        yield start, end, joined
        position = end


def _looks_like_path(joined: str) -> bool:
    # Rooted, at least two segments, and none of base64's other symbols.  Not "contains //": random base64
    # holds a `//` about one time in five at 800 characters, so that test would skip whole random blobs.
    return (
        joined.startswith(("/", "./", "~/"))
        and "+" not in joined
        and "=" not in joined
        and sum(1 for segment in joined.split("/") if segment) >= 2
    )


def _in_url_or_path(text: str, start: int, joined: str) -> bool:
    if _looks_like_path(joined):
        return True
    # Back to the start of the whitespace-delimited token: a `://` there makes this part of a URL.
    # A bounded look-back: a URL's scheme is close to its path, and searching back to the start of a long
    # text for every run would make this quadratic in the text's length.
    window = max(0, start - _URL_LOOKBACK)
    token_start = max(text.rfind(c, window, start) for c in " \t\r\n\"'=") + 1
    before = text[max(token_start, window) : start]
    # A dot is not a base64 character, so a folder such as `build.x7Kq` splits a path, and the run is only its end.
    if before.endswith(".") and is_absolute_path(before) and _looks_like_path(before + joined):
        return True
    return "://" in before


# Public keys look random but are public, so the generic rule leaves them alone: the body of an OpenSSH
# public key, after its key type, and the inside of a PEM public key or certificate block.  A private key
# is still caught, by the PEM rule above.
_OPENSSH_KEY_TYPE = re.compile(
    r"(?:ssh-(?:rsa|dss|ed25519)|ecdsa-sha2-nistp(?:256|384|521)|sk-(?:ssh-ed25519|ecdsa-sha2-nistp256)@openssh\.com)"
    r" $"
)
_PEM_PUBLIC = re.compile(
    r"-----BEGIN ((?:[A-Z0-9]+ )*(?:PUBLIC KEY|CERTIFICATE))-----.*?-----END \1-----",
    re.DOTALL,
)


def _public_key_spans(text: str) -> list[tuple[int, int]]:
    if "-----BEGIN" not in text:
        return []
    return [match.span() for match in _PEM_PUBLIC.finditer(text)]


def _is_public_key(text: str, start: int, joined: str, public: list[tuple[int, int]]) -> bool:
    if joined.startswith("AAAA") and _OPENSSH_KEY_TYPE.search(text, max(0, start - 40), start):
        return True
    return any(begin <= start < end for begin, end in public)


def _generic(text: str) -> Iterator[Span]:
    public = _public_key_spans(text)
    for start, end, joined in _runs(text):
        if not _GENERIC_MIN_LENGTH <= len(joined) <= MAX_DISCOVERED_MATCH_LENGTH:
            continue
        if _HEX.fullmatch(joined.rstrip("=")):
            continue  # digests and identifiers; hex carries at most 4 bits per character anyway
        if _in_url_or_path(text, start, joined):
            continue
        if _is_public_key(text, start, joined, public):
            continue
        if entropy(joined) >= _GENERIC_MIN_ENTROPY:
            yield Span(start, end)


# Rule name -> finder.  Order does not matter: the redactor replaces each cluster of overlapping spans
# whole.
_RULES: dict[str, Callable[[str], Iterator[Span]]] = {
    "pem": _pem,
    "github": _group_spans(_GITHUB),
    "stripe": _group_spans(_STRIPE),
    "slack": _group_spans(_SLACK),
    "aws_key_id": _group_spans(_AWS_KEY_ID),
    "jwt": _jwt,
    "authorization": _authorization,
    "api_key_header": _group_spans(_API_KEY_HEADER, "value"),
    "cookie": _group_spans(_COOKIE),
    "json_cookie": _group_spans(_JSON_COOKIE, "value"),
    "url_userinfo": _group_spans(_URL_USERINFO),
    "connection_password": _group_spans(_CONNECTION_PASSWORD),
    "assignment": _assignments,
    "flag": _flags,
    "generic": _generic,
}


_WORD = re.compile(r"[^\W_]")


def find(text: str) -> list[Span]:
    """Every span any rule judges to be a credential, possibly overlapping.

    Args:
        text: the text to search

    Returns:
        list: the spans, in no particular order
    """
    found = []
    for rule in _RULES.values():
        for span in rule(text):
            # What is found is mostly stored and replaced everywhere from then on, so punctuation alone, such as
            # a quote mark out of a command quoted for a shell, must not count: it would then go from every answer.
            if span.end - span.start <= MAX_DISCOVERED_MATCH_LENGTH and _WORD.search(text, span.start, span.end):
                found.append(span)
    return found
