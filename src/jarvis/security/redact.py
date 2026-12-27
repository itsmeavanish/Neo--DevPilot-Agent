"""
Secret redaction for anything that leaves the process: log records, audit
rows, SSE frames, and the text tools hand back.

Two rules, and together they are what keeps a coding agent readable on the
phone:

* A secret is masked because the system KNOWS it — :func:`register_secret`
  where it is minted or configured — or because it sits in a shape only
  credentials have: a URL's ``?api_key=``, an ``Authorization`` header, a
  vendor key prefix, a password flag.
* Nothing is masked for merely looking opaque. A commit SHA, a checksum, a
  variable called ``password`` in a diff and ``api_key: SecretStr`` in an
  annotation all pass through byte-identical.

Structured payloads go through :func:`redact_obj`, which walks the parsed
value and leaves serialisation to the caller. No pattern ever runs over
serialised JSON, so an audit row or SSE frame is parseable by construction.
"""

from __future__ import annotations

import dataclasses
import logging
import re
import threading
import traceback
from typing import Any
from urllib.parse import quote, quote_plus, urlsplit, urlunsplit

#: The placeholder every rule substitutes for a secret.
REDACTED = "[REDACTED]"

#: Below this length an exact match is as likely a coincidence as a credential.
MIN_REGISTERED_SECRET_LENGTH = 8


# ── Known values ────────────────────────────────────────────────────────────
_lock = threading.Lock()
_known: dict[str, None] = {}  # insertion-ordered set: raw and percent-encoded forms


def register_secret(value: object) -> None:
    """Mask this exact value wherever redaction sees it — log records, audit
    rows, SSE frames. Call it where the secret is minted or configured.

    Values below ``MIN_REGISTERED_SECRET_LENGTH`` are ignored, and so are
    values containing a bracket: they could corrupt the placeholder itself.
    The percent-encoded forms are registered with it, because a URL carries
    a key that way.
    """
    if not isinstance(value, str) or len(value) < MIN_REGISTERED_SECRET_LENGTH or "[" in value:
        return
    with _lock:
        for form in (value, quote(value, safe=""), quote_plus(value)):
            _known[form] = None


def unregister_secret(value: object) -> None:
    """Stop masking a value that is no longer a live secret (session ended)."""
    if not isinstance(value, str):
        return
    with _lock:
        for form in (value, quote(value, safe=""), quote_plus(value)):
            _known.pop(form, None)


def _known_values() -> tuple[str, ...]:
    with _lock:
        return tuple(sorted(_known, key=len, reverse=True))  # longest first


def _mask_known(text: str) -> str:
    for secret in _known_values():
        if secret in text:
            text = text.replace(secret, REDACTED)
    return text


# ── Names that say "credential" ─────────────────────────────────────────────
_CREDENTIAL_PARAM_SUFFIXES = (
    "key", "token", "secret", "password", "passwd", "signature", "sig",
    "credential", "authorization", "auth", "phone_id",
)


def is_credential_param(name: object) -> bool:
    """Is this URL query parameter one whose value is a credential?"""
    if not isinstance(name, str):
        return False
    normalized = name.strip().lower().replace("-", "_")
    return normalized.endswith(_CREDENTIAL_PARAM_SUFFIXES)


#: Key names whose string value is a credential: the name ends in one of these
#: words (compared without separators, so ``clientSecret`` and ``HTTP-X-Api-Key``
#: count). ``device``, ``token_count`` and ``keyboard`` do not.
_CREDENTIAL_KEY_WORDS = (
    "apikey", "token", "secret", "password", "passwd", "authorization",
    "phoneid", "credential", "privatekey", "secretkey", "accesskey",
)
#: Credential variables no suffix rule reaches, named in full. ``PWD`` is not
#: among them: it is where you are. (``PGPASSWORD`` needs no row: it ends in
#: "password". ``GOOGLE_APPLICATION_CREDENTIALS`` holds a path, not a secret.)
_NAMED_CREDENTIALS = frozenset({"mysqlpwd", "rediscliauth"})
#: The bare words among them are also ordinary nouns ("token": "if" is what a
#: lexer returns), so for them the value has to look like a credential too.
_BARE_NOUN_KEYS = frozenset({"token", "secret"})


