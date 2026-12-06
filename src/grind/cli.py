"""grind — your tickets, freshly ground from every source.

Structure: ``main`` is a Click group. Its callback resolves global flags
against the config file once, into a single :class:`Settings` object stored
on ``ctx.obj``. Subcommands declare ``@click.pass_obj`` and receive that one
object.

The ticket commands never talk to JIRA or GitHub themselves. They resolve a
source to a :class:`~grind.providers.Provider` and speak only the model in
``tickets.py``, which is what lets a plugin add a new system without touching
this file.
"""

import hashlib
import json
import os
import random
import shutil
import sys
import time
from dataclasses import asdict, replace
from enum import StrEnum, auto

import click
from wcwidth import wcswidth, wcwidth

# Imported for their side effect: each registers a built-in provider.
from . import github, jira  # noqa: F401
from .cache import parse_ttl, read_cache, write_cache
from .config import (
    load_config,
    misplaced_settings,
    show_config,
    update_config,
    write_default_config,
)
from .constants import (
    ACTIVE_CONTEXT_PLAIN,
    APP_ITEMS,
    APP_NAME,
    ASSIGNEE_EMOJI,
    BINARY_NAME,
    CHECK_FAILED_PLAIN,
    CHILDREN_EMOJI,
    COFFEE_EMOJI,
    COMMENT_EMOJI,
    CREATED_EMOJI,
    DEBUG_EMOJI,
    DEFAULT_CACHE_TTL,
    DEFAULT_HIERARCHY_DEPTH,
    DEFAULT_LIMIT,
    DEFAULT_SECTION_STYLE,
    DEFAULT_TABLE_STYLE,
    DESCRIPTION_EMOJI,
    EDITED_EMOJI,
    ENVVAR_PREFIX,
    FACT_EMOJI,
    FACT_LABEL_WIDTH,
    FAILURE_EMOJI,
    LABEL_PALETTE_INDEX,
    MAX_HIERARCHY_DEPTH,
    MIN_TEXT_WIDTH,
    MOVED_EMOJI,
    NO_SOURCES_MESSAGE,
    OUTPUT_FORMATS,
    SECTION_LAYOUTS,
    SECTION_RULE,
    SECTION_STYLES,
    STATE_NOUNS,
    SUCCESS_EMOJI,
    TABLE_STYLES,
    TREE_BRANCH,
    TREE_LAST,
    TREE_PIPE,
    TREE_SPACE,
    UPDATE_CHECK_EMOJI,
    VALUE_PALETTE_INDEX,
    WARNING_EMOJI,
    SectionLayout,
)
from .contexts import (
    ContextError,
    apply_context,
    load_contexts,
    read_active_context,
    write_active_context,
)
from .logger import configure as configure_logging
from .providers import (
    Provider,
    ProviderError,
    available_providers,
    build_sources,
    plugin_dir,
    resolve_ref,
)
from .settings import Settings
from .tables import render_table, terminal_columns
from .tickets import ME, STATES, ListQuery, Ticket, TicketChanges, TicketDraft
from .ui import (
    CALENDAR_NAMES,
    THEME_NAMES,
    get_random_cake_recipe,
    get_random_coffee_recipe,
    get_random_pastry_recipe,
    get_theme,
    has_shown_holiday_gift,
    is_birthday,
    is_christmas,
    mark_holiday_gift_shown,
    render_cake_recipe,
    render_coffee_recipe,
    render_pastry_recipe,
    with_emoji,
)
from .updater import UpdateStatus, check_for_update, perform_update

__all__ = [
    "CONFIG_FREE_COMMANDS",
    "env_flag_is_set",
    "finish_run",
    "main",
    "resolve_option",
]

_CONTEXT_SETTINGS = {"help_option_names": ["-h", "--help"]}

# Subcommands that must run before, and independently of, config resolution.
CONFIG_FREE_COMMANDS = frozenset({"completions", "update"})


def env_flag_is_set(name: str) -> bool:
    """Report whether an environment variable is set to any non-empty value.

    This is the no-color.org convention: presence is the signal and the value
    is deliberately ignored, so ``GRIND_NO_COLOUR=0`` disables colour just
    as ``=1`` does.

    Click's ``envvar=`` on a boolean flag cannot express this. It routes the
    value through the BOOL converter, so ``=false`` reads as "leave it on" —
    the opposite of the spec — and an unrecognised value aborts the run
    outright. A typo in a shell profile should be ignored, not fatal.
    """
    return bool(os.environ.get(name))


def resolve_option(flag_value, cfg: dict, key: str, default):
    """Resolve an option: CLI flag beats config file beats *default*."""
    if flag_value is not None:
        return flag_value
    return cfg.get(key, default)


