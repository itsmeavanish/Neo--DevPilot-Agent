"""
`redact()`, `redact_obj()`, `redact_url()` — the pure helpers. Where they are
applied (audit rows, log records, SSE frames, the Laptop Agent) is covered by
test_redact_call_sites.py and test_phase1_reliability.py.

Two rules organise these tests:

1. A coding agent shows diffs and command output on the phone. Commit SHAs,
   checksums, variable names and type annotations must come through
   byte-identical — nothing is masked for merely *looking* opaque.
2. A secret is masked because the system knows it (`register_secret`) or
   because it sits in a shape only credentials have: a URL's `?api_key=`, an
   Authorization header, a vendor key prefix, a password flag.

Fixtures are fake, low-entropy placeholders — gitleaks scans this tree too.
"""

import dataclasses
import json
from datetime import datetime, timezone
from enum import IntEnum
from uuid import uuid4

import pytest
from pydantic import BaseModel

from jarvis.security.redact import (
    REDACTED,
    redact,
    redact_obj,
    redact_url,
    register_secret,
    unregister_secret,
)
from tests.redaction_fixtures import (
    FAKE_ROUTER_KEY,
    PASSWORD,
    PEM,
    PEM_MASKED,
    UNSHAPED_KEY,
    curl_user,
)

# Fake, low-entropy placeholders, assembled at run time where a literal would
# trip the secret scanner — see tests/redaction_fixtures.py.


@pytest.fixture
def known():
    """A registered secret, and a registry left as it was found."""
    value = f"Wq9Known{uuid4().hex[:8]}"

    def add(secret: str) -> str:
        registered.append(secret)
        register_secret(secret)
        return secret

    registered = [value]
    register_secret(value)
    yield value, add
    for secret in registered:
        unregister_secret(secret)


class TestCodingContentPassesThrough:
    DIFF = (
        "diff --git a/app/auth.py b/app/auth.py\n"
        "index 3f2b8c1e9d4c4e8f9a1b2c3d4e5f6a7b8c9d0e1f..9a8b7c6d5e4f3a2b1c0d9e8f7a6b5c4d3e2f1a0b 100644\n"
        "--- a/app/auth.py\n"
        "+++ b/app/auth.py\n"
        "@@ -10,7 +10,7 @@ def login(user, password):\n"
        "-    password = generate_password_hash(password)\n"
        "+    password_hash = generate_password_hash(password)\n"
        "     api_key: SecretStr = Field(default_factory=secret_key)\n"
        "     key = \"createdAt\"\n"
        "     password = undefined\n"
        "     token = lexer.next_token(source)\n"
        "     sha256 = hashlib.sha256(data).hexdigest()\n"
        "     # sha512-AbCdEf1234567890AbCdEf1234567890AbCdEf1234567890AbCdEf1234==\n"
        "     return {\"device\": 123456, \"name\": \"usb\", \"etag\": \"3f2b8c1e9d4c4e8f9a1b2c3d4e5f6a7b\"}\n"
        "\n"
        "Signed-off-by: Dev <dev@example.test>\n"
    )

    def test_a_diff_with_shas_and_hashes_is_byte_identical(self):
        assert redact(self.DIFF) == self.DIFF

    @pytest.mark.parametrize(
        "text",
        [
            "commit 9a8b7c6d5e4f3a2b1c0d9e8f7a6b5c4d3e2f1a0b",
            "sha256: 3f2b8c1e9d4c4e8f9a1b2c3d4e5f6a7b8c9d0e1f2a3b4c5d6e7f8a9b0c1d2e3f",
            "integrity sha512-AbCdEf1234567890AbCdEf1234567890AbCdEf1234567890AbCdEf1234==",
            'ETag: "3f2b8c1e9d4c4e8f9a1b2c3d4e5f6a7b"',
            "token_count = len(tokens)",
            "device 123456 is offline",
            "Agent unregistered: E69B43",  # a Device id is an identifier, not a secret
            "x 1.5e+300 y",
        ],
    )
    def test_opaque_looking_non_secrets_are_not_masked(self, text):
        assert redact(text) == text

    def test_structured_coding_data_is_untouched(self):
        payload = {
            "token": "if",  # a lexer's token
            "token_count": 5,
            "device": 123456,
            "keyboard": "us",
            "password_hash": "pbkdf2:sha256:260000$AbCdEf123456",
            "pairing_code": "E69B43",  # the Device id: kept, it names the subject
            "max_tokens": 1000,
        }
        assert redact_obj(payload) == payload


