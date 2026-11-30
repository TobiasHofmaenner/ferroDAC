"""Wire-id validation, per-boundary path containment, git remote-URL check
(stdlib only).

Ids that arrive over the wire (project ids, the project half of a doc id) are
joined into filesystem paths on the hub (project folders, backups, zips, docs)
and on the client (the hub cache). A crafted id such as ``../victim`` or an
absolute path would otherwise reach outside the intended folder. Two checks,
applied at every such join:

* ``is_safe_id`` gates the VALUE: one ASCII letter/digit, then up to 127 more
  letters, digits, ``_`` or ``-``. Real ids (uuid4, with or without hyphens)
  always match; nothing that names a path (``.``, ``/``, ``\\``, ``:``) does.
* ``contained`` gates the RESULT: the joined path, symlinks resolved, must lie
  strictly inside the resolved base, so a symlink pointing out of the base is
  refused too.

A third check gates git remote URLs, which reach git's argv on the client
(clone, ``remote add``/``set-url``) and travel in the shared project record:

* ``check_remote_url`` refuses anything git could read as an option (a leading
  ``-`` or ``[-``, an ssh host or user starting with ``-``, percent-encoded or
  not, inside ``[...]`` IPv6 brackets or not) or as a ``<transport>::`` remote
  helper, and admits only the network forms (http, https, ssh, git+ssh,
  ssh+git, scp-like ``user@host:path``) unless the caller opts into local
  paths and ``file://`` (``allow_local``, for a remote the user typed
  themselves).

Shared by the hub (``server/hub``) and the app, so both sides agree on one rule.
"""

from __future__ import annotations

import os
import re
from urllib.parse import unquote, urlsplit

_SAFE_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]{0,127}")


def is_safe_id(v) -> bool:
    """True if `v` is a string usable as a single path segment: matches
    ``[A-Za-z0-9][A-Za-z0-9_-]{0,127}`` in full. Anything else (non-str, empty,
    dots, separators, drive letters, whitespace, non-ASCII) is False."""
    return isinstance(v, str) and _SAFE_ID.fullmatch(v) is not None


def contained(base: str, *parts: str) -> "str | None":
    """``realpath(join(base, *parts))`` if it lies STRICTLY inside
    ``realpath(base)``, else None. None also for a path that cannot be resolved or
    compared (an embedded NUL, a different drive on Windows). The returned path is
    the resolved one, so callers act on exactly what was checked."""
    if any("\x00" in p for p in (base, *parts)):
        return None             # POSIX realpath raises on a NUL; Windows' swallows it
    try:
        root = os.path.realpath(base)
        path = os.path.realpath(os.path.join(base, *parts))
        if path != root and os.path.commonpath([root, path]) == root:
            return path
    except (OSError, ValueError):
        pass
    return None


# git's "<transport>::<address>" remote-helper syntax (ext::, fd::, any helper).
# Names follow git's is_urlschemechar: first an alphanumeric (a digit too, so
# "0x::" is a helper), then alphanumerics, '+', '-' or '.'.
_HELPER = re.compile(r"[A-Za-z0-9][A-Za-z0-9+.-]*::")
# "<scheme>://" — git treats exactly this shape (same name rule) as a URL, and
# execs git-remote-<scheme> for a scheme it has no built-in transport for
_SCHEME = re.compile(r"([A-Za-z0-9][A-Za-z0-9+.-]*)://")
# scp-like "[user@]host:path". Without a user part the host needs 2+ characters,
# so a drive path like C:\x stays a path; with one ("git@h:o/r") one is enough.
_SCP = re.compile(r"(?:[^@/\s]+@[A-Za-z0-9][A-Za-z0-9.-]*|[A-Za-z0-9][A-Za-z0-9.-]+)"
                  r":(?!//)\S+")
_NETWORK_SCHEMES = frozenset({"http", "https", "ssh", "git+ssh", "ssh+git"})


def check_remote_url(url, *, allow_local: bool = False) -> str:
    """Return `url` unchanged if it is a git remote URL safe to hand to git, else
    raise ValueError saying why. Callers still put ``--`` before it in argv.

    Always refused: a non-string or empty value; NUL, CR or LF anywhere; a
    leading ``-`` (git would parse it as an option) or ``[-`` (git reads
    ``[-oX]:path`` as scp-like and strips the brackets, leaving the ssh host
    ``-oX``); ``<transport>::`` remote
    helpers (``ext::``, ``fd::``, ``0x::``, ...: any name git's helper syntax
    admits, digit-first included); a ``<scheme>://`` URL other than http, https,
    ssh, git+ssh, ssh+git (``git://`` included) — and those need a host that is
    present. The host and the whole authority (``user@host:port``) are checked
    AFTER percent-decoding, because git url-decodes ssh://, git+ssh:// and
    ssh+git:// URLs before it parses the host, and with leading ``[`` removed,
    because git then strips ``[IPv6]`` brackets from the host before it hands
    it to ssh: neither may start with ``-`` (``ssh://%2DoProxyCommand=x/y``
    and ``ssh://%5B-oProxyCommand=x%5D/y`` are both the host
    ``-oProxyCommand=x`` to git) or contain a decoded NUL, CR or LF. A real
    IPv6 host (``ssh://git@[::1]:22/y``) passes.
    Accepted: the network URLs just named and scp-like ``[user@]host:path``
    (without ``user@`` the host needs 2+ characters, so ``C:\\x`` is not one).
    With `allow_local`, also ``file://`` URLs and any other (local or NAS)
    path."""
    if not isinstance(url, str) or not url:
        raise ValueError("the remote URL is empty")
    if any(c in url for c in "\0\r\n"):
        raise ValueError("the remote URL contains a NUL or line-break character")
    if url.lstrip("[").startswith("-"):
        raise ValueError("the remote URL starts with '-' or '[-' (git would read "
                         "it as an option)")
    if _HELPER.match(url):
        raise ValueError("'<transport>::' remote helpers are not allowed")
    m = _SCHEME.match(url)
    if m:
        scheme = m.group(1).lower()
        if scheme == "file":
            if allow_local:
                return url
            raise ValueError("a file:// remote is local to this machine; use an "
                             "http(s) or ssh URL")
        if scheme not in _NETWORK_SCHEMES:
            raise ValueError(f"the {scheme}:// scheme is not allowed (use http, "
                             "https or ssh)")
        try:
            parts = urlsplit(url)
            host = parts.hostname or ""
        except ValueError as exc:               # e.g. a malformed [IPv6] host
            raise ValueError(f"the remote URL is malformed ({exc})") from None
        if not host:
            raise ValueError("the remote URL has no host")
        # git strips [IPv6] brackets from the decoded host before ssh sees it
        host = unquote(host).lstrip("[")
        authority = unquote(parts.netloc).lstrip("[")
        if host.startswith("-") or authority.startswith("-"):
            raise ValueError("the remote URL's host or user name starts with '-'")
        if any(c in authority for c in "\0\r\n"):
            raise ValueError("the remote URL's host or user name contains an "
                             "encoded NUL or line-break character")
        return url
    if _SCP.fullmatch(url):
        return url
    if allow_local:
        return url
    raise ValueError("not a network git URL (use http(s)://, ssh:// or "
                     "user@host:path); local paths are not allowed here")