@click.group(context_settings=_CONTEXT_SETTINGS, invoke_without_command=True)
@click.version_option(package_name=APP_NAME)
# ── Config ─────────────────────────────────────────────────────────────────
@click.option(
    "--config",
    "config_path",
    default=None,
    metavar="PATH",
    help="Path to a TOML config file.",
)
@click.option(
    "-C",
    "--context",
    "context_name",
    default=None,
    metavar="NAME",
    envvar=f"{ENVVAR_PREFIX}_CONTEXT",
    help=(
        "Working context for this run, overriding the one chosen with "
        f"`{BINARY_NAME} context use`. Also {ENVVAR_PREFIX}_CONTEXT."
    ),
)
# ── Display ─────────────────────────────────────────────────────────────────
@click.option(
    "--theme",
    type=click.Choice(THEME_NAMES, case_sensitive=False),
    default=None,
    help=f"Colour theme. Choices: {', '.join(THEME_NAMES)}.",
)
@click.option(
    "--seasonal-colours/--no-seasonal-colours",
    default=None,
    help="Apply seasonal ANSI colours based on the current date.",
)
@click.option(
    "--seasonal-calendar",
    type=click.Choice(CALENDAR_NAMES, case_sensitive=False),
    default=None,
    help="Which cultural calendar drives seasonal colours (default: western).",
)
@click.option(
    "--table-style",
    type=click.Choice(TABLE_STYLES),
    default=None,
    help=f"How tables are drawn. Default: {DEFAULT_TABLE_STYLE}.",
)
@click.option(
    "--section-style",
    type=click.Choice(SECTION_STYLES),
    default=None,
    help="How show lays out the description and comments under their headings. "
    f"Default: {DEFAULT_SECTION_STYLE}.",
)
@click.option(
    "--emoji/--no-emoji",
    default=None,
    help="Print emoji in show, progress and messages (on by default).",
)
@click.option(
    "--progress/--no-progress",
    default=None,
    help="Say on stderr what list is fetching (on by default).",
)
@click.option(
    "--no-colour",
    "no_colour",
    is_flag=True,
    default=False,
    # No envvar= here: Click would route GRIND_NO_COLOUR through its BOOL
    # converter, so unrecognised values abort the run. Resolved by presence in
    # the callback instead — see env_flag_is_set.
    help=(
        "Disable all ANSI colour output."
        f" Also honoured via {ENVVAR_PREFIX}_NO_COLOUR, set to any"
        " non-empty value."
    ),
)
# ── Caching ─────────────────────────────────────────────────────────────────
@click.option(
    "--cache/--no-cache",
    "cache_enabled",
    default=None,
    help="Enable disk caching of results (off by default).",
)
@click.option(
    "--cache-ttl",
    default=None,
    metavar="TTL",
    help="Cache TTL: seconds (300), or suffixed (5m, 2h). Default: 300.",
)
# ── Updates ─────────────────────────────────────────────────────────────────
@click.option(
    "--no-update-check",
    is_flag=True,
    default=False,
    # No envvar= here — see the note on --no-colour.
    help=(
        "Disable the automatic update check."
        f" Also honoured via {ENVVAR_PREFIX}_NO_UPDATE_CHECK, set to any"
        " non-empty value."
    ),
)
@click.option(
    "--update-summary/--no-update-summary",
    default=None,
    help="Include release highlights in the update notice.",
)
# ── Diagnostics ─────────────────────────────────────────────────────────────
@click.option(
    "--debug-summary/--no-debug-summary",
    default=None,
    help="Print a run summary (timing, work done) to stderr when finished.",
)
# ── Easter eggs ─────────────────────────────────────────────────────────────
@click.option(
    "--brew",
    "--coffee",
    "brew",
    is_flag=True,
    default=False,
    hidden=True,
    help="Secret coffee recipe easter egg.",
)
@click.option(
    "--cake",
    is_flag=True,
    default=False,
    hidden=True,
    help="Secret cake recipe easter egg.",
)
@click.option(
    "--pastry",
    is_flag=True,
    default=False,
    hidden=True,
    help="Secret croissant and pain au chocolat easter egg.",
)
@click.pass_context
def main(
    ctx,
    config_path,
    context_name,
    theme,
    seasonal_colours,
    seasonal_calendar,
    table_style,
    section_style,
    emoji,
    progress,
    no_colour,
    cache_enabled,
    cache_ttl,
    no_update_check,
    update_summary,
    debug_summary,
    brew,
    cake,
    pastry,
):
    """☕ grind — your tickets, freshly ground from every source.

    One queue for JIRA, GitHub and anything else with an HTTP API. Configure
    your sources with ``grind config init``, then see what is on your plate.

    Running with no subcommand is equivalent to ``grind list``.
    """
    # Before anything else, so the elapsed row covers config resolution too.
    started_at = time.monotonic()
    configure_logging()

    # Resolved by presence, not parsed: see env_flag_is_set. Composed with
    # the flag, and for the update check with the config key below too, so any
    # one of them switching it off is enough and none can switch it back on.
    no_colour = no_colour or env_flag_is_set(f"{ENVVAR_PREFIX}_NO_COLOUR")
    no_update_check = no_update_check or env_flag_is_set(
        f"{ENVVAR_PREFIX}_NO_UPDATE_CHECK"
    )

    # completions and update must stay usable when the config file is broken.
    # The shell runs the completion script on every tab-press, so a config error
    # would spew into the user's prompt; and if a bad config could block update,
    # there would be no way to install the release that fixes it.
    if ctx.invoked_subcommand in CONFIG_FREE_COMMANDS:
        # Only what the flags say: these never read the config file.
        ctx.obj = Settings(colour=not no_colour, emoji=emoji is not False)
        return

    try:
        cfg = load_config(config_path)
        ttl = parse_ttl(resolve_option(cache_ttl, cfg, "cache-ttl", DEFAULT_CACHE_TTL))
        style = _config_choice(
            "table-style",
            resolve_option(table_style, cfg, "table-style", DEFAULT_TABLE_STYLE),
            TABLE_STYLES,
        )
        layout = _config_choice(
            "section-style",
            resolve_option(section_style, cfg, "section-style", DEFAULT_SECTION_STYLE),
            SECTION_STYLES,
        )
        contexts = load_contexts(cfg)
        show_emoji = resolve_option(emoji, cfg, "emoji", True)
        # The context commands are how a bad choice gets fixed, so a bad name
        # must not stop them from running.
        context = _choose_context(
            contexts,
            context_name,
            strict=ctx.invoked_subcommand != "context",
            emoji=show_emoji,
        )
    except ValueError as exc:
        raise click.ClickException(str(exc)) from exc

    theme_name = resolve_option(theme, cfg, "theme", "default")
    ctx.obj = Settings(
        cfg=cfg,
        config_path=config_path,
        theme_name=theme_name,
        theme=get_theme(theme_name),
        seasonal_colours=resolve_option(
            seasonal_colours, cfg, "seasonal-colours", True
        ),
        seasonal_calendar=resolve_option(
            seasonal_calendar, cfg, "seasonal-calendar", "western"
        ),
        colour=not (no_colour or cfg.get("no-colour", False)),
        table_style=style,
        section_style=layout,
        emoji=show_emoji,
        progress=resolve_option(progress, cfg, "progress", True),
        contexts=contexts,
        context=context,
        cache_enabled=resolve_option(cache_enabled, cfg, "cache", False),
        cache_ttl=ttl,
        update_check=not (no_update_check or cfg.get("no-update-check", False)),
        update_summary=resolve_option(update_summary, cfg, "update-summary", False),
        debug_summary=resolve_option(debug_summary, cfg, "debug-summary", False),
        brew=brew,
        cake=cake,
        pastry=pastry,
        started_at=started_at,
    )
    # config update moves them, so warning about them there is only noise.
    if ctx.invoked_subcommand != "config":
        _warn_misplaced_settings(ctx.obj)

    if ctx.invoked_subcommand is None:
        ctx.invoke(list_tickets)


def _warn_misplaced_settings(settings: Settings) -> None:
    """Say so when a setting has landed inside a ``[sources.<name>]`` table.

    TOML puts every key after a table header into that table, so a setting
    written below the sources is read as part of the last one, and grind would
    otherwise ignore it without a word.
    """
    for source, key in misplaced_settings(settings.cfg):
        message = (
            f"'{key}' is inside [sources.{source}], so it has no effect. "
            "Move it above the first [sources.<name>] table, or run "
            f"`{BINARY_NAME} config update` if an earlier update put it there."
        )
        warning = settings.with_emoji(WARNING_EMOJI, message)
        click.echo(
            settings.theme.apply(warning, role="warn"),
            err=True,
            color=settings.colour,
        )


