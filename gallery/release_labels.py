# Copyright (C) 2026 Jonas Brehmer

"""Semantic version labels for signed device releases."""

import re

NUMBER = r"(?:0|[1-9][0-9]*)"
PRERELEASE_ID = rf"(?:{NUMBER}|[0-9]*[A-Za-z-][0-9A-Za-z-]*)"
BUILD_ID = r"[0-9A-Za-z-]+"
SEMVER = re.compile(
    rf"{NUMBER}\.{NUMBER}\.{NUMBER}"
    rf"(?:-(?P<prerelease>{PRERELEASE_ID}(?:\.{PRERELEASE_ID})*))?"
    rf"(?:\+{BUILD_ID}(?:\.{BUILD_ID})*)?"
)


def valid_release_label(label, channel=None):
    if not isinstance(label, str) or len(label) > 128:
        return False
    match = SEMVER.fullmatch(label)
    if not match:
        return False
    return channel is None or bool(match["prerelease"]) == (channel == "dev")
