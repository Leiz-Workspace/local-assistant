"""Read-only Swagger UI page for the product app, sandboxed away from the UI session (opt-in)."""

import base64
import hashlib
import json

from fastapi.responses import HTMLResponse

SWAGGER_UI_VERSION = "5.17.14"
SWAGGER_UI_BASE = f"https://cdn.jsdelivr.net/npm/swagger-ui-dist@{SWAGGER_UI_VERSION}"
SWAGGER_UI_SCRIPT = f"{SWAGGER_UI_BASE}/swagger-ui-bundle.js"
SWAGGER_UI_STYLE = f"{SWAGGER_UI_BASE}/swagger-ui.css"
# Fixed text, so its CSP hash is fixed; the schema travels in a JSON data block instead.
INIT_SCRIPT = (
    "SwaggerUIBundle({spec: JSON.parse(document.getElementById('aevra-openapi')"
    ".textContent), dom_id: '#swagger-ui', deepLinking: false, "
    "supportedSubmitMethods: [], tryItOutEnabled: false, validatorUrl: null});"
)


def init_hash():
    """Return the CSP source expression that allows only the fixed init script."""
    digest = hashlib.sha256(INIT_SCRIPT.encode()).digest()
    return "'sha256-" + base64.b64encode(digest).decode() + "'"


def docs_policy():
    """Sandbox the page into an opaque origin with no network, so remote script cannot use the session."""
    return (
        "sandbox allow-scripts; default-src 'none'; "
        f"script-src {SWAGGER_UI_SCRIPT} {init_hash()}; "
        f"style-src {SWAGGER_UI_STYLE} 'unsafe-inline'; img-src data:; font-src data:; "
        "connect-src 'none'; frame-src 'none'; frame-ancestors 'none'; "
        "base-uri 'none'; form-action 'none'"
    )


def schema_block(schema):
    """Encode the schema so no character can close the data block or start markup."""
    text = json.dumps(schema, separators=(",", ":"), ensure_ascii=True)
    return text.replace("<", "\\u003c").replace(">", "\\u003e").replace("&", "\\u0026")


def docs_page(schema, headers):
    """Render Swagger UI with the schema inline, no request buttons and no external favicon."""
    page = (
        '<!DOCTYPE html>\n<html lang="en">\n<head>\n<meta charset="utf-8">\n'
        '<meta name="viewport" content="width=device-width, initial-scale=1">\n'
        '<title>Aevra API</title>\n<link rel="icon" href="data:,">\n'
        f'<link rel="stylesheet" href="{SWAGGER_UI_STYLE}">\n</head>\n<body>\n'
        '<div id="swagger-ui"></div>\n'
        f'<script type="application/json" id="aevra-openapi">{schema_block(schema)}</script>\n'
        f'<script src="{SWAGGER_UI_SCRIPT}"></script>\n'
        f"<script>{INIT_SCRIPT}</script>\n</body>\n</html>\n"
    )
    return HTMLResponse(
        page, headers={**headers, "Content-Security-Policy": docs_policy()}
    )
