# Workflows CDK

A powerful CDK (Connector Development Kit) for building Stacksync Workflows Connectors with Python and Flask.

## Features

- 🚀 Automatic route discovery and registration file based (like in Next.js!)
- 🔒 Built-in error handling and Sentry integration
- 📦 Standardized request/response handling
- 🛠️ Error management with standardized error handling
- 🔄 Environment-aware configuration

## Installation

This package is not currently published on PyPI. Install directly from the repo:

```bash
pip install git+https://github.com/stacksyncdata/workflows-cdk.git
```

## Quick Start

1. Create a new project directory:

```bash
mkdir my-workflow-connector
cd my-workflow-connector
```

2. Install the required dependencies:

```bash
pip install git+https://github.com/stacksyncdata/workflows-cdk.git flask pyyaml
```

3. Create the basic project structure:

```
my-workflow-connector/
├── main.py
├── app_config.yaml
├── requirements.txt
└── routes/
    └── hello/
        └── v1/
            └── route.py
```

4. Set up your `app_config.yaml`:

```yaml
app_settings:
  app_type: "example"
  app_name: "My Workflow Connector"
  app_description: "A simple workflow connector"
  sentry_dsn: "your-sentry-dsn" # Optional
  cors_origins: ["*"]
  routes_directory: "routes"
  debug: true
  host: "0.0.0.0"
  port: 2005
```

5. Create your `main.py`:

```python
from flask import Flask
from workflows_cdk import Router

# Create Flask app
app = Flask("my-workflow-connector")

# Initialize router with configuration
router = Router(app)

# Run the app
if __name__ == "__main__":
    router.run_app(app)
```

6. Create your first route in `routes/send_message/v1/route.py`:

```python
from workflows_cdk import Request, Response, ManagedError
from main import router

@router.route("/execute", methods=["POST"])
def execute():
    """Execute the send message action."""
    request = Request(flask_request)
    data = request.data

    name = data.get("name", "World")
    return Response.success(data={
        "message": f"Hello, {name}!"
    })
```

## Core Components

### Router

The `Router` class is the heart of the CDK, providing:

- Automatic route discovery based on file system structure
- Built-in error handling and Sentry integration
- CORS configuration
- Health check endpoints
- API documentation

### Request

The `Request` class wraps Flask's request object, providing:

- Easy access to request data and credentials
- Automatic JSON parsing
- Type-safe access to common properties

### Response

The `Response` class provides standardized response formatting:

- Success responses with optional metadata
- Error responses with appropriate status codes
- Environment-aware error details
- Sentry integration

### ManagedError

The `ManagedError` class provides structured error handling:

- Type-safe error creation
- Automatic Sentry reporting
- Environment-aware error details
- Common error types (validation, not found, unauthorized, etc.)

## Project Structure

Recommended project structure for a workflow connector:

```
my-workflow-connector/
├── main.py                 # Application entry point
├── app_config.yaml         # Application configuration
├── requirements.txt        # Python dependencies
├── README.md              # Project documentation
├── Dockerfile             # Container configuration
├── .env                   # Environment variables
└── routes/                # Route modules
    └── action_name/       # Group routes by action
        ├── v1/            # Version 1 of the action
        │   ├── route.py   # Route implementation
        │   └── schema.json # JSON Schema for validation
        └── v2/            # Version 2 of the action
            ├── route.py
            └── schema.json
```

## Module Route Authentication

Stacksync's services call a managed connector with the workflows modules token (`Authorization: Bearer <token>`, an
Auth0 RS256 JWT). `WORKFLOWS_MODULES_AUTH_MODE` says what a call to a module route (its `execute`, `content`, `schema`
and other router routes) gets without a valid token. It defaults to `enforce`, so a forgotten setting never leaves a
module open. An unknown value also enforces:

- `off`: nothing is checked. Set it explicitly for apps deployed outside Stacksync's infrastructure (customer private
  apps never get the regional file or a token) and for local runs without a token;
- `log`: the call runs and is logged;
- `enforce` (default): the call is refused with 401 (503 when Auth0's keys cannot be fetched).

The core routes (`/`, `/health`, `/app-config`, `/modules-list`, `/routes`), the `context.md` documents (`/context`) and routes added on the Flask app itself are
never checked. The mode, `WORKFLOWS_MODULES_AUTH0_DOMAIN` and `WORKFLOWS_MODULES_AUTH0_AUDIENCE` (defaulting to the
environment's workflows modules API) are read from the environment, then from
`environment_variables/regional/variables_<ENVIRONMENT>_<REGION>.env`, once at start.

## Error Handling

The CDK provides comprehensive error handling:

```python
from workflows_cdk import ManagedError

# Validation error
raise ManagedError.validation_error(
    error="Invalid input",
    data={"field": "email"}
)

# Not found error
raise ManagedError.not_found(
    resource="User",
    identifier="123"
)

# Authorization error
raise ManagedError.unauthorized(
    message="Invalid API key"
)

# Server error
raise ManagedError.server_error(
    error="Database connection failed"
)
```

## Response Formatting

Standardized response formatting:

```python
from workflows_cdk import Response

# Success response
return Response.success(
    data={"result": "ok"},
    message="Operation completed",
    metadata={"timestamp": "2024-02-17"}
)

# Error response
return Response.error(
    error="Something went wrong",
    status_code=400
)
```

## License

This project is licensed under the [Stacksync Source Available License 1.0](./LICENSE).