class TestKnownValues:
    def test_a_registered_value_is_masked_wherever_it_appears(self, known):
        value, _ = known
        assert redact(f"using {value} now") == f"using {REDACTED} now"
        assert redact(f"https://h/x?note={value}&a=1") == f"https://h/x?note={REDACTED}&a=1"
        assert redact_obj({"note": f"{value} twice {value}"}) == {"note": f"{REDACTED} twice {REDACTED}"}

    def test_a_bare_token_on_its_own_line_survives_until_registered(self, known):
        _, add = known
        token = "0a1b" * 16  # 64 hex chars, as secrets.token_hex(32) mints

        assert redact(f"presented\n{token}\n") == f"presented\n{token}\n"

        add(token)
        assert redact(f"presented\n{token}\n") == f"presented\n{REDACTED}\n"

    def test_values_shorter_than_eight_characters_are_not_registered(self):
        register_secret("abc")
        try:
            assert redact("abc abc") == "abc abc"
        finally:
            unregister_secret("abc")

    def test_percent_encoded_form_is_masked_too(self):
        secret = f"p+ss/={uuid4().hex}"
        register_secret(secret)
        try:
            encoded = secret.replace("+", "%2B").replace("/", "%2F").replace("=", "%3D")
            # A neutral context: the URL rule would mask any ?api_key= anyway.
            assert redact(f"note {encoded} end") == f"note {REDACTED} end"
        finally:
            unregister_secret(secret)

    def test_unregistering_stops_the_masking(self, known):
        value, _ = known
        unregister_secret(value)
        assert redact(f"using {value}") == f"using {value}"


class TestCredentialUrls:
    def test_agent_url_inside_a_log_line(self):
        url = "wss://neo-api-oths.onrender.com/api/v1/ws/agents/E69B43?api_key=test-secret-key-123"
        assert redact(f"Connecting to {url} ...") == (
            "Connecting to wss://neo-api-oths.onrender.com/api/v1/ws/agents/E69B43?api_key=[REDACTED] ..."
        )

    def test_redact_url(self):
        assert redact_url("https://h/p?timeout=60&X-Api-Key=Lm1Lm1Lm1Lm1Lm1&page=2#frag") == (
            "https://h/p?timeout=60&X-Api-Key=[REDACTED]&page=2#frag"
        )

    @pytest.mark.parametrize("scheme", ["https", "postgres", "redis", "mongodb+srv"])
    def test_userinfo(self, scheme):
        assert redact_url(f"{scheme}://alice:{PASSWORD}@db.example.net:5432/x") == (
            f"{scheme}://alice:[REDACTED]@db.example.net:5432/x"
        )

    def test_userinfo_without_a_password_is_the_secret(self):
        assert redact_url("https://ghp_FAKE000000000000000000000000000000@github.com/o/r.git") == (
            "https://[REDACTED]@github.com/o/r.git"
        )

    def test_path_without_a_scheme_as_an_access_log_shows_it(self):
        line = '"WebSocket /api/v1/ws/agents/E69B43?api_key=test-secret-key-123" [accepted]'
        assert redact(line) == '"WebSocket /api/v1/ws/agents/E69B43?api_key=[REDACTED]" [accepted]'

    @pytest.mark.parametrize("param", ["token", "access_token", "phone_id", "x-auth", "x-sig", "sig"])
    def test_credential_query_parameters(self, param):
        assert redact(f"/v1/items?page=2&{param}=Lm1Lm1Lm1Lm1") == f"/v1/items?page=2&{param}=[REDACTED]"

    def test_url_without_credentials_is_returned_untouched(self):
        url = "https://example.net/a/b?timeout=60&page=2#frag"
        assert redact_url(url) == url
        assert redact(f"see {url} now") == f"see {url} now"

    def test_a_bare_name_value_in_code_is_not_a_query(self):
        assert redact("lexer.next_token(source, token=curr)") == "lexer.next_token(source, token=curr)"


