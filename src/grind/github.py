"""The GitHub Issues provider.

Keys are ``owner/repo#123``. With ``repo`` set on the source, ``#123`` or a
bare ``123`` is enough.

``list`` can be scoped to one repo (``repo``), a group of repos (``repos``) or
everything an org or user owns (``org``). Each is one search: GitHub ORs
repeated ``repo:`` and ``org:`` qualifiers, and ``org:`` matches personal
accounts as well as organisations.
"""

import re

import requests

from .providers import HttpProvider, ProviderError, register_builtin
from .tickets import ME, Comment, ListQuery, Ticket, TicketChanges, TicketDraft

__all__ = [
    "GitHubProvider",
]

_KEY = re.compile(r"^(?:(?P<repo>[\w.-]+/[\w.-]+))?#?(?P<number>\d+)$")

#: What ``move`` accepts, mapped to the issue's state and state_reason.
_TRANSITIONS = {
    "open": ("open", None),
    "reopen": ("open", "reopened"),
    "reopened": ("open", "reopened"),
    "closed": ("closed", "completed"),
    "close": ("closed", "completed"),
    "done": ("closed", "completed"),
    "completed": ("closed", "completed"),
    "not-planned": ("closed", "not_planned"),
    "wontfix": ("closed", "not_planned"),
}


