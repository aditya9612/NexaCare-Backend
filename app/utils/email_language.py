"""Dynamic 3-language (English, Hindi, Marathi) email translation and normalization helpers."""

from __future__ import annotations

import asyncio
import json
import re
from typing import Any

from app.core.logger import logger

SUPPORTED_EMAIL_LANGUAGES: frozenset[str] = frozenset({"en", "hi", "mr"})

_LANGUAGE_CANONICAL_MAP: dict[str, str] = {
    "en": "en",
    "en-in": "en",
    "en_in": "en",
    "en-us": "en",
    "en_us": "en",
    "en-gb": "en",
    "en_gb": "en",
    "english": "en",
    "hi": "hi",
    "hi-in": "hi",
    "hi_in": "hi",
    "hindi": "hi",
    "हिन्दी": "hi",
    "हिंदी": "hi",
    "mr": "mr",
    "mr-in": "mr",
    "mr_in": "mr",
    "marathi": "mr",
    "मराठी": "mr",
}

_LANGUAGE_ALIASES: dict[str, tuple[str, ...]] = {
    "en": ("en", "english", "en-in", "en_in", "en-us", "en_us", "en-gb", "en_gb"),
    "hi": ("hi", "hindi", "hi-in", "hi_in", "हिन्दी", "हिंदी"),
    "mr": ("mr", "marathi", "mr-in", "mr_in", "मराठी"),
}

_LANGUAGE_DISPLAY_NAMES: dict[str, str] = {
    "en": "English",
    "hi": "Hindi (Devanagari script)",
    "mr": "Marathi (Devanagari script)",
}

_DEVANAGARI_RE = re.compile(r"[\u0900-\u097F]")
_PLACEHOLDER_RE = re.compile(r"\{\{\s*[a-zA-Z0-9_]+\s*\}\}|\{\s*[a-zA-Z0-9_]+\s*\}")
_TRANSLATION_CACHE: dict[tuple[str, str, str, str], tuple[str, str, str | None]] = {}

_OFFLINE_PHRASE_FALLBACK: dict[str, tuple[tuple[str, str], ...]] = {
    "mr": (
        ("Welcome to", "मध्ये तुमचे स्वागत आहे -"),
        ("Your registration is successful.", "तुमची नोंदणी यशस्वी झाली आहे."),
        ("Appointment Reminder", "अपॉइंटमेंट स्मरणपत्र"),
        ("Health Advisory", "आरोग्य सूचना"),
        ("Patient Code", "रुग्ण क्रमांक"),
        ("Best regards,", "आपला विश्वासू,"),
        ("Regards,", "आपला विश्वासू,"),
        ("Thank you!", "धन्यवाद!"),
        ("Thank you", "धन्यवाद"),
        ("Dear", "प्रिय"),
        ("Hello", "नमस्कार"),
        ("Hi", "नमस्कार"),
    ),
    "hi": (
        ("Welcome to", "में आपका स्वागत है -"),
        ("Your registration is successful.", "आपका पंजीकरण सफल रहा।"),
        ("Appointment Reminder", "अपॉइंटमेंट रिमाइंडर"),
        ("Health Advisory", "स्वास्थ्य परामर्श"),
        ("Patient Code", "रोगी कोड"),
        ("Best regards,", "सादर,"),
        ("Regards,", "सादर,"),
        ("Thank you!", "धन्यवाद!"),
        ("Thank you", "धन्यवाद"),
        ("Dear", "प्रिय"),
        ("Hello", "नमस्ते"),
        ("Hi", "नमस्ते"),
    ),
}


def normalize_email_language(language: str | None) -> str | None:
    if language is None:
        return None
    cleaned = str(language).strip()
    if not cleaned:
        return None
    lowered = cleaned.lower()
    return _LANGUAGE_CANONICAL_MAP.get(lowered, lowered)


def validate_supported_email_language(language: str | None) -> str | None:
    normalized = normalize_email_language(language)
    if normalized is None:
        return None
    if normalized not in SUPPORTED_EMAIL_LANGUAGES:
        raise ValueError(
            "Unsupported language. Allowed languages: English (en), Hindi (hi), Marathi (mr)"
        )
    return normalized


def email_language_aliases(language: str | None) -> tuple[str, ...]:
    canonical = normalize_email_language(language)
    if not canonical:
        return ()
    return _LANGUAGE_ALIASES.get(canonical, (canonical,))


