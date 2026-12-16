"""before_send must strip customer data from a Sentry event.

Why: the Sentry fixtures in test_sentry_reporting.py never install before_send, so nothing else checks that
messages, query values and upstream response bodies stay out of events. Nothing more is needed: one event
carrying a distinct marker in every field before_send handles covers each redaction.
"""

import requests

from workflows_cdk.core.sentry import before_send

MARKER = "CUSTOMER-DATA-MARKER"


def build_event_and_hint():
    response = requests.Response()
    response.status_code = 500
    response.url = f"https://api.example.com/v1/records?token={MARKER}"
    response._content = MARKER.encode()
    response.headers["Authorization"] = f"Bearer {MARKER}"
    error = requests.exceptions.HTTPError(f"failed: {MARKER}", response=response)
    event = {
        "request": {"url": f"https://module.example.com/x/routes/a?email={MARKER}", "method": "POST", "query_string": f"email={MARKER}"},
        "exception": {"values": [{"type": "HTTPError", "value": f"failed: {MARKER}", "stacktrace": {"frames": []}}]},
    }
    return event, {"exc_info": (type(error), error, None)}


def test_event_carries_no_customer_data_after_before_send():
    event, hint = build_event_and_hint()
    assert MARKER in str(event)
    assert MARKER not in str(before_send(event, hint))


def test_event_keeps_status_and_exception_type():
    event, hint = build_event_and_hint()
    result = before_send(event, hint)
    assert result["extra"]["http_status"] == 500
    assert result["extra"]["exception_type"] == "HTTPError"