@register_builtin
class GitHubProvider(HttpProvider):
    """GitHub Issues, on github.com or GitHub Enterprise (set ``url``)."""

    name = "github"
    scope_keys = ("org", "repo", "repos")
    default_url = "https://api.github.com"
    default_token_env = ("GH_TOKEN", "GITHUB_TOKEN")

    def __init__(self, source: str, config: dict):
        super().__init__(source, config)
        self.session.headers["Accept"] = "application/vnd.github+json"
        self.session.headers["X-GitHub-Api-Version"] = "2022-11-28"

    def error_detail(self, response: requests.Response) -> str:
        try:
            return str(response.json().get("message", ""))
        except (ValueError, AttributeError):
            return super().error_detail(response)

    # ── Keys ───────────────────────────────────────────────────────────────

    def _split(self, key: str) -> tuple[str, int]:
        """Split a GitHub issue *key* into ``(owner/repo, number)``."""
        match = _KEY.match(key.strip())
        repos = self.config_list("repos") or self.config_list("repo")
        default_repo = repos[0] if len(repos) == 1 else ""
        repo = (match and match["repo"]) or default_repo
        if not match or not repo or "/" not in str(repo):
            raise ProviderError(
                f"'{key}' is not a GitHub issue. Use owner/repo#123, pass "
                f"--in owner/repo, or set 'repo' on source '{self.source}' "
                "and use #123."
            )
        return str(repo), int(match["number"])

    def qualify_key(self, key: str, container: str) -> str:
        """Attach *container* (``owner/repo``) to a bare ``#123`` or ``123`` key."""
        if not container or "/" in key:
            return key
        return f"{container}#{key.lstrip('#')}"

    def _repo(self, container: str) -> str:
        """The one repository ``create`` files into.

        The same precedence as ``list``: ``repos``, when set, outranks ``repo``.
        """
        repos = self.config_list("repos") or self.config_list("repo")
        repo = container or (repos[0] if len(repos) == 1 else "")
        if not repo or "/" not in str(repo):
            choices = f" Choose from: {', '.join(repos)}." if len(repos) > 1 else ""
            raise ProviderError(
                f"Which repository? Pass --in owner/repo, or set 'repo' on "
                f"source '{self.source}'.{choices}"
            )
        return str(repo)

    def _scope(self, containers: tuple[str, ...]) -> list[str]:
        """The search qualifiers that narrow ``list`` to repos or orgs.

        Most specific wins, and each level replaces the ones below it:
        ``--in``, then ``repos`` or ``repo``, then ``org``. An ``--in`` value
        with a slash is a repo and one without is an org or user. The config
        keys say which they are, so a malformed one is an error rather than a
        silently wider search.
        """
        if containers:
            return [
                f"repo:{name}" if "/" in name else f"org:{name}" for name in containers
            ]
        repos = self.config_list("repos") or self.config_list("repo")
        if repos:
            bad = [name for name in repos if "/" not in name]
            if bad:
                raise ProviderError(
                    f"Source '{self.source}': '{bad[0]}' is not a repository. "
                    "Write it as owner/repo, or use org for a whole account."
                )
            return [f"repo:{name}" for name in repos]
        org = self.config.get("org")
        if org:
            if not isinstance(org, str) or "/" in org:
                raise ProviderError(
                    f"Source '{self.source}': org '{org}' should be an owner "
                    "only. Use repo or repos for owner/repo."
                )
            return [f"org:{org}"]
        return []

    def _ticket(self, issue: dict, comments: tuple[Comment, ...] = ()) -> Ticket:
        """Translate a raw GitHub issue payload into a :class:`Ticket`."""
        # Search results carry no "repository" object, only its API URL.
        repo = issue["repository_url"].rsplit("/repos/", 1)[-1]
        assignees = [a["login"] for a in issue.get("assignees") or []]
        status = issue["state"]
        if status == "closed" and issue.get("state_reason") == "not_planned":
            status = "not planned"
        return Ticket(
            source=self.source,
            key=f"{repo}#{issue['number']}",
            container=repo,
            short_key=f"#{issue['number']}",
            title=issue["title"],
            status=status,
            is_open=issue["state"] == "open",
            type=(issue.get("type") or {}).get("name", "") or "issue",
            assignee=", ".join(assignees),
            reporter=(issue.get("user") or {}).get("login", ""),
            labels=tuple(label["name"] for label in issue.get("labels") or []),
            url=issue.get("html_url", ""),
            created=issue.get("created_at", ""),
            updated=issue.get("updated_at", ""),
            body=issue.get("body") or "",
            comments=comments,
        )

    # ── Reading ────────────────────────────────────────────────────────────

    def whoami(self) -> str:
        return self.request("GET", "/user").json()["login"]

    def list_tickets(self, query: ListQuery) -> list[Ticket]:
        """List GitHub issues matching *query*."""
        scope = self._scope(query.containers)
        if not scope and not query.mine:
            raise ProviderError(
                f"Listing everyone's issues needs a repository or an org: pass "
                f"--in owner/repo or --in org, or set 'repo', 'repos' or 'org' "
                f"on source '{self.source}'."
            )
        terms = ["is:issue", *scope]
        if query.mine:
            terms.append("assignee:@me")
        if query.state != "all":
            terms.append(f"state:{query.state}")
        for kind in query.types:
            terms.append(f'type:"{kind}"' if " " in kind else f"type:{kind}")
        if query.text:
            terms.append(query.text)
        search = " ".join(terms)
        self.last_query = search

        tickets: list[Ticket] = []
        page = 1
        while len(tickets) < query.limit:
            per_page = min(100, query.limit - len(tickets))
            items = self.request(
                "GET",
                "/search/issues",
                params={
                    "q": search,
                    "sort": "updated",
                    "order": "desc",
                    "per_page": per_page,
                    "page": page,
                },
            ).json()["items"]
            tickets += [self._ticket(item) for item in items]
            if len(items) < per_page:
                break
            page += 1
        return tickets[: query.limit]

    def get_ticket(self, key: str, *, comments: bool = False) -> Ticket:
        repo, number = self._split(key)
        path = f"/repos/{repo}/issues/{number}"
        issue = self.request("GET", path).json()
        if "pull_request" in issue:
            raise ProviderError(f"{repo}#{number} is a pull request, not an issue.")
        found: tuple[Comment, ...] = ()
        if comments:
            raw = self.request(
                "GET", f"{path}/comments", params={"per_page": 100}
            ).json()
            found = tuple(
                Comment(
                    author=(c.get("user") or {}).get("login", ""),
                    body=c.get("body") or "",
                    created=c.get("created_at", ""),
                )
                for c in raw
            )
        return self._ticket(issue, found)

    # ── Writing ────────────────────────────────────────────────────────────

    def _login(self, assignee: str) -> str:
        return self.whoami() if assignee == ME else assignee

    def create_ticket(self, draft: TicketDraft) -> Ticket:
        if draft.type:
            raise ProviderError(
                "GitHub issues have no --type here; use --label instead."
            )
        payload: dict = {"title": draft.title, "body": draft.body}
        if draft.labels:
            payload["labels"] = list(draft.labels)
        if draft.assignee:
            payload["assignees"] = [self._login(draft.assignee)]
        repo = self._repo(draft.container)
        issue = self.request("POST", f"/repos/{repo}/issues", json=payload).json()
        return self._ticket(issue)

    def _patch(self, key: str, payload: dict) -> Ticket:
        repo, number = self._split(key)
        issue = self.request(
            "PATCH", f"/repos/{repo}/issues/{number}", json=payload
        ).json()
        return self._ticket(issue)

    def update_ticket(self, key: str, changes: TicketChanges) -> Ticket:
        payload: dict = {}
        if changes.title is not None:
            payload["title"] = changes.title
        if changes.body is not None:
            payload["body"] = changes.body
        if changes.add_labels or changes.remove_labels:
            # The API replaces the whole label set, so start from what is there.
            current = self.get_ticket(key).labels
            kept = [name for name in current if name not in changes.remove_labels]
            added = [name for name in changes.add_labels if name not in kept]
            payload["labels"] = kept + added
        return self._patch(key, payload)

    def add_comment(self, key: str, body: str) -> Comment:
        repo, number = self._split(key)
        created = self.request(
            "POST", f"/repos/{repo}/issues/{number}/comments", json={"body": body}
        ).json()
        return Comment(
            author=(created.get("user") or {}).get("login", ""),
            body=created.get("body") or "",
            created=created.get("created_at", ""),
        )

    def assign(self, key: str, assignee: str | None) -> Ticket:
        assignees = [self._login(assignee)] if assignee else []
        return self._patch(key, {"assignees": assignees})

    def transition(self, key: str, status: str) -> Ticket:
        wanted = _TRANSITIONS.get(status.strip().lower().replace(" ", "-"))
        if wanted is None:
            raise ProviderError(
                f"GitHub issues cannot move to '{status}'. "
                "Choose from: open, closed, not-planned."
            )
        state, reason = wanted
        payload = {"state": state}
        if reason:
            payload["state_reason"] = reason
        return self._patch(key, payload)
