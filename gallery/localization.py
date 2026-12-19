# Copyright (C) 2026 Jonas Brehmer

"""Gallery message catalogs shared by templates and browser scripts."""

import json
from pathlib import Path

from flask import current_app, g, has_request_context, request

DEFAULT_LANGUAGE = "en"
CATALOGS = {
    path.stem: json.loads(path.read_text(encoding="utf-8"))
    for path in (Path(__file__).parent / "locales").glob("*.json")
}
LANGUAGES = {language: catalog["language"] for language, catalog in CATALOGS.items()}


def gallery_language():
    if not has_request_context():
        return DEFAULT_LANGUAGE
    if "gallery_language" not in g:
        preferred = current_app.extensions["gallery_preferences"]()["language"]
        g.gallery_language = preferred if preferred in LANGUAGES else request.accept_languages.best_match(
            (DEFAULT_LANGUAGE, *sorted(LANGUAGES.keys() - {DEFAULT_LANGUAGE})), default=DEFAULT_LANGUAGE,
        )
    return g.gallery_language


def translate(message, **values):
    localized = CATALOGS[gallery_language()]["messages"].get(message, message)
    return localized.format(**values) if values else localized
