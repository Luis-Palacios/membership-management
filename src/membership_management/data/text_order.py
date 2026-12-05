"""Comparing people's and groups' names the way a reader expects: without case or accents.

Plain `str` order (or `casefold()`) compares code points, so "Álvaro" sorts after "Zeledón" and "Fátima"
after "Freddy". These helpers drop the accents first.
"""

import unicodedata


def fold(text: str) -> str:
    """Lowercase and drop accents, so "jovenes" finds "Jóvenes"."""
    decomposed = unicodedata.normalize("NFD", text.casefold())
    return "".join(c for c in decomposed if not unicodedata.combining(c))


def name_sort_key(name: str) -> tuple[str, str]:
    """Sort key for a name: by its folded form, then by the name itself so the order stays stable when two
    names fold to the same text ("Gomez" and "Gómez")."""
    return fold(name), name.casefold()
