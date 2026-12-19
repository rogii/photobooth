#!/usr/bin/env python3
# Copyright (C) 2026 Jonas Brehmer

"""Verify that Gallery language catalogs contain the same messages and format fields."""

import ast
from pathlib import Path
from string import Formatter

from jinja2 import Environment, nodes

from localization import CATALOGS, DEFAULT_LANGUAGE

ROOT = Path(__file__).resolve().parent


def format_fields(text):
    return {field for _, field, _, _ in Formatter().parse(text) if field is not None}


def literal_messages():
    for path in (ROOT / "templates").glob("*.html"):
        tree = Environment().parse(path.read_text(encoding="utf-8"))
        for call in tree.find_all(nodes.Call):
            if isinstance(call.node, nodes.Name) and call.node.name == "gallery_t" and call.args:
                message = call.args[0]
                candidates = (message.expr1, message.expr2) if isinstance(message, nodes.CondExpr) else (message,)
                for candidate in candidates:
                    if isinstance(candidate, nodes.Const) and isinstance(candidate.value, str):
                        yield candidate.value

    for path in ROOT.glob("*.py"):
        tree = ast.parse(path.read_text(encoding="utf-8"))
        for call in ast.walk(tree):
            if (isinstance(call, ast.Call) and isinstance(call.func, ast.Name)
                    and call.func.id in {"translate", "t"} and call.args
                    and isinstance(call.args[0], ast.Constant) and isinstance(call.args[0].value, str)):
                yield call.args[0].value


def check():
    english = CATALOGS[DEFAULT_LANGUAGE]["messages"]
    errors = [f"Missing English message {message!r}" for message in sorted(set(literal_messages()) - english.keys())]
    for language, catalog in CATALOGS.items():
        messages = catalog["messages"]
        errors.extend(f"{language}: missing {message!r}" for message in sorted(english.keys() - messages.keys()))
        errors.extend(f"{language}: unknown {message!r}" for message in sorted(messages.keys() - english.keys()))
        for message in sorted(english.keys() & messages.keys()):
            if not messages[message] or format_fields(english[message]) != format_fields(messages[message]):
                errors.append(f"{language}: invalid translation or format fields for {message!r}")
    return errors


if __name__ == "__main__":
    problems = check()
    if problems:
        raise SystemExit("\n".join(problems))
    print("Gallery localization catalogs passed.")
