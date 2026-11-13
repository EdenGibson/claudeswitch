"""pi's copy of a Codex login.

pi, the coding agent, keeps its own ChatGPT login under ``openai-codex`` in
``~/.pi/agent/auth.json`` (``$PI_CODING_AGENT_DIR/auth.json`` when set). It
re-reads that file whenever the file's revision changes, so a rewrite moves a
running pi on its next request, with no restart.

pi renews the token itself, five minutes before ``expires``, under its file
lock, and re-checks expiry under that lock first. OpenAI rotates the refresh
token on every grant and retires the old one. So a cswap refresh of a login pi
holds runs under the same lock, and hands the result to pi before letting go.

pi locks with ``proper-lockfile``: an ``auth.json.lock`` directory, taken with
mkdir, whose holder touches its mtime while it holds it. pi 0.x locks the path
as given and pi 1.x locks the resolved path, so ``locked`` takes both when a
symlinked auth.json makes them differ.

This module reads and writes pi's file and nothing else. Which generation wins
is the store's decision, in ``CodexAccountStore.settle``.
"""

from __future__ import annotations

import json
import logging
import os
import sys
import tempfile
import threading
import time
from contextlib import ExitStack, contextmanager
from datetime import datetime, timezone
from pathlib import Path

from claude_swap.fsutil import replace_with_retry
from claude_swap.providers import codex

_logger = logging.getLogger("claude-swap")

#: pi's key for the ChatGPT login.
PROVIDER_KEY = "openai-codex"

#: A lock untouched this long is abandoned. pi's async lock uses 30 seconds
#: and touches its mtime only every 15, so a shorter limit breaks a live lock.
ABANDONED_S = 30.0

#: How often a held lock is touched. pi's sync lock breaks one untouched for
#: 10 seconds, so this must stay well under that.
TOUCH_S = 4.0

#: How long a usage poll waits for pi's lock before it gives up on this pass.
WAIT_S = 2.0

#: How long a switch waits. pi's refresh times out at 15 seconds, and an
#: abandoned lock is broken at ``ABANDONED_S``, so a switch outlasts both.
SWITCH_WAIT_S = ABANDONED_S + 5.0

#: ``expires`` for a login pi must never renew itself: one the router's
#: backend renews. pi then only ever uses the access token cswap hands it.
NEVER_MS = 32503680000000  # 3000-01-01

_held = threading.local()


class Busy(ValueError):
    """pi held its lock past the wait. Retry later."""


def auth_path() -> Path:
    """pi's auth.json, by pi's own resolution."""
    env = os.environ.get("PI_CODING_AGENT_DIR")
    if env:
        return Path(os.path.expanduser(env)) / "auth.json"
    return Path.home() / ".pi" / "agent" / "auth.json"


def installed() -> bool:
    """Whether pi has an auth file to follow."""
    return auth_path().is_file()


def _lock_paths() -> list[Path]:
    """Where pi 0.x and pi 1.x put the lock. Two only for a symlinked file.

    A symlinked directory leads both to one place: pi 0.x makes its lock
    beside the link, and the link resolves into the same directory.
    """
    given = auth_path()
    beside = Path(os.path.realpath(given.parent)) / (given.name + ".lock")
    real = Path(os.path.realpath(given))
    resolved = real.with_name(real.name + ".lock")
    return [beside] if resolved == beside else [beside, resolved]


def _acquire(lock: Path, deadline: float) -> None:
    while True:
        try:
            os.mkdir(lock)
            return
        except FileExistsError:
            try:
                if time.time() - os.stat(lock).st_mtime > ABANDONED_S:
                    os.rmdir(lock)
                    continue
            except OSError:
                continue  # released or broken meanwhile; try again
            if time.monotonic() >= deadline:
                raise Busy(f"pi holds {lock}") from None
            time.sleep(0.02)


@contextmanager
def _one_lock(lock: Path, deadline: float):
    _acquire(lock, deadline)
    stop = threading.Event()

    def keep_fresh() -> None:
        while not stop.wait(TOUCH_S):
            try:
                os.utime(lock)
            except OSError:
                return

    keeper = threading.Thread(target=keep_fresh, daemon=True)
    keeper.start()
    try:
        yield
    finally:
        stop.set()
        keeper.join()
        try:
            os.rmdir(lock)
        except OSError:
            pass


@contextmanager
def locked(wait_s: float | None = None):
    """Hold pi's lock. Re-entrant within a thread.

    Raises Busy when pi holds it past the wait, and OSError when the lock
    cannot be made at all. A thread touches the lock while it is held, as
    proper-lockfile does, so pi never judges a slow refresh abandoned.
    """
    if getattr(_held, "depth", 0):
        _held.depth += 1
        try:
            yield
        finally:
            _held.depth -= 1
        return
    deadline = time.monotonic() + (WAIT_S if wait_s is None else wait_s)
    with ExitStack() as stack:
        for lock in _lock_paths():
            stack.enter_context(_one_lock(lock, deadline))
        _held.depth = 1
        try:
            yield
        finally:
            _held.depth = 0