class TestAuthHeaders:
    @pytest.mark.parametrize(
        "header, expected",
        [
            ("Authorization: Bearer eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiIxIn0.AAAA1111BBBB2222", "Authorization: Bearer [REDACTED]"),
            ("Authorization: Bearer abc", "Authorization: Bearer [REDACTED]"),  # short
            ("Authorization: Bearer AbCdEfGhIjKl", "Authorization: Bearer [REDACTED]"),  # digit-less
            ("Authorization: Basic dXNlcjpwYXNz", "Authorization: Basic [REDACTED]"),
            ("Authorization:Basic abc", "Authorization:Basic [REDACTED]"),  # no space
        ],
    )
    def test_any_shape_of_token_is_masked(self, header, expected):
        assert redact(header) == expected

    def test_in_a_curl_command_and_in_serialised_text(self):
        assert redact("-H 'Authorization: Bearer abc' https://h") == "-H 'Authorization: Bearer [REDACTED]' https://h"
        assert redact('"Authorization": "Bearer abc"') == '"Authorization": "Bearer [REDACTED]"'

    @pytest.mark.parametrize(
        "text",
        [
            "Bearer authentication is required",
            "Basic auth is enabled",
            "Authorization: required",
            "the token is passed as a Bearer token",
        ],
    )
    def test_prose_is_left_alone(self, text):
        assert redact(text) == text


class TestVendorKeys:
    @pytest.mark.parametrize(
        "fake, prefix",
        [
            (FAKE_ROUTER_KEY, "freellmapi-"),
            ("sk-FAKE0000000000000000000000000000000000", "sk-"),
            ("sk-ant-FAKE0000000000000000000000000000000", "sk-ant-"),
            ("gho_FAKE000000000000000000000000000000", "gho_"),
            ("ghp_FAKE000000000000000000000000000000", "ghp_"),
            ("github_pat_FAKE0000000000000000000000000000000000000", "github_pat_"),
            ("xoxb-FAKE0000000000-FAKE0000000000-FAKE000000000000", "xoxb-"),
            ("AKIAFAKE000000000000", "AKIA"),
            ("AIzaFAKE0000000000000000000000000000000000", "AIza"),
        ],
    )
    def test_prefix_is_kept_as_the_label(self, fake, prefix):
        assert redact(f"found {fake} in output") == f"found {prefix}[REDACTED] in output"

    def test_bare_on_its_own_line(self):
        assert redact("gho_FAKE000000000000000000000000000000\n") == "gho_[REDACTED]\n"


