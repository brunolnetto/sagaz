"""The members of a class in the order they are written in (#1127).

``dir()`` and ``inspect.getmembers()`` sort names alphabetically; decorated steps and
triggers follow the class body instead.
"""

from collections.abc import Iterator


def declared_names(cls: type) -> Iterator[str]:
    """Each attribute name of *cls* and its bases once, in definition order.

    The MRO is walked from the furthest base to *cls*, each class's ``__dict__`` in
    insertion order; a name keeps the position where it first appears, so a subclass that
    overrides a member keeps the member's place and new members come after inherited ones.
    Dunder names are skipped.
    """
    seen: set[str] = set()
    for klass in reversed(cls.__mro__):
        for name in vars(klass):
            if name in seen or (name.startswith("__") and name.endswith("__")):
                continue
            seen.add(name)
            yield name
