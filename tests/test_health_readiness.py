"""
GET /health of a connector served by the real Router: 200 only when it loaded completely, else 503 with the failed
checks named by type, never by message or value. Cloud Run's startup probe switches traffic on this answer.

Reuses the temporary greeter connector of test_module_authentication (ENVIRONMENT=prod, REGION=besg).
"""
import json
import logging

import pytest

from test_module_authentication import build_connector, connector_directory  # noqa: F401 (fixture)

SECRET_VALUE = "s3cr3t-value-never-reported"


def health_of(client):
    response = client.get("/health")
    return response.status_code, response.get_json()["data"], response.get_data(as_text=True)


@pytest.fixture
def on_cloud_run(monkeypatch):
    monkeypatch.setenv("K_SERVICE", "greeter")


def test_a_complete_connector_on_cloud_run_is_healthy(connector_directory, on_cloud_run):
    """Why: the healthy answer is what lets every deploy switch traffic; a check that fails on a sound connector
    blocks all of them. Covers the template-shaped connector with its deploy variables set, the case every other
    test breaks one piece of. Add no more: each failure has its own test."""
    status, data, _ = health_of(build_connector()[0])
    assert (status, data) == (200, {"status": "healthy"})


def test_a_route_module_that_fails_to_import_answers_503_and_logs_an_error_in_prod(connector_directory, caplog):
    """Why: a module whose import fails simply has no routes (404s in prod) while the rest of the connector boots;
    without this check the probe sees 200 and the broken revision takes traffic. Covers the 503, the check named
    after the file with the exception TYPE only (the message carries a secret here), and an ERROR log in prod
    (print_error is silent there). Add no more: other ways to fail are the tests below."""
    broken_directory = connector_directory.path / "src" / "modules" / "broken" / "v1"
    broken_directory.mkdir(parents=True)
    (broken_directory / "route.py").write_text(f'raise RuntimeError("api_key={SECRET_VALUE}")\n')
    (broken_directory / "schema.json").write_text(json.dumps({"fields": []}))

    with caplog.at_level(logging.WARNING):
        status, data, body = health_of(build_connector()[0])

    assert status == 503 and data["status"] == "unhealthy"
    assert data["failed_checks"] == [{"check": "route_module:src/modules/broken/v1/route.py", "reason": "RuntimeError"}]
    assert SECRET_VALUE not in body
    errors = [record for record in caplog.records if record.levelno >= logging.ERROR and "broken" in record.getMessage()]
    assert errors and SECRET_VALUE not in " ".join(record.getMessage() for record in caplog.records)


def test_a_connector_without_any_module_answers_503(connector_directory):
    """Why: a renamed routes directory boots a connector that serves nothing, with no import error to notice.
    Covers the "at least one module" check alone. Add no more."""
    for path in sorted((connector_directory.path / "src" / "modules").rglob("*"), reverse=True):
        path.unlink() if path.is_file() else path.rmdir()

    status, data, _ = health_of(build_connector()[0])
    assert status == 503 and [failed["check"] for failed in data["failed_checks"]] == ["route_modules"]


def test_an_unreadable_app_config_answers_503_with_the_error_type_only(connector_directory):
    """Why: an unparsable app_config.yaml silently falls back to defaults (wrong routes directory, wrong app type).
    Covers the app_config check and that the YAML text, which can hold a secret, is not echoed. Add no more."""
    (connector_directory.path / "app_config.yaml").write_text(f"app_settings: [unclosed {SECRET_VALUE}\n")

    status, data, body = health_of(build_connector()[0])
    app_config_failures = [failed for failed in data["failed_checks"] if failed["check"] == "app_config"]
    assert status == 503 and len(app_config_failures) == 1
    assert app_config_failures[0]["reason"] in ("ScannerError", "ParserError")
    assert SECRET_VALUE not in body


@pytest.mark.parametrize("missing_variable", ["ENVIRONMENT", "REGION"])
def test_a_missing_deploy_variable_answers_503_on_cloud_run_only(connector_directory, monkeypatch, missing_variable):
    """Why: without ENVIRONMENT or REGION a deployed connector silently uses dev Auth0, no regional variables and
    no Sentry; a local run has neither and must stay healthy. Covers each variable on Cloud Run, the same connector
    off Cloud Run, and that the other variable's value never appears. Add no more."""
    monkeypatch.delenv(missing_variable)
    other_variable = "REGION" if missing_variable == "ENVIRONMENT" else "ENVIRONMENT"
    monkeypatch.setenv(other_variable, SECRET_VALUE)

    status, data, _ = health_of(build_connector()[0])
    assert (status, data) == (200, {"status": "healthy"})

    monkeypatch.setenv("K_SERVICE", "greeter")
    status, data, body = health_of(build_connector()[0])
    assert status == 503
    assert data["failed_checks"] == [{"check": "runtime_configuration", "reason": f"{missing_variable} is not set"}]
    assert SECRET_VALUE not in body



def test_a_schema_only_connector_is_healthy(connector_directory, monkeypatch):
    """Why: a module with only a schema.json is served by register_schema_routes, so the "no module" check must
    not block it (Greptile found it did). Covers the schema-only shape alone, which the template connector (it
    has a route.py) cannot. Auth mode is set to `off` here (per test, via monkeypatch) because the enforce default
    would 401 the tokenless schema GET, which is not what this test is about; the default itself is pinned in
    test_module_authentication.py. Add no more: an empty routes directory is the 503 test above."""
    monkeypatch.setenv("WORKFLOWS_MODULES_AUTH_MODE", "off")
    (connector_directory.path / "src" / "modules" / "greet" / "v1" / "route.py").unlink()
    client = build_connector()[0]
    assert client.get("/greet/v1/schema").status_code == 200
    assert health_of(client)[:2] == (200, {"status": "healthy"})