class TestCliForms:
    CURL_PASSWORD = curl_user(f"alice:{PASSWORD}")
    CURL_PASSWORD_MASKED = curl_user(f"alice:{REDACTED}")

    @pytest.mark.parametrize(
        "command, expected",
        [
            (CURL_PASSWORD, CURL_PASSWORD_MASKED),
            (curl_user(f"alice:{PASSWORD}", flag="--user", sep="="),
             curl_user(f"alice:{REDACTED}", flag="--user", sep="=")),
            (curl_user(PASSWORD), curl_user(REDACTED)),
            ("mysql -u root -phunter2hunter2 db", "mysql -u root -p[REDACTED] db"),
            ("mysqldump -uroot -phunter2hunter2 db > dump.sql", "mysqldump -uroot -p[REDACTED] db > dump.sql"),
            ("sshpass -p hunter2hunter2 ssh h", "sshpass -p [REDACTED] ssh h"),
            ("docker login -u ci -p hunter2hunter2 registry.test", "docker login -u ci -p [REDACTED] registry.test"),
            ("run --password=hunter2hunter2", "run --password=[REDACTED]"),
            ("run --password hunter2hunter2 --host h", "run --password [REDACTED] --host h"),
            ('run --password "two words here"', 'run --password "[REDACTED]"'),
            ("run --api-key Lm1Lm1Lm1Lm1", "run --api-key [REDACTED]"),
            ("run --client-secret=Lm1Lm1Lm1Lm1", "run --client-secret=[REDACTED]"),
            ('set "OPENAI_API_KEY=Lm1Lm1Lm1Lm1"', 'set "OPENAI_API_KEY=[REDACTED]"'),
            ('$env:OPENAI_API_KEY = "Lm1Lm1Lm1Lm1"', '$env:OPENAI_API_KEY = "[REDACTED]"'),
            ("DB_PASSWORD=hunter2hunter2", "DB_PASSWORD=[REDACTED]"),
            ("export DB_PASSWORD=hunter2hunter2  # for scripts", "export DB_PASSWORD=[REDACTED]  # for scripts"),
        ],
    )
    def test_password_bearing_forms(self, command, expected):
        assert redact(command) == expected

    @pytest.mark.parametrize(
        "text",
        [
            "git push -u origin main",  # -u, but not curl
            curl_user("$CI_USER:$CI_TOKEN"),  # references, not values
            "mysql -u root -p",  # prompts; no password on the line
            "docker login --password-stdin",
            "run --max-tokens 1000",
            "run --token-count 5",
            "run --password $DB_PASSWORD",
            'set "PATH=C:\\tools\\bin"',
            "$env:PATH = 'C:\\tools\\bin'",
            "TOKEN=args.token",  # not a literal
            "path=C:\\Users\\me\\x",
            "device_token=<hex>",
        ],
    )
    def test_lookalikes_are_left_alone(self, text):
        assert redact(text) == text


class TestEnvironmentAssignments:
    """`NAME=value` as a shell sees it: on a line of its own, or prefixing the
    command that reads it (`PGPASSWORD=… psql`). The names are the ones tools
    document for passing a credential without putting it in argv."""

    def test_pgpassword_prefixing_a_command(self):
        assert redact("PGPASSWORD=s3cr3t psql -h db -U app") == "PGPASSWORD=[REDACTED] psql -h db -U app"

    def test_mysql_pwd(self):
        assert redact("MYSQL_PWD=s3cr3t mysql -u root") == "MYSQL_PWD=[REDACTED] mysql -u root"
        assert redact("MYSQL_PWD=s3cr3t") == "MYSQL_PWD=[REDACTED]"

    def test_rediscli_auth(self):
        assert redact("REDISCLI_AUTH=s3cr3t redis-cli ping") == "REDISCLI_AUTH=[REDACTED] redis-cli ping"
        assert redact("export REDISCLI_AUTH=s3cr3t") == "export REDISCLI_AUTH=[REDACTED]"

    def test_any_credential_named_variable_prefixing_a_command(self):
        # No vendor prefix to give the value away: only the form masks it.
        command = f"AWS_SECRET_ACCESS_KEY={UNSHAPED_KEY} aws s3 ls"

        assert redact(command) == "AWS_SECRET_ACCESS_KEY=[REDACTED] aws s3 ls"

    def test_a_quoted_value_with_spaces(self):
        assert redact('export PGPASSWORD="two words" psql') == 'export PGPASSWORD="[REDACTED]" psql'

    def test_each_line_of_a_script(self):
        script = "PGPASSWORD=s3cr3t psql -c '\\dt'\nMYSQL_PWD=s3cr3t mysqldump app\n"

        assert redact(script) == "PGPASSWORD=[REDACTED] psql -c '\\dt'\nMYSQL_PWD=[REDACTED] mysqldump app\n"

    @pytest.mark.parametrize(
        "text",
        [
            "GOOGLE_APPLICATION_CREDENTIALS=/home/me/svc.json gcloud auth list",  # a path, not a secret
            "PATH=/usr/local/bin:/usr/bin python3",
            "PWD=/home/me1/bin",  # PWD is where you are, not a password
            "PGPASSWORD=$PG_PASS psql -h db",  # a reference
            "PGPASSWORD=hunter psql -h db",  # a plain word: no more a credential than `password = x` is
            "    password=req.form.get('pw')\n",  # code, not an environment
            "    password=user.password1; next()\n",
        ],
    )
    def test_lookalikes_are_left_alone(self, text):
        assert redact(text) == text