def _choose_context(
    contexts: dict, flagged: str | None, *, strict: bool = True, emoji: bool = True
):
    """Return the context in force: the flag or env var, else the stored one.

    A name the user typed and got wrong is an error when *strict*, and a
    warning otherwise. A stored name that has since left the config is only
    ever a warning: it must not lock the user out of ``context use``.
    """
    if flagged:
        if flagged in contexts:
            return contexts[flagged]
        if strict:
            raise ContextError(_unknown_context(flagged, contexts))
        warning = f"{_unknown_context(flagged, contexts)} Ignored."
        click.echo(with_emoji(WARNING_EMOJI, warning, emoji), err=True)
        return None
    stored = read_active_context()
    if stored is None:
        return None
    if stored not in contexts:
        warning = (
            f"The active context '{stored}' is no longer in your config, so "
            f"it is ignored. Pick another with `{BINARY_NAME} context use NAME`, "
            f"or clear it with `{BINARY_NAME} context use --none`."
        )
        click.echo(with_emoji(WARNING_EMOJI, warning, emoji), err=True)
        return None
    return contexts[stored]


def _unknown_context(name: str, contexts: dict) -> str:
    """Format an error message for an unknown context *name*."""
    defined = ", ".join(contexts) or "none defined"
    return f"Unknown context '{name}'. Defined: {defined}."


def _config_choice(key: str, name: str, choices: tuple[str, ...]) -> str:
    """Validate a choice that may have come from the config file.

    The flag is checked by its ``click.Choice``; the config value is not, and
    a typo there must fail with the choices rather than a traceback later.
    """
    if name not in choices:
        raise ValueError(
            f"Invalid {key} '{name}' in config. Choose from: {', '.join(choices)}."
        )
    return name


def _notify_update(settings: Settings) -> None:
    """Print an update notice to stderr if a newer release is available."""
    if not settings.update_check:
        return
    update_msg = check_for_update(
        show_summary=settings.update_summary, emoji=settings.emoji
    )
    if update_msg:
        click.echo(
            click.style(settings.theme.apply(update_msg), bold=True),
            err=True,
            color=settings.colour,
        )


def _serve_easter_eggs(settings: Settings) -> None:
    """Print the recipe easter eggs, if today or the flags have earned one.

    The once-a-year gifts are gated on colour and emoji: they are pure
    decoration, so a user who asked for plain output should not have them
    appear unbidden.
    The explicit --brew/--cake/--pastry flags are not gated — the user asked.
    All of it goes to stderr, so a piped stdout is never polluted.
    """
    decorate = settings.colour and settings.emoji
    if decorate and is_birthday() and not has_shown_holiday_gift("birthday"):
        recipe = get_random_cake_recipe()
        click.echo(
            render_cake_recipe(recipe, occasion="birthday", colour=settings.colour),
            err=True,
            color=settings.colour,
        )
        mark_holiday_gift_shown("birthday")
    elif settings.cake:
        click.echo(
            render_cake_recipe(get_random_cake_recipe(), colour=settings.colour),
            err=True,
            color=settings.colour,
        )

    if decorate and is_christmas() and not has_shown_holiday_gift("christmas"):
        recipe = get_random_coffee_recipe()
        click.echo(
            render_coffee_recipe(recipe, occasion="christmas", colour=settings.colour),
            err=True,
            color=settings.colour,
        )
        mark_holiday_gift_shown("christmas")
    elif settings.brew:
        click.echo(
            render_coffee_recipe(get_random_coffee_recipe(), colour=settings.colour),
            err=True,
            color=settings.colour,
        )


def _serve_pastry(settings: Settings) -> None:
    if settings.pastry:
        click.echo(
            render_pastry_recipe(get_random_pastry_recipe(), colour=settings.colour),
            err=True,
            color=settings.colour,
        )


def _print_debug_summary(
    settings: Settings, item_count: int, extra: dict[str, str] | None = None
) -> None:
    """Print a run summary to stderr: timing, work done, and app-specific rows.

    *extra* is where a scaffolded CLI adds its own rows — request counts, rate
    limit headroom, bytes transferred. breakfast's equivalent is spelled
    ``--api-stats`` and fills this slot with REST and GraphQL counters; here
    the flag is named for what it prints, since a template has no API to count.
    """
    elapsed = time.monotonic() - settings.started_at
    rows = {
        "Total elapsed": f"{elapsed:.2f}s",
        "Items processed": str(item_count),
        "Cache": (
            f"enabled, ttl {settings.cache_ttl}s"
            if settings.cache_enabled
            else "disabled"
        ),
        **(extra or {}),
    }
    width = max(len(label) for label in rows)
    title = settings.theme.apply(
        settings.with_emoji(DEBUG_EMOJI, "Debug summary"), role="accent"
    )
    lines = [click.style(title, bold=True)]
    lines += [f"  {label + ':':<{width + 1}} {value}" for label, value in rows.items()]
    click.echo("\n".join(lines), err=True, color=settings.colour)


def finish_run(
    settings: Settings,
    item_count: int = 0,
    extra: dict[str, str] | None = None,
) -> None:
    """Run the end-of-invocation chores every command shares.

    Call this last from any command that produces user-facing output, so the
    notices land after the command's own output rather than interleaved.
    """
    _notify_update(settings)
    _serve_easter_eggs(settings)
    _serve_pastry(settings)
    if settings.debug_summary:
        _print_debug_summary(settings, item_count, extra)


# ── Tickets ─────────────────────────────────────────────────────────────────


def _fail(exc: ProviderError) -> click.ClickException:
    return click.ClickException(str(exc))


def _load_sources(
    settings: Settings, names: tuple[str, ...] = ()
) -> dict[str, Provider]:
    """Build every configured source, or exit with a pointer to the config.

    The active context is laid over its own source, unless *names* (the
    sources a command was pointed at with ``--source``) leaves that source
    out: then the context is set aside for this run, and a note says so.
    """
    try:
        sources = build_sources(settings.cfg)
    except ProviderError as exc:
        raise _fail(exc) from exc
    if not sources:
        raise click.ClickException(NO_SOURCES_MESSAGE)
    context = settings.context
    if context is None:
        return sources
    if context.source not in sources:
        raise click.ClickException(
            f"Context '{context.name}' is for source '{context.source}', which "
            f"is not configured. Configured: {', '.join(sources)}."
        )
    if names and context.source not in names:
        click.echo(
            settings.theme.apply(
                f"Context '{context.name}' is for source '{context.source}', so "
                f"it is set aside: {', '.join(names)} use their own config.",
                role="muted",
            ),
            err=True,
            color=settings.colour,
        )
        return sources
    base = sources[context.source]
    try:
        merged = apply_context(context, base.config, base.scope_keys)
        sources[context.source] = type(base)(context.source, merged)
    except (ContextError, ProviderError) as exc:
        raise click.ClickException(str(exc)) from exc
    return sources


def _in_scope(settings: Settings, names: tuple[str, ...]) -> dict[str, Provider]:
    """The sources a listing covers: the ones named, else the context's own,
    else every source."""
    sources = _load_sources(settings, names)
    if not names and settings.context is not None:
        names = (settings.context.source,)
    return _pick_sources(sources, names)


def _pick_sources(
    sources: dict[str, Provider], names: tuple[str, ...]
) -> dict[str, Provider]:
    unknown = [name for name in names if name not in sources]
    if unknown:
        raise click.ClickException(
            f"Unknown source '{unknown[0]}'. Configured: {', '.join(sources)}."
        )
    return {name: sources[name] for name in names} if names else sources


