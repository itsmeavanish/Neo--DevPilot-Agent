"""
`redact()` — the pure helper. Where it is applied (audit rows, log call sites,
SSE payloads, the Laptop Agent) is covered by test_redact_call_sites.py and
test_phase1_reliability.py.

Every secret below is a deliberately fake, LOW-ENTROPY placeholder: gitleaks
scans this tree too (see .gitleaks.toml) and flags realistic-looking fixtures.
That is also why the base64 fixture spells "Lm1": every letter of "Ab1" is a
hex digit, so the long-hex rule would claim it before the base64 rule ran.
"""

import json

import pytest

from jarvis.security.redact import REDACTED, redact, redact_url

# Shape of the Router's keys (freellmapi- + body). Not a real key.
FAKE_ROUTER_KEY = "freellmapi-FAKE00000000000000000000000000000000000000000000000000000000"
# 42 chars carrying upper case, lower case and digits — base64-shaped, not hex.
B64 = "Lm1" * 14
# 64 hex chars — what secrets.token_hex(32) (Device token, session token) is.
HEX64 = "0a1b" * 16


class TestRedactKeys:
    def test_router_key_is_masked_and_its_prefix_kept(self):
        assert redact(f"using key {FAKE_ROUTER_KEY} now") == "using key freellmapi-[REDACTED] now"

    @pytest.mark.parametrize(
        "fake, prefix",
        [
            ("sk-FAKE0000000000000000000000000000000000", "sk-"),
            ("sk-ant-FAKE0000000000000000000000000000000", "sk-ant-"),
            ("ghp_FAKE000000000000000000000000000000", "ghp_"),
            ("github_pat_FAKE0000000000000000000000000000000000000", "github_pat_"),
            ("xoxb-FAKE0000000000-FAKE0000000000-FAKE000000000000", "xoxb-"),
            ("AKIAFAKE000000000000", "AKIA"),
            ("AIzaFAKE0000000000000000000000000000000000", "AIza"),
            ("glpat-FAKE00000000000000000000", "glpat-"),
        ],
    )
    def test_other_vendor_key_formats(self, fake, prefix):
        # A key found bare keeps its vendor prefix — that is what tells a
        # reader which service's credential leaked.
        assert redact(f"found {fake} in output") == f"found {prefix}[REDACTED] in output"

    def test_assignment_masks_the_whole_value_whatever_the_vendor(self):
        # Under a credential-named assignment the value goes whole, so the
        # outcome never depends on how long the vendor prefix happens to be.
        assert redact("token=github_pat_FAKE0000000000000000000000000000000000000") == "token=[REDACTED]"

    def test_prefix_inside_a_word_is_not_a_key(self):
        # "task-" ends in "sk-": a key prefix must start a token of its own.
        # (The body is non-hex, digit-free filler so no shape rule claims it.)
        assert redact("task-zzzzzzzzzzzzzzzzzzzzzzzzzzzzzzzz done") == (
            "task-zzzzzzzzzzzzzzzzzzzzzzzzzzzzzzzz done"
        )

    def test_placeholder_constant_is_the_marker(self):
        assert REDACTED == "[REDACTED]"


class TestRedactBearerTokens:
    def test_bearer_token_in_curl_header(self):
        line = f'curl -H "Authorization: Bearer {B64}" https://api.test'
        assert redact(line) == 'curl -H "Authorization: Bearer [REDACTED]" https://api.test'

    def test_bearer_word_in_prose_is_left_alone(self):
        assert redact("Bearer authentication is required") == "Bearer authentication is required"

    def test_jwt_is_masked_whole(self):
        # header.payload.signature — three dot-joined base64url segments
        jwt = "eyJAAAAAAAA.eyJBBBBBBBB.1111"
        assert redact(f"jwt={jwt}") == "jwt=[REDACTED]"