@contextmanager
def holding(account: str, wait_s: float | None = None):
    """pi's lock when pi holds ``account``, else nothing. Raises Busy.

    A lock that cannot be made is logged and skipped: pi cannot make it
    either, so pi cannot renew or write meanwhile.
    """
    if not account or (login() or {}).get("accountId") != account:
        yield
        return
    with ExitStack() as stack:
        try:
            stack.enter_context(locked(wait_s))
        except OSError as exc:  # Busy is a ValueError, and propagates
            _logger.warning("pi's login lock is unavailable: %s", exc)
        yield


@contextmanager
def switching():
    """pi's lock for the length of a switch. Raises Busy.

    Yields "" with the lock held, or a note when pi is installed but its lock
    cannot be made, in which case the switch leaves pi alone. Held across the
    whole switch, so pi cannot renew between the banking of its latest copy
    and the move to the new account.
    """
    note = ""
    with ExitStack() as stack:
        if installed():
            try:
                stack.enter_context(locked(SWITCH_WAIT_S))
            except OSError as exc:
                note = f"pi did not follow: {exc}"
        yield note


def _read_all() -> dict | None:
    """pi's whole auth file, or None when absent or unreadable."""
    try:
        data = json.loads(auth_path().read_text(encoding="utf-8-sig"))
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) else None


def login() -> dict | None:
    """pi's Codex login, when complete."""
    cred = (_read_all() or {}).get(PROVIDER_KEY)
    if not isinstance(cred, dict) or cred.get("type") != "oauth":
        return None
    if not all(isinstance(cred.get(k), str) and cred[k] for k in ("access", "refresh", "accountId")):
        return None
    return cred


def account_of(blob: str) -> str:
    """The ChatGPT account a Codex auth.json body belongs to, or ""."""
    tokens = codex._tokens(blob) or {}
    account = tokens.get("account_id")
    if isinstance(account, str) and account:
        return account
    ident = codex.identity(blob)
    return ident.account_uuid if ident else ""


def as_blob(base: str, cred: dict) -> str:
    """``base``, a Codex auth.json body, carrying pi's tokens.

    pi keeps no id_token, so the identity claims stay as they were, which is
    right for one account. ``last_refresh`` moves to the access token's issue
    time, because the Codex CLI schedules its own renewal from that field.
    """
    data = json.loads(base)
    tokens = dict(data["tokens"])
    tokens["access_token"] = cred["access"]
    tokens["refresh_token"] = cred["refresh"]
    data["tokens"] = tokens
    claims = codex._decode_jwt_payload(cred["access"]) or {}
    issued = claims.get("iat")
    if isinstance(issued, (int, float)):
        stamp = datetime.fromtimestamp(issued, timezone.utc)
        data["last_refresh"] = stamp.strftime("%Y-%m-%dT%H:%M:%S.%f")[:-3] + "Z"
    return json.dumps(data)


def put(blob: str, *, renewable: bool = True) -> None:
    """Make pi hold ``blob``. Call under ``locked``; raises OSError.

    ``renewable=False`` stops pi from renewing it, for a login the router's
    backend renews. Writes through a symlinked auth.json to its target.
    """
    tokens = codex._tokens(blob) or {}
    expires = codex.access_token_expires_at(blob)
    account = account_of(blob)
    if not (tokens.get("access_token") and tokens.get("refresh_token") and expires and account):
        raise ValueError("Codex login is incomplete")
    data = _read_all()
    if data is None:
        raise ValueError(f"{auth_path()} is unreadable")
    data[PROVIDER_KEY] = {
        "type": "oauth",
        "access": tokens["access_token"],
        "refresh": tokens["refresh_token"],
        "expires": int(expires * 1000) if renewable else NEVER_MS,
        "accountId": account,
    }
    target = Path(os.path.realpath(auth_path()))
    fd, tmp_path = tempfile.mkstemp(dir=str(target.parent), suffix=".tmp")
    try:
        os.write(fd, json.dumps(data, indent=2).encode("utf-8"))
        os.close(fd)
        fd = -1
        if sys.platform != "win32":
            os.chmod(tmp_path, 0o600)
        replace_with_retry(tmp_path, str(target))
    except BaseException:
        if fd >= 0:
            os.close(fd)
        try:
            os.unlink(tmp_path)
        except OSError:
            pass
        raise
