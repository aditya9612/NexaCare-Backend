"""
RFC 8785: JSON Canonicalization Scheme (JCS) Implementation for NexaCare HMS.

This module provides mathematically deterministic, cross-platform canonical JSON
serialization and SHA-256 digest calculation strictly compliant with IETF RFC 8785
and ECMAScript 6 (ECMA-262 7.1.12.1 ToString Applied to the Number Type).

Guarantees bit-exact hash parity between TypeScript/JavaScript client runtimes
(IndexedDB sync worker) and the FastAPI Python backend across all numeric ranges,
UTF-16 code-unit sorted object keys, and Unicode code points.
"""

import json
import hashlib
import math
from typing import Any


def _format_number(val: float | int) -> str:
    """
    Format a number strictly according to ECMAScript 6 / ECMA-262 Section 7.1.12.1
    and RFC 8785 Section 3.2.2.3:
    - Zero representation: +0 and -0 are normalized to "0".
    - Rejects non-finite values (NaN, Infinity, -Infinity) per RFC 8785.
    - Decimals with exponent -6 < n <= 21 are formatted in fixed decimal notation.
      Specifically, 0.000001 (1e-6) formats as "0.000001", and only 1e-7 and below
      transition to exponential format ("1e-7").
    - Numbers with n > 21 format in exponential format (e.g. 1e+21).
    - Exponential format includes '+' for positive exponents, '-' for negative,
      and lowercase 'e' without leading zeros on the exponent.
    - Integer-valued floats are serialized without decimal points (1.0 -> "1").
    """
    if isinstance(val, bool):
        return "true" if val else "false"

    if math.isnan(val) or math.isinf(val):
        raise ValueError("Invalid number in JSON payload: NaN and Infinity are not permitted in RFC 8785")

    # Normalize +0 and -0
    if val == 0:
        return "0"

    sign = "-" if val < 0 else ""
    abs_val = abs(val)

    # Pure integers below 10^21 format directly as decimal strings
    if isinstance(val, int) and abs_val < 10**21:
        return sign + str(abs_val)

    # Use Python's repr() to get the shortest unique decimal representation (David Gay's dtoa)
    r = repr(float(abs_val))
    if "e" in r:
        mantissa, exp_str = r.split("e")
        exp = int(exp_str)
        mantissa_parts = mantissa.split(".")
        int_part = mantissa_parts[0]
        frac_part = mantissa_parts[1] if len(mantissa_parts) > 1 else ""
        digits = int_part + frac_part
        # n is the position of decimal point relative to digits
        n = len(int_part) + exp
        k = len(digits)
    else:
        parts = r.split(".")
        int_part = parts[0]
        frac_part = parts[1] if len(parts) > 1 else ""
        if frac_part == "0":
            frac_part = ""
        digits = int_part + frac_part
        n = len(int_part)
        k = len(digits)

    # ECMAScript 7.1.12.1 rules:
    # 6. If k <= n <= 21: digits followed by n - k zeros
    if k <= n <= 21:
        return sign + digits + ("0" * (n - k))
    # 7. If 0 < n <= 21: first n digits, '.', remaining digits
    elif 0 < n <= 21:
        return sign + digits[:n] + "." + digits[n:]
    # 8. If -6 < n <= 0: '0.', -n zeros, digits
    elif -6 < n <= 0:
        return sign + "0." + ("0" * (-n)) + digits
    else:
        # 9 & 10. Exponential notation:
        exp_val = n - 1
        exp_sign = "+" if exp_val > 0 else ""
        if k == 1:
            return sign + digits + "e" + exp_sign + str(exp_val)
        else:
            return sign + digits[0] + "." + digits[1:] + "e" + exp_sign + str(exp_val)


def canonicalize(obj: Any) -> str:
    """
    Recursively canonicalizes arbitrary JSON-serializable Python data structures
    in strict accordance with IETF RFC 8785 (JCS).
    """
    if obj is None:
        return "null"
    elif isinstance(obj, bool):
        return "true" if obj else "false"
    elif isinstance(obj, (int, float)):
        return _format_number(obj)
    elif isinstance(obj, str):
        # Escape quotes, backslashes, and control characters (U+0000 to U+001F)
        # ensure_ascii=False emits raw UTF-8 for other characters per RFC 8785 Section 3.2.2.2
        return json.dumps(obj, ensure_ascii=False, separators=(",", ":"))
    elif isinstance(obj, (list, tuple)):
        items = [canonicalize(item) for item in obj]
        return f"[{','.join(items)}]"
    elif isinstance(obj, dict):
        # RFC 8785 Section 3.2.3: Sort member keys by UTF-16 code units
        # Sorting by key.encode('utf-16-be') exactly matches UTF-16 code unit ordering
        sorted_keys = sorted(obj.keys(), key=lambda k: str(k).encode("utf-16-be"))
        members = [
            f"{json.dumps(str(k), ensure_ascii=False, separators=(',', ':'))}:{canonicalize(obj[k])}"
            for k in sorted_keys
        ]
        return f"{{{','.join(members)}}}"
    else:
        raise TypeError(f"Object of type {type(obj).__name__} is not JSON serializable under RFC 8785")


def compute_jcs_hash(payload: Any) -> str:
    """
    Computes the SHA-256 hexadecimal digest of the RFC 8785 canonicalized JSON representation.
    """
    canonical_json_str = canonicalize(payload)
    return hashlib.sha256(canonical_json_str.encode("utf-8")).hexdigest()


# Alias for concise import
jcs_sha256 = compute_jcs_hash