class TestRedactOpaqueTokens:
    HEX_TOKEN = HEX64
    B64_TOKEN = B64

    def test_long_hex_token(self):
        assert redact(f"verify ABCDEF given {self.HEX_TOKEN} ok") == f"verify ABCDEF given {REDACTED} ok"

    def test_long_hex_token_is_case_insensitive(self):
        upper = self.HEX_TOKEN.upper()
        assert self.HEX_TOKEN.upper() not in redact(f"tok {upper}")
        assert redact(f"tok {upper}") == f"tok {REDACTED}"

    def test_long_base64_token(self):
        assert redact(f"cert: {self.B64_TOKEN}!") == f"cert: {REDACTED}!"

    def test_sha1_sized_hex_is_masked_too(self):
        sha1 = "0123456789abcdef0123456789abcdef01234567"
        assert redact(f"rev {sha1}") == f"rev {REDACTED}"

    def test_hyphenated_slug_is_not_a_token(self):
        # Long, mixed-case, digit-bearing — but words, not entropy: a branch name.
        slug = "React-Server-Components-v2-Release-Notes-And-Migration-Guide"
        assert redact(f"git checkout {slug}") == f"git checkout {slug}"

    def test_overlong_mixed_run_is_masked_whole(self):
        assert redact("x Ab1xxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxx y") == "x [REDACTED] y"

    def test_dashed_uuid_survives_as_a_correlation_id(self):
        # Request ids / phone ids are "3f2b8c1e-9d4"-style: they must stay
        # readable or logs can no longer be traced end to end.
        rid = "3f2b8c1e-9d4c-4e8f-9a1b-2c3d4e5f6a7b"
        assert redact(f"request {rid} done") == f"request {rid} done"


class TestRedactPairingCodes:
    """A code is 6–8 hex chars — far too short to recognise by shape — so it is
    masked only where a log template names it (pairing code / device / agent)."""

    @pytest.mark.parametrize(
        "line, expected",
        [
            # PairingManager (8-char pairing codes)
            ("Generated pairing code A1B2C3D4 for phone 3f2b8c1e-9d4",
             "Generated pairing code [REDACTED] for phone 3f2b8c1e-9d4"),
            ("Invalid pairing code: A1B2C3D4", "Invalid pairing code: [REDACTED]"),
            ("Pairing code expired: A1B2C3D4", "Pairing code expired: [REDACTED]"),
            # Registration path (6-char Device ids)
            ("Agent connection attempt: E69B43", "Agent connection attempt: [REDACTED]"),
            ("Agent registered: E69B43 (LAPTOP-1) on Windows",
             "Agent registered: [REDACTED] (LAPTOP-1) on Windows"),
            ("Agent unregistered: E69B43", "Agent unregistered: [REDACTED]"),
            ("Agent disconnected: E69B43", "Agent disconnected: [REDACTED]"),
            ("Enrolled device credential for E69B43 (LAPTOP-1)",
             "Enrolled device credential for [REDACTED] (LAPTOP-1)"),
            ("Marked stale agents offline: E69B43, A1B2C3D4",
             "Marked stale agents offline: [REDACTED], [REDACTED]"),
            ("WebSocket error with agent E69B43: boom", "WebSocket error with agent [REDACTED]: boom"),
        ],
    )
    def test_known_log_templates(self, line, expected):
        assert redact(line) == expected

    def test_code_in_json_field_form(self):
        # An audit row is serialised JSON: the key name is the label.
        row = '{"action": "paired_shell_exec", "pairing_code": "E69B43", "success": true}'
        assert redact(row) == (
            '{"action": "paired_shell_exec", "pairing_code": "[REDACTED]", "success": true}'
        )

    @pytest.mark.parametrize(
        "text",
        [
            "color: #a1b2c3;",  # a CSS hex color in read-file output
            "Built image 1a2b3c4 successfully",
            "Agent request timeout after 120s",
            "Agent error from DESKTOP01: boom",
            "status code DEADBEEF",
            "pairing code A1B2C",  # too short to be a code
            "pairing code A1B2C3D4E",  # too long to be a code
        ],
    )
    def test_short_hex_without_a_code_label_is_kept(self, text):
        assert redact(text) == text