class TestRedisCliPassword:
    """redis-cli takes its password with `-a` / `--pass`. Its port flag is
    `-p` — and a spaced bare `-p <value>` stays alone everywhere, because it
    is a port at least as often as a password."""

    @pytest.mark.parametrize(
        "command, expected",
        [
            ("redis-cli -a s3cr3t ping", "redis-cli -a [REDACTED] ping"),
            ("redis-cli --no-auth-warning -a s3cr3t --scan", "redis-cli --no-auth-warning -a [REDACTED] --scan"),
            ("redis-cli --pass=s3cr3t ping", "redis-cli --pass=[REDACTED] ping"),
        ],
    )
    def test_password_flag(self, command, expected):
        assert redact(command) == expected

    @pytest.mark.parametrize(
        "text",
        [
            "redis-cli -h cache -p 6379 ping",  # the port
            "pg_dump -h db -p 5432 -U app",  # a port on another tool
            "redis-cli -a $REDIS_PASSWORD ping",  # a reference
        ],
    )
    def test_port_flags_and_references_are_left_alone(self, text):
        assert redact(text) == text


class TestRedactObj:
    def test_string_values_under_credential_named_keys(self):
        payload = {
            "token": "Lm1Lm1Lm1Lm1Lm1",
            "api_key": PASSWORD,
            "clientSecret": PASSWORD,  # camelCase counts
            "Authorization": "Bearer abc",
            "HTTP-X-Api-Key": PASSWORD,
            "phone_id": "3f2b8c1e-9d4",  # a session credential on the legacy pairing routes
            "result": {"nested": [{"refresh_token": PASSWORD, "page": 2}]},
        }
        assert redact_obj(payload) == {
            "token": REDACTED,
            "api_key": REDACTED,
            "clientSecret": REDACTED,
            "Authorization": REDACTED,
            "HTTP-X-Api-Key": REDACTED,
            "phone_id": REDACTED,
            "result": {"nested": [{"refresh_token": REDACTED, "page": 2}]},
        }

    def test_keys_are_never_changed(self):
        assert list(redact_obj({"password": PASSWORD})) == ["password"]

    def test_well_known_credential_variables_name_a_credential(self):
        # One predicate drives the text rules and the key masking alike.
        payload = {"MYSQL_PWD": "s3cr3t", "REDISCLI_AUTH": "s3cr3t", "env": {"PGPASSWORD": "s3cr3t"}}

        assert redact_obj(payload) == {
            "MYSQL_PWD": REDACTED, "REDISCLI_AUTH": REDACTED, "env": {"PGPASSWORD": REDACTED},
        }

    @pytest.mark.parametrize("key", ["PWD", "PATH", "GOOGLE_APPLICATION_CREDENTIALS"])
    def test_ordinary_variables_do_not(self, key):
        assert redact_obj({key: "/home/me1/bin"}) == {key: "/home/me1/bin"}

    def test_non_string_values_are_untouched(self):
        payload = {"device": 123456, "name": "usb", "token": 1234567, "ratio": 1.5e300, "ok": True, "x": None}
        assert redact_obj(payload) == payload

    @pytest.mark.parametrize(
        "key, value",
        [
            ("password", "$DB_PASSWORD"),
            ("api_key", "%OPENAI_API_KEY%"),
            ("token", "${SESSION_TOKEN}"),
            ("password", "********"),
            ("password", "true"),
            ("token", "if"),  # short, plain word: a lexer's token, not a credential
            ("secret", "file"),
        ],
    )
    def test_references_placeholders_and_words_are_kept(self, key, value):
        assert redact_obj({key: value}) == {key: value}

    def test_lists_tuples_and_objects(self):
        @dataclasses.dataclass
        class Session:
            name: str
            token: str

        class Key(BaseModel):
            api_key: str

        assert redact_obj([FAKE_ROUTER_KEY, "x", (FAKE_ROUTER_KEY,)]) == [
            "freellmapi-[REDACTED]", "x", ("freellmapi-[REDACTED]",),
        ]
        assert redact_obj(Session("ci", PASSWORD)) == {"name": "ci", "token": REDACTED}
        assert redact_obj(Key(api_key=PASSWORD)) == {"api_key": REDACTED}

    def test_scalars_pass_through(self):
        class Level(IntEnum):
            LOW = 1

        assert redact_obj(7) == 7
        assert redact_obj(1.5) == 1.5
        assert redact_obj(True) is True
        assert redact_obj(None) is None
        assert redact_obj(Level.LOW) is Level.LOW  # json writes it as 1, not as its name

    def test_an_object_json_cannot_write_is_redacted_as_its_text(self):
        """Both consumers serialise with `default=str`, and that text would be
        written AFTER redaction: an exception in an audit row's detail, say.
        So the text form is what the object becomes, redacted."""
        error = RuntimeError(f"clone failed: https://alice:{PASSWORD}@h/r.git")

        assert redact_obj({"error": error}) == {"error": "clone failed: https://alice:[REDACTED]@h/r.git"}
        assert redact_obj({"at": datetime(2026, 1, 2, tzinfo=timezone.utc)}) == {
            "at": "2026-01-02 00:00:00+00:00"
        }
        # …and serialising it writes exactly that, no str() afterwards.
        assert json.loads(json.dumps(redact_obj({"error": error}), default=str)) == {
            "error": "clone failed: https://alice:[REDACTED]@h/r.git"
        }


