"""The catch-all /context route only serves context.md files inside the connector's routes directory (Casco 20abbdc5).

The path comes from the request URL. Werkzeug decodes %2F to "/" before routing, so "..%2F" segments reached
os.path.join and read a context.md from another connector's modules or anywhere on the machine running the CDK, as the
local bridge relays a developer's requests to it. The schema catch-all already had this check.
"""

import json
from pathlib import Path

import pytest
from flask import Flask

from workflows_cdk import Router


@pytest.fixture
def client(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    """A connector with one module, next to a context.md outside its routes directory."""
    connector_directory = tmp_path / "connector"
    module_directory = connector_directory / "src" / "modules" / "lookup" / "v1"
    module_directory.mkdir(parents=True)
    (module_directory / "schema.json").write_text(json.dumps({"fields": []}))
    (module_directory / "context.md").write_text("module context")
    (connector_directory / "app_config.yaml").write_text(
        "app_settings:\n"
        "  app_type: verify\n"
        "  app_name: Verify\n"
        "  routes_directory: src/modules\n"
    )
    (connector_directory / "context.md").write_text("connector root context")
    (tmp_path / "context.md").write_text("outside the connector")
    monkeypatch.setenv("ENVIRONMENT", "dev")
    monkeypatch.chdir(connector_directory)
    app = Flask(__name__)
    Router(app)
    return app.test_client()


@pytest.mark.parametrize(
    "path",
    [
        "/..%2F..%2Fcontext",
        "/..%2F..%2F..%2Fcontext",
        "/lookup/..%2F..%2F..%2Fcontext",
        "/lookup/v1/..%2F..%2F..%2F..%2Fcontext",
        "/%2E%2E%2F%2E%2E%2Fcontext",
    ],
)
def test_a_path_out_of_the_routes_directory_is_not_found(client, path):
    response = client.get(path)

    assert response.status_code == 404
    body = response.get_data(as_text=True)
    assert "connector root context" not in body
    assert "outside the connector" not in body


def test_a_modules_own_context_is_still_served(client):
    response = client.get("/lookup/v1/context")

    assert response.status_code == 200
    assert response.get_json()["data"]["module_context"] == "module context"


def test_a_context_added_after_startup_is_served_by_the_catch_all(client):
    # Written after the Router registered its routes, so only the catch-all can answer it
    late_module = Path("src/modules/lookup/v2")
    late_module.mkdir(parents=True)
    (late_module / "context.md").write_text("added later")

    response = client.get("/lookup/v2/context")

    assert response.status_code == 200
    assert response.get_json()["data"]["module_context"] == "added later"