class TestRedactUrls:
    # How the Laptop Agent connects: the server API key rides in the query.
    AGENT_URL = "wss://neo-api-oths.onrender.com/api/v1/ws/agents/E69B43?api_key=test-secret-key-123"
    AGENT_URL_SAFE = "wss://neo-api-oths.onrender.com/api/v1/ws/agents/E69B43?api_key=[REDACTED]"

    def test_agent_url_inside_a_log_line(self):
        assert redact(f"Connecting to {self.AGENT_URL} ...") == f"Connecting to {self.AGENT_URL_SAFE} ..."

    def test_redact_url(self):
        assert redact_url(self.AGENT_URL) == self.AGENT_URL_SAFE

    def test_percent_encoded_value(self):
        assert redact_url("https://h/p?api_key=abc%2Fdef%3D") == "https://h/p?api_key=[REDACTED]"

    def test_only_credential_params_are_masked(self):
        url = "https://h/p?timeout=60&X-Api-Key=AbCdEf1234567890&page=2#frag"
        assert redact_url(url) == "https://h/p?timeout=60&X-Api-Key=[REDACTED]&page=2#frag"

    @pytest.mark.parametrize("scheme", ["https", "postgres", "redis", "mongodb+srv"])
    def test_userinfo_password(self, scheme):
        assert redact_url(f"{scheme}://alice:hunter2hunter2@db.example.net:5432/x") == (
            f"{scheme}://alice:[REDACTED]@db.example.net:5432/x"
        )

    def test_userinfo_without_a_password_is_the_secret(self):
        assert redact_url("https://ghp_FAKE000000000000000000000000000000@github.com/o/r.git") == (
            "https://[REDACTED]@github.com/o/r.git"
        )

    def test_url_without_credentials_is_returned_untouched(self):
        url = "https://example.net/a/b?timeout=60&page=2#frag"
        assert redact_url(url) == url

    def test_url_in_text_stops_at_whitespace(self):
        assert redact("git clone https://alice:hunter2hunter2@h/r.git done") == (
            "git clone https://alice:[REDACTED]@h/r.git done"
        )


class TestRedactNamedSecrets:
    """`NAME=value` / `NAME: value` / `--name value` where the NAME says it is a
    credential — how most secrets appear in the commands an audit row records."""

    @pytest.mark.parametrize(
        "text, expected",
        [
            (f"OPENAI_API_KEY={B64}", "OPENAI_API_KEY=[REDACTED]"),
            ('db_password: "hunter2hunter2"', 'db_password: "[REDACTED]"'),
            ("curl --password hunter2hunter2 https://h", "curl --password [REDACTED] https://h"),
            ('-H "X-Api-Key: Lm1Lm1Lm1Lm1Lm1"', '-H "X-Api-Key: [REDACTED]"'),
            ("SESSION_TOKEN=0a1b0a1b0a1b0a1b0a1b0a1b0a1b0a1b", "SESSION_TOKEN=[REDACTED]"),
            # Not only "API" keys: any name that says key is a credential name
            # unless it is an obviously non-secret compound (see below).
            ("SECRET_KEY=Lm1Lm1Lm1Lm1", "SECRET_KEY=[REDACTED]"),
            ("SERVICE_KEY=Lm1Lm1Lm1Lm1", "SERVICE_KEY=[REDACTED]"),
            ("ENCRYPTION_KEY=0a1b0a1b", "ENCRYPTION_KEY=[REDACTED]"),
        ],
    )
    def test_assignment_value_is_masked_name_kept(self, text, expected):
        assert redact(text) == expected

    @pytest.mark.parametrize(
        "text",
        [
            "max_tokens=1000",  # a setting, not a credential
            "token_count=42",
            "tokenizer=cl100k_base",
            "password=$GITHUB_TOKEN",  # a reference to a secret, not the secret
            "api_key=%OPENAI_API_KEY%",
            "token=${SESSION_TOKEN}",
            "token=os.environ.get",
            "Invalid token provided",
            "sort_key=created_at",  # a "key" that names no credential
            "primary_key=customer_id",
            "partition_key=deviceid01",
        ],
    )
    def test_lookalikes_are_left_alone(self, text):
        assert redact(text) == text


