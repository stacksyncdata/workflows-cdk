"""
Readiness of a connector, answered by GET /health.

Cloud Run's startup probe sends traffic to a new revision only once /health answers 200, so /health answers 200 only
when the connector really loaded, and 503 with the failed checks otherwise. Every check is in-process: a database or
third-party outage must not stop deploys or new instances from starting.

A failed check is reported by name and a short reason, never a value: exception messages and settings can carry
customer data or secrets, so a reason holds an exception type or a variable name only.
"""
import os
from typing import Dict, List

# Cloud Run sets K_SERVICE on every instance and a local run does not, so the deployment checks only apply there
CLOUD_RUN_SERVICE_VARIABLE = "K_SERVICE"
# Every managed connector deploy sets these: without them the module authentication falls back to the dev Auth0
# settings, reads no regional variables file, and Sentry stays off, all without an error
REQUIRED_CLOUD_RUN_VARIABLES = ("ENVIRONMENT", "REGION")

FailedCheck = Dict[str, str]


def failed_check(check: str, reason: str) -> FailedCheck:
    """One failed readiness check, as /health lists it."""
    return {"check": check, "reason": reason}


def describe_error(error: BaseException) -> str:
    """
    Short reason for an error: its type and, for an import error, the module that could not be imported.

    Never the message: it can quote a setting's value or a response body.
    """
    if isinstance(error, ImportError) and error.name:
        return f"{type(error).__name__}: {error.name}"
    return type(error).__name__


def runtime_configuration_failures() -> List[FailedCheck]:
    """The variables a deployed connector needs that are missing (none outside Cloud Run)."""
    if not os.getenv(CLOUD_RUN_SERVICE_VARIABLE):
        return []
    return [
        failed_check("runtime_configuration", f"{variable_name} is not set")
        for variable_name in REQUIRED_CLOUD_RUN_VARIABLES
        if not os.getenv(variable_name)
    ]
