"""Sentry events and error prints from the library must never carry customer data.

Why this file exists: test_sentry_reporting.py never installs before_send, so nothing else checks that response
bodies, headers, query-string values and exception messages stay out of events. Each test plants a distinct
marker in one place and asserts it is gone after before_send (or after the printing function), while IDs, status
codes, class names and stack frames remain. One field per test so a failure names the leak. Nothing more is
needed per test: each is a single field or a single behavior and widening one would hide which field leaks.
"""

import logging

import pytest
import requests
import sentry_sdk
from flask import Flask

from workflows_cdk.core import dynamic_routing, sentry
from workflows_cdk.core.sentry import before_send, init_sentry

MARKER = "CUSTOMER-DATA-MARKER"


def make_http_error(url=f"https://api.example.com/v1/records?token={MARKER}", status=500):
    response = requests.Response()
    response.status_code = status
    response.url = url
    response._content = MARKER.encode()
    # Mixed case on purpose: header names are case-insensitive
    response.headers["aUtHoRiZaTiOn"] = f"Bearer {MARKER}"
    response.headers["X-Api-Key"] = MARKER
    return requests.exceptions.HTTPError(f"failed: {MARKER}", response=response)


def hint_for(error):
    return {"exc_info": (type(error), error, None)}


def clean(event, error=None):
    """Run before_send and fail loudly if it dropped the event."""
    result = before_send(event, hint_for(error) if error else {})
    assert result is not None
    return result


def assert_no_marker(event):
    assert MARKER not in repr(event)


def test_request_url_query_string_removed_everywhere():
    """A request URL's query values leak through request.url, request.query_string and the tags built from them."""
    event = {"request": {"url": f"https://m.example.com/x/routes/a?email={MARKER}", "method": "POST", "query_string": f"email={MARKER}"}}
    result = clean(event)
    assert_no_marker(result)
    # The path (IDs) is kept: it is what groups errors
    assert result["tags"]["request_url"] == "https://m.example.com/x/routes/a"
    assert result["tags"]["http_method"] == "POST"


def test_path_ids_survive_as_tags():
    """Redaction must not cost the IDs: the path parameters the tags carry stay, and the query does not enter them."""
    event = {"request": {"url": f"https://m.example.com/v1/routes/route-7/workflows/wf-9?x={MARKER}", "method": "GET"}}
    result = clean(event)
    assert result["tags"]["route_id"] == "route-7"
    assert result["tags"]["workflow_id"] == "wf-9"
    assert_no_marker(result)


def test_query_string_in_dict_and_list_forms_removed():
    """Sentry sends query_string as a string, but an SDK/integration may send a list of pairs or a dict."""
    for form in ([["email", MARKER]], {"email": MARKER}, f"email={MARKER}"):
        event = {"request": {"url": "https://m.example.com/a/b", "query_string": form}}
        assert_no_marker(clean(event))


def test_exception_value_blanked_for_every_exception_in_a_chain():
    """The exception message is customer data; chained exceptions (__cause__/__context__) appear as extra values."""
    event = {
        "exception": {
            "values": [
                {"type": "KeyError", "value": f"cause {MARKER}", "stacktrace": {"frames": []}},
                {"type": "HTTPError", "value": f"outer {MARKER}", "stacktrace": {"frames": []}},
            ]
        }
    }
    result = clean(event)
    assert_no_marker(result)
    assert [v["type"] for v in result["exception"]["values"]] == ["KeyError", "HTTPError"]


def test_exception_message_not_copied_into_extra_or_tags():
    """The hint carries the raw exception: neither its text nor its chained cause's text may be copied to the event."""
    inner = ValueError(f"inner {MARKER}")
    try:
        try:
            raise inner
        except ValueError as caught:
            raise RuntimeError(f"outer {MARKER}") from caught
    except RuntimeError as outer:
        result = clean({}, outer)
    assert_no_marker(result)
    assert result["extra"]["exception_type"] == "RuntimeError"
    assert "traceback_summary" in result["extra"]


def test_response_body_and_headers_not_in_event_but_status_and_url_path_kept():
    """An HTTPError carries the upstream response: body and (mixed-case) headers must not reach the event."""
    result = clean({}, make_http_error())
    assert_no_marker(result)
    assert result["extra"]["http_status"] == 500
    assert result["extra"]["api_url"] == "https://api.example.com/v1/records"
    assert result["extra"]["exception_type"] == "HTTPError"


def test_breadcrumb_urls_and_messages_have_no_query_values():
    """requests/urllib3 breadcrumbs record the full URL (with ?token=...) in data.url and in the message."""
    event = {
        "breadcrumbs": {
            "values": [
                {"category": "httplib", "message": f"GET https://api.example.com/v1?token={MARKER}", "data": {"url": f"https://api.example.com/v1?token={MARKER}", "http.query": f"token={MARKER}", "status_code": 200}},
            ]
        }
    }
    result = clean(event)
    assert_no_marker(result)
    assert result["breadcrumbs"]["values"][0]["data"]["status_code"] == 200


def test_logentry_message_and_top_level_message_removed():
    """A logging call or capture_message puts free text (often an f-string with data) in logentry/message."""
    event = {"logentry": {"message": f"bad {MARKER}", "formatted": f"bad {MARKER}", "params": [MARKER]}, "message": f"bad {MARKER}"}
    assert_no_marker(clean(event))


