"""
Dynamic routing implementation for Flask applications.
Automatically discovers and registers routes based on your file system structure.
"""

import gc
import importlib.util
import inspect
import json
import logging
import os
import re
import sys
import traceback
import types
from contextlib import contextmanager
from functools import wraps
from pathlib import Path
from typing import Any, Callable

import sentry_sdk
import yaml
from flask import Flask
from flask import Response as FlaskResponse
from flask import request as flask_request
from flask_cors import CORS

from .errors import ManagedError
from .get_environment import get_environment
from .health import FailedCheck, describe_error, failed_check, runtime_configuration_failures
from .homepage_template import get_homepage_template
from .module_authentication import ModuleAuthenticator
from .module_metadata import generate_module_metadata
from .responses import Response
from .sentry import init_sentry
from .validation import validate_request

logger = logging.getLogger(__name__)


APP_CONFIG_ERRORS = (yaml.YAMLError, OSError, ValueError)


def read_app_config(app_dir: str) -> dict[str, Any]:
    """Read app_config.yaml (an empty config when there is none), raising one of APP_CONFIG_ERRORS when unreadable."""
    config_path = os.path.join(app_dir, "app_config.yaml")
    if not os.path.exists(config_path):
        return {}
    with open(config_path, "r") as f:
        return yaml.safe_load(f) or {}


def load_app_config(app_dir: str) -> dict[str, Any]:
    """Load app config with proper file handle cleanup, an empty config when it cannot be read."""
    try:
        return read_app_config(app_dir)
    except APP_CONFIG_ERRORS:
        return {}


def load_schema_file(schema_path: str) -> dict[str, Any] | None:
    """Load schema file with explicit resource cleanup."""
    if not os.path.exists(schema_path):
        return None

    try:
        with open(schema_path, "r") as f:
            schema_data = json.load(f)

        if not isinstance(schema_data, dict):
            return None

        return schema_data
    except json.JSONDecodeError as e:
        logging.warning(f"Failed to parse schema file {schema_path}: {e}")
        return None
    except Exception as e:
        logging.warning(f"Error loading schema file {schema_path}: {e}")
        return None


def find_schema_paths(directory: str) -> list[str]:
    """Find schema.json file paths without loading content.


    Args:
        directory: Root directory to search from

    Returns:
        list[str]: list of route paths that have schema files
    """
    schema_paths = []
    try:
        for root, _, files in os.walk(directory):
            if "schema.json" in files:
                # Calculate route path without loading the file
                rel_path = os.path.relpath(root, directory)
                path_parts = rel_path.split(os.sep)
                path_parts = [part.replace(" ", "_") for part in path_parts]
                route_path = "/" + "/".join(path_parts)
                if route_path == "/.":
                    route_path = ""
                schema_paths.append(route_path)

    except Exception as e:
        logging.error(f"Error scanning for schema paths: {e}")

    return schema_paths


def find_context_paths(directory: str) -> list[str]:
    """Find context.md file paths without loading content.

    Mirrors ``find_schema_paths``: walks the routes directory and returns the
    route path of every module that ships a ``context.md``, so a ``/context``
    route can be auto-registered for it without editing that module's route.py.

    Args:
        directory: Root directory to search from

    Returns:
        list[str]: route paths (e.g. ``/create_records/v1``) that have a context file
    """
    context_paths = []
    try:
        for root, _, files in os.walk(directory):
            if "context.md" in files:
                rel_path = os.path.relpath(root, directory)
                path_parts = rel_path.split(os.sep)
                path_parts = [part.replace(" ", "_") for part in path_parts]
                route_path = "/" + "/".join(path_parts)
                if route_path == "/.":
                    route_path = ""
                context_paths.append(route_path)
    except Exception as e:
        logging.error(f"Error scanning for context paths: {e}")

    return context_paths


def load_context_file(file_path: str) -> str | None:
    """The raw text of a ``context.md`` file, or ``None`` when it is absent or unreadable.

    Callers return HTTP 404 for ``None`` so a missing ``context.md`` is a proper
    not-found rather than a silent empty string. Context is static markdown served
    as-is, read per request so edits show up on the next fetch. The catch-all
    /context route builds the path from the request, so it checks the path stays
    inside the routes directory before calling this.
    """
    if not os.path.isfile(file_path):
        return None
    try:
        with open(file_path, "r", encoding="utf-8") as f:
            return f.read()
    except OSError:
        return None


def is_production_environment() -> bool:
    """Check if current environment is production.

    Returns:
        bool: True if environment is production, False otherwise
    """
    return get_environment() in ["prod", "production"]


def print_error(message: str) -> None:
    """Log error messages in non-production environments only.

    Args:
        message: The error message to log
    """
    if not is_production_environment():
        print(message)