def _one_source(
    sources: dict[str, Provider], name: str | None, settings: Settings
) -> Provider:
    """Resolve the single source a write command operates on."""
    if not name and settings.context is not None:
        name = settings.context.source
    if name:
        return next(iter(_pick_sources(sources, (name,)).values()))
    if len(sources) == 1:
        return next(iter(sources.values()))
    raise click.ClickException(
        f"Which source? Pass --source. Configured: {', '.join(sources)}."
    )


def _resolve(
    settings: Settings,
    ref: str,
    *,
    source_name: str | None = None,
    container: str = "",
) -> tuple[dict, Provider, str]:
    """Resolve *ref* (with optional ``--source`` / ``--in``) to a provider and key."""
    if source_name:
        sources = _load_sources(settings, (source_name,))
        _pick_sources(sources, (source_name,))
        default_source = source_name
    else:
        sources = _load_sources(settings)
        default_source = settings.context.source if settings.context else None
    try:
        provider, key = resolve_ref(ref, sources, default_source=default_source)
    except ProviderError as exc:
        raise _fail(exc) from exc
    if container:
        key = provider.qualify_key(key, container)
    return sources, provider, key


def _progress(settings: Settings, message: str) -> None:
    if not settings.progress:
        return
    if settings.emoji:
        message = f"{message} {random.choice(APP_ITEMS)}"
    click.echo(
        settings.theme.apply(message, role="muted"),
        err=True,
        color=settings.colour,
    )


def _request_rows(sources: dict[str, Provider]) -> dict[str, str]:
    """Per-source request counts and last search queries for ``--debug-summary``."""
    rows: dict[str, str] = {}
    for name, provider in sources.items():
        rows[f"Requests to {name}"] = str(provider.request_count)
        last_query = getattr(provider, "last_query", "")
        if last_query:
            rows[f"Query for {name}"] = last_query
    return rows


def _format(settings: Settings, output_format: str | None) -> str:
    chosen = resolve_option(output_format, settings.cfg, "format", "table")
    if chosen not in OUTPUT_FORMATS:
        raise click.ClickException(
            f"Invalid format '{chosen}' in config. "
            f"Choose from: {', '.join(OUTPUT_FORMATS)}."
        )
    return chosen


def _short_date(stamp: str) -> str:
    return stamp[:10]


def _ticket_row(
    ticket: Ticket, *, prefix: str = "", parent: Ticket | None = None
) -> list[str]:
    """Build one table row for *ticket*, optionally indented under *parent*."""
    same_source = parent is not None and ticket.source == parent.source
    same_container = same_source and ticket.container == parent.container
    return [
        "" if same_source else ticket.source,
        "" if same_container else (ticket.container or "—"),
        f"{prefix}{ticket.short_key or ticket.key}",
        ticket.status,
        ticket.assignee or "—",
        _short_date(ticket.updated),
        ticket.title,
    ]


def _nest_tickets(tickets: list[Ticket]) -> list[Ticket]:
    """Move tickets whose parent is also in *tickets* under that parent."""
    by_ref = {(t.source, t.key): t for t in tickets}
    children_of: dict[tuple[str, str], list[Ticket]] = {}
    nested_refs: set[tuple[str, str]] = set()
    for ticket in tickets:
        parent_ref = (ticket.source, ticket.parent)
        if (
            ticket.parent
            and parent_ref in by_ref
            and parent_ref != (ticket.source, ticket.key)
        ):
            children_of.setdefault(parent_ref, []).append(ticket)
            nested_refs.add((ticket.source, ticket.key))

    def attach(ticket: Ticket, seen: frozenset[tuple[str, str]]) -> Ticket:
        """Recursively merge in-list children onto *ticket* without cycles."""
        ref = (ticket.source, ticket.key)
        next_seen = seen | {ref}
        merged: dict[tuple[str, str], Ticket] = {}
        for child in ticket.children:
            child_ref = (child.source, child.key)
            if child_ref not in next_seen:
                merged[child_ref] = attach(by_ref.get(child_ref, child), next_seen)
        for child in children_of.get(ref, ()):
            child_ref = (child.source, child.key)
            if child_ref not in next_seen and child_ref not in merged:
                merged[child_ref] = attach(child, next_seen)
        if not merged:
            return ticket
        return replace(ticket, children=tuple(merged.values()))

    return [
        attach(ticket, frozenset())
        for ticket in tickets
        if (ticket.source, ticket.key) not in nested_refs
    ]


def _flatten_tree(tickets: list[Ticket]) -> tuple[list[list[str]], list[str]]:
    """Flatten *tickets* and their nested ``children`` into rows and row indices."""
    rows: list[list[str]] = []
    indices: list[str] = []

    def walk(children: tuple[Ticket, ...], parent: Ticket, indent: str) -> None:
        """Append *children* under *parent* with box-drawing tree connectors."""
        last = len(children) - 1
        for i, child in enumerate(children):
            branch = TREE_LAST if i == last else TREE_BRANCH
            rows.append(_ticket_row(child, prefix=indent + branch, parent=parent))
            indices.append("")
            if child.children:
                step = TREE_SPACE if i == last else TREE_PIPE
                walk(child.children, child, indent + step)

    for number, ticket in enumerate(tickets):
        rows.append(_ticket_row(ticket))
        indices.append(str(number))
        if ticket.children:
            walk(ticket.children, ticket, "")
    return rows, indices


def _render_tickets(
    settings: Settings, tickets: list[Ticket], *, tree: bool = False
) -> str:
    """Render *tickets* as a table with separate source, project and ticket columns."""
    headers = [
        "SOURCE",
        "PROJECT",
        "TICKET",
        "STATUS",
        "ASSIGNEE",
        "UPDATED",
        "TITLE",
    ]
    if tree:
        rows, indices = _flatten_tree(tickets)
        return render_table(
            settings,
            headers,
            rows,
            shrink=headers.index("TITLE"),
            index=indices,
            preserve_whitespace=True,
        )
    rows = [_ticket_row(ticket) for ticket in tickets]
    return render_table(settings, headers, rows, shrink=headers.index("TITLE"))


def _render_fact(settings: Settings, label: str, value: str) -> str:
    """One ``show`` field: a bold label and its value, in the theme's pair.

    On a holiday whose palette cycles (December, Pride, Holi) the indices give
    the label and value neighbouring colours. Most holidays have a single
    colour, and there the bold is what keeps the label apart from its value.
    """
    icon = f"{FACT_EMOJI[label]} " if settings.emoji else ""
    name = f"{label + ':':<{FACT_LABEL_WIDTH}}"
    if not settings.colour:
        return f"  {icon}{name}{value}"
    painted = click.style(
        settings.paint(name, role="label", index=LABEL_PALETTE_INDEX), bold=True
    )
    shown = settings.paint(value, role="value", index=VALUE_PALETTE_INDEX)
    return f"  {icon}{painted}{shown}"