def is_credential_key(key: object) -> bool:
    """Is this dict key / variable / flag the name of a credential?"""
    if not isinstance(key, str):
        return False
    compact = re.sub(r"[^a-z0-9]+", "", key.lower())
    return compact in _NAMED_CREDENTIALS or compact.endswith(_CREDENTIAL_KEY_WORDS)


def _looks_opaque(value: str) -> bool:
    """Token-shaped rather than a word: has a digit, or base64 punctuation, or
    is long. Dots, dashes and underscores do not count — `args.token` is a
    path and `well-known-name` is a name."""
    return any(c.isdigit() for c in value) or len(value) >= 20 or any(c in "+/=" for c in value)


def _is_placeholder(value: str) -> bool:
    """A reference to a secret, or a non-value: ``$VAR``, ``<key>``, ``true``."""
    stripped = value.strip()
    return (
        not stripped
        or stripped[0] in "$%<{[("
        or stripped.lower() in {"true", "false", "none", "null", "undefined", "yes", "no"}
        or set(stripped) == {"*"}
        or REDACTED in stripped
    )


# ── Credential-bearing URLs ─────────────────────────────────────────────────
_URL = re.compile(r"(?<![\w+.-])[A-Za-z][A-Za-z0-9+.-]*://[^\s'\"<>\\]+")
# …and the query on its own, as an access log shows a request path.
_QUERY_SECRET = re.compile(
    r"(?P<lead>[?&])(?P<name>[^?&#=\s]+)(?P<eq>=)(?P<value>[^&#\s'\"<>]*)"
)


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
            pairs.append(name + equals + REDACTED if equals and is_credential_param(name) else pair)
        query = "&".join(pairs)

    rebuilt = urlunsplit((parts.scheme, netloc, parts.path, query, parts.fragment))
    return url if rebuilt == url else rebuilt


def _mask_query_secret(match: re.Match[str]) -> str:
    if not is_credential_param(match.group("name")):
        return match.group(0)
    return f"{match.group('lead')}{match.group('name')}{match.group('eq')}{REDACTED}"


# ── Shapes only credentials have ────────────────────────────────────────────
# Authorization: Bearer abc — any length, digits or none. Anchored on the
# header name so "Bearer authentication is required" stays prose.
_AUTH_HEADER = re.compile(
    r"""(?xi)
    (?P<head> \b (?:proxy-)? authorization ["']? [ \t]* [:=] [ \t]* ["']? [ \t]*
              (?: (?:bearer|basic|negotiate|ntlm|digest) [ \t]+ )? )
    (?P<cred> [^\s"'\\,;)]+ )
    """
)
_NOT_A_CREDENTIAL = frozenset({
    "required", "none", "null", "missing", "anonymous", "public", "basic", "bearer",
    "negotiate", "ntlm", "digest", "true", "false", "undefined",
})

# "Bearer <token>" with no header before it: only when the word after is
# neither prose nor short.
_SCHEME_ONLY = re.compile(r"(?i)\b(bearer|basic)[ \t]+(?P<cred>[A-Za-z0-9\-._~+/=]{6,})")
_PROSE_AFTER_SCHEME = frozenset({
    "authentication", "auth", "token", "tokens", "credential", "credentials", "scheme",
    "header", "headers", "authorization", "access", "required", "login", "logout",
})

_JWT = re.compile(
    r"(?<![A-Za-z0-9_-])eyJ[A-Za-z0-9_-]{8,}(?:\.[A-Za-z0-9_-]+){1,2}(?![A-Za-z0-9_.-])"
)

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

