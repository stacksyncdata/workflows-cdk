"""
The workflows modules token on a connector's module routes (src/workflows_cdk/core/module_authentication.py).

A small connector is built in a temporary directory (one module with execute, content and schema routes, and a route
the connector adds on its Flask app) and served by the real Router. Auth0's key set is replaced by a key generated
here, so the tokens are real RS256 JWTs verified by authlib.
"""
import io
import json
import logging
import sys
import textwrap
import time
import types

import pytest
from authlib.jose import JsonWebKey, jwt
from flask import Flask

from workflows_cdk.core import module_authentication
from workflows_cdk.core.module_authentication import ModuleAuthenticator

AUTH0_DOMAIN = "auth.stacksync.com"
AUTH0_AUDIENCE = "https://workflows-modules-prod/api"
SIGNING_KEY = JsonWebKey.generate_key("RSA", 2048, is_private=True, options={"kid": "signing-key"})
OTHER_KEY = JsonWebKey.generate_key("RSA", 2048, is_private=True, options={"kid": "other-key"})
MODULE_ROUTES = [
    ("POST", "/greet/v1/execute"), ("POST", "/greet/v1/content"), ("GET", "/greet/v1/schema"), ("POST", "/greet/v1/schema"),
    ("POST", "/greet/v1/module"), ("POST", "/greet/v1/edges"),
]
# every route kind the contract names: execute, content, schema, module, edges
ROUTE_KINDS = ["execute", "content", "schema", "module", "edges"]
CORE_ROUTES = ["/", "/health", "/app-config", "/modules-list", "/routes", "/context", "/greet/v1/context"]

ROUTE_FILE = """
from flask import jsonify
from main import router


@router.route("/execute", methods=["POST"])
def execute():
    return {"ran": "execute"}


@router.route("/content", methods=["POST"])
def content():
    return {"ran": "content"}


@router.route("/schema", methods=["GET", "POST"])
def schema():
    return {"ran": "schema"}


@router.route("/module", methods=["POST"])
def module():
    return {"ran": "module"}


@router.route("/edges", methods=["POST"])
def edges():
    return {"ran": "edges"}
"""


def mint_token(key=SIGNING_KEY, audience=AUTH0_AUDIENCE, issuer=f"https://{AUTH0_DOMAIN}/", expires_in=3600, algorithm="RS256"):
    now = int(time.time())
    header = {"alg": algorithm, "kid": key.as_dict()["kid"]} if algorithm == "RS256" else {"alg": algorithm}
    signing_key = key if algorithm == "RS256" else "a-shared-secret"
    return jwt.encode(header, {"iss": issuer, "aud": audience, "exp": now + expires_in, "iat": now, "sub": "client@clients"}, signing_key).decode()


