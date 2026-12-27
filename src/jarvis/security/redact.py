"""
Secret redaction for text that leaves the process: log lines, audit rows and
SSE payloads.

Tool output, commands and error text routinely carry credentials — a ``.env``
that a tool read, a ``curl -H "Authorization: Bearer …"``, a ``?api_key=``
URL. :func:`redact` replaces secret-looking values with ``[REDACTED]`` so a
line stays useful evidence (what happened, which kind of secret) without
carrying the secret itself.

This is pattern based, not data-loss-prevention: it catches the shapes listed
in :data:`_RULES`. It deliberately keeps labels (``Bearer [REDACTED]``,
``?api_key=[REDACTED]``) because that is what makes a redacted line readable.
"""

from __future__ import annotations

import re
from urllib.parse import urlsplit, urlunsplit

#: The placeholder every rule substitutes for a secret.
REDACTED = "[REDACTED]"

# ── API keys with a vendor prefix ──────────────────────────────────────────
# The Router mints ``freellmapi-`` + 48 hex chars; the rest are the common
# vendor formats. Add a row when a new vendor shows up in tool output.
_VENDOR_PREFIXED = re.compile(
    r"""(?x)
    (?<![A-Za-z0-9])
    (?P<prefix>
        freellmapi- | sk-(?:ant-|proj-)?
      | (?:sk|pk|rk)_(?:live|test)_
      | gh[posr]_ | github_pat_ | glpat-
      | xox[abprs]- | npm_ | shpat_ | whsec_ | hf_
      | AKIA | AIza
    )
    [A-Za-z0-9_-]{16,}
    """
)


def _keep_prefix(match: re.Match[str]) -> str:
    return match.group("prefix") + REDACTED


# ── HTTP auth schemes ───────────────────────────────────────────────────────
_AUTH_SCHEME = re.compile(r"(?i)\b(bearer|basic)\s+([A-Za-z0-9\-._~+/=]{8,})")


def _mask_auth_scheme(match: re.Match[str]) -> str:
    credential = match.group(2)
    # "Bearer authentication", "Basic credentials": a word, not a credential.
    # Real tokens are high-entropy — they almost always carry a digit, or run long.
    if not (any(ch.isdigit() for ch in credential) or len(credential) >= 20):
        return match.group(0)
    return f"{match.group(1)} {REDACTED}"


# ── Opaque long tokens ──────────────────────────────────────────────────────
# Device tokens, session tokens, HMAC secrets and digests are 64 hex chars;
# bearer credentials and PEM bodies are base64. Nothing that short-lived ids
# look like ("3f2b8c1e-9d4" request ids, 7-char short SHAs) reaches the length.
_JWT = re.compile(
    r"(?<![A-Za-z0-9_-])eyJ[A-Za-z0-9_-]{8,}(?:\.[A-Za-z0-9_-]+){1,2}(?![A-Za-z0-9_.-])"
)
_LONG_HEX = re.compile(r"(?<![0-9A-Za-z])[0-9a-fA-F]{32,}(?![0-9A-Za-z])")
# `=` is padding here, never a boundary: `token=AbCd…` must still match. Which
# runs are really base64 is decided in _mask_if_opaque — one linear pass, no
# backtracking however long the input.
_LONG_B64_RUN = re.compile(r"(?<![A-Za-z0-9+/_-])[A-Za-z0-9+/_-]{32,}={0,2}(?![A-Za-z0-9+/_-])")
_B64_HYPHEN_LIMIT = 3