# The body of a private key, between its PEM fences.
_PEM_BODY = re.compile(
    r"(?P<head>-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----\r?\n)"
    r"(?P<body>[A-Za-z0-9+/=\r\n]+?\r?\n)"
    r"(?P<end>-----END [A-Z0-9 ]*PRIVATE KEY-----)"
)


def _keep_prefix(match: re.Match[str]) -> str:
    return match.group("prefix") + REDACTED


def _mask_auth_header(match: re.Match[str]) -> str:
    credential = match.group("cred")
    if credential.lower() in _NOT_A_CREDENTIAL:
        return match.group(0)
    return match.group("head") + REDACTED


def _mask_scheme_only(match: re.Match[str]) -> str:
    credential = match.group("cred")
    if credential.lower() in _PROSE_AFTER_SCHEME or not _looks_opaque(credential):
        return match.group(0)
    return f"{match.group(1)} {REDACTED}"


# ── Secret-bearing command forms ────────────────────────────────────────────
_NAME = r"(?P<name>[A-Za-z_][A-Za-z0-9_]*)"
#: One value: a quoted string (spaces allowed) or a run without whitespace.
#: No spaces outside the groups — it is used in verbose and plain patterns alike.
_VALUE = r"""(?:(?P<quote>["'])(?P<quoted>[^"']*)(?P=quote)|(?P<bare>[^\s"']+))"""
_SAME_COMMAND = r"[^\n|;&]*?"  # the rest of this simple command, never the next one

_CURL_USER = re.compile(
    rf"""(?x)
    (?P<lead> \b(?:curl|wget)\b {_SAME_COMMAND} \s (?:-u|--user) (?P<sep>\s+|=) )
    (?P<cred>[^\s"']+)
    """
)
_MYSQL_PASSWORD = re.compile(
    rf"""(?x)
    (?P<lead> \b(?:mysql|mysqldump|mysqladmin|mysqlimport|mysqlshow|mariadb|mariadb-dump)\b
             {_SAME_COMMAND} \s -p )
    (?P<cred>[^\s-]\S*)
    """
)
_SSHPASS_PASSWORD = re.compile(
    rf"""(?x)
    (?P<lead> \bsshpass\b {_SAME_COMMAND} \s -p )(?P<sep>\s+)?
    (?P<cred>[^\s-]\S*)
    """
)
_DOCKER_LOGIN_PASSWORD = re.compile(
    rf"""(?x)
    (?P<lead> \bdocker[ \t]+login\b {_SAME_COMMAND} \s -p[ \t]+ )
    (?P<cred>\S+)
    """
)
# redis-cli takes its password with -a (attached or spaced) or --pass. Its
# port flag is -p, like every other tool's.
_REDISCLI_PASSWORD = re.compile(
    rf"""(?x)
    (?P<lead> \bredis-cli\b {_SAME_COMMAND} \s (?P<flag>-a|--pass) (?P<sep>=|\s+)? )
    (?P<cred>\S+)
    """
)
# A long flag whose name ends in the credential word: --password, --api-key,
# --client-secret — but not --max-tokens or --token-count.
_LONG_FLAG = re.compile(
    rf"""(?xi)
    (?P<flag> (?<!\S) -- (?:[a-z0-9]+(?:-[a-z0-9]+)*-)? (?:password|passwd|pwd|api-key|apikey|token|secret) )
    (?P<sep> =|\s+ )
    {_VALUE}
    """
)
# `set "K=V"`, `$env:K=V` and an environment line `NAME=value` (no space around
# the "="): only when K names a credential.
_SET_QUOTED = re.compile(rf'(?P<lead>(?<!\S)set[ \t]+"{_NAME}=)(?P<quoted>[^"]*)(?P<close>")')
_ENV_POWERSHELL = re.compile(rf"(?i)(?P<lead>\$env:{_NAME}[ \t]*=[ \t]*){_VALUE}")
_ENV_LINE = re.compile(rf"(?xm)(?P<lead>^[ \t]*(?:export[ \t]+)?{_NAME}=){_VALUE}(?P<tail>[ \t]*)(?=\#|$)")
# `NAME=value command …`: an assignment prefixing the command that reads it (the
# shell passes it in the environment). The unquoted value is one shell word —
# it ends at whitespace, so `;` `|` `&` `(` `)` cannot be part of it, and code
# such as `password=get_pw(); next()` is not an environment line.
_ENV_PREFIX = re.compile(
    rf"""(?xm)
    (?P<lead> ^[ \t]*(?:export[ \t]+)?{_NAME}= )
    (?: (?P<quote>["'])(?P<quoted>[^"']*)(?P=quote) | (?P<bare>[^\s"';|&()]+) )
    (?P<sep>[ \t]+) (?=\S)
    """
)


