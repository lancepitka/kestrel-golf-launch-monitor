"""The version of this kestrel release (project notes 10.16).

The PC app, the Pi's capture software and the control board's firmware are released
together under one number. This is where it is written. Every package's
`pyproject.toml` repeats it, and a test fails if one of them differs, so change them
all with `uv run kestrel-bump-version <new version>`.
"""

__version__ = "0.1.0"


def parse(text: str) -> tuple[int, ...] | None:
    """A version as numbers, for comparing: "0.10.2" -> (0, 10, 2).

    Takes the last word of the text, so "kestrel-capture 0.3.0" and "v0.3.0" work.
    None if that is not plain dotted numbers.
    """
    words = text.split()
    if not words:
        return None
    try:
        return tuple(int(part) for part in words[-1].lstrip("vV").split("."))
    except ValueError:
        return None


def newer(candidate: str, than: str) -> bool:
    """Whether `candidate` is a later version than `than`. False if either cannot be read."""
    a, b = parse(candidate), parse(than)
    return a is not None and b is not None and a > b