def _render_ticket(settings: Settings, ticket: Ticket) -> str:
    title = f"{ticket.ref}  {ticket.title}"
    painted = settings.paint(title, role="accent")
    lines = [click.style(painted, bold=True) if settings.colour else title]
    facts = {
        "Status": ticket.status,
        "Type": ticket.type,
        "Parent": ticket.parent,
        "Assignee": ticket.assignee or "—",
        "Reporter": ticket.reporter,
        "Labels": ", ".join(ticket.labels),
        "Created": _short_date(ticket.created),
        "Updated": _short_date(ticket.updated),
        "URL": ticket.url,
    }
    lines += [
        _render_fact(settings, label, value) for label, value in facts.items() if value
    ]
    layout = SECTION_LAYOUTS[settings.section_style]
    columns = terminal_columns()
    # A description of only whitespace has nothing to put under a heading.
    if ticket.body.strip():
        lines += _render_heading(settings, layout, DESCRIPTION_EMOJI, "Description")
        lines += _render_block(layout.text, ticket.body, columns)
    if ticket.children:
        title = f"Children ({len(ticket.children)})"
        lines += _render_heading(settings, layout, CHILDREN_EMOJI, title)
        lines += _render_tickets(
            settings, list(ticket.children), tree=True
        ).splitlines()
    if ticket.comments:
        title = f"Comments ({len(ticket.comments)})"
        lines += _render_heading(settings, layout, COMMENT_EMOJI, title)
        for number, comment in enumerate(ticket.comments):
            if number:
                lines.append(layout.text.rstrip())
            byline = f"{comment.author} · {_short_date(comment.created)}"
            lines.append(layout.text + settings.paint(byline, role="accent"))
            lines += _render_block(layout.text + layout.nest, comment.body, columns)
    return "\n".join(lines)


def _render_heading(
    settings: Settings, layout: SectionLayout, emoji: str, title: str
) -> list[str]:
    """A ``show`` section heading with a rule under it, after a blank line."""
    heading = settings.with_emoji(emoji, title)
    rule = SECTION_RULE * wcswidth(heading)
    if settings.colour:
        heading = click.style(settings.paint(heading, role="accent"), bold=True)
        rule = settings.paint(rule, role="accent")
    return ["", f"{layout.heading}{heading}", f"{layout.heading}{rule}"]


def _render_block(prefix: str, text: str, columns: int) -> list[str]:
    """*text* with *prefix* on every line, its blank lines included.

    A blank line keeps the prefix too (less any trailing space), so in the
    gutter style the bar runs unbroken from the first line to the last. Blank
    lines at either end are dropped, so none opens a gap under a heading; an
    indented first line keeps its indent. Tabs are expanded first, since the
    prefix would otherwise move the text off the terminal's tab stops.

    A line too long for the *columns*-wide terminal is wrapped here rather
    than left to the terminal, which would start the rest of it at the left
    edge without the prefix and break the gutter. With no prefix there is
    nothing to keep, so the terminal wraps it, and a long URL stays whole.
    """
    lines = [line.rstrip() for line in text.expandtabs().rstrip().splitlines()]
    while lines and not lines[0]:
        lines.pop(0)
    if not prefix:
        return lines
    width = max(columns - _cells(prefix), MIN_TEXT_WIDTH)
    return [
        f"{prefix}{piece}".rstrip() for line in lines for piece in _wrap(line, width)
    ]


def _cells(text: str) -> int:
    """How many terminal cells *text* takes; a control character takes none.

    ``wcswidth`` measures whole sequences, such as an emoji with a variation
    selector, but gives up on a control character, so that case is counted a
    character at a time.
    """
    cells = wcswidth(text)
    if cells >= 0:
        return cells
    return sum(max(wcwidth(char), 0) for char in text)


def _wrap(line: str, width: int) -> list[str]:
    """Break *line* at spaces into pieces no wider than *width* cells.

    Each piece after the first keeps the line's own indent, so a wrapped list
    item stays under its marker. A word too wide for a line on its own, such
    as a long URL, is cut at the width: left whole, the terminal would wrap it
    and break the gutter anyway. A run of spaces inside a wrapped line becomes
    one; a line that fits is left exactly as it was.
    """
    if _cells(line) <= width:
        return [line]
    indent = line[: len(line) - len(line.lstrip(" "))]
    # An indent eating most of the line would leave no room for the words.
    if _cells(indent) > width // 2:
        indent = ""
    pieces: list[str] = []
    current = ""
    for word in line.split(" "):
        if not word:
            continue
        candidate = f"{current} {word}" if current else word
        if _cells(indent + candidate) <= width:
            current = candidate
            continue
        if current:
            pieces.append(indent + current)
        while _cells(indent + word) > width:
            head = _fit(word, width - _cells(indent))
            pieces.append(indent + head)
            word = word[len(head) :]
        current = word
    if current:
        pieces.append(indent + current)
    return pieces


def _fit(word: str, cells: int) -> str:
    """The longest start of *word* that fits in *cells*, at least one char."""
    taken = ""
    for char in word:
        # A zero-width mark (a variation selector, a joiner) stays with the
        # character before it rather than starting the next piece.
        if taken and wcwidth(char) and _cells(taken + char) > cells:
            break
        taken += char
    return taken


def _emit_ticket(settings: Settings, ticket: Ticket, output_format: str) -> None:
    if output_format == "json":
        click.echo(json.dumps(ticket.to_dict(), indent=2))
    else:
        click.echo(_render_ticket(settings, ticket))


def _source_mine(provider: Provider) -> bool:
    """Whether *provider*'s source lists only your tickets by default."""
    mine = provider.config.get("mine", True)
    if not isinstance(mine, bool):
        raise click.ClickException(
            f"Source '{provider.source}': mine must be true or false, not '{mine}'."
        )
    return mine


def _describe_scope(
    query: ListQuery, mine_by_source: dict[str, bool], context=None
) -> str:
    """Say what ``list`` is about to show, so a filtered list never looks
    like the whole story: whose tickets, in which state, from where.
    """
    yours = [name for name, mine in mine_by_source.items() if mine]
    everyones = [name for name, mine in mine_by_source.items() if not mine]
    parts = []
    if yours:
        parts.append(f"assigned to you in {', '.join(yours)}")
    if everyones:
        parts.append(f"for everyone in {', '.join(everyones)}")
    line = f"Grinding through {STATE_NOUNS[query.state]} {'; '.join(parts)}"
    if query.containers:
        line += f", within {', '.join(query.containers)}"
    if query.types:
        line += f", of type {', '.join(query.types)}"
    if query.text:
        line += f', matching "{query.text}"'
    if context is not None and context.source in mine_by_source:
        line += f" (context {context.name})"
    return line + "..."