def _mask_userinfo_style(match: re.Match[str]) -> str:
    """`curl -u user:password` keeps the user; `-u token` has no user to keep."""
    credential = match.group("cred")
    if _is_placeholder(credential):
        return match.group(0)
    user, colon, _password = credential.partition(":")
    return match.group("lead") + (user + colon + REDACTED if colon and user else REDACTED)


def _mask_attached_password(match: re.Match[str]) -> str:
    return match.group("lead") + (match.groupdict().get("sep") or "") + REDACTED


def _mask_redis_password(match: re.Match[str]) -> str:
    # `--pass` takes its value after "=" or a space; a bare `--passthrough` is
    # another flag. `-a` takes it attached as well.
    if match.group("flag") == "--pass" and not match.group("sep"):
        return match.group(0)
    if _is_placeholder(match.group("cred")):  # `-a $REDIS_PASSWORD`
        return match.group(0)
    return match.group("lead") + REDACTED


def _mask_flag(match: re.Match[str]) -> str:
    groups = match.groupdict()
    quoted = groups["quoted"] is not None
    value = groups["quoted"] if quoted else groups["bare"]
    # A reference (`--password $DB_PASSWORD`) or the next flag, not a value.
    if _is_placeholder(value) or (not quoted and value.startswith("-")):
        return match.group(0)
    quote = groups["quote"] or ""
    return f"{match.group('flag')}{match.group('sep')}{quote}{REDACTED}{quote}"


def _mask_named_assignment(match: re.Match[str]) -> str:
    """Only when the name is a credential's; an unquoted value must also look
    like one, so `TOKEN=args.token` and `set "PATH=…"` stay as they are."""
    groups = match.groupdict()
    if not is_credential_key(groups["name"]):
        return match.group(0)
    quoted = groups.get("quoted") is not None
    value = groups["quoted"] if quoted else groups.get("bare", groups.get("cred"))
    if _is_placeholder(value) or (not quoted and not _looks_opaque(value)):
        return match.group(0)
    quote = groups.get("quote") or ""
    tail = groups.get("tail") or ""  # an environment line's trailing blank
    sep = groups.get("sep") or ""  # the space between a prefixing assignment and its command
    return f"{match.group('lead')}{quote}{REDACTED}{quote}{groups.get('close') or ''}{tail}{sep}"


def _mask_pem_body(match: re.Match[str]) -> str:
    return f"{match.group('head')}{REDACTED}\n{match.group('end')}"


#: (pattern, replacement) applied in order. Earlier rules see the raw text, so
#: a vendor key found bare keeps its prefix (`found ghp_[REDACTED]`).
_RULES: list[tuple[re.Pattern[str], Any]] = [
    (_URL, lambda m: redact_url(m.group(0))),
    (_QUERY_SECRET, _mask_query_secret),
    (_AUTH_HEADER, _mask_auth_header),
    (_SCHEME_ONLY, _mask_scheme_only),
    (_JWT, REDACTED),
    (_VENDOR_PREFIXED, _keep_prefix),
    (_PEM_BODY, _mask_pem_body),
    (_CURL_USER, _mask_userinfo_style),
    (_MYSQL_PASSWORD, _mask_attached_password),
    (_SSHPASS_PASSWORD, _mask_attached_password),
    (_DOCKER_LOGIN_PASSWORD, lambda m: m.group("lead") + REDACTED),
    (_REDISCLI_PASSWORD, _mask_redis_password),
    (_LONG_FLAG, _mask_flag),
    (_SET_QUOTED, _mask_named_assignment),
    (_ENV_POWERSHELL, _mask_named_assignment),
    (_ENV_PREFIX, _mask_named_assignment),
    (_ENV_LINE, _mask_named_assignment),
]


