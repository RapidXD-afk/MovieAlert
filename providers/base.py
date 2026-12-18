from abc import ABC, abstractmethod

from models import Cinema, ShowDay, SourceMovie


def walk(obj):
    """Yield every dict nested anywhere inside obj (site JSON shapes drift, so
    parsers look for dicts by their keys instead of fixed paths)."""
    if isinstance(obj, dict):
        yield obj
        for v in obj.values():
            yield from walk(v)
    elif isinstance(obj, list):
        for v in obj:
            yield from walk(v)


class Provider(ABC):
    name: str    # short key, e.g. "pvr"
    label: str   # shown to users, e.g. "PVR INOX"

    @abstractmethod
    async def list_movies(self) -> list[SourceMovie]:
        """Movies this site lists for Delhi NCR (including upcoming, where it has them)."""

    @abstractmethod
    async def get_shows(
        self, source_movie_id: str, wanted: list[Cinema] | None
    ) -> dict[str, dict[str, ShowDay]]:
        """
        Bookable shows right now, keyed by the venue name AS THE SITE CALLS IT:
            {venue_name: {"YYYY-MM-DD": ShowDay}}
        `wanted` only limits requests/output (None = everything); the catalog
        does the final venue -> cinema matching. A failed request must raise
        (never return {}), so an outage is never mistaken for "tickets not open".
        """

    async def discover_venues(self) -> dict[str, list[str]]:
        """Optional helper for discover.py: {area-or-group: [venue names]}."""
        return {}
