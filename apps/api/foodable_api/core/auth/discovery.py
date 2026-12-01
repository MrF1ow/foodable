"""OAuth discovery documents (RFC 8414, RFC 9728), byte for byte as today (Q37).

A port of ``apps/server/src/discovery.ts``. The MCP endpoint has a path (``/mcp``),
so the documents are served at the root, with the path inserted after the well-known
suffix, and with it appended after ``/mcp``: six URLs. The protected-resource
documents differ in ``resource`` (RFC 9728 §3.3 requires it to equal the URL the
document was derived from); the authorization-server document is the same on every
route and its issuer is the bare origin (RFC 8414 §3.3).

Not rate limited: static JSON from a request header, and what a stuck client hammers.
"""

from collections.abc import Callable
from typing import Any

MCP_PATH = "/mcp"


def mcp_resource_url(base_url: str) -> str:
    return f"{base_url}{MCP_PATH}"


def resource_metadata_url(base_url: str) -> str:
    """What a 401 from ``/mcp`` names in ``WWW-Authenticate``."""
    return f"{base_url}/.well-known/oauth-protected-resource{MCP_PATH}"


def protected_resource_metadata(base_url: str, resource: str) -> dict[str, Any]:
    return {
        "resource": resource,
        "authorization_servers": [base_url],
        "bearer_methods_supported": ["header"],
    }


def authorization_server_metadata(base_url: str) -> dict[str, Any]:
    return {
        "issuer": base_url,
        "authorization_endpoint": f"{base_url}/authorize",
        "token_endpoint": f"{base_url}/token",
        "registration_endpoint": f"{base_url}/register",
        "grant_types_supported": ["authorization_code", "refresh_token"],
        "response_types_supported": ["code"],
        "code_challenge_methods_supported": ["S256"],
        "token_endpoint_auth_methods_supported": ["none", "client_secret_post"],
    }


def _resource_at_root(base_url: str) -> dict[str, Any]:
    return protected_resource_metadata(base_url, base_url)


def _resource_at_mcp(base_url: str) -> dict[str, Any]:
    return protected_resource_metadata(base_url, mcp_resource_url(base_url))


# Every discovery path and the document it serves.
DISCOVERY_DOCUMENTS: dict[str, Callable[[str], dict[str, Any]]] = {
    "/.well-known/oauth-protected-resource": _resource_at_root,
    f"/.well-known/oauth-protected-resource{MCP_PATH}": _resource_at_mcp,
    f"{MCP_PATH}/.well-known/oauth-protected-resource": _resource_at_mcp,
    "/.well-known/oauth-authorization-server": authorization_server_metadata,
    f"/.well-known/oauth-authorization-server{MCP_PATH}": authorization_server_metadata,
    f"{MCP_PATH}/.well-known/oauth-authorization-server": authorization_server_metadata,
}