def redact(text: str) -> str:
    """Return ``text`` with secrets replaced by ``[REDACTED]``: every registered
    value, and every value in a shape only credentials have.

    Pure: no I/O, no clock, no config. Non-string input is returned unchanged.
    """
    if not isinstance(text, str) or not text:
        return text
    text = _mask_known(text)
    for pattern, replacement in _RULES:
        text = pattern.sub(replacement, text)
    return text


def redact_obj(value: Any) -> Any:
    """A copy of ``value`` with its secrets masked, walking the structure.

    A string is :func:`redact`ed. Under a credential-named key
    (``api_key``, ``token``, ``password``, ``phone_id``…), a string value is
    masked whole — unless it is plainly a reference or a placeholder, and for
    the bare nouns ``token``/``secret`` unless it looks like a credential.
    Keys, numbers, booleans and ``None`` are never touched, so a structure
    that went in comes back with the same shape.

    Anything JSON cannot write (an exception in an audit row's detail, a
    datetime) becomes its text form, redacted — the very text
    ``json.dumps(..., default=str)`` would otherwise write *after* redaction.
    """
    if isinstance(value, str):
        return redact(value)
    if isinstance(value, dict):
        return {key: _mask_member(key, item) for key, item in value.items()}
    if isinstance(value, list):
        return [redact_obj(item) for item in value]
    if isinstance(value, tuple):
        return tuple(redact_obj(item) for item in value)
    if dataclasses.is_dataclass(value) and not isinstance(value, type):
        return redact_obj(dataclasses.asdict(value))
    model_dump = getattr(value, "model_dump", None)  # pydantic
    if callable(model_dump):
        return redact_obj(model_dump())
    if value is None or isinstance(value, (int, float)):
        return value  # bool included: it is an int
    return redact(str(value))


def _mask_member(key: object, value: Any) -> Any:
    if not isinstance(value, str) or not is_credential_key(key):
        return redact_obj(value)
    compact = re.sub(r"[^a-z0-9]+", "", key.lower())
    if _is_placeholder(value):
        return redact(value)
    if compact in _BARE_NOUN_KEYS and not _looks_opaque(value):
        return redact(value)
    return REDACTED


# ── Log records ─────────────────────────────────────────────────────────────
class RedactingFilter(logging.Filter):
    """Redacts every record it sees, so no log line can forget.

    Attach with :func:`install_redaction` — on the emitting logger, where the
    record is fixed before it reaches any handler (pytest's caplog included).
    A traceback is rendered and redacted here too, into the ``exc_text`` cache
    every formatter reads. Applying the filter twice is harmless: the
    placeholder has no secret shape.
    """

    def filter(self, record: logging.LogRecord) -> bool:
        message = record.getMessage()
        redacted = redact(message)
        if redacted != message:
            record.msg, record.args = redacted, ()
        if record.exc_info and not record.exc_text:
            record.exc_text = redact("".join(traceback.format_exception(*record.exc_info)))
        return True


def install_redaction(logger: logging.Logger) -> None:
    """Attach the redacting filter to ``logger``, once."""
    if not any(isinstance(item, RedactingFilter) for item in logger.filters):
        logger.addFilter(RedactingFilter())


__all__ = [
    "REDACTED",
    "MIN_REGISTERED_SECRET_LENGTH",
    "redact",
    "redact_obj",
    "redact_url",
    "register_secret",
    "unregister_secret",
    "is_credential_key",
    "RedactingFilter",
    "install_redaction",
]
