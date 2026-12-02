"""Parse ICU control structure without treating translatable branch prose as placeholders."""

import re

from l10n_platform.policies import LOCALIZATION

ARGUMENT = re.compile(r"[A-Za-z_][A-Za-z0-9_.-]*|[0-9]+")
SELECTOR = re.compile(r"(?:=[+-]?\d+(?:\.\d+)?|[A-Za-z_][A-Za-z0-9_.-]*)")
OFFSET = re.compile(r"offset\s*:\s*(\d+(?:\.\d+)?)")
CONTROL_TYPES = {"plural", "selectordinal", "select"}
# These observed prose suffixes follow a literal percentage.
# Do not use a general trailing-letter rule: `%02dms` formats a number and a unit.
_SUFFIXES = "|".join(map(re.escape, LOCALIZATION.icu.literal_percent_suffixes))
_PERCENT_EXCLUSION = rf"(?! (?:{_SUFFIXES})\b)" if _SUFFIXES else ""
PRINTF = re.compile(rf"%{_PERCENT_EXCLUSION}(?:\d+\$)?[-+0 #]*\d*(?:\.\d+)?[sdifuxXeEgGc]")
COMPLEX = re.compile(r"\{\s*[^{}\s,]+\s*,\s*(plural|selectordinal|select)\s*,")

ICU_URL = re.compile(r"https?://(?:[^\s<>{}]|\{[^{}\s]+\})*")


def protected_token(token):
    bare = token.rstrip(".,;:!?。，”；：！？")
    # Strip prose punctuation from a bare origin or scheme, never from a URL path/query.
    if re.fullmatch(r"https?://(?:[A-Za-z0-9.-]+(?::[0-9]+)?)?", bare):
        return bare
    return token


class InvalidICU(ValueError):
    pass


class Parser:
    def __init__(self, text):
        self.text = text
        self.i = 0

    def take(self, pattern):
        match = pattern.match(self.text, self.i)
        if match is None:
            raise InvalidICU
        self.i = match.end()
        return match.group()

    def whitespace(self):
        while self.i < len(self.text) and self.text[self.i].isspace():
            self.i += 1

    def at(self, text):
        return self.text.startswith(text, self.i)

    def expect(self, token):
        if not self.at(token):
            raise InvalidICU
        self.i += len(token)

    def apostrophe(self, pound, arguments):
        self.i += 1
        if self.at("'"):
            self.i += 1
        elif self.at("{") or self.at("}") or (pound and self.at("#")):
            while self.i < len(self.text):
                self.url(arguments)
                if self.at("''"):
                    self.i += 2
                elif self.at("'"):
                    self.i += 1
                    break
                elif match := PRINTF.match(self.text, self.i):
                    arguments.append(("%", match.group()))
                    self.i = match.end()
                else:
                    self.i += 1

    def url(self, arguments):
        if self.text[self.i] == "h" and (match := ICU_URL.match(self.text, self.i)):
            arguments.append(("url", protected_token(match.group())))
        # Leave the cursor in place: URL arguments such as {id} still belong to ICU.

    def message(self, *, nested=False, pound=False, depth=0):
        if depth > LOCALIZATION.icu.max_depth:
            raise InvalidICU
        arguments = []
        while self.i < len(self.text):
            self.url(arguments)
            if self.at("{"):
                arguments.append(self.argument(pound, depth))
            elif self.at("}"):
                if not nested:
                    raise InvalidICU
                return tuple(sorted(arguments))
            elif self.at("'"):
                self.apostrophe(pound, arguments)
            elif match := PRINTF.match(self.text, self.i):
                arguments.append(("%", match.group()))
                self.i = match.end()
            else:
                if pound and self.at("#"):
                    arguments.append(("#",))
                self.i += 1
        if nested:
            raise InvalidICU
        return tuple(sorted(arguments))

    def argument(self, pound, depth):
        self.expect("{")
        self.whitespace()
        name = self.take(ARGUMENT)
        self.whitespace()
        if self.at("}"):
            self.i += 1
            return (name, "argument")
        self.expect(",")
        self.whitespace()
        kind = self.take(ARGUMENT)
        self.whitespace()
        if kind not in CONTROL_TYPES:
            start = self.i
            while self.i < len(self.text) and not self.at("}"):
                if self.at("{"):
                    raise InvalidICU
                self.i += 1
            style = self.text[start : self.i].strip()
            self.expect("}")
            return (name, "format", kind, style)
        self.expect(",")
        self.whitespace()
        offset = ""
        if kind != "select" and (match := OFFSET.match(self.text, self.i)):
            offset = match.group(1)
            self.i = match.end()
        branches = {}
        while True:
            self.whitespace()
            if self.at("}"):
                self.i += 1
                break
            selector = self.take(SELECTOR)
            if selector in branches or (kind == "select" and selector.startswith("=")):
                raise InvalidICU
            self.whitespace()
            self.expect("{")
            branches[selector] = self.message(
                nested=True, pound=pound or kind != "select", depth=depth + 1
            )
            self.expect("}")
        if "other" not in branches:
            raise InvalidICU
        return (name, "control", kind, offset, tuple(sorted(branches.items())))


def same_complex_structure(source, translation):
    """When possible, compare all ICU branch selectors, arguments, formats and pound signs."""
    try:
        original = Parser(source).message()
    except InvalidICU:
        return None  # Keep the existing strict fallback for non-ICU/mixed markup source strings.
    try:
        return original == Parser(translation).message()
    except InvalidICU:
        return False
