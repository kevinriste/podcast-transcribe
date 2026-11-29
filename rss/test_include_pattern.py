"""The include_pattern feed filter keeps only matching entries."""

import logging
from types import SimpleNamespace

from feed_filter import compile_include_pattern, entry_is_included

logging.basicConfig(level=logging.INFO)


def _entry(title: str, summary: str) -> SimpleNamespace:
    return SimpleNamespace(title=title, summary=summary)


def check() -> None:
    """Verify the filter matches title or summary, case-insensitively, and passes all without a pattern.

    Raises:
        AssertionError: If an entry is wrongly included or excluded.

    """
    if compile_include_pattern(None) is not None or compile_include_pattern("") is not None:
        msg = "a missing or empty pattern must compile to None"
        raise AssertionError(msg)
    if not entry_is_included(None, _entry("Anything", "")):
        msg = "a feed without a pattern must include every entry"
        raise AssertionError(msg)

    pattern = compile_include_pattern("Ross Douthat")
    cases = [
        (_entry("Extended Interview: A Senator", "With correspondent ROSS DOUTHAT, the senator..."), True),
        (_entry("Ross Douthat on the midterms", ""), True),
        (_entry("Extended Interview: An Athlete", "Correspondent Jon Wertheim sat down with..."), False),
        (SimpleNamespace(), False),
    ]
    for entry, expected in cases:
        got = entry_is_included(pattern, entry)
        if got != expected:
            msg = f"entry_is_included({entry!r}) = {got}, expected {expected}"
            raise AssertionError(msg)


if __name__ == "__main__":
    check()
    logging.info("include_pattern filter test passed.")
