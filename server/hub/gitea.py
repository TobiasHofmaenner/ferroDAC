"""Provision per-project git repos in a bundled Gitea — the 'transparent' dial
(DESIGN §8.2).

The hub creates an empty repo per project in Gitea (via its REST API) and returns a
**credential-free** clone URL that becomes the project record's `git_remote` — so a
non-power-user never sets up git or types a URL. The push/pull TOKEN is deliberately
NOT in that URL (it used to be, and leaked into project.json / backups / zips — a
hub-wide admin credential in every member's clone). Instead the token is handed out
on demand via `credentials()` over the authenticated Projects.GetGitCredential RPC,
held in memory client-side and injected at git time (never persisted).

This is the only piece that needs a git server: Gitea runs as its own compose service,
and the hub merely TALKS to its API (it never reimplements git). Fully defensive — any
failure returns "" and the project simply has no auto-provisioned remote. Every call is
blocking HTTP, so the hub only ever runs `provision` on its own Gitea thread pool
(Hub.attach_git_remote), never on the event loop.
"""
from __future__ import annotations

import json
import logging
import time
import urllib.error
import urllib.parse
import urllib.request

from ferrodac.core.wirecheck import is_safe_id

log = logging.getLogger(__name__)

# Gitea refuses repo names longer than this.
_MAX_REPO_NAME = 100

# Per-request HTTP timeout. A provision makes up to 3 requests, so ≤ 15 s in all.
_HTTP_TIMEOUT_S = 5

# Circuit breaker: after a failed provision, skip Gitea for this long — provision()
# returns "" at once instead of spending up to 3 timeouts per publish on a dead Gitea.
_FAIL_COOLDOWN_S = 60.0


class GiteaProvisioner:
    def __init__(self, base_url: str, token: str, org: str = "ferrodac",
                 user: str = "ferrodac", public_url: str = None):
        self.base = base_url.rstrip("/")          # API base (internal, e.g. http://gitea:3000)
        # the clone URL handed to CLIENTS must be reachable from OUTSIDE the hub's network
        self.public = (public_url or base_url).rstrip("/")
        self.token = token
        self.org = org
        self.user = user                          # the token owner (URL username)
        self._fail_until = 0.0                    # monotonic; breaker open until then

    # -- REST ----------------------------------------------------------------
    def _api(self, method: str, path: str, body=None):
        url = f"{self.base}/api/v1{path}"
        data = json.dumps(body).encode() if body is not None else None
        req = urllib.request.Request(
            url, data=data, method=method,
            headers={"Authorization": f"token {self.token}",
                     "Content-Type": "application/json"})
        with urllib.request.urlopen(req, timeout=_HTTP_TIMEOUT_S) as r:  # noqa: S310 — our own hub→gitea
            raw = r.read()
            return r.status, (json.loads(raw) if raw else None)

    def ensure_org(self) -> None:
        try:
            self._api("POST", "/orgs", {"username": self.org})
        except urllib.error.HTTPError as exc:
            if exc.code not in (409, 422):        # already exists → fine
                raise

    def repo_exists(self, name: str) -> bool:
        try:
            # each name is ONE path segment: safe='' so a '/' cannot reach another
            # admin-token API path
            self._api("GET", f"/repos/{urllib.parse.quote(self.org, safe='')}/"
                             f"{urllib.parse.quote(name, safe='')}")
            return True
        except urllib.error.HTTPError as exc:
            if exc.code == 404:
                return False
            raise

    def ensure_repo(self, name: str) -> None:
        if not self.repo_exists(name):
            self._api("POST", f"/orgs/{urllib.parse.quote(self.org, safe='')}/repos",
                      {"name": name, "private": True, "auto_init": False})

    def clone_url(self, name: str) -> str:
        """The externally-reachable, **credential-free** clone URL that goes into the
        shared record. The token rides separately (see `credentials`)."""
        return f"{self.public}/{self.org}/{name}.git"

    def credentials(self, name: str) -> tuple:
        """The (url, username, password) a member needs to push/pull `name` — the
        ephemeral git credential handed out over GetGitCredential, NEVER stored in the
        record. `password` is the shared provisioning token today; the per-user scoped
        token plugs in here once the hub validates identity (DESIGN §13)."""
        return self.clone_url(name), self.user, self.token

    # -- the one call the hub makes ------------------------------------------
    def provision(self, project_id: str) -> str:
        """Ensure a repo for the project exists and return its credential-free clone
        URL, or "" on any failure (the hub then leaves git_remote unset). An id that is
        not a safe wire id (`is_safe_id`) or exceeds Gitea's 100-char repo-name limit
        is refused with a warning before any API call. Blocking (up to 3 requests of
        ≤ `_HTTP_TIMEOUT_S` each). After a failure, every call within
        `_FAIL_COOLDOWN_S` returns "" at once without touching the API."""
        if not is_safe_id(project_id) or len(project_id) > _MAX_REPO_NAME:
            log.warning("gitea provision refused for unsafe repo name %r", project_id)
            return ""
        if time.monotonic() < self._fail_until:
            log.debug("gitea provision skipped for %s: Gitea failed recently", project_id)
            return ""
        try:
            self.ensure_org()
            self.ensure_repo(project_id)
            return self.clone_url(project_id)
        except Exception as exc:                  # noqa: BLE001 — never break a publish
            self._fail_until = time.monotonic() + _FAIL_COOLDOWN_S
            log.warning("gitea provision failed for %s: %s (not calling Gitea again "
                        "for %g s)", project_id, exc, _FAIL_COOLDOWN_S)
            return ""
