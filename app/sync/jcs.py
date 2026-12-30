"""Legacy compatibility shim forwarding to canonical RFC 8785 implementation in app.core.jcs."""
from typing import Any

from app.core.jcs import canonicalize, compute_jcs_hash


def compute_rfc8785_sha256(payload: Any) -> str:
    """Computes RFC 8785 SHA-256 digest via canonical app.core.jcs."""
    return compute_jcs_hash(payload)


__all__ = ["canonicalize", "compute_rfc8785_sha256"]
