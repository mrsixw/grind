"""Ticket references: ``<source>:<key>``."""

from .base import Provider, ProviderError

__all__ = [
    "resolve_ref",
]


def resolve_ref(
    ref: str,
    sources: dict[str, Provider],
    *,
    default_source: str | None = None,
) -> tuple[Provider, str]:
    """Split a ticket reference into its provider and the provider's key.

    ``work:PROJ-1`` names the source explicitly. With *default_source* (from
    ``--source`` or an active working context) or when only one source is
    configured, the ``<source>:`` prefix may be dropped.
    """
    prefix, sep, rest = ref.partition(":")
    if sep and prefix in sources and rest:
        return sources[prefix], rest
    if default_source and default_source in sources:
        return sources[default_source], ref
    if len(sources) == 1:
        return next(iter(sources.values())), ref
    names = ", ".join(sources) or "none configured"
    raise ProviderError(
        f"Which source is '{ref}' from? Write it as <source>:<key>. Sources: {names}."
    )
