# Writing a provider

A **provider** teaches grind to talk to one kind of ticket system. JIRA and
GitHub are built in; anything else with an HTTP API is a small Python class.

## The smallest plugin

```python
# grind_kettle.py
from grind.providers import HttpProvider
from grind.tickets import ListQuery, Ticket


class KettleProvider(HttpProvider):
    name = "kettle"                        # provider = "kettle" in the config
    default_token_env = ("KETTLE_TOKEN",)  # where the token is read from
    scope_keys = ("board",)                # what a working context may override

    def _ticket(self, raw: dict) -> Ticket:
        return Ticket(
            source=self.source,
            key=str(raw["id"]),
            title=raw["subject"],
            status=raw["state"],
            is_open=raw["state"] != "resolved",
            assignee=raw.get("owner", ""),
            url=f"{self.base_url}/tickets/{raw['id']}",
            updated=raw.get("updated_at", ""),
        )

    def list_tickets(self, query: ListQuery) -> list[Ticket]:
        params = {"limit": query.limit, "q": query.text}
        boards = query.containers or self.config_list("board")
        if boards:
            params["board"] = ",".join(boards)
        if query.mine:
            params["owner"] = "me"
        if query.state != "all":
            params["state"] = query.state
        rows = self.request("GET", "/api/tickets", params=params).json()
        return [self._ticket(row) for row in rows]

    def get_ticket(self, key: str, *, comments: bool = False) -> Ticket:
        return self._ticket(self.request("GET", f"/api/tickets/{key}").json())
```

That is a complete, read-only provider. `list` and `show` work; the write
commands answer "the 'kettle' provider does not support …" until you
implement them.

## Registering it

Declare the class under the `grind.providers` entry-point group:

```toml
# pyproject.toml of your plugin package
[project]
name = "grind-kettle"
version = "0.1.0"
dependencies = []

[project.entry-points."grind.providers"]
kettle = "grind_kettle:KettleProvider"
```

## Installing it

grind ships as a self-contained executable, so plugins go in its plugin
directory rather than a virtualenv:

```bash
pip install --target "$(grind sources --plugin-dir)" ./grind-kettle
grind sources          # kettle now appears under PROVIDER
```

If you run grind from a virtualenv instead (`uv run grind`), installing the
plugin into the same environment works too.

Then use it like any other provider:

```toml
[sources.office]
provider = "kettle"
url = "https://kettle.acme.example"
```

## What `HttpProvider` gives you

| | |
| --- | --- |
| `self.request(method, path, **kwargs)` | One authenticated call. `path` is joined onto the source's `url`; an absolute URL is used as-is, for following pagination links. Returns the `requests.Response`, or raises `ProviderError` with a readable message on connection failures and on any 4xx/5xx |
| `self.token()` | The token, from `token-env` in the source config, else `default_token_env` |
| `self.auth()` | Override when a bearer token is not what the API wants. Return anything `requests` accepts as `auth=` — a `(user, password)` tuple, or a callable |
| `self.error_detail(response)` | Override to pull the API's own error message out of an error body |
| `self.config` | The source's `[sources.<name>]` table, for your own keys |
| `self.require("key")` | A config value, or a `ProviderError` naming the missing key |
| `self.config_list("key")` | A config value as a tuple of strings (a lone string counts as one), empty when unset, or a `ProviderError` naming the key |
| `self.qualify_key(key, container)` | Override to combine a short ticket key with `--in` on `show` (default returns `key` unchanged) |
| `self.session` | The `requests.Session`, for default headers |
| `default_url` | Class attribute: the URL used when the source sets none |

For something that is not HTTP at all, subclass `grind.providers.Provider`
directly.

## The operations

Only the first two are required.

| Method | Command |
| ------ | ------- |
| `list_tickets(query: ListQuery) -> list[Ticket]` | `list` |
| `get_ticket(key, *, comments=False) -> Ticket` | `show` |
| `whoami() -> str` | `sources --check` |
| `create_ticket(draft: TicketDraft) -> Ticket` | `create` |
| `update_ticket(key, changes: TicketChanges) -> Ticket` | `edit` |
| `add_comment(key, body) -> Comment` | `comment` |
| `assign(key, assignee) -> Ticket` | `assign` — `assignee` is a name, `tickets.ME`, or `None` to unassign |
| `transition(key, status) -> Ticket` | `move` |

The dataclasses live in `grind.tickets`. In a `ListQuery`, `containers` is a
tuple of whatever your system files tickets under (projects, boards, queues),
one per `--in`, to be ORed together. Empty means "use the source's own scope".
A system that can only search one at a time should raise `ProviderError` for
more than one rather than silently picking the first. `ListQuery.types` is a
tuple of ticket types (`--type`) to OR together; empty means any type. Set
`self.last_query` in `list_tickets` to surface the upstream query in
`--debug-summary`. A `Ticket` may also set
`container` (shown in `list`'s `PROJECT` column), `short_key` (a shorter
identifier to show beside `container` when `key` already repeats it, such as
`#7` for GitHub; unset falls back to `key`), `parent` (the parent ticket's
key), and `children` (nested child `Ticket`s, populated on `show` or when
`ListQuery.children` is `True`, up to `ListQuery.depth` levels). All four are
optional.

`scope_keys` lists the config keys that narrow what `list` searches. A
[working context](options.md#working-contexts) may override those keys, and
`mine`, on a source using your provider. Anything else it sets is refused.
Leave it empty and a context can only choose mine or everyone's.

## Rules of the road

- **Raise `ProviderError`** for anything the user can act on. Its message is
  printed as-is; any other exception is a bug and shows a traceback.
- **Never print.** Return data; the CLI decides what goes to stdout.
- **Never log or echo the token.**
- **Keys must not need a colon-prefixed source name** — grind strips
  `<source>:` before your provider sees the key.
- A plugin cannot replace a built-in: `provider = "github"` always means the
  one that ships with grind.
