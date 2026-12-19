# Copyright (C) 2026 Jonas Brehmer

"""Shared message catalogs for the booth templates and browser."""

import json
from functools import partial
from pathlib import Path

DEFAULT_LANGUAGE = "en"
LANGUAGES = {"en": "English", "sv": "Swedish"}
LOCALE_DIR = Path(__file__).resolve().parent / "locales"
CATALOGS = {
    language: json.loads((LOCALE_DIR / f"{language}.json").read_text(encoding="utf-8"))
    for language in LANGUAGES if language != DEFAULT_LANGUAGE
}


def translate(language, message):
    return CATALOGS.get(language, {}).get("messages", {}).get(message, message)


def localization_context(language):
    return {
        "language": language,
        "languages": LANGUAGES,
        "catalog": CATALOGS.get(language, {}),
        "t": partial(translate, language),
    }