def capture_unexpected_error(error: Exception) -> None:
    """Send an unexpected exception (a bug) to Sentry once and, outside prod, print its type and stack frames."""
    try:
        sentry_sdk.capture_exception(error)
    except Exception as sentry_error:
        print_error(f"Error capturing exception in Sentry: {type(sentry_error).__name__}")

    # print, not a logger: Sentry's LoggingIntegration would turn logger.error into a second event
    # Frames only, never the message: an HTTP or database error can embed the response body or the values
    print_error(f"{type(error).__name__}\n{''.join(traceback.format_tb(error.__traceback__))}")


def wrap_route_handler(handler: Callable) -> Callable:
    """Wrap route handler with error handling and request context."""

    @wraps(handler)
    def wrapped_handler(*args: Any, **kwargs: Any) -> Any:
        try:
            # Get required fields from route info if it exists
            required_fields = getattr(handler, "__route_info__", {}).get(
                "required_fields", []
            )

            # Execute handler and get response
            validate_request(flask_request, required_fields)
            response = handler(*args, **kwargs)

            # If response is a dict, convert to JSON response
            if isinstance(response, dict):
                return Response.success(data=response)
            return response

        except ManagedError as managed_error:
            # Raised on purpose to show the user a message (missing connection, invalid input,
            # upstream refusal or quota): not a bug, so it is logged and never sent to Sentry.
            # Status and error type only: the message and metadata can embed upstream response data
            logger.warning(
                "Managed error (status %s, type %s)",
                managed_error.status_code,
                (managed_error.metadata or {}).get("type"),
            )
            raise
        except ValueError as validation_error:
            capture_unexpected_error(validation_error)
            # Re-raise as ManagedError to ensure consistent error handling
            raise ManagedError(
                error=validation_error,
                metadata={
                    "type": "validation_error",
                    "original_error": str(validation_error),
                },
                status_code=400,
            ) from validation_error
        except Exception as unhandled_error:
            # Captured here, once: the ManagedError it becomes is not captured again
            capture_unexpected_error(unhandled_error)
            raise ManagedError(
                error=f"Internal server error: {str(unhandled_error)}",
                metadata={
                    "type": "internal_error",
                    "original_error": str(unhandled_error),
                },
                status_code=500,
            ) from unhandled_error

    return wrapped_handler


