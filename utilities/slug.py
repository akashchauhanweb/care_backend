"""Group-name slugs (B4).

A guest group's name must be globally unique so a booking agent never sees two
groups with the same label across the whole fleet. The name is system-assigned,
not typed: it is a lowercase, hyphenated slug of the lead's last name, the word
"party", and the voyage name — e.g. "okafor-party-voyage-02". When two leads with
the same last name sail the same voyage the base collides, so a counter is
appended (`-2`, `-3`, …). The AK_GUEST_GROUP UNIQUE(GROUP_NAME) constraint is the
hard backstop; these helpers produce a name that already respects it.

Both the one-time rename migration and the live create_group use these, so the
scheme is identical in history and going forward.
"""
import re


def slugify(text: str) -> str:
    """Lowercase, collapse every run of non-alphanumerics to a single hyphen, trim hyphens."""
    s = (text or "").strip().lower()
    s = re.sub(r"[^a-z0-9]+", "-", s)
    return s.strip("-")


def group_base_slug(last_name: str, trip_name: str) -> str:
    """The preferred name before any collision counter: {lastname}-party-{voyage}."""
    last = slugify(last_name) or "guest"
    voyage = slugify(trip_name) or "voyage"
    return f"{last}-party-{voyage}"


def unique_slug(base: str, taken: set[str]) -> str:
    """`base` if free, else the first `base-N` (N>=2) not in `taken`. Does not mutate `taken`."""
    if base not in taken:
        return base
    n = 2
    while f"{base}-{n}" in taken:
        n += 1
    return f"{base}-{n}"