# ── Pairing codes / Device ids, only where a log template names one ─────────
# Six hex chars cannot be told apart from a CSS color or a short commit SHA,
# so a code is masked only directly after the word that labels it — "pairing
# code …", "device …", "agent …" — with at most three words in between
# ("Agent connection attempt: E69B43", "Enrolled device credential for E69B43").
# The serialised-JSON form counts too: `"pairing_code": "E69B43"`.
_LABELLED_CODE = re.compile(
    r"""(?x)
    (?P<head>
        \b(?i:pairing[ _-]?codes?|devices?|agents?)\b
        (?:[ \t:'"(#=<>|]+[A-Za-z][A-Za-z0-9./_+-]*){0,3}?
        [ \t:'"(#=<>|]+
    )
    (?P<codes>(?i:[0-9a-f]{6,8})(?:,\s*(?i:[0-9a-f]{6,8}))*)
    (?![0-9A-Za-z])
    """
)
_HEX_CODE = re.compile(r"(?i:[0-9a-f]{6,8})")


def _mask_codes(match: re.Match[str]) -> str:
    return match.group("head") + _HEX_CODE.sub(REDACTED, match.group("codes"))


def _mask_if_opaque(match: re.Match[str]) -> str:
    """Mask a long run only if it is really token-like: it carries digits, lower
    and upper case together (plain words and hex-only runs do not) and is not a
    hyphenated phrase ("React-Server-Components-v2-Release-Notes")."""
    run = match.group(0).rstrip("=")
    has = (any(c.isdigit() for c in run), any(c.islower() for c in run), any(c.isupper() for c in run))
    return REDACTED if all(has) and run.count("-") < _B64_HYPHEN_LIMIT else match.group(0)


# ── Credential-bearing URLs ─────────────────────────────────────────────────
_URL = re.compile(r"(?<![\w+.-])[A-Za-z][A-Za-z0-9+.-]*://[^\s'\"<>\\]+")

#: Query-parameter names whose value is a credential, matched on the name in
#: lower case with ``-`` normalised to ``_``: exactly these, or ending in one
#: of these. "key" alone counts because that is how the Gemini API passes keys.
_CREDENTIAL_PARAM_EXACT = frozenset({"sig", "auth", "key", "token"})
_CREDENTIAL_PARAM_SUFFIX = ("key", "token", "secret", "password", "passwd",
                            "signature", "credential", "authorization")


def _is_credential_param(name: str) -> bool:
    normalized = name.strip().lower().replace("-", "_")
    return normalized in _CREDENTIAL_PARAM_EXACT or normalized.endswith(_CREDENTIAL_PARAM_SUFFIX)


def redact_url(url: str) -> str:
    """Return ``url`` with its credentials masked: the password in
    ``user:password@host`` (the whole userinfo when there is no password part)
    and the values of credential-bearing query parameters.

    Scheme, host, path, other parameters and the parameter *names* are kept.
    A URL that cannot be parsed is masked whole.
    """
    try:
        parts = urlsplit(url)
    except ValueError:
        return REDACTED
    netloc, query = parts.netloc, parts.query

    if "@" in netloc:
        userinfo, _, host = netloc.rpartition("@")
        user, colon, _password = userinfo.partition(":")
        netloc = (user + colon if colon else "") + REDACTED + "@" + host

    if query:
        pairs = []
        for pair in query.split("&"):
            name, equals, _value = pair.partition("=")
            pairs.append(name + equals + REDACTED if equals and _is_credential_param(name) else pair)
        query = "&".join(pairs)

    rebuilt = urlunsplit((parts.scheme, netloc, parts.path, query, parts.fragment))
    return url if rebuilt == url else rebuilt


