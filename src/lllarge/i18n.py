"""File-backed translations shared by the local UI and native application."""

from __future__ import annotations

import html
import json
import locale
import os
import re
import sys
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from functools import lru_cache
from pathlib import Path
from typing import Literal

Language = Literal["en-US", "ru-RU"]
LANGUAGES: dict[str, Language] = {"en-us": "en-US", "ru-ru": "ru-RU"}
_LOCALES = Path(__file__).with_name("locales")
_language: ContextVar[Callable[[], Language]] = ContextVar("language", default=lambda: "ru-RU")


def _system_locale() -> str:
    if sys.platform == "win32":
        import ctypes

        # The display language may differ from Windows regional number formats.
        lang_id = ctypes.windll.kernel32.GetUserDefaultUILanguage()
        return locale.windows_locale.get(lang_id, "")
    return (
        os.getenv("LC_ALL")
        or os.getenv("LC_MESSAGES")
        or os.getenv("LANGUAGE")
        or os.getenv("LANG")
        or locale.getlocale()[0]
        or ""
    )


def detect_language() -> Language:
    try:
        primary = re.split(r"[-_.:@]", _system_locale().lower(), maxsplit=1)[0]
    except (AttributeError, OSError, ValueError, locale.Error):
        return "en-US"
    return "ru-RU" if primary == "ru" else "en-US"


@contextmanager
def use_language(language: Language | Callable[[], Language]) -> Iterator[None]:
    # Tasks and to_thread workers inherit a resolver, so running transfers also
    # see later settings changes without sharing mutable globals across apps.
    token = _language.set(language if callable(language) else lambda: language)
    try:
        yield
    finally:
        _language.reset(token)


def current_language() -> Language:
    return _language.get()()


@lru_cache(maxsize=2)
def catalog(language: Language) -> dict[str, str]:
    if language not in LANGUAGES.values():
        raise ValueError("Unsupported language")
    return json.loads((_LOCALES / f"{language}.json").read_text(encoding="utf-8"))


def tr(key: str, *args: object) -> str:
    template = catalog(current_language())[key]
    return template.format(*args) if args else template


@lru_cache(maxsize=2)
def _saved_messages(language: Language) -> dict[str, str]:
    return {
        message: key
        for key, message in catalog(language).items()
        if key.startswith("msg.") and "{" not in message
    }


def localized_error(message: str) -> str:
    """Read existing task errors without rewriting history or translating user input."""
    for language in LANGUAGES.values():
        if language == current_language():
            continue
        previous = catalog(language)
        known = _saved_messages(language)
        if message in known:
            return tr(known[message])
        # Old task rows contain formatted text, including a file name or retry count.
        for key in ("msg.recovery_failed", "msg.item_missing", "msg.github_error"):
            before, after = previous[key].split("{0}")
            if message.startswith(before) and message.endswith(after):
                return tr(key, message.removeprefix(before).removesuffix(after))
        suffix = previous["msg.after_attempts"].removeprefix("{0}")
        before, after = suffix.split("{1}")
        reason, _, number = message.rpartition(before)
        if reason in known and number.endswith(after) and number.removesuffix(after).isdigit():
            return tr("msg.after_attempts", tr(known[reason]), number.removesuffix(after))
    return message


_TOKEN = re.compile(r"\[\[(?:(js|markup):)?([\w.]+)\]\]")
_JS_ESCAPES = {ord(c): f"\\u{ord(c):04x}" for c in "'\x60$<>\u2028\u2029"}


def render_ui(template: str, language: Language) -> str:
    """Translate only explicit tokens, before injecting the nonce and session token."""
    messages = catalog(language)

    def replace(match: re.Match[str]) -> str:
        context, key = match.groups()
        value = language if key == "locale" else messages[key]
        if context != "js":
            value = html.escape(value, quote=True)
        if context:
            # Both quoted JS strings and template literals in an inline script.
            value = json.dumps(value, ensure_ascii=False)[1:-1].translate(_JS_ESCAPES)
        return value

    return _TOKEN.sub(replace, template)