@pytest.fixture
def connector_directory(tmp_path, monkeypatch):
    (tmp_path / "app_config.yaml").write_text('app_settings:\n  app_type: "greeter"\n  routes_directory: "src/modules"\n')
    module_directory = tmp_path / "src" / "modules" / "greet" / "v1"
    module_directory.mkdir(parents=True)
    (module_directory / "route.py").write_text(textwrap.dedent(ROUTE_FILE))
    (module_directory / "schema.json").write_text(json.dumps({"fields": []}))
    (module_directory / "context.md").write_text("# Greet\n")
    monkeypatch.chdir(tmp_path)
    monkeypatch.syspath_prepend(str(tmp_path))
    for name in ("ENVIRONMENT", "REGION", "WORKFLOWS_MODULES_AUTH_MODE", "WORKFLOWS_MODULES_AUTH0_DOMAIN", "WORKFLOWS_MODULES_AUTH0_AUDIENCE"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("ENVIRONMENT", "prod")
    monkeypatch.setenv("REGION", "besg")
    key_set_fetches = []

    def fetch_key_set_document(self):
        key_set_fetches.append(self.auth0_domain)
        return {"keys": [SIGNING_KEY.as_dict(is_private=False)]}

    monkeypatch.setattr(ModuleAuthenticator, "fetch_key_set_document", fetch_key_set_document)
    return types.SimpleNamespace(path=tmp_path, key_set_fetches=key_set_fetches)


def build_connector():
    from workflows_cdk import Router

    app = Flask("greeter")
    router = Router(app)
    sys.modules.pop("main", None)

    @app.route("/webhook", methods=["POST"])
    def webhook():
        return {"ran": "webhook"}

    return app.test_client(), router


def call(client, method, path, token=None):
    headers = {"Authorization": f"Bearer {token}"} if token else {}
    return client.open(path, method=method, json={"data": {}}, headers=headers)


def test_an_explicit_off_runs_every_route_without_a_token_as_before(connector_directory, monkeypatch):
    """
    Why: `off` is the opt-out the cdk-deployment-service sets for private apps; the new enforce default must not
    swallow it. Covers: the explicit value only (the unset default is tested below as enforce), checking that no hook
    is installed, every guarded route answers 200 and Auth0 is never contacted. Nothing more: the other modes and
    the exempt routes have their own tests.
    """
    monkeypatch.setenv("WORKFLOWS_MODULES_AUTH_MODE", "off")
    client, router = build_connector()

    assert router.app.before_request_funcs.get(None) in (None, [])
    for method, path in MODULE_ROUTES:
        assert call(client, method, path).status_code == 200, path
    assert connector_directory.key_set_fetches == []


@pytest.mark.parametrize("value", [None, "", "   "])
@pytest.mark.parametrize("method, path", MODULE_ROUTES)
def test_without_a_mode_every_module_route_refuses_a_call_without_a_token(connector_directory, monkeypatch, method, path, value):
    """
    Why: the default must be enforce, so a forgotten setting never leaves a module open (the incident behind this
    PR). Covers: unset, empty and blank values on each route kind (execute, content, schema GET and POST, module,
    edges), with 401 and a token-bearing call still passing. Nothing more: the 401 body and the token variants are
    covered by the explicit-enforce test.
    """
    if value is not None:
        monkeypatch.setenv("WORKFLOWS_MODULES_AUTH_MODE", value)
    client, _ = build_connector()

    assert call(client, method, path).status_code == 401
    assert call(client, method, path, token=mint_token()).status_code == 200


@pytest.mark.parametrize("mode", [None, "", "enforce", "log", "off", "typo"])
def test_the_exempt_routes_stay_open_in_every_mode(connector_directory, monkeypatch, mode):
    """
    Why: the health checks and the module list must answer without a token whatever the mode, or Cloud Run
    probes and the engine's discovery break when the default flips to enforce. Covers: each exempt route in all
    modes, including the unset default and a typo. Nothing more: the connector's own routes and OPTIONS are
    covered by the explicit-enforce test.
    """
    if mode is not None:
        monkeypatch.setenv("WORKFLOWS_MODULES_AUTH_MODE", mode)
    client, _ = build_connector()

    # not 401/503: /routes answers 500 on any connector whose routes were discovered (a PosixPath in its JSON)
    for path in ["/", "/health", "/app-config", "/modules-list", "/routes", "/context", "/greet/v1/context"]:
        assert client.get(path).status_code not in (401, 503), path


@pytest.mark.parametrize("typo", ["enforced", "ENFORCE_ME", "true", "0", "disabled"])
def test_a_mode_typo_enforces_and_logs_a_warning(connector_directory, monkeypatch, caplog, typo):
    """
    Why: a typo of `off` or `log` (or a made-up value) must fail closed, never open a module. Covers: the
    behaviour through real HTTP calls (401, valid token still 200) and the warning naming the bad value. Nothing
    more: the accepted spellings and case are covered below.
    """
    monkeypatch.setenv("WORKFLOWS_MODULES_AUTH_MODE", typo)
    with caplog.at_level(logging.WARNING, logger=module_authentication.__name__):
        client, _ = build_connector()

    assert any("unknown" in record.getMessage() and repr(typo.lower()) in record.getMessage() for record in caplog.records)
    assert call(client, "POST", "/greet/v1/execute").status_code == 401
    assert call(client, "POST", "/greet/v1/execute", token=mint_token()).status_code == 200


@pytest.mark.parametrize("value, expected", [("OFF", "off"), (" Log ", "log"), ("Enforce", "enforce")])
def test_the_mode_ignores_case_and_surrounding_blanks(connector_directory, caplog, value, expected):
    """
    Why: the fleet's variables files are hand-edited; a capitalised `OFF` must mean off, not fall to the typo path.
    Covers: strip and lower-casing, with no warning. Nothing more: unknown values are tested above.
    """
    with caplog.at_level(logging.WARNING, logger=module_authentication.__name__):
        assert ModuleAuthenticator({"WORKFLOWS_MODULES_AUTH_MODE": value}).mode == expected

    assert caplog.records == []


def test_log_runs_a_call_without_a_valid_token_and_logs_it(connector_directory, monkeypatch, caplog):
    monkeypatch.setenv("WORKFLOWS_MODULES_AUTH_MODE", "log")
    client, _ = build_connector()

    with caplog.at_level(logging.WARNING, logger=module_authentication.__name__):
        responses = [call(client, "POST", "/greet/v1/execute"), call(client, "POST", "/greet/v1/execute", token="not-a-jwt")]

    assert [response.status_code for response in responses] == [200, 200]
    assert [response.get_json()["data"] for response in responses] == [{"ran": "execute"}] * 2
    messages = [record.getMessage() for record in caplog.records]
    assert len(messages) == 2 and all("(log): POST /greet/v1/execute" in message for message in messages)
    assert "no bearer token" in messages[0] and "invalid token" in messages[1]
    assert not any("not-a-jwt" in message for message in messages)


def test_log_does_not_log_a_valid_token(connector_directory, monkeypatch, caplog):
    monkeypatch.setenv("WORKFLOWS_MODULES_AUTH_MODE", "log")
    client, _ = build_connector()

    with caplog.at_level(logging.WARNING, logger=module_authentication.__name__):
        assert call(client, "POST", "/greet/v1/execute", token=mint_token()).status_code == 200

    assert caplog.records == []


@pytest.mark.parametrize("method, path", MODULE_ROUTES)
def test_enforce_refuses_a_module_route_without_a_valid_token(connector_directory, monkeypatch, method, path):
    monkeypatch.setenv("WORKFLOWS_MODULES_AUTH_MODE", "enforce")
    client, _ = build_connector()

    refused = [
        call(client, method, path),
        call(client, method, path, token="not-a-jwt"),
        call(client, method, path, token=mint_token(key=OTHER_KEY)),
        call(client, method, path, token=mint_token(audience="https://workflows-modules-dev/api")),
        call(client, method, path, token=mint_token(issuer="https://auth.dev.stacksync.com/")),
        call(client, method, path, token=mint_token(expires_in=-3600)),
        call(client, method, path, token=mint_token(algorithm="HS256")),
    ]

    assert [response.status_code for response in refused] == [401] * len(refused)
    assert refused[0].get_json() == {"error": "Unauthorized", "message": "A valid Stacksync token is required"}
    assert refused[0].headers["WWW-Authenticate"] == "Bearer"
    assert call(client, method, path, token=mint_token()).status_code == 200


def test_enforce_leaves_the_core_routes_and_the_connectors_own_routes_open(connector_directory, monkeypatch):
    monkeypatch.setenv("WORKFLOWS_MODULES_AUTH_MODE", "enforce")
    client, _ = build_connector()

    # not refused: /routes answers 500 on any connector whose routes were discovered (a PosixPath in its JSON)
    for path in CORE_ROUTES:
        assert client.get(path).status_code not in (401, 503), path
    assert call(client, "POST", "/webhook").status_code == 200
    assert client.options("/greet/v1/execute").status_code == 200
    assert client.get("/no/such/route").status_code == 404


def test_enforce_answers_503_when_auth0_cannot_be_reached(connector_directory, monkeypatch):
    monkeypatch.setenv("WORKFLOWS_MODULES_AUTH_MODE", "enforce")

    def unreachable(self):
        raise OSError("connection refused")

    monkeypatch.setattr(ModuleAuthenticator, "fetch_key_set_document", unreachable)
    client, _ = build_connector()

    assert call(client, "POST", "/greet/v1/execute", token=mint_token()).status_code == 503


def test_the_key_set_is_fetched_once_and_an_unknown_key_refetches_it_at_most_once_a_minute(connector_directory, monkeypatch):
    monkeypatch.setenv("WORKFLOWS_MODULES_AUTH_MODE", "enforce")
    client, _ = build_connector()

    for _ in range(3):
        assert call(client, "POST", "/greet/v1/execute", token=mint_token()).status_code == 200
    for _ in range(3):
        assert call(client, "POST", "/greet/v1/execute", token=mint_token(key=OTHER_KEY)).status_code == 401

    assert connector_directory.key_set_fetches == [AUTH0_DOMAIN]


def write_regional_file(connector_directory, mode, region="besg"):
    regional_directory = connector_directory.path / "environment_variables" / "regional"
    regional_directory.mkdir(parents=True, exist_ok=True)
    (regional_directory / f"variables_prod_{region}.env").write_text(f"SOME_OTHER_VARIABLE=1\nWORKFLOWS_MODULES_AUTH_MODE={mode}\n")


def test_the_mounted_regional_file_sets_the_mode_when_the_environment_does_not(connector_directory):
    """
    Why: one edit of the regional file is how Stacksync changes the mode of the whole managed fleet. Covers: the
    file alone, with `off` (the opposite of the default, so ignoring the file fails) and a file for another region
    being ignored. Nothing more: precedence is tested separately.
    """
    write_regional_file(connector_directory, "off")
    write_regional_file(connector_directory, "log", region="usnv")

    assert ModuleAuthenticator().mode == "off"


def test_the_regional_file_is_ignored_for_another_region(connector_directory, monkeypatch):
    """
    Why: the file name carries environment and region; reading the wrong one would apply another region's mode.
    Covers: a region with no file falling back to the enforce default while another region's file says off.
    Nothing more: the file read itself is tested above.
    """
    write_regional_file(connector_directory, "off", region="besg")
    monkeypatch.setenv("REGION", "usnv")

    assert ModuleAuthenticator().mode == "enforce"


@pytest.mark.parametrize("file_mode, environment_mode", [("off", "enforce"), ("enforce", "off"), ("enforce", "log")])
def test_the_environment_variable_wins_over_the_regional_file(connector_directory, monkeypatch, file_mode, environment_mode):
    """
    Why: the contract is environment over file, so one service can be switched without touching the shared file.
    Covers: both directions (file off with env enforce, file enforce with env off) so an inverted precedence fails
    whichever way it is inverted. Nothing more: the file-only case is tested above.
    """
    write_regional_file(connector_directory, file_mode)
    monkeypatch.setenv("WORKFLOWS_MODULES_AUTH_MODE", environment_mode)

    assert ModuleAuthenticator().mode == environment_mode


def test_a_private_app_without_any_setting_enforces(connector_directory, monkeypatch):
    """
    Why: a private app with no ENVIRONMENT, REGION or file now gets enforce (its deployer must set `off`
    explicitly); a silent fallback to off would reopen the hole. Covers: no regional file lookup at all.
    Nothing more: the HTTP behaviour of the default is tested above.
    """
    monkeypatch.delenv("ENVIRONMENT")
    monkeypatch.delenv("REGION")

    assert ModuleAuthenticator().mode == "enforce"


@pytest.mark.parametrize(
    "environment, domain, audience",
    [
        ("prod", "auth.stacksync.com", "https://workflows-modules-prod/api"),
        ("stage", "auth.stage.stacksync.com", "https://workflows-modules-stage/api"),
        ("dev", "auth.dev.stacksync.com", "https://workflows-modules-dev/api"),
    ],
)
def test_each_environment_verifies_its_own_modules_api(connector_directory, monkeypatch, environment, domain, audience):
    monkeypatch.setenv("ENVIRONMENT", environment)
    authenticator = ModuleAuthenticator({})

    assert (authenticator.auth0_domain, authenticator.auth0_audience) == (domain, audience)


def add_module(connector_directory, name):
    module_directory = connector_directory.path / "src" / "modules" / name / "v1"
    module_directory.mkdir(parents=True)
    (module_directory / "route.py").write_text(textwrap.dedent(ROUTE_FILE))
    (module_directory / "schema.json").write_text(json.dumps({"fields": []}))


def test_a_module_named_like_a_context_route_is_still_checked(connector_directory, monkeypatch):
    # only the generated context.md routes are open; a module directory starting with context_ is a module
    monkeypatch.setenv("WORKFLOWS_MODULES_AUTH_MODE", "enforce")
    add_module(connector_directory, "context_search")
    client, _ = build_connector()

    for method, path in [("POST", "/context_search/v1/execute"), ("POST", "/context_search/v1/content"), ("POST", "/context_search/v1/schema")]:
        assert call(client, method, path).status_code == 401, path
    assert call(client, "POST", "/context_search/v1/execute", token=mint_token()).status_code == 200
    assert client.get("/greet/v1/context").status_code != 401


def test_a_failed_refresh_is_retried_at_most_once_a_minute_and_the_cached_keys_keep_verifying(connector_directory, monkeypatch):
    authenticator = ModuleAuthenticator({})
    attempts = []

    def fetch_once_then_fail(self):
        attempts.append(time.monotonic())
        if len(attempts) > 1:
            raise OSError("Auth0 unreachable")
        return {"keys": [SIGNING_KEY.as_dict(is_private=False)]}

    monkeypatch.setattr(ModuleAuthenticator, "fetch_key_set_document", fetch_once_then_fail)
    authenticator.verify_token(mint_token())
    # the cached keys are older than their lifetime and the last attempt was over a minute ago
    authenticator.key_set_fetched_at -= module_authentication.JWKS_LIFETIME_SECONDS + 1
    authenticator.key_set_attempted_at -= module_authentication.JWKS_REFETCH_INTERVAL_SECONDS + 1

    for _ in range(5):
        authenticator.verify_token(mint_token())

    assert len(attempts) == 2


def test_an_unreachable_auth0_is_asked_at_most_once_a_minute_when_nothing_is_cached(connector_directory, monkeypatch):
    monkeypatch.setenv("WORKFLOWS_MODULES_AUTH_MODE", "enforce")
    attempts = []

    def unreachable(self):
        attempts.append(1)
        raise OSError("Auth0 unreachable")

    monkeypatch.setattr(ModuleAuthenticator, "fetch_key_set_document", unreachable)
    client, _ = build_connector()

    statuses = [call(client, "POST", "/greet/v1/execute", token=mint_token()).status_code for _ in range(5)]

    assert statuses == [503] * 5
    assert len(attempts) == 1


LARGE_BODY = json.dumps({"data": {"form_data": {}}, "credentials": {"value": "x" * 12000}}).encode()


class CountingInput(io.BytesIO):
    """A wsgi.input that records how many bytes the application read (tests/test_schema_routes_consume_request_body.py)."""

    def __init__(self, payload):
        super().__init__(payload)
        self.bytes_read = 0

    def read(self, size=-1):
        chunk = super().read(size)
        self.bytes_read += len(chunk)
        return chunk

    def readline(self, size=-1):
        chunk = super().readline(size)
        self.bytes_read += len(chunk)
        return chunk


def post_large_body(app, path, token=None):
    wsgi_input = CountingInput(LARGE_BODY)
    captured = {}

    def start_response(status, headers, exc_info=None):
        captured["status"] = int(status.split()[0])

    environ = {
        "REQUEST_METHOD": "POST", "PATH_INFO": path, "SERVER_NAME": "localhost", "SERVER_PORT": "80",
        "SERVER_PROTOCOL": "HTTP/1.1", "CONTENT_TYPE": "application/json", "CONTENT_LENGTH": str(len(LARGE_BODY)),
        "wsgi.input": wsgi_input, "wsgi.url_scheme": "http", "wsgi.version": (1, 0), "wsgi.errors": io.StringIO(),
        "wsgi.multithread": False, "wsgi.multiprocess": True, "wsgi.run_once": False,
    }
    if token:
        environ["HTTP_AUTHORIZATION"] = f"Bearer {token}"
    b"".join(app.wsgi_app(environ, start_response))
    return captured["status"], wsgi_input


@pytest.mark.parametrize("path", ["/greet/v1/execute", "/greet/v1/schema"])
def test_a_refused_large_post_is_read_whole_so_cloud_run_answers_the_refusal_not_502(connector_directory, monkeypatch, path):
    monkeypatch.setenv("WORKFLOWS_MODULES_AUTH_MODE", "enforce")
    _, router = build_connector()

    status, wsgi_input = post_large_body(router.app, path)

    assert status == 401
    assert wsgi_input.bytes_read == len(LARGE_BODY)


def test_a_large_post_refused_with_503_is_read_whole_too(connector_directory, monkeypatch):
    monkeypatch.setenv("WORKFLOWS_MODULES_AUTH_MODE", "enforce")

    def unreachable(self):
        raise OSError("Auth0 unreachable")

    monkeypatch.setattr(ModuleAuthenticator, "fetch_key_set_document", unreachable)
    _, router = build_connector()

    status, wsgi_input = post_large_body(router.app, "/greet/v1/execute", token=mint_token())

    assert status == 503
    assert wsgi_input.bytes_read == len(LARGE_BODY)


@pytest.mark.parametrize("path", ["/../../outside/schema", "/../outside_routes/schema"])
def test_the_catch_all_schema_route_never_reads_a_schema_outside_the_routes_directory(connector_directory, monkeypatch, path):
    # ZeroPath on PR #11: the dynamic path was joined to the routes directory unchecked
    # mode off on purpose: this tests path traversal, and under the enforce default a 401 would hide the 404 check
    monkeypatch.setenv("WORKFLOWS_MODULES_AUTH_MODE", "off")
    for directory in (connector_directory.path / "outside", connector_directory.path / "src" / "outside_routes"):
        directory.mkdir(parents=True)
        (directory / "schema.json").write_text(json.dumps({"secret": "outside the routes directory"}))
    client, _ = build_connector()

    response = client.get(path)

    assert response.status_code == 404
    assert "outside the routes directory" not in response.get_data(as_text=True)


def test_cached_keys_stop_verifying_a_day_after_the_last_successful_fetch(connector_directory, monkeypatch):
    # ZeroPath on #11: during a long Auth0 outage a key Auth0 retired (a leaked one) would keep verifying tokens
    authenticator = ModuleAuthenticator({})
    attempts = []

    def fetch_once_then_fail(self):
        attempts.append(1)
        if len(attempts) > 1:
            raise OSError("Auth0 unreachable")
        return {"keys": [SIGNING_KEY.as_dict(is_private=False)]}

    monkeypatch.setattr(ModuleAuthenticator, "fetch_key_set_document", fetch_once_then_fail)
    authenticator.verify_token(mint_token())

    # an hour into the outage the cached keys still verify
    authenticator.key_set_fetched_at -= 3600
    authenticator.key_set_attempted_at -= module_authentication.JWKS_REFETCH_INTERVAL_SECONDS + 1
    authenticator.verify_token(mint_token())

    # past a day without a successful fetch they no longer do
    authenticator.key_set_fetched_at -= module_authentication.JWKS_MAX_STALE_SECONDS
    authenticator.key_set_attempted_at -= module_authentication.JWKS_REFETCH_INTERVAL_SECONDS + 1
    with pytest.raises(module_authentication.VerificationUnavailableError):
        authenticator.verify_token(mint_token())