class TestSerialisedJsonSurvivesRedaction:
    """Every audit row and SSE frame is `redact_obj(payload)` serialised once.
    Whatever the payload, the result must still load."""

    @pytest.mark.parametrize(
        "payload",
        [
            {"device": 123456, "name": "usb"},
            {"token": 1234567, "page": 2},
            {"text": "line1\nline2 é — \ttab \"quoted\" back\\slash"},
            {"big": 1.5e300, "small": 0.1, "neg": -3},
            {"note": "café " + FAKE_ROUTER_KEY},
            {"cmd": 'set "OPENAI_API_KEY=Lm1Lm1Lm1Lm1"'},
            {"cmd": "run --password " + PASSWORD},
            {"nested": {"deep": [{"Authorization": "Bearer abc", "n": 1}]}},
        ],
        ids=["int-under-device", "int-under-token", "escapes-and-unicode", "floats", "unicode-next-to-secret",
             "windows-set", "trailing-flag", "nested-header"],
    )
    def test_every_frame_loads(self, payload):
        wire = json.dumps(redact_obj(payload), ensure_ascii=False)
        assert json.loads(wire) == redact_obj(payload)

    def test_private_key_body_is_masked_and_its_frame_loads(self):
        wire = json.dumps(redact_obj({"key": PEM}), ensure_ascii=False)

        assert "AbCdEf" not in wire
        assert json.loads(wire) == {"key": PEM_MASKED}

    def test_a_gho_key_on_its_own_line(self):
        assert json.loads(json.dumps(redact_obj({"line": "gho_FAKE000000000000000000000000000000\n"}))) == {
            "line": "gho_[REDACTED]\n"
        }


class TestSafeToApplyEverywhere:
    def test_plain_text_is_returned_unchanged(self):
        line = "Agent LAPTOP-1 ran git status in C:\\Users\\me\\repo (exit 0, 1.2s)"
        assert redact(line) == line

    def test_empty_and_non_string_input(self):
        assert redact("") == ""
        assert redact(None) is None
        assert redact(42) == 42

    def test_applying_twice_changes_nothing(self, known):
        value, _ = known
        once = redact(f"a {FAKE_ROUTER_KEY} b {PASSWORD} c {value}")
        assert redact(once) == once