class Router:
    """Flask File System Router that enables automatic route path detection based on file location."""

    def __init__(
        self,
        app: Flask | None = None,
        *,
        config: dict[str, Any] | None = None,
        sentry_dsn: str | None = None,
        cors_origins: list[str] | None = None,
    ) -> None:
        """Initialize router with storage for routes.

        Args:
            app: Optional Flask application instance
            config: Optional configuration dictionary
            sentry_dsn: Optional Sentry DSN for error tracking
            cors_origins: Optional list of allowed CORS origins
        """
        # list to store all discovered routes
        self.routes: list[dict[str, Any]] = []
        # The endpoints serving a module's context.md: documents, open like /app-config
        self.context_endpoints: set[str] = set()
        # list to store module metadata
        self.modules_list: list[dict[str, Any]] = []
        # What failed while the app loaded, answered by /health (see failed_health_checks)
        self.app_config_failures: list[FailedCheck] = []
        self.route_module_failures: list[FailedCheck] = []
        # Flask application instance
        self.app: Flask | None = None
        self._router_instance = self
        self.environment = get_environment()

        # Initial app config loading
        self.app_config = load_app_config(os.getcwd())
        self.config = config or {}
        self.sentry_dsn = sentry_dsn
        self.cors_origins = cors_origins or ["*"]

        # Apply configuration settings
        self.refresh_app_config_variables(self.app_config)

        if app is not None:
            self.init_app(app)

    def refresh_app_config_variables(self, app_config: dict[str, Any]) -> None:
        """Apply configuration settings to the router instance.

        This function centralizes the logic for applying configuration settings,
        making it reusable across initialization and configuration refreshes.

        Args:
            app_config: The application configuration dictionary
        """
        # Extract key settings sections
        self.app_config = app_config
        self.app_settings = app_config.get("app_settings", {})
        self.local_development_settings = app_config.get(
            "local_development_settings", {}
        )

        # Apply core settings
        self.app_type = self.app_settings.get("app_type", "unknown_app")
        self.port = (
            self.local_development_settings.get("port")
            or self.app_settings.get("port")
            or 2003
        )
        self.debug = self.local_development_settings.get(
            "debug", True
        ) or self.app_settings.get("debug", True)

        # Apply Sentry and CORS settings with override priority
        self.sentry_dsn = self.app_settings.get(
            "sentry_dsn"
        ) or self.local_development_settings.get("sentry_dsn")
        self.cors_origins = self.local_development_settings.get("cors_origins") or ["*"]

        # Determine routes directory
        routes_directory_possible_key_names = [
            "routes_directory_path",
            "routes_directory",
            "routes_dir",
            "routes_path",
        ]
        self.routes_directory = next(
            (
                self.app_settings[key]
                for key in routes_directory_possible_key_names
                if key in self.app_settings
            ),
            "src/routes",
        )

    def run_app(self, app: Flask) -> None:
        """Run the app."""
        # Enable debug mode
        app.debug = True
        # Run with output unbuffered
        port = self.port
        logging.getLogger(__name__)
        debug_mode = self.debug

        app.run(
            host="0.0.0.0",
            port=port,
            debug=debug_mode,
            use_reloader=debug_mode,
            use_debugger=debug_mode,
        )

    def configure_logging(self, app: Flask) -> None:
        """Configure application logging."""
        logging.basicConfig(level=logging.INFO, format="%(levelname)s - %(message)s")

    def configure_sentry(self, app: Flask) -> None:
        """Configure Sentry error tracking."""
        dsn = self.sentry_dsn
        init_sentry(app, dsn)

    def configure_cors(self, app: Flask) -> None:
        """Configure CORS settings."""
        origins = self.cors_origins
        if origins:
            CORS(app, origins=origins)

    def _create_route_info(
        self,
        function: Callable,
        rule: str | None = None,
        options: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Create route information dictionary from a function and options.

        Args:
            function: The route handler function
            rule: Optional URL rule
            options: Optional route options

        Returns:
            dictionary containing route information

        Raises:
            ValueError: If module path cannot be determined
        """
        options = options or {}
        function_module = inspect.getmodule(function)
        if not function_module or not function_module.__file__:
            raise ValueError("Could not determine the module path for the function")

        routes_directory = Path(os.path.join(os.getcwd(), self.routes_directory))
        module_file_path = Path(function_module.__file__).resolve()

        # Check if the module is in the routes directory and generate metadata
        try:
            relative_path = module_file_path.relative_to(routes_directory)
            # Generate base path from routes directory structure
            path_parts = list(relative_path.parent.parts)
            # Replace spaces with underscores in each path part
            path_parts = [part.replace(" ", "_") for part in path_parts]
            base_path = "/" + "/".join(path_parts)

            # --- Module Metadata Generation ---
            module_dir_rel_str = str(
                relative_path.parent
            )  # Path relative to routes_directory
            routes_dir_abs_str = str(routes_directory.resolve())
            module_metadata = generate_module_metadata(
                module_dir_rel_str, routes_dir_abs_str, self.app_type
            )
            if module_metadata:
                # Add metadata if not already present (check by module_id)
                if not any(
                    m["module_id"] == module_metadata["module_id"]
                    for m in self.modules_list
                ):
                    self.modules_list.append(module_metadata)
            # --- End Module Metadata Generation ---

        except ValueError:
            # Module is not in routes directory, likely a core or manually placed route.
            # Use provided rule as is, no automatic metadata generation.
            base_path = ""
            path_parts = []

        # Generate the full URL path
        if rule:
            endpoint_path = rule if rule.startswith("/") else f"/{rule}"
        else:
            endpoint_path = f"/{function.__name__}"

        full_url_path = f"{base_path}{endpoint_path}"

        # Set default HTTP methods to POST if not specified
        http_methods = options.get("methods", ["POST"])

        # Generate unique endpoint name
        endpoint_name = (
            f"{'.'.join(path_parts)}.{function.__name__}"
            if path_parts
            else function.__name__
        )

        # Wrap the function with error handling and response formatting
        wrapped_function = wrap_route_handler(function)
        # Create route information dictionary
        route_info = {
            "path": full_url_path,
            "endpoint": endpoint_name,
            "view_func": wrapped_function,
            "methods": http_methods,
        }
        # Add any additional options
        for key, value in options.items():
            if key != "methods":  # Skip methods as we've already handled it
                route_info[key] = value

        return route_info

    def _scan_routes_directory(self) -> list:
        """Scan the routes directory and return route file paths.

        Returns:
            list: list of route file paths (Path objects)
        """
        current_working_directory = os.getcwd()
        routes_directory = Path(
            os.path.join(current_working_directory, self.routes_directory)
        )

        if not routes_directory.exists():
            print_error(f"Routes directory not found at: {routes_directory}")
            return []

        # Find all Python files in routes directory and its subdirectories
        # Only include .py files that are directly inside a version directory (v1, v2, vX, etc.)
        version_dir_pattern = re.compile(r"^v[\w\d]+$")
        route_files = []
        for path in routes_directory.rglob("*.py"):
            if path.name == "__init__.py":
                continue

            # Get the relative parts from routes directory
            path_parts = path.parts
            routes_dir_parts = routes_directory.parts
            relative_parts = path_parts[len(routes_dir_parts) :]

            # We want: .../<module>/<version>/file.py (relative_parts = [module, version, file.py])
            # So only include if len(relative_parts) == 3 and relative_parts[1] matches version pattern
            if len(relative_parts) == 3 and version_dir_pattern.match(
                relative_parts[1]
            ):
                route_files.append(path)
            # Otherwise, skip (this includes any file in subdirs of version dirs)
        return route_files

    def _collect_route_information(self) -> tuple:
        """Collect information about routes and modules without importing modules.

        Returns:
            tuple: (routes_info, modules_list) containing metadata
        """
        current_working_directory = os.getcwd()
        routes_directory = Path(
            os.path.join(current_working_directory, self.routes_directory)
        )

        # lists to store collected data
        routes_info = []
        modules_list = []

        # Get all route files
        route_files = self._scan_routes_directory()
        if not route_files:
            return routes_info, modules_list

        # Process each route file path to extract information
        for route_file_path in route_files:
            try:
                # Convert file path to a module path
                relative_path = route_file_path.relative_to(current_working_directory)
                module_name = str(relative_path.with_suffix("")).replace(os.sep, ".")

                # Get route path from directory structure
                rel_to_routes_dir = route_file_path.parent.relative_to(routes_directory)
                route_path = "/" + str(rel_to_routes_dir).replace(os.sep, "/")
                if route_path == "/.":
                    route_path = "/"

                # Add route info without importing
                route_info = {
                    "path": route_path,
                    "file": str(route_file_path),
                    "module": module_name,
                    "route_file_path": route_file_path,  # Keep the original Path object for discover_routes
                }
                routes_info.append(route_info)

                # Generate module metadata
                module_dir_rel_str = (
                    str(relative_path.parent.relative_to(self.routes_directory))
                    if str(relative_path.parent) != self.routes_directory
                    else ""
                )
                routes_dir_abs_str = str(routes_directory.resolve())

                module_metadata = generate_module_metadata(
                    module_dir_rel_str, routes_dir_abs_str, self.app_type
                )

                if module_metadata and not any(
                    m.get("module_id") == module_metadata["module_id"]
                    for m in modules_list
                ):
                    modules_list.append(module_metadata)

            except Exception as e:
                print_error(
                    f"Error collecting info for route file {route_file_path}: {e}"
                )

        return routes_info, modules_list

    def _route_exists(self, path: str) -> bool:
        """Check if a route with the given path already exists."""
        return any(r.get("path") == path for r in self.routes)

    def _add_route_if_not_exists(self, route_info: dict[str, Any]) -> bool:
        """Add route only if it doesn't already exist. Returns True if added."""
        if not self._route_exists(route_info["path"]):
            self.routes.append(route_info)
            return True
        return False

    def clear_accumulated_data(self) -> None:
        """
        Clear accumulated data to prevent memory accumulation in serverless environments.
        """
        # Keep only essential routes (everything else can be rediscovered)
        core_paths = ["/health", "/app-config", "/modules-list", "/routes", "/"]

        # Filter out schema routes and user routes (they end with /schema or are user-defined)
        essential_routes = []
        for route in self.routes:
            path = route.get("path", "")
            # Keep core routes only
            if path in core_paths:
                essential_routes.append(route)
            # Remove schema routes (they'll be re-registered)
            # Remove user routes (they'll be rediscovered)

        self.routes = essential_routes

        # Clear module metadata (it holds file paths and other references)
        self.modules_list.clear()

        # Force Python to clean up now (don't wait for automatic GC)
        gc.collect()

    def discover_routes(self) -> None:
        """
        Discover routes while preventing memory accumulation.

        Key issue: Each discovery loads Python modules that stay in memory forever.
        In serverless, this grows with each container reuse.
        """
        current_working_directory = os.getcwd()
        self.route_module_failures = []

        # Collect route info without any imports first
        routes_info, module_list = self._collect_route_information()

        # Add module metadata (but clear old references first)
        for module in module_list:
            if not any(
                m.get("module_id") == module["module_id"] for m in self.modules_list
            ):
                self.modules_list.append(module)

        routes_directory_path = os.path.join(current_working_directory, self.routes_directory)
        if not routes_info and not module_list and not find_schema_paths(routes_directory_path):
            # a renamed or missing routes directory: the connector would serve none of its modules (a schema.json
            # alone is a module: register_schema_routes serves it)
            logger.error(f"No module found under {self.routes_directory}")
            self.route_module_failures.append(
                failed_check("route_modules", f"no module found under {self.routes_directory}")
            )
        if not routes_info:
            return

        # Add working directory to path for imports
        if current_working_directory not in sys.path:
            sys.path.insert(0, current_working_directory)

        # Use clean import context to prevent module accumulation
        with clean_module_import():
            # Set up temporary main module for route discovery
            original_router_module = sys.modules.get("main", None)
            temporary_main_module = types.ModuleType("main")
            setattr(temporary_main_module, "router", self)
            setattr(
                temporary_main_module,
                "__file__",
                os.path.join(current_working_directory, "main.py"),
            )
            sys.modules["main"] = temporary_main_module

            try:
                # Process each route file to import modules and register routes
                for route_info in routes_info:
                    try:
                        route_file_path = route_info["route_file_path"]
                        module_name = route_info["module"]

                        # Create a module specification for importing
                        module_spec = importlib.util.spec_from_file_location(
                            module_name, str(route_file_path)
                        )
                        if module_spec is None or module_spec.loader is None:
                            self._record_route_module_failure(route_file_path, "no loader for the file")
                            continue

                        # Create the module and set up its environment
                        route_module = importlib.util.module_from_spec(module_spec)
                        sys.modules[module_name] = route_module

                        # Add the route file's parent directory to path for relative imports
                        route_parent_directory = str(route_file_path.parent)
                        if route_parent_directory not in sys.path:
                            sys.path.insert(0, route_parent_directory)

                        # Execute the module to process its contents
                        module_spec.loader.exec_module(route_module)

                        # Find all functions that have been decorated with our route decorator
                        for _, function_object in inspect.getmembers(route_module):
                            if inspect.isfunction(function_object):
                                # Check if this function has route information attached
                                if hasattr(function_object, "__route_info__"):
                                    route_info = getattr(
                                        function_object, "__route_info__"
                                    )
                                    self._add_route_if_not_exists(route_info)

                        # Clean up by removing the temporary path addition
                        if route_parent_directory in sys.path:
                            sys.path.remove(route_parent_directory)

                    except Exception as error:
                        self._record_route_module_failure(route_file_path, describe_error(error))
                        # the full message, which can quote values, is printed outside prod only, as before
                        print_error(
                            f"Error while processing route file {route_file_path}: {error}"
                        )

            finally:
                # Restore the original state
                if original_router_module is not None:
                    sys.modules["main"] = original_router_module
                else:
                    sys.modules.pop("main", None)

                # Remove the project root from sys.path
                if current_working_directory in sys.path:
                    sys.path.remove(current_working_directory)

    def _record_route_module_failure(self, route_file_path: Any, reason: str) -> None:
        """Remember a route file that could not be loaded, for /health, and log it in every environment."""
        relative_path = os.path.relpath(str(route_file_path), os.getcwd())
        # its routes are missing (404): an error, not a warning, so a broken module is seen in prod logs and Sentry
        logger.error(f"Route file {relative_path} could not be loaded: {reason}")
        self.route_module_failures.append(failed_check(f"route_module:{relative_path}", reason))

    def failed_health_checks(self) -> list[FailedCheck]:
        """
        Run every readiness check /health answers with; a new check is added here.

        Returns:
            The failed checks, empty when the connector loaded completely.
        """
        return [
            *self.app_config_failures,
            *self.route_module_failures,
            *runtime_configuration_failures(),
        ]

    def register_error_handlers(self, app: Flask) -> None:
        """Register error handlers for the application."""

        @app.errorhandler(ManagedError)
        def handle_managed_error(error: ManagedError):
            return Response.error(error)

        @app.errorhandler(Exception)
        def handle_unhandled_error(error: Exception):
            return Response.error(error, status_code=500)

    def _get_serializable_routes(self) -> list:
        """Create a JSON-serializable version of the routes list."""
        serializable_routes = []

        for route in self.routes:
            serializable_route = {
                "path": route.get("path", ""),
                "endpoint": route.get("endpoint", ""),
                "methods": route.get("methods", ["GET"]),
            }
            serializable_routes.append(serializable_route)
        return serializable_routes

    def _register_core_routes(self, app: Flask) -> None:
        """Register core routes."""

        @app.route("/", methods=["GET"])
        def root():
            # Get the connector name from the app settings
            connector_name = self.app_settings.get("app_name", "Stacksync Connector")
            # Get modules and sort by module_name
            _, modules_list = self._collect_route_information()
            module_names = sorted(
                [m.get("module_name", "") for m in modules_list if m.get("module_name")]
            )
            # HTML template with Stacksync logo and connector name
            html = get_homepage_template(
                connector_name, self.app_type, self.environment, module_names
            )
            return html

        @app.route("/health", methods=["GET"])
        def health_check():
            failed_checks = self.failed_health_checks()
            if failed_checks:
                return Response(data={"status": "unhealthy", "failed_checks": failed_checks}, status_code=503)
            return Response.success(data={"status": "healthy"})

        @app.route("/context", methods=["GET"])
        def app_context():
            # App-level context: the connector-root context.md, shared across modules.
            content = load_context_file(os.path.join(os.getcwd(), "context.md"))
            if content is None:
                return Response(
                    data={
                        "connector_context": None,
                        "error": "No connector-level context.md found",
                    },
                    status_code=404,
                )
            return Response.success(data={"connector_context": content})

        @app.route("/app-config", methods=["GET"])
        def app_config():
            try:
                # Reload app config to get fresh settings
                fresh_app_config = load_app_config(os.getcwd())

                # Apply the fresh configuration
                self.refresh_app_config_variables(fresh_app_config)

                # Refresh modules list
                _, modules_list = self._collect_route_information()

                # Return updated config
                return Response.success(
                    data={"app_settings": self.app_settings, "modules": modules_list}
                )
            except Exception as error:
                print_error(f"Error retrieving app config: {type(error).__name__}")
                return Response.error(error)

        @app.route("/modules-list", methods=["GET"])
        def modules_list():
            try:
                # Collect module information without importing modules
                _, modules_list_data = self._collect_route_information()

                # Ensure we return a clean response without potential circular references
                clean_modules = []
                for module in modules_list_data:
                    if isinstance(module, dict):
                        # Only include serializable data
                        clean_module = {
                            key: value
                            for key, value in module.items()
                            if isinstance(
                                value, (str, int, float, bool, list, dict, type(None))
                            )
                        }
                        clean_modules.append(clean_module)

                return Response.success(data={"modules": clean_modules})
            except Exception as error:
                print_error(f"Error retrieving modules list: {type(error).__name__}")
                return Response.error(
                    error=f"Failed to retrieve modules list: {str(error)}",
                    status_code=500,
                )

        @app.route("/routes", methods=["GET"])
        def routes():
            try:
                # Get route file information without importing
                routes_info, _ = self._collect_route_information()
                # Get serializable version of registered routes
                serializable_routes = self._get_serializable_routes()

                # Return both discovered file paths and registered routes
                return Response.success(
                    data={"endpoints": serializable_routes, "route_files": routes_info}
                )
            except Exception as error:
                print_error(f"Error retrieving routes list: {type(error).__name__}")
                return Response.error(error)

    def register_schema_routes(self, app: Flask) -> None:
        """Register schema routes without loading schema content into memory."""
        routes_path = os.path.join(os.getcwd(), self.routes_directory)

        # Only proceed if auto-registration is enabled
        if self.app_settings.get("automatically_register_schema_routes", True):
            schema_paths = find_schema_paths(routes_path)

            # Register each schema route
            for route_path in schema_paths:
                self._register_schema_route(route_path, app)

    def register_context_routes(self, app: Flask) -> None:
        """Auto-register a ``/context`` route for every module that ships a context.md.

        Mirrors ``register_schema_routes`` so a developer only has to drop a
        ``context.md`` into a module directory; no route.py change is needed.
        """
        routes_path = os.path.join(os.getcwd(), self.routes_directory)
        for route_path in find_context_paths(routes_path):
            self._register_context_route(route_path, app)

    def _register_context_route(self, route_path: str, app: Flask | None = None) -> None:
        """Register a GET ``{route_path}/context`` serving that module's context.md.

        Args:
            route_path: The module route path (e.g. ``/create_records/v1``)
            app: The Flask app to register with (if None, just adds to routes list)
        """
        context_route = f"{route_path}/context"
        context_file = os.path.join(
            os.getcwd(), self.routes_directory, route_path.lstrip("/"), "context.md"
        )

        def view_func(
            _file: str = context_file, _label: str = route_path.lstrip("/")
        ) -> Any:
            content = load_context_file(_file)
            if content is None:
                return Response(
                    data={
                        "module_context": None,
                        "error": f"No context.md found for {_label}",
                    },
                    status_code=404,
                )
            return Response.success(data={"module_context": content})

        route_info = {
            "path": context_route,
            "endpoint": f"context_{route_path.replace('/', '_')}",
            "view_func": view_func,
            "methods": ["GET"],
        }
        self.context_endpoints.add(route_info["endpoint"])

        added = self._add_route_if_not_exists(route_info)
        if app is not None and added and hasattr(app, "add_url_rule"):
            app.add_url_rule(
                route_info["path"],
                endpoint=route_info["endpoint"],
                view_func=route_info["view_func"],
                methods=route_info["methods"],
            )
            if self.environment in ["dev", "development"]:
                print(f"Registered context route: {route_info['path']}")

    def _handle_dynamic_context_request(self, dynamic_path: str) -> FlaskResponse:
        """Serve a module's context.md for a ``/context`` path not explicitly registered.

        Mirrors ``_handle_dynamic_schema_request``. A module without a context.md
        reaches here instead of a stack-trace 404: it returns a clean HTTP 404 JSON
        body (``module_context: null`` + error) so a missing file is a known state.
        """
        routes_directory = os.path.realpath(
            os.path.join(os.getcwd(), self.routes_directory)
        )
        context_file = os.path.realpath(
            os.path.join(routes_directory, dynamic_path, "context.md")
        )
        # A path climbing out of the routes directory ("..", an encoded slash, an absolute path, a symlink) is not a module
        is_inside_routes_directory = (
            os.path.commonpath([routes_directory, context_file]) == routes_directory
        )
        content = load_context_file(context_file) if is_inside_routes_directory else None
        if content is None:
            return Response(
                data={
                    "module_context": None,
                    "error": f"No context.md found for {dynamic_path}",
                },
                status_code=404,
            )
        return Response.success(data={"module_context": content})

    def _handle_dynamic_schema_request(self, dynamic_path: str) -> FlaskResponse:
        """Handle schema requests for paths that might not have been registered at startup.

        This is a catch-all handler that will check if a schema.json file exists for the
        requested path and return it if found, even if it was added after startup.

        Args:
            dynamic_path: The dynamic part of the path (everything before /schema)

        Returns:
            FlaskResponse: The schema response
        """
        try:
            # Consume the request body before answering. The schema comes from a file, so nothing
            # below reads the body; without this, gunicorn closes the socket with the unread bytes
            # still queued, the kernel answers with a TCP reset, and Cloud Run turns that into a
            # 502 for any POST larger than one 8 KB socket read.
            flask_request.get_data(cache=False)

            # Construct the full path to the schema file
            current_working_directory = os.getcwd()
            routes_directory = os.path.realpath(
                os.path.join(current_working_directory, self.routes_directory)
            )
            schema_file_path = os.path.realpath(
                os.path.join(routes_directory, dynamic_path, "schema.json")
            )
            # A path climbing out of the routes directory ("..", an absolute path, a symlink) is not a module
            is_inside_routes_directory = (
                os.path.commonpath([routes_directory, schema_file_path])
                == routes_directory
            )

            # Check if the schema file exists
            if not is_inside_routes_directory or not os.path.exists(schema_file_path):
                return Response(
                    data={
                        "schema": {},
                        "error": f"Schema not found for {dynamic_path}",
                    },
                    status_code=404,
                )

            # Load the schema file
            try:
                with open(schema_file_path, "r") as f:
                    schema_data = json.load(f)

                # Log discovery of new schema
                if self.environment in ["dev", "development"]:
                    if not any(
                        r.get("path") == f"/{dynamic_path}/schema" for r in self.routes
                    ):
                        print(
                            f"Dynamically served schema for new path: /{dynamic_path}/schema"
                        )

                return Response(data={"schema": schema_data})
            except json.JSONDecodeError:
                return Response(
                    data={
                        "schema": {},
                        "error": f"Invalid schema format for {dynamic_path}",
                    },
                    status_code=400,
                )
        except Exception as e:
            # Log and return error
            print_error(f"Error handling dynamic schema for {dynamic_path}: {type(e).__name__}")
            return Response.error(
                error=ManagedError(
                    error=e, metadata={"dynamic_path": dynamic_path}, status_code=500
                )
            )

    def _create_dynamic_schema_handler(
        self, route_path: str
    ) -> Callable[[], FlaskResponse]:
        """Create a handler that dynamically loads schema data on each request.

        For routes registered at startup.

        Args:
            route_path: The route path to load schema for

        Returns:
            Callable: A handler function that loads and returns schema data
        """

        def dynamic_schema_handler() -> FlaskResponse:
            try:
                # Consume the request body before answering (see _handle_dynamic_schema_request).
                flask_request.get_data(cache=False)

                # Get absolute path to schema file
                current_working_directory = os.getcwd()
                routes_directory = os.path.join(
                    current_working_directory, self.routes_directory
                )
                schema_file_path = os.path.join(
                    routes_directory, route_path.lstrip("/"), "schema.json"
                )

                # Check if file exists
                if not os.path.exists(schema_file_path):
                    return Response(
                        data={"schema": {}, "error": "Schema not found"},
                        status_code=404,
                    )

                # Read and parse schema file
                try:
                    with open(schema_file_path, "r") as f:
                        schema_data = json.load(f)

                    return Response(data={"schema": schema_data})
                except json.JSONDecodeError:
                    return Response(
                        data={"schema": {}, "error": "Invalid schema format"},
                        status_code=400,
                    )
            except Exception as e:
                # Log and return error
                print_error(f"Error loading schema for {route_path}: {e}")
                return Response.error(
                    error=ManagedError(
                        error=e, metadata={"route_path": route_path}, status_code=500
                    )
                )

        return dynamic_schema_handler

    def _register_schema_route(self, route_path: str, app: Flask | None = None) -> None:
        """Register a schema route for the given path.

        Args:
            route_path: The route path to load schema for
            app: The Flask app to register with (if None, just adds to routes list)
        """
        schema_route = f"{route_path}/schema"

        # Create route info
        route_info = {
            "path": schema_route,
            "endpoint": f"schema_{route_path.replace('/', '_')}",
            "view_func": self._create_dynamic_schema_handler(route_path),
            "methods": ["GET", "POST"],
        }

        # Add route only if it doesn't exist (consistent duplicate checking)
        added = self._add_route_if_not_exists(route_info)

        # If app is provided and route was added, register immediately
        if app is not None and added and hasattr(app, "add_url_rule"):
            app.add_url_rule(
                route_info["path"],
                endpoint=route_info["endpoint"],
                view_func=route_info["view_func"],
                methods=route_info["methods"],
            )
            if self.environment in ["dev", "development"]:
                print(
                    f"Registered schema route: {route_info['path']} with methods {route_info['methods']}"
                )

    def init_app(self, app: Flask) -> None:
        """Initialize the router with a Flask app and register all discovered routes."""
        self.app = app

        self.clear_accumulated_data()

        self.app_config = self._read_app_config_or_record_failure()
        self.refresh_app_config_variables(self.app_config)

        # Update Flask configuration
        self.configure_sentry(app)
        app.config.update(
            {
                "JSON_SORT_KEYS": False,
                "PROPAGATE_EXCEPTIONS": True,
                **self.config,
                **self.app_settings,
            }
        )

        # Configure components
        self.configure_logging(app)
        self.configure_cors(app)

        # First discover all routes in the project
        self.discover_routes()

        # Register schema routes
        self.register_schema_routes(app)

        # Register a /context route for every module that ships a context.md
        self.register_context_routes(app)

        # Register a catch-all route for dynamic schema discovery
        # This will handle any schema requests for paths that don't have explicit routes
        app.add_url_rule(
            "/<path:dynamic_path>/schema",
            endpoint="dynamic_schema_handler",
            view_func=self._handle_dynamic_schema_request,
            methods=["GET", "POST"],
        )

        # Catch-all so a module without a context.md returns a clean 404 (not a
        # stack-trace 404) for its /context path.
        app.add_url_rule(
            "/<path:dynamic_path>/context",
            endpoint="dynamic_context_handler",
            view_func=self._handle_dynamic_context_request,
            methods=["GET"],
        )

        # Register error handlers
        self.register_error_handlers(app)

        # Check the token of the calls to the module routes (off unless the connector's settings turn it on)
        self.register_module_authentication(app)

        # Register core routes
        self._register_core_routes(app)

        # Register all discovered routes
        for route in self.routes:
            app.add_url_rule(
                route["path"],
                endpoint=route["endpoint"],
                view_func=route["view_func"],
                methods=route.get("methods", ["POST"]),
                **{
                    k: v
                    for k, v in route.items()
                    if k not in ["path", "endpoint", "view_func", "methods"]
                },
            )
            if self.environment in ["dev", "development"]:
                print(
                    f"Registered route: {route['path']} with methods {route['methods']}"
                )

    def _read_app_config_or_record_failure(self) -> dict[str, Any]:
        """Read app_config.yaml; an unreadable one is recorded for /health and the defaults are used, as before."""
        self.app_config_failures = []
        try:
            return read_app_config(os.getcwd())
        except APP_CONFIG_ERRORS as error:
            logger.error(f"app_config.yaml could not be read: {describe_error(error)}")
            self.app_config_failures = [failed_check("app_config", describe_error(error))]
            return {}

    def register_module_authentication(self, app: Flask) -> None:
        """Check the workflows modules token of each call to a route this router registered.

        The module routes and their schema routes are checked; the core routes (/, /health, /app-config,
        /modules-list, /routes), the context.md documents (/context) and any route the connector adds on the Flask
        app itself are not.
        """
        module_authenticator = ModuleAuthenticator()
        logging.getLogger(__name__).info(
            f"Module authentication mode: {module_authenticator.mode}"
        )
        if module_authenticator.mode == "off":
            return

        @app.before_request
        def check_module_route_token() -> Any:
            if (
                flask_request.method == "OPTIONS"
                or flask_request.endpoint in self.context_endpoints
            ):
                return None
            is_module_route = flask_request.endpoint == "dynamic_schema_handler" or any(
                route["endpoint"] == flask_request.endpoint for route in self.routes
            )
            if not is_module_route:
                return None
            return module_authenticator.check_request()

    def route(self, rule: str | None = None, **options: Any) -> Callable:
        """
        Route decorator that combines base path with endpoint path.

        Examples:

        1. Simple route with parameter:
            @router.route("/users/<user_id>")
            def get_user(user_id):
                return f"User {user_id}"

        2. Route with type-specific parameter:
            @router.route("/users/<int:user_id>/posts/<int:post_id>")
            def get_user_post(user_id, post_id):
                return f"User {user_id}, Post {post_id}"

        3. Route with multiple parameters:
            @router.route("/org/<org_id>/users/<user_id>/teams/<team_id>")
            def get_org_user_team(org_id, user_id, team_id):
                return f"Org {org_id}, User {user_id}, Team {team_id}"
        """

        def decorator(function: Callable) -> Callable:
            try:
                # Create route information using helper method
                route_info = self._create_route_info(function, rule, options)

                # Store route info on the function for later discovery
                setattr(function, "__route_info__", route_info)

                # Add route only if it doesn't exist
                self._add_route_if_not_exists(route_info)

                # If Flask app is already initialized, register the route immediately
                if self.app:
                    self.app.add_url_rule(
                        route_info["path"],
                        endpoint=route_info["endpoint"],
                        view_func=route_info["view_func"],
                        methods=route_info["methods"],
                        **{
                            k: v
                            for k, v in route_info.items()
                            if k not in ["path", "endpoint", "view_func", "methods"]
                        },
                    )

            except Exception as error:
                print_error(f"Error registering route for {function.__name__}: {error}")
                raise

            @wraps(function)
            def wrapper(*args: Any, **kwargs: Any) -> Any:
                return function(*args, **kwargs)

            return wrapper

        return decorator


@contextmanager
def clean_module_import():
    """
    Simple context manager that cleans up imported modules.

    The real issue: Python keeps ALL imported modules in memory forever.
    In serverless, this means each route discovery adds to memory permanently.
    """
    modules_before = set(sys.modules.keys())
    path_before = sys.path[:]

    try:
        yield
    finally:
        # Remove any new modules (they're just route files, don't need to persist)
        new_modules = set(sys.modules.keys()) - modules_before
        for module_name in new_modules:
            sys.modules.pop(module_name, None)

        # Reset path
        sys.path[:] = path_before

        # Force cleanup of module references
        gc.collect()
