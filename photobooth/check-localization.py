#!/usr/bin/env python3
# Copyright (C) 2026 Jonas Brehmer

"""Check that the Photobooth catalogs cover translation calls and preserve placeholders."""

import json
import re
from pathlib import Path

from localization import CATALOGS, LANGUAGES

ROOT = Path(__file__).resolve().parent
SOURCES = [
    path
    for folder, pattern in (("templates", "*.html"), ("static", "*.js"))
    for path in (ROOT / folder).glob(pattern)
    if not path.name.startswith(".")
]
MESSAGE = r'"(?:[^"\\]|\\.)*"'
MARKER = re.compile(rf'\b(t|boothPlural)\(\s*({MESSAGE})')
PLACEHOLDER = re.compile(r"\{(\w+)\}")


def check():
    required = {"messages": set(LANGUAGES.values()), "plurals": set()}
    for path in SOURCES:
        for helper, literal in MARKER.findall(path.read_text(encoding="utf-8")):
            section = "messages" if helper == "t" else "plurals"
            required[section].add(json.loads(literal))

    errors = []
    for language, catalog in CATALOGS.items():
        for section, messages in required.items():
            for message in sorted(messages - catalog.get(section, {}).keys()):
                errors.append(f"{language}: missing {section} entry {message!r}")

        for section, entries in catalog.items():
            for message, entry in entries.items():
                if section == "plurals":
                    if not entry.get("other"):
                        errors.append(f"{language}: missing 'other' plural for {message!r}")
                    translations = entry.values()
                else:
                    translations = [entry]
                for translation in translations:
                    if not translation or set(PLACEHOLDER.findall(message)) != set(PLACEHOLDER.findall(translation)):
                        errors.append(f"{language}: invalid translation or placeholders for {message!r}")
    return errors


if __name__ == "__main__":
    problems = check()
    if problems:
        raise SystemExit("\n".join(problems))
    print("Photobooth localization catalogs passed.")
