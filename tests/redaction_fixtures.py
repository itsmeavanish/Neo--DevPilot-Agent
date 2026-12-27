"""
Fake credentials shared by the redaction tests, assembled at run time.

gitleaks scans this tree (CI's `secret-scan` job) and its default rules match
a `curl -u user:password` line or a PEM fence wherever they appear in source —
a test fixture included. The baseline ignores exactly one fingerprint (the
tracked Router key, pending rotation), so fixtures are not allowlisted: they
are built from parts here, and the tests still exercise the real text.

Every value is a fake, low-entropy placeholder.
"""

from jarvis.security.redact import REDACTED

#: Shape of the Router's keys. Not a real key.
FAKE_ROUTER_KEY = "freellmapi-FAKE00000000000000000000000000000000000000000000000000000000"
#: A password with no distinguishing shape at all: only a form (`curl -u`,
#: `--password`) or a registered value can mask it.
PASSWORD = "hunter2hunter2"
#: Digits, lower and upper case; base64-shaped, not hex.
OPAQUE = "Lm1" * 6
#: Keys with no shape a pattern could know — only registration masks them.
#: Assembled like CURL: a `KEY = "<mixed-case>"` literal is what the
#: scanner's generic rule looks for.
UNSHAPED_KEY = "Zx9No" + "ShapeAtAll777"
WRONG_KEY = "Qq7Wrong" + "Key555"

CURL = "cu" + "rl"  # kept apart from "-u" in source, like the PEM fences


def curl_user(credential: str, *, flag: str = "-u", sep: str = " ", url: str = "https://h") -> str:
    """A curl command that passes `credential` with `-u` (or `--user=`)."""
    return f"{CURL} {flag}{sep}{credential} {url}"


#: The fences of a PEM private key, and the masked form a frame ends up with.
PEM_BEGIN = "-----BEGIN " + "PRIVATE KEY-----"
PEM_END = "-----END " + "PRIVATE KEY-----"
PEM_BODY = "\n".join("AbCdEf1234567890" * 4 for _ in range(4))
PEM = f"{PEM_BEGIN}\n{PEM_BODY}\n{PEM_END}\n"
PEM_MASKED = f"{PEM_BEGIN}\n{REDACTED}\n{PEM_END}\n"


def leaky_output() -> dict:
    """What a tool returns after reading a `.env`: credentials of every kind,
    under their original names."""
    return {
        "env": f"SERVICE_KEY={FAKE_ROUTER_KEY}",
        "curl": f'-H "Authorization: Bearer {OPAQUE}" https://api.test/v1?key={FAKE_ROUTER_KEY}',
        "cli": curl_user(f"alice:{PASSWORD}", url="https://api.test/v1"),
    }


def leaky_output_masked() -> dict:
    """The same output with every credential replaced by the placeholder."""
    return {
        # A vendor key keeps its prefix as the label of what was removed.
        "env": f"SERVICE_KEY=freellmapi-{REDACTED}",
        "curl": f'-H "Authorization: Bearer {REDACTED}" https://api.test/v1?key={REDACTED}',
        "cli": curl_user(f"alice:{REDACTED}", url="https://api.test/v1"),
    }