class TestRedactIsSafeToApplyEverywhere:
    def test_plain_text_is_returned_unchanged(self):
        line = "Agent LAPTOP-1 ran git status in C:\\Users\\me\\repo (exit 0, 1.2s)"
        assert redact(line) == line

    def test_empty_and_non_string_input(self):
        assert redact("") == ""
        assert redact(None) is None
        assert redact(42) == 42

    def test_applying_twice_changes_nothing(self):
        once = redact(f"a {FAKE_ROUTER_KEY} b 0123456789abcdef0123456789abcdef0123456789")
        assert redact(once) == once


class TestRedactKeepsSerialisedJsonParseable:
    """Audit rows and SSE frames are redacted as TEXT, after json.dumps. There a
    string's own quotes appear backslash-escaped and the string ends at a bare
    double quote. A rule that ate one escape's backslash, or a closing quote,
    would turn the row or the frame into something no reader could parse."""

    @pytest.mark.parametrize(
        "payload",
        [
            {"command": 'set "OPENAI_API_KEY=Lm1Lm1Lm1Lm1"'},  # Windows set "VAR=value"
            {"command": "run --password hunter2hunter2"},  # the value ends the string
            {"command": 'run --password "hunter2hunter2"'},
            {"error": 'bad key=Lm1Lm1Lm1" really'},  # an escaped quote right after a value
            {"password": 'abcdefgh"ijklmn'},  # an escaped quote inside a quoted value
            {"command": "OPENAI_API_KEY=Lm1Lm1Lm1Lm1"},
            {"path": "C:\\Users\\me\\x", "token": "Lm1Lm1Lm1Lm1"},  # backslashes that are content
            {"text": "line1\nline2 é — \t tab"},
            {"code": "E69B43", "msg": "Agent disconnected: E69B43"},
            {"url": "https://alice:hunter2hunter2@h/x?timeout=60"},
        ],
    )
    def test_round_trip(self, payload):
        result = json.loads(redact(json.dumps(payload, ensure_ascii=False)))

        assert result.keys() == payload.keys()
        assert all(isinstance(value, str) for value in result.values())

    @pytest.mark.parametrize(
        "payload, expected",
        [
            (
                {"command": 'set "OPENAI_API_KEY=Lm1Lm1Lm1Lm1"'},
                {"command": 'set "OPENAI_API_KEY=[REDACTED]'},
            ),
            ({"command": "run --password hunter2hunter2"}, {"command": "run --password [REDACTED]"}),
            (
                {"command": 'run --password "hunter2hunter2"'},
                {"command": 'run --password "[REDACTED]"'},
            ),
            ({"password": 'abcdefgh"ijklmn', "note": "x"}, {"password": "[REDACTED]", "note": "x"}),
            # A secret stored under a JSON key — tool output streaming to the phone.
            ({"token": "Lm1Lm1Lm1Lm1"}, {"token": "[REDACTED]"}),
            (
                {"result": {"api_key": "Lm1Lm1Lm1Lm1", "page": 2}, "ok": True},
                {"result": {"api_key": "[REDACTED]", "page": 2}, "ok": True},
            ),
        ],
    )
    def test_and_the_secret_is_gone(self, payload, expected):
        assert json.loads(redact(json.dumps(payload, ensure_ascii=False))) == expected