def _ticket_to_cache(ticket: Ticket) -> dict:
    """Serialise *ticket* and its nested children for the disk cache."""
    data = asdict(ticket)
    data["labels"] = list(ticket.labels)
    data["children"] = [_ticket_to_cache(child) for child in ticket.children]
    return data


def _ticket_from_cache(row: dict) -> Ticket:
    """Reconstruct a :class:`Ticket` (and any nested children) from cached JSON."""
    children = tuple(_ticket_from_cache(child) for child in row.get("children") or ())
    return Ticket(
        **{
            **row,
            "labels": tuple(row["labels"]),
            "comments": (),
            "children": children,
        }
    )


def _cached_list(
    settings: Settings, provider: Provider, query: ListQuery
) -> list[Ticket]:
    """List from *provider*, through the disk cache when it is enabled."""
    if not settings.cache_enabled:
        return provider.list_tickets(query)
    # The source's own config is part of the key, so editing a source's url
    # or jql can never serve the old source's tickets.
    material = json.dumps(
        [provider.source, provider.config, asdict(query)], sort_keys=True, default=str
    )
    key = "list-" + hashlib.sha256(material.encode()).hexdigest()[:24]
    cached = read_cache(key, settings.cache_ttl)
    if cached is not None:
        return [_ticket_from_cache(row) for row in cached]
    tickets = provider.list_tickets(query)
    write_cache(key, [_ticket_to_cache(t) for t in tickets])
    return tickets


@main.command("list")
@click.option(
    "-s",
    "--source",
    "source_names",
    multiple=True,
    metavar="NAME",
    help="Only this source. Repeatable. Default: every configured source.",
)
@click.option(
    "--mine/--everyone",
    "mine",
    default=None,
    help=(
        "Tickets assigned to you, or to anyone. Default: mine, unless the "
        "source sets mine = false."
    ),
)
# The flag's first spelling, kept working so nothing that used it breaks. A
# separate hidden option, because a flag pair cannot hide one of its names.
@click.option("--all", "everyone", is_flag=True, default=False, hidden=True)
@click.option(
    "--state",
    type=click.Choice(STATES),
    default="open",
    show_default=True,
    help="Which tickets to include.",
)
@click.option("-q", "--query", "text", default="", help="Free-text search.")
@click.option(
    "--in",
    "containers",
    multiple=True,
    metavar="PROJECT",
    help=(
        "Project, repository (owner/repo) or GitHub org to look in, overriding "
        "the source's scope. Repeatable."
    ),
)
@click.option(
    "--type",
    "types",
    multiple=True,
    metavar="TYPE",
    help="Only these ticket types (e.g. Story, Bug, Epic). Repeatable.",
)
@click.option(
    "--tree/--no-tree",
    "tree",
    default=False,
    help="Show child tickets (subtasks, epic children) nested under their parents.",
)
@click.option(
    "--depth",
    type=click.IntRange(1, MAX_HIERARCHY_DEPTH),
    default=DEFAULT_HIERARCHY_DEPTH,
    show_default=True,
    help="Levels of children to fetch with --tree.",
)
@click.option(
    "--limit",
    type=click.IntRange(min=1),
    default=None,
    help="Most tickets to fetch per source. Default: 50.",
)
@click.option(
    "--format",
    "output_format",
    type=click.Choice(OUTPUT_FORMATS),
    default=None,
    help="Output format. Default: table.",
)
@click.pass_obj
def list_tickets(
    settings: Settings,
    source_names=(),
    mine=None,
    everyone=False,
    state="open",
    text="",
    containers=(),
    types=(),
    tree=False,
    depth=DEFAULT_HIERARCHY_DEPTH,
    limit=None,
    output_format=None,
):
    """List tickets across your sources (the default command)."""
    output_format = _format(settings, output_format)
    sources = _in_scope(settings, tuple(source_names))
    if everyone:
        if mine is True:
            raise click.UsageError("Pass --mine or --all, not both.")
        mine = False
    query = ListQuery(
        state=state,
        text=text,
        limit=resolve_option(limit, settings.cfg, "limit", DEFAULT_LIMIT),
        containers=tuple(containers),
        children=tree,
        depth=depth,
        types=tuple(types),
    )
    # The flag decides for every source; without it, each source's own default.
    mine_by_source = {
        name: mine if mine is not None else _source_mine(provider)
        for name, provider in sources.items()
    }
    _progress(settings, _describe_scope(query, mine_by_source, settings.context))

    tickets: list[Ticket] = []
    capped: list[str] = []
    failed = False
    for name, provider in sources.items():
        try:
            found = _cached_list(
                settings, provider, replace(query, mine=mine_by_source[name])
            )
            tickets += found
            if len(found) >= query.limit:
                capped.append(name)
        except ProviderError as exc:
            # One source being down must not hide the others' tickets.
            failed = True
            click.echo(
                settings.theme.apply(
                    settings.with_emoji(WARNING_EMOJI, str(exc)), role="warn"
                ),
                err=True,
                color=settings.colour,
            )
    tickets.sort(key=lambda t: t.updated, reverse=True)
    if tree:
        tickets = _nest_tickets(tickets)

    if output_format == "json":
        click.echo(json.dumps([t.to_dict() for t in tickets], indent=2))
    elif tickets:
        click.echo(_render_tickets(settings, tickets, tree=tree))
        if capped:
            names = ", ".join(capped)
            click.echo(
                settings.theme.apply(
                    f"Showing {query.limit} ticket(s) from {names} (the --limit cap); "
                    "there may be more — pass --limit N to check.",
                    role="muted",
                ),
                err=True,
                color=settings.colour,
            )
    elif not failed:
        click.echo(
            settings.with_emoji(
                COFFEE_EMOJI, "Nothing to grind. The cup is empty — put the kettle on."
            ),
            err=True,
        )

    finish_run(settings, item_count=len(tickets), extra=_request_rows(sources))
    if failed:
        raise SystemExit(1)


@main.command()
@click.argument("ref")
@click.option(
    "-s",
    "--source",
    "source_name",
    default=None,
    metavar="NAME",
    help="Source holding the ticket, instead of prefixing REF with <source>:.",
)
@click.option(
    "--in",
    "container",
    default="",
    metavar="PROJECT",
    help="Project or repository (owner/repo) for a bare ticket number like #28.",
)
@click.option("--comments/--no-comments", default=False, help="Include comments.")
@click.option(
    "--format",
    "output_format",
    type=click.Choice(OUTPUT_FORMATS),
    default=None,
    help="Output format. Default: table.",
)
@click.pass_obj
def show(
    settings: Settings,
    ref: str,
    source_name: str | None,
    container: str,
    comments: bool,
    output_format: str | None,
):
    """Show one ticket. REF is <source>:<key>, or a bare key with -s / context."""
    output_format = _format(settings, output_format)
    sources, provider, key = _resolve(
        settings, ref, source_name=source_name, container=container
    )
    try:
        ticket = provider.get_ticket(key, comments=comments)
    except ProviderError as exc:
        raise _fail(exc) from exc
    _emit_ticket(settings, ticket, output_format)
    finish_run(settings, item_count=1, extra=_request_rows(sources))