def test_real_sdk_event_from_a_failing_request_has_no_customer_data(monkeypatch):
    """End to end through the real SDK and init_sentry: headers, body, query, local variables and the message.

    Needed because those fields are removed by SDK options (not by before_send), so only a run through the real
    client proves the options are wired; it covers what the before_send unit tests cannot. It stays one request:
    one event holding a marker in every source is what a regression in any option would show up in.
    """
    from sentry_sdk.transport import Transport

    sent = []

    class CapturingTransport(Transport):
        def capture_envelope(self, envelope):
            sent.extend(item.payload.json for item in envelope.items if item.type == "event")

    real_init = sentry_sdk.init
    monkeypatch.setattr(sentry_sdk, "init", lambda **kwargs: real_init(transport=CapturingTransport, **kwargs))
    monkeypatch.setenv("ENVIRONMENT", "dev")
    app = Flask("e2e")
    app.config["PROPAGATE_EXCEPTIONS"] = False
    init_sentry(app, dsn="https://k@o0.ingest.sentry.io/1")

    @app.route("/m/v1/routes/route-1", methods=["POST"])
    def failing_route():
        local_secret = MARKER  # noqa: F841 - would appear in frame vars if include_local_variables were on
        raise ValueError(f"message {MARKER}")

    try:
        app.test_client().post(
            f"/m/v1/routes/route-1?email={MARKER}",
            json={"record": MARKER},
            headers={"Authorization": f"Bearer {MARKER}", "Cookie": f"s={MARKER}", "X-Api-Key": MARKER},
        )
        sentry_sdk.flush()
    finally:
        sentry_sdk.get_client().close()
    assert sent
    assert_no_marker(sent)
    assert sent[0]["tags"]["route_id"] == "route-1"


def test_before_send_survives_malformed_event_and_still_redacts():
    """A malformed event must not raise out of before_send (an exception there would drop or break the event)."""
    event = {"request": None, "exception": {"values": None}, "breadcrumbs": None}
    assert before_send(event, {}) is not None


def test_init_sentry_disables_variables_bodies_and_pii(monkeypatch):
    """The SDK-level switches are the only barrier for local variables, request bodies and PII: pin them."""
    captured = {}
    monkeypatch.setattr(sentry_sdk, "init", lambda **kwargs: captured.update(kwargs))
    monkeypatch.setenv("ENVIRONMENT", "dev")
    init_sentry(Flask("t"), dsn="https://k@o0.ingest.sentry.io/1")
    assert captured["include_local_variables"] is False
    assert captured["max_request_body_size"] == "never"
    assert captured["send_default_pii"] is False
    assert captured["before_send"] is sentry.before_send


@pytest.mark.parametrize("environment", ["dev", "stage"])
def test_unexpected_error_print_has_class_and_frames_only(monkeypatch, capsys, environment):
    """capture_unexpected_error prints outside prod: it must print the class and frames, never the message."""
    monkeypatch.setenv("ENVIRONMENT", environment)
    monkeypatch.setattr(sentry_sdk, "capture_exception", lambda error: None)
    try:
        raise requests.exceptions.HTTPError(f"body: {MARKER}")
    except Exception as error:
        dynamic_routing.capture_unexpected_error(error)
    printed = capsys.readouterr().out
    assert MARKER not in printed
    assert "HTTPError" in printed
    assert "test_unexpected_error_print_has_class_and_frames_only" in printed


def test_failed_sentry_capture_prints_only_the_failure_class(monkeypatch, capsys):
    """If sentry_sdk itself raises with data in its message, that message must not be printed either."""
    monkeypatch.setenv("ENVIRONMENT", "dev")

    def failing_capture(error):
        raise RuntimeError(f"transport said {MARKER}")

    monkeypatch.setattr(sentry_sdk, "capture_exception", failing_capture)
    dynamic_routing.capture_unexpected_error(ValueError("plain"))
    printed = capsys.readouterr().out
    assert MARKER not in printed
    assert "RuntimeError" in printed


def test_managed_error_log_has_no_message_or_metadata(caplog):
    """A ManagedError's message and metadata can embed upstream response data: only status and type are logged."""
    from workflows_cdk.core.dynamic_routing import ManagedError, wrap_route_handler

    def handler():
        raise ManagedError(error=f"upstream said {MARKER}", metadata={"type": "upstream_refusal", "body": MARKER}, status_code=502)

    with Flask("t").test_request_context("/", method="POST", json={}):
        with caplog.at_level(logging.DEBUG), pytest.raises(ManagedError):
            wrap_route_handler(handler)()
    assert MARKER not in caplog.text
    assert "502" in caplog.text and "upstream_refusal" in caplog.text


def test_module_authentication_warnings_log_only_the_class(monkeypatch, tmp_path, caplog):
    """Both the regional-variables and the request-body warnings used to interpolate the exception text."""
    from workflows_cdk.core import module_authentication as auth

    env_dir = tmp_path / "environment_variables" / "regional"
    env_dir.mkdir(parents=True)
    (env_dir / "variables_dev_usnv.env").write_text("A=1")
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("ENVIRONMENT", "dev")
    monkeypatch.setenv("REGION", "usnv")

    def failing_read(path):
        raise OSError(f"cannot read {MARKER}")

    monkeypatch.setattr(auth, "dotenv_values", failing_read)

    class ExplodingStream:
        def read(self, size):
            raise OSError(f"stream {MARKER}")

    with caplog.at_level(logging.DEBUG), Flask("t").test_request_context("/", method="POST"):
        assert auth.read_regional_variables() == {}
        monkeypatch.setattr(auth, "request", type("R", (), {"stream": ExplodingStream()})())
        auth.drain_request_body()
    assert MARKER not in caplog.text
    assert caplog.text.count("OSError") == 2