# ── Credential assignments ──────────────────────────────────────────────────
# `OPENAI_API_KEY=…`, `SECRET_KEY: "…"`, `--password …`: the NAME has to say
# it is a credential — it ends in key, token, secret or password. A value that
# is plainly a reference to one ($VAR, %VAR%) or a setting (1000, true) is kept.
_SECRET_NAME = (
    r"(?<![A-Za-z0-9])[A-Za-z0-9_-]*(?i:key|token|secret|password|passwd)(?![A-Za-z0-9])"
)
# A value is a run of content characters, and a backslash only ever counts as
# half of a two-character escape — never on its own. That is what keeps
# redacted JSON parseable: audit rows and SSE frames are redacted after
# json.dumps, where a string's own quotes appear backslash-escaped and the
# string ends at a bare quote. An escape is consumed whole or left whole, so
# that boundary stays where it was. A quoted value may open backslash-escaped
# for the same reason (a quoted flag inside a serialised command).
_VALUE = r'''
    (?:
        (?P<quote>\\?["'])(?P<quoted>(?:[^"'\\\n]|\\.){8,})(?P=quote)
      | (?P<bare>(?:[^\s"'\\;&|{}<>\[\]()]|\\.){8,})
    )
'''
# `key_quote` is the closing quote of a serialised object key, so that
# `{"token": "…"}` is read as token = "…" and not skipped over.
_NAMED_ASSIGNMENT = re.compile(
    rf"""(?x)
    (?P<name>{_SECRET_NAME})(?P<key_quote>\\?["'])?(?P<sep>\s*[:=]\s*)
    {_VALUE}
    """
)
# A flag whose name ends in the credential word: `--password x`, but not
# `--max-tokens 1000`.
_CLI_FLAG = re.compile(
    rf"""(?x)
    (?P<name>(?<!\S)--?[A-Za-z0-9-]*(?i:key|token|password|secret))(?P<sep>\s+)
    {_VALUE}
    """
)
# "…_key" names that are not credentials, by the word in front of "key".
_NON_SECRET_KEY_WORDS = frozenset({
    "primary", "foreign", "sort", "partition", "cache", "route",
    "translation", "dedup", "index", "public", "host",
})
_DOTTED_NAME = re.compile(r"[A-Za-z_]+(?:\.[A-Za-z_]+)+")  # os.environ.get


def _is_credential_name(name: str) -> bool:
    normalized = name.lower().replace("-", "_").lstrip("_")
    if not normalized.endswith("key"):
        return True  # …token / …secret / …password
    return normalized[:-3].rstrip("_").rsplit("_", 1)[-1] not in _NON_SECRET_KEY_WORDS


def _is_secret_value(value: str) -> bool:
    if value[0] in "$%<{[" or value.lower() in {"true", "false", "null", "none"}:
        return False
    if value.replace(".", "", 1).isdigit() or _DOTTED_NAME.fullmatch(value):
        return False
    return True


def _mask_assignment(match: re.Match[str]) -> str:
    groups = match.groupdict()
    value = groups.get("quoted") or groups.get("bare")
    if not _is_credential_name(groups["name"]) or not _is_secret_value(value):
        return match.group(0)
    quote = groups.get("quote") or ""
    key_quote = groups.get("key_quote") or ""
    return f"{groups['name']}{key_quote}{groups['sep']}{quote}{REDACTED}{quote}"


#: (pattern, replacement) applied in order. Earlier rules see the raw text, so
#: a credential-named assignment claims its whole value first (`token=[REDACTED]`)
#: and a vendor key found bare keeps its prefix (`found ghp_[REDACTED]`).
_RULES: list[tuple[re.Pattern[str], object]] = [
    (_URL, lambda m: redact_url(m.group(0))),
    (_JWT, REDACTED),
    (_NAMED_ASSIGNMENT, _mask_assignment),
    (_CLI_FLAG, _mask_assignment),
    (_VENDOR_PREFIXED, _keep_prefix),
    (_AUTH_SCHEME, _mask_auth_scheme),
    (_LONG_HEX, REDACTED),
    (_LONG_B64_RUN, _mask_if_opaque),
    (_LABELLED_CODE, _mask_codes),
]


def redact(text: str) -> str:
    """Return ``text`` with every secret-looking value replaced by ``[REDACTED]``.

    Pure: no I/O, no clock, no config. Non-string input is returned unchanged.
    """
    if not isinstance(text, str) or not text:
        return text
    for pattern, replacement in _RULES:
        text = pattern.sub(replacement, text)
    return text


__all__ = ["REDACTED", "redact", "redact_url"]