def _read_body(body: str | None, body_file) -> str | None:
    if body is not None and body_file is not None:
        raise click.UsageError("Pass --body or --body-file, not both.")
    if body_file is not None:
        return body_file.read()
    return body


def _done(
    settings: Settings, emoji: str, message: str, sources: dict[str, Provider]
) -> None:
    """Report a successful write on stderr; the ticket itself goes to stdout."""
    click.echo(
        settings.theme.apply(settings.with_emoji(emoji, message), role="success"),
        err=True,
        color=settings.colour,
    )
    finish_run(settings, item_count=1, extra=_request_rows(sources))


@main.command()
@click.option("-s", "--source", "source_name", default=None, metavar="NAME")
@click.option("-t", "--title", required=True, help="Ticket title.")
@click.option("-b", "--body", default=None, help="Ticket description.")
@click.option(
    "--body-file",
    type=click.File("r"),
    default=None,
    help="Read the description from a file ('-' for stdin).",
)
@click.option("--type", "ticket_type", default="", help="Ticket type, e.g. Bug.")
@click.option("-l", "--label", "labels", multiple=True, help="Label. Repeatable.")
@click.option(
    "-a", "--assignee", default="", help=f"Who to assign. Use {ME} for yourself."
)
@click.option(
    "--in",
    "container",
    default="",
    metavar="PROJECT",
    help="Project or repository to file it in.",
)
@click.pass_obj
def create(
    settings: Settings,
    source_name,
    title,
    body,
    body_file,
    ticket_type,
    labels,
    assignee,
    container,
):
    """Create a ticket. Prints the new ticket's reference on stdout."""
    sources = _load_sources(settings, (source_name,) if source_name else ())
    provider = _one_source(sources, source_name, settings)
    draft = TicketDraft(
        title=title,
        body=_read_body(body, body_file) or "",
        type=ticket_type,
        labels=tuple(labels),
        assignee=assignee,
        container=container,
    )
    try:
        ticket = provider.create_ticket(draft)
    except ProviderError as exc:
        raise _fail(exc) from exc
    # The bare reference, so `grind show "$(grind create ...)"` composes.
    click.echo(ticket.ref)
    _done(
        settings,
        CREATED_EMOJI,
        f"Freshly ground: {ticket.title} — {ticket.url}",
        sources,
    )


@main.command()
@click.argument("ref")
@click.option("-t", "--title", default=None, help="New title.")
@click.option("-b", "--body", default=None, help="New description.")
@click.option(
    "--body-file",
    type=click.File("r"),
    default=None,
    help="Read the new description from a file ('-' for stdin).",
)
@click.option("--add-label", "add_labels", multiple=True, help="Label to add.")
@click.option("--remove-label", "remove_labels", multiple=True, help="Label to remove.")
@click.pass_obj
def edit(settings: Settings, ref, title, body, body_file, add_labels, remove_labels):
    """Edit a ticket's title, description or labels."""
    changes = TicketChanges(
        title=title,
        body=_read_body(body, body_file),
        add_labels=tuple(add_labels),
        remove_labels=tuple(remove_labels),
    )
    if changes.is_empty():
        raise click.UsageError("Nothing to change. Pass at least one option.")
    sources, provider, key = _resolve(settings, ref)
    try:
        ticket = provider.update_ticket(key, changes)
    except ProviderError as exc:
        raise _fail(exc) from exc
    click.echo(ticket.ref)
    _done(settings, EDITED_EMOJI, f"Updated {ticket.ref}.", sources)


@main.command()
@click.argument("ref")
@click.argument("body", required=False)
@click.option(
    "--body-file",
    type=click.File("r"),
    default=None,
    help="Read the comment from a file ('-' for stdin).",
)
@click.pass_obj
def comment(settings: Settings, ref, body, body_file):
    """Add a comment to a ticket."""
    text = _read_body(body, body_file)
    if not text or not text.strip():
        raise click.UsageError("A comment needs some words: pass BODY or --body-file.")
    sources, provider, key = _resolve(settings, ref)
    try:
        provider.add_comment(key, text)
    except ProviderError as exc:
        raise _fail(exc) from exc
    _done(
        settings, COMMENT_EMOJI, f"Comment added to {provider.source}:{key}.", sources
    )


@main.command()
@click.argument("ref")
@click.argument("user", required=False)
@click.option("--nobody", is_flag=True, help="Unassign the ticket.")
@click.pass_obj
def assign(settings: Settings, ref, user, nobody):
    """Assign a ticket to USER — to yourself when USER is omitted."""
    if nobody and user:
        raise click.UsageError("Pass a USER or --nobody, not both.")
    sources, provider, key = _resolve(settings, ref)
    try:
        ticket = provider.assign(key, None if nobody else (user or ME))
    except ProviderError as exc:
        raise _fail(exc) from exc
    click.echo(ticket.ref)
    who = ticket.assignee or "nobody"
    _done(settings, ASSIGNEE_EMOJI, f"{ticket.ref} is now assigned to {who}.", sources)


@main.command()
@click.argument("ref")
@click.argument("status")
@click.pass_obj
def move(settings: Settings, ref, status):
    """Move a ticket to STATUS, e.g. "In Progress", done, closed."""
    sources, provider, key = _resolve(settings, ref)
    try:
        ticket = provider.transition(key, status)
    except ProviderError as exc:
        raise _fail(exc) from exc
    click.echo(ticket.ref)
    _done(settings, MOVED_EMOJI, f"{ticket.ref} is now {ticket.status}.", sources)


@main.command("sources")
@click.option("--check", is_flag=True, help="Test each source's credentials.")
@click.option(
    "--plugin-dir",
    "show_plugin_dir",
    is_flag=True,
    help="Print the directory provider plugins are installed into, and exit.",
)
@click.pass_obj
def list_sources(settings: Settings, check: bool, show_plugin_dir: bool):
    """Show the configured sources and the providers available to them."""
    if show_plugin_dir:
        click.echo(plugin_dir())
        return
    providers = available_providers()
    try:
        sources = build_sources(settings.cfg)
    except ProviderError as exc:
        raise _fail(exc) from exc

    failed = False
    rows = []
    for name, provider in sources.items():
        row = [name, provider.name, getattr(provider, "base_url", "")]
        if check:
            try:
                row.append(settings.with_emoji(SUCCESS_EMOJI, provider.whoami()))
            except ProviderError as exc:
                failed = True
                # Without the emoji, a word keeps a failure from passing as a name.
                failure = f"{exc}" if settings.emoji else f"{CHECK_FAILED_PLAIN} {exc}"
                row.append(settings.with_emoji(FAILURE_EMOJI, failure))
        rows.append(row)
    if rows:
        headers = ["SOURCE", "PROVIDER", "URL"] + (["CHECK"] if check else [])
        click.echo(render_table(settings, headers, rows))
    else:
        click.echo(NO_SOURCES_MESSAGE, err=True)
    click.echo("")
    click.echo(
        render_table(
            settings, ["PROVIDER", "FROM"], [list(p) for p in providers.items()]
        )
    )
    finish_run(settings, item_count=len(rows), extra=_request_rows(sources))
    if failed:
        raise SystemExit(1)


