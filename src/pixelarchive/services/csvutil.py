"""CSV helpers shared by exports and the audit log."""

FORMULA_START = ("=", "+", "-", "@", "\t", "\r")


def cell(value: object) -> str:
    """A value safe to open in a spreadsheet: text that a spreadsheet would run as a formula
    (=, +, -, @ …) gets a leading apostrophe. People's captions and tags end up in these files."""
    text = "" if value is None else str(value)
    return "'" + text if text.startswith(FORMULA_START) else text