def needs_translation(*, text_sample: str, source_language: str | None, target_language: str) -> bool:
    target = normalize_email_language(target_language) or "en"
    source = normalize_email_language(source_language)
    has_devanagari = bool(_DEVANAGARI_RE.search(text_sample or ""))

    if target == "en":
        return (source is not None and source != "en") or has_devanagari
    if target in ("hi", "mr"):
        return (source != target) or not has_devanagari
    return source != target


def _freeze_placeholders(text: str, tokens: list[str]) -> str:
    def _repl(match: re.Match[str]) -> str:
        idx = len(tokens)
        tokens.append(match.group(0))
        return f"__VAR_{idx}__"

    return _PLACEHOLDER_RE.sub(_repl, text)


def _restore_placeholders(text: str, tokens: list[str]) -> str:
    out = text
    for idx, tok in enumerate(tokens):
        out = out.replace(f"__VAR_{idx}__", tok)
    return out


def _offline_phrase_fallback(
    subject: str,
    body_html: str,
    body_text: str | None,
    target_language: str,
) -> tuple[str, str, str | None]:
    rules = _OFFLINE_PHRASE_FALLBACK.get(target_language, ())
    if not rules:
        return subject, body_html, body_text

    def _apply(s: str) -> str:
        out = s
        for src, dst in rules:
            out = re.sub(rf"\b{re.escape(src)}\b", dst, out, flags=re.IGNORECASE)
        return out

    return _apply(subject), _apply(body_html), (_apply(body_text) if body_text else None)


async def translate_email_content(
    *,
    subject: str,
    body_html: str,
    body_text: str | None = None,
    target_language: str,
) -> tuple[str, str, str | None]:
    """
    Dynamically translate email subject, HTML body, and plain text into English ('en'),
    Hindi ('hi'), or Marathi ('mr') while keeping HTML markup and {variable} / {{variable}}
    placeholders intact.
    """
    canonical = normalize_email_language(target_language) or "en"
    cache_key = (canonical, subject, body_html, body_text or "")
    cached = _TRANSLATION_CACHE.get(cache_key)
    if cached is not None:
        return cached

    try:
        from app.agent.llm import _gemini_configured, _get_client
        from app.core.config import settings

        if _gemini_configured():
            tokens: list[str] = []
            safe_subj = _freeze_placeholders(subject, tokens)
            safe_html = _freeze_placeholders(body_html, tokens)
            safe_text = _freeze_placeholders(body_text, tokens) if body_text else None

            lang_label = _LANGUAGE_DISPLAY_NAMES.get(canonical, canonical)
            prompt = (
                f"Translate the following hospital email fields into natural, polite {lang_label}.\n"
                "Rules:\n"
                "1. Preserve ALL HTML tags, inline styles, and URLs untouched.\n"
                "2. Keep ALL placeholder tokens like __VAR_0__, __VAR_1__, ... EXACTLY unchanged.\n"
                "3. Return ONLY a valid JSON object with keys: subject, body_html, body_text (null if input body_text is null).\n\n"
                + json.dumps(
                    {"subject": safe_subj, "body_html": safe_html, "body_text": safe_text},
                    ensure_ascii=False,
                )
            )

            def _call_gemini() -> dict[str, Any] | None:
                client = _get_client()
                model_name = settings.GEMINI_MODEL or "gemini-2.5-flash"
                resp = client.models.generate_content(
                    model=model_name,
                    contents=prompt,
                )
                raw = (getattr(resp, "text", None) or "").strip()
                if not raw:
                    return None
                if raw.startswith("```"):
                    raw = re.sub(
                        r"^```(?:json)?\s*|\s*```$",
                        "",
                        raw,
                        flags=re.IGNORECASE | re.DOTALL,
                    ).strip()
                return json.loads(raw)

            parsed = await asyncio.wait_for(asyncio.to_thread(_call_gemini), timeout=15.0)
            if isinstance(parsed, dict) and parsed.get("subject") and parsed.get("body_html"):
                res_subj = _restore_placeholders(str(parsed["subject"]), tokens)
                res_html = _restore_placeholders(str(parsed["body_html"]), tokens)
                raw_txt = parsed.get("body_text")
                res_text = (
                    _restore_placeholders(str(raw_txt), tokens)
                    if raw_txt is not None and body_text is not None
                    else None
                )
                result = (res_subj, res_html, res_text)
                _TRANSLATION_CACHE[cache_key] = result
                return result
    except Exception as exc:
        logger.warning("Dynamic email translation to '%s' failed cleanly: %s", canonical, exc)

    if canonical in _OFFLINE_PHRASE_FALLBACK:
        fallback = _offline_phrase_fallback(subject, body_html, body_text, canonical)
        _TRANSLATION_CACHE[cache_key] = fallback
        return fallback

    return subject, body_html, body_text