# ── Working contexts ────────────────────────────────────────────────────────


@main.group("context", invoke_without_command=True)
@click.pass_context
def context_group(ctx):
    """Show, list or switch the working context.

    A context narrows one source: an org, a repo or group of repos, a project
    or group of projects, and whether you see only your own tickets. Define
    them as [contexts.<name>] tables in the config file.
    """
    if ctx.invoked_subcommand is None:
        ctx.invoke(context_show)


@context_group.command("show")
@click.pass_obj
def context_show(settings: Settings):
    """Print the context in force and what it narrows."""
    context = settings.context
    if context is None:
        click.echo(
            "No context is active, so every source lists as configured.", err=True
        )
        return
    click.echo(f"{context.name}  ({context.describe()})")


@context_group.command("list")
@click.pass_obj
def context_list(settings: Settings):
    """List the contexts defined in the config, marking the active one."""
    if not settings.contexts:
        click.echo(
            "No contexts defined. Add a [contexts.<name>] table to the config.",
            err=True,
        )
        return
    active = settings.context.name if settings.context else None
    mark = COFFEE_EMOJI if settings.emoji else ACTIVE_CONTEXT_PLAIN
    rows = [
        [mark if name == active else "", name, context.describe()]
        for name, context in settings.contexts.items()
    ]
    click.echo(render_table(settings, ["", "CONTEXT", "NARROWS"], rows))


@context_group.command("use")
@click.argument("name", required=False)
@click.option("--none", "clear", is_flag=True, help="Clear the active context.")
@click.pass_obj
def context_use(settings: Settings, name: str | None, clear: bool):
    """Make NAME the working context for every run from now on."""
    if clear == bool(name):
        raise click.UsageError("Pass a context NAME or --none, not both or neither.")
    if clear:
        write_active_context(None)
        click.echo(
            settings.theme.apply("Context cleared.", role="success"),
            err=True,
            color=settings.colour,
        )
        return
    if name not in settings.contexts:
        raise click.ClickException(_unknown_context(name, settings.contexts))
    context = settings.contexts[name]
    # Build the sources with it applied, so a context that cannot work is
    # refused now rather than on the next list.
    _load_sources(replace(settings, context=context))
    write_active_context(name)
    click.echo(
        settings.theme.apply(
            settings.with_emoji(
                COFFEE_EMOJI, f"Now working in '{name}' ({context.describe()})."
            ),
            role="success",
        ),
        err=True,
        color=settings.colour,
    )


# ── Config management ───────────────────────────────────────────────────────


@main.group("config")
def config_group():
    """Manage the grind configuration file."""


@config_group.command("show")
@click.pass_obj
def config_show(settings: Settings):
    """Print the resolved configuration."""
    click.echo(show_config(settings.cfg, settings.config_path))


@config_group.command("init")
@click.pass_obj
def config_init(settings: Settings):
    """Write a default config file to the XDG config directory."""
    path = write_default_config()
    click.echo(settings.with_emoji(SUCCESS_EMOJI, f"Default config written to: {path}"))


@config_group.command("update")
@click.pass_obj
def config_update(settings: Settings):
    """Merge missing keys from the template into your config file (with backup)."""
    if not update_config(settings.config_path, emoji=settings.emoji):
        raise SystemExit(1)


# ── Shell completions ───────────────────────────────────────────────────────


class Shell(StrEnum):
    """A shell that ``completions`` can emit a completion script for.

    ``StrEnum`` + ``auto()`` yields the lowercase member name as the value, so
    members pass straight into Click's completion machinery and into f-strings
    without a trail of ``.value``.
    """

    BASH = auto()
    ZSH = auto()
    FISH = auto()


# Click matches enum choices on member *names*, so click.Choice(Shell) would
# demand "BASH" rather than "bash" — pass the values explicitly instead.
_SHELL_CHOICES = [shell.value for shell in Shell]


@main.command()
@click.argument("shell", type=click.Choice(_SHELL_CHOICES))
def completions(shell: str):
    """Print the shell completion script for SHELL.

    Eval it in your shell config, e.g. ``eval "$(grind completions bash)"``.
    """
    from click.shell_completion import get_completion_class

    comp_cls = get_completion_class(Shell(shell))
    comp = comp_cls(
        cli=main,
        ctx_args={},
        prog_name=BINARY_NAME,
        complete_var=f"_{ENVVAR_PREFIX}_COMPLETE",
    )
    click.echo(comp.source(), nl=False)


# ── Self-update ─────────────────────────────────────────────────────────────


def _current_executable_path() -> str:
    """Resolve the absolute path of the running grind executable.

    ``sys.argv[0]`` is what the user actually invoked, so prefer it whenever it
    names a real file: ``./grind update`` must update *that* copy, not a
    different one that happens to sit earlier on PATH. Fall back to a PATH
    lookup for the usual case, where argv[0] is the bare console-script name.

    ``abspath`` rather than ``resolve`` so a symlinked install has its link
    replaced and not the file it points at, and so a relative argv[0] cannot
    send ``os.replace()`` to the current working directory.
    """
    invoked = sys.argv[0]
    if os.sep in invoked and os.path.isfile(invoked):
        return os.path.abspath(invoked)
    return os.path.abspath(shutil.which(BINARY_NAME) or invoked)


@main.command()
@click.pass_obj
def update(settings: Settings):
    """Download and install the latest grind release over this executable."""
    click.echo(
        click.style(
            settings.with_emoji(UPDATE_CHECK_EMOJI, "Checking for a newer release..."),
            fg="cyan",
        ),
        err=True,
    )
    status, current, detail = perform_update(_current_executable_path())

    if status is UpdateStatus.UNKNOWN:
        raise click.ClickException("Could not reach GitHub to check for a new release.")
    if status is UpdateStatus.ERROR:
        raise click.ClickException(f"Update failed: {detail}")
    if status is UpdateStatus.UP_TO_DATE:
        click.echo(
            click.style(
                settings.with_emoji(SUCCESS_EMOJI, f"Already up to date, v{current}."),
                fg="green",
            ),
            err=True,
        )
        return

    click.echo(
        click.style(
            settings.with_emoji(SUCCESS_EMOJI, f"grind has been updated to v{detail}."),
            fg="green",
        ),
        err=True,
    )
    # The completion scripts re-invoke the binary, so they track it for free.
    # The man page is a static file and may sit somewhere needing privileges,
    # so point at the installer rather than trying to rewrite it here.
    click.echo(
        click.style(
            "   Re-run install.sh if you also want a refreshed man page.", fg="cyan"
        ),
        err=True,
    )
