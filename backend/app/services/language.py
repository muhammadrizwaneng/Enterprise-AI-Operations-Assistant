"""Shared language/locale instruction helper for LLM system prompts.

Used by chat, stateless RAG, tenant RAG, and AI analysis narration so all
four call sites apply the same instruction text for a given language code.
"""

from __future__ import annotations

SUPPORTED_LANGUAGES = ("en", "ur", "roman_ur")

_LANGUAGE_INSTRUCTIONS: dict[str, str] = {
    "ur": "Respond in the Urdu language, written in Urdu script.",
    "roman_ur": (
        "Respond in Roman Urdu (the Urdu language written using the "
        "English/Latin alphabet, not Urdu script)."
    ),
}


def apply_language_instruction(system_content: str, language: str | None) -> str:
    """Append a language instruction to a system prompt when requested.

    `language="en"` (or None/unknown) leaves the prompt unchanged, so
    existing English-only behavior is a no-op regression-safe default.
    """
    instruction = _LANGUAGE_INSTRUCTIONS.get(language or "en")
    if not instruction:
        return system_content
    return f"{system_content}\n\n{instruction}"
