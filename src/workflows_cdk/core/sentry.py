"""
Centralized Sentry error handling for the Workflows CDK.
"""

import os
import traceback

import requests
import sentry_sdk
from flask import Flask
from sentry_sdk.consts import DEFAULT_OPTIONS
from sentry_sdk.integrations.flask import FlaskIntegration


def append_external_request_info(event, hint):
    """Add external request information to the event."""
    try:
        exc_info = hint.get("exc_info")
        if exc_info:
            _, exception_value, _ = exc_info
            if isinstance(exception_value, requests.exceptions.RequestException):
                response = getattr(exception_value, "response", None)
                if response is not None:
                    event.setdefault("extra", {})
                    # Without the query string: its values can be credentials or customer data
                    event["extra"]["api_url"] = (
                        response.url.split("?")[0] if hasattr(response, "url") else "Unknown URL"
                    )
                    event["extra"]["http_status"] = response.status_code
                    # Never the response body or headers: they carry customer data and credentials
    except Exception as e:
        print(f"Error appending request info: {type(e).__name__}")
    return event


def append_path_params(event, hint):
    """Add path parameters to the event."""
    try:
        event.setdefault("tags", {})
        request = event.get("request") or {}
        path = request.get("url", "")
        if path:
            # Remove query parameters and protocol
            path = path.split("?")[0]
            path = path.split("//")[-1] if "//" in path else path

            # Split path into components
            path_components = [p for p in path.split("/") if p][
                2:
            ]  # Skip domain and version

            # URL path to variable name mapping
            url_mapping = {
                "routes": "route_id",
                "workflows": "workflow_id",
                "modules": "module_id",
                "schemas": "schema_id",
                "connections": "connection_id",
                "variables": "variable_id",
            }

            # Create path dictionary
            path_dict = {}
            path_components = [c for c in path_components if c != "id"]
            for i in range(len(path_components) - 1):
                if path_components[i] in url_mapping:
                    path_dict[url_mapping[path_components[i]]] = path_components[i + 1]

            # Add path parameters as tags
            for key, value in path_dict.items():
                event["tags"][key] = value

    except Exception as e:
        print(f"Error appending path params: {type(e).__name__}")
    return event


REDACTED_MESSAGE = "[message removed: it can contain customer data]"
# Breadcrumb data fields that never hold customer data; everything else is dropped
SAFE_BREADCRUMB_DATA_KEYS = ("method", "status_code", "reason")


def scrub_breadcrumbs(event):
    """Keep each breadcrumb's category, level and type, its URL without the query string, and status fields."""
    breadcrumbs = event.get("breadcrumbs")
    breadcrumb_list = breadcrumbs.get("values", []) if isinstance(breadcrumbs, dict) else breadcrumbs or []
    for breadcrumb in breadcrumb_list:
        breadcrumb.pop("message", None)
        breadcrumb_data = breadcrumb.get("data") or {}
        scrubbed_data = {key: breadcrumb_data[key] for key in SAFE_BREADCRUMB_DATA_KEYS if key in breadcrumb_data}
        if "url" in breadcrumb_data:
            scrubbed_data["url"] = str(breadcrumb_data["url"]).split("?")[0]
        breadcrumb["data"] = scrubbed_data


def before_send(event, hint):
    """Process and enrich Sentry events before sending.

    Args:
        event: The event to be sent to Sentry
        hint: A dictionary of hints about the event

    Returns:
        The processed event or None to drop the event
    """
    try:
        # Add basic error information
        exc_info = hint.get("exc_info")
        if exc_info:
            exception_type, exception_value, _ = exc_info

            # Add exception details to event context
            event.setdefault("extra", {})
            event["extra"]["exception_type"] = str(exception_type.__name__)
            # The message is left out: an HTTP or database error can embed the response body or the values

            # Extract and add traceback information
            if hasattr(exception_value, "__traceback__"):
                tb_summary = "".join(traceback.format_tb(exception_value.__traceback__))
                event["extra"]["traceback_summary"] = str(tb_summary)

        # Log and capture_message text is usually an f-string with data: keep only that a message existed
        if event.get("logentry"):
            event["logentry"] = {"message": REDACTED_MESSAGE}
        if event.get("message"):
            event["message"] = REDACTED_MESSAGE
        scrub_breadcrumbs(event)

        # Initialize tags if not present
        event.setdefault("tags", {})

        # Extract request information if available
        request = event.get("request") or {}
        if request:
            # Add request method and URL
            event["tags"]["http_method"] = str(request.get("method", "unknown"))
            # Without the query string: its values can be credentials or customer data
            request["url"] = str(request.get("url", "unknown")).split("?")[0]
            request.pop("query_string", None)
            event["tags"]["request_url"] = request["url"]

        # Extract route information from stack frames
        values = (event.get("exception") or {}).get("values") or []

        for value in values:
            # Drop the exception message (it can embed customer data); the type and stack trace remain
            value["value"] = ""
            frames = value.get("stacktrace", {}).get("frames", [])

            for frame in frames:
                file_path = str(frame.get("filename", ""))
                function_name = str(frame.get("function", ""))

                # Extract module/route information
                if "/routes/" in file_path:
                    route_path = file_path.split("/routes/")[1].split(".")[0]
                    event["tags"]["route_path"] = route_path

                # Extract function information
                if function_name:
                    event["tags"]["function"] = function_name

                # Add module information
                if file_path:
                    event["tags"]["module"] = file_path.split("/")[-1]

        # Add external request information
        event = append_external_request_info(event, hint)

        # Add path parameters
        event = append_path_params(event, hint)

    except Exception as e:
        # Fail closed: an event that could not be scrubbed may still carry customer data, so drop it
        print(f"Error in before_send, event dropped: {type(e).__name__}")
        return None

    return event


def privacy_options() -> dict:
    """Keep local variables and request bodies out of Sentry, under the option names of the installed SDK.

    Modules pin different sentry-sdk versions (1.26.0 in most), and sentry_sdk.init raises on an
    unknown option, so a wrong name stops every gunicorn worker from booting (prod incident 2026-12-16).
    """
    body_option = "max_request_body_size" if "max_request_body_size" in DEFAULT_OPTIONS else "request_bodies"
    locals_option = "include_local_variables" if "include_local_variables" in DEFAULT_OPTIONS else "with_locals"
    return {body_option: "never", locals_option: False, "send_default_pii": False}


def init_sentry(app: Flask, dsn: str | None = None) -> None:
    """Initialize Sentry with the given configuration."""
    sentry_dsn = dsn or app.config.get("sentry_dsn")

    if not sentry_dsn or not isinstance(sentry_dsn, str):
        app.logger.info("Sentry disabled - no valid DSN")
        return

    environment = os.getenv("ENVIRONMENT")
    # Only deployed services report: a local run has no ENVIRONMENT and its errors are not incidents
    if not environment:
        app.logger.info("Sentry disabled - ENVIRONMENT is not set")
        return

    sentry_sdk.init(
        dsn=sentry_dsn,
        integrations=[FlaskIntegration()],
        environment=environment,
        traces_sample_rate=1.0,
        profiles_sample_rate=1.0,
        before_send=before_send,
        attach_stacktrace=True,
        include_source_context=True,
        debug=False,
        # Option names depend on the SDK version, so they cannot be written as literal keyword arguments
        **privacy_options(),
    )
    app.logger.info("Sentry initialized successfully")
