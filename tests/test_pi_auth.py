"""pi keeps a copy of the live Codex login and follows it.

pi stores its ChatGPT login under ``openai-codex`` in its own auth.json and
renews the token itself. OpenAI retires a refresh token once it is used, so
every holder of one login must hand each renewal to the others, and no two of
them may renew at once.
"""

from __future__ import annotations

import json
import os
import sys
import time
from pathlib import Path
from unittest.mock import patch

import pytest

from claude_swap import paths, pi_auth
from claude_swap.codex_store import CodexAccountStore
from claude_swap.exceptions import ConfigError
from claude_swap.oauth import RefreshOutcome
from claude_swap.providers import codex
from tests.providers.conftest import make_codex_auth

A = ("a@example.com", "acc-a")
B = ("b@example.com", "acc-b")
C = ("c@example.com", "acc-c")
LONG = 900000  # a later grant than the default 864000s one


def _blob(who, refresh: str, expires_in: int = 864000) -> str:
    return make_codex_auth(
        email=who[0], account_id=who[1], refresh_token=refresh,
        access_expires_in=expires_in,
    )


def _pi_cred(blob: str) -> dict:
    tokens = json.loads(blob)["tokens"]
    return {
        "type": "oauth",
        "access": tokens["access_token"],
        "refresh": tokens["refresh_token"],
        "expires": int(codex.access_token_expires_at(blob) * 1000),
        "accountId": tokens["account_id"],
    }


def _pi_file(home: Path) -> Path:
    return home / ".pi" / "agent" / "auth.json"


def _write_pi(home: Path, data: dict) -> None:
    path = _pi_file(home)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, indent=2))


def _read_pi(home: Path) -> dict:
    return json.loads(_pi_file(home).read_text())


def _pi_refresh(home: Path) -> str:
    return _read_pi(home)["openai-codex"]["refresh"]


def _live_refresh(store: CodexAccountStore) -> str:
    return json.loads(store.read_live())["tokens"]["refresh_token"]


def _slot_refresh(store: CodexAccountStore, slot: str, email: str) -> str:
    return json.loads(store.read_credential(slot, email))["tokens"]["refresh_token"]


def _no_refresh(calls: list):
    return lambda *a, **k: calls.append(a) or RefreshOutcome(None, "invalid_grant")


@pytest.fixture
def store(temp_home: Path) -> CodexAccountStore:
    return CodexAccountStore()


@pytest.fixture(autouse=True)
def _no_live_servers(monkeypatch):
    monkeypatch.setattr("claude_swap.codex_live.sync_live", lambda: {
        "updated": 0, "failed": [], "unsupported": [], "warnings": []})


@pytest.fixture
def pool(temp_home):
    """Codex accounts A in slot 2 (live) and B in slot 3, in the main pool."""
    from claude_swap.switcher import ClaudeAccountSwitcher

    root = paths.get_backup_root()
    root.mkdir(parents=True, exist_ok=True)
    (root / "sequence.json").write_text(json.dumps({
        "activeAccountNumber": 1,
        "activeProviderAccounts": {"codex": "2"},
        "sequence": [1, 2, 3],
        "accounts": {
            "1": {"email": "claude@example.com", "uuid": "u-1",
                  "organizationUuid": "", "organizationName": ""},
            "2": {"email": A[0], "uuid": A[1], "organizationUuid": "",
                  "organizationName": "", "provider": "codex"},
            "3": {"email": B[0], "uuid": B[1], "organizationUuid": "",
                  "organizationName": "", "provider": "codex"},
        },
    }))
    store = CodexAccountStore()
    store.write_credential("2", A[0], _blob(A, "ra-1"))
    store.write_credential("3", B[0], _blob(B, "rb-1"))
    store.write_live(_blob(A, "ra-1"))
    return ClaudeAccountSwitcher()


def _poll(switcher, slot: str, email: str, refresh):
    """One usage fetch for a Codex slot. Returns (record, refresh tokens used)."""
    store = CodexAccountStore()
    creds = store.read_live() if slot == "2" else store.read_credential(slot, email)
    seen = []

    def fake_usage(blob):
        seen.append(json.loads(blob)["tokens"]["refresh_token"])
        return {"seven_day": {"pct": 1.0}}

    with patch.object(codex, "try_refresh", refresh), \
            patch.object(codex, "fetch_usage", fake_usage):
        record = switcher._fetch_provider_usage("codex", slot, email, creds)
    return record, seen


class TestASwitchMovesPi:
    def test_pi_moves_to_the_new_account(self, pool, temp_home):
        _write_pi(temp_home, {
            "openai-codex": _pi_cred(_blob(A, "ra-1")),
            "anthropic": {"type": "api_key", "key": "sk-keep"},
        })

        result = pool.switch_to("3", json_output=True)

        pi = _read_pi(temp_home)
        assert pi["openai-codex"]["accountId"] == B[1]
        assert pi["openai-codex"]["refresh"] == "rb-1"
        assert pi["anthropic"] == {"type": "api_key", "key": "sk-keep"}
        assert result["warnings"] == []

    def test_pis_renewal_is_banked_before_pi_moves(self, pool, temp_home, store):
        """The hand-back: without it, a later switch back restores a spent token."""
        _write_pi(temp_home, {"openai-codex": _pi_cred(_blob(A, "ra-2", LONG))})

        pool.switch_to("3", json_output=True)

        assert _slot_refresh(store, "2", A[0]) == "ra-2"
        pool.switch_to("2", json_output=True)
        assert _pi_refresh(temp_home) == "ra-2"
        assert _live_refresh(store) == "ra-2"

    def test_pi_cannot_renew_during_the_switch(self, pool, temp_home, store, monkeypatch):
        _write_pi(temp_home, {"openai-codex": _pi_cred(_blob(A, "ra-1"))})
        lock = _pi_file(temp_home).with_name("auth.json.lock")
        held = []
        real_write = CodexAccountStore.write_live

        def write_live(self, blob):
            held.append(lock.is_dir())
            real_write(self, blob)

        monkeypatch.setattr(CodexAccountStore, "write_live", write_live)

        pool.switch_to("3", json_output=True)

        assert held and all(held)
        assert not lock.exists()

    def test_a_busy_pi_stops_the_switch_before_anything_moves(
        self, pool, temp_home, store, monkeypatch
    ):
        """A half switch would leave pi on a login nobody else keeps current."""
        monkeypatch.setattr(pi_auth, "SWITCH_WAIT_S", 0.1)
        _write_pi(temp_home, {"openai-codex": _pi_cred(_blob(A, "ra-1"))})
        _pi_file(temp_home).with_name("auth.json.lock").mkdir()

        with pytest.raises(ConfigError, match="retry the switch"):
            pool.switch_to("3", json_output=True)

        assert _live_refresh(store) == "ra-1"
        assert _pi_refresh(temp_home) == "ra-1"

    def test_a_pi_login_to_another_account_is_left_alone(self, pool, temp_home):
        other = _pi_cred(_blob(C, "rc-1"))
        _write_pi(temp_home, {"openai-codex": other})

        pool.switch_to("3", json_output=True)

        assert _read_pi(temp_home)["openai-codex"] == other

    def test_pi_without_a_codex_login_gets_none(self, pool, temp_home):
        _write_pi(temp_home, {"anthropic": {"type": "api_key", "key": "sk-keep"}})

        pool.switch_to("3", json_output=True)

        assert "openai-codex" not in _read_pi(temp_home)

    def test_no_pi_install_means_no_pi_file(self, pool, temp_home):
        pool.switch_to("3", json_output=True)

        assert not _pi_file(temp_home).exists()

    def test_pi_agent_dir_override_is_honoured(self, pool, temp_home, monkeypatch):
        agent = temp_home / "elsewhere"
        agent.mkdir()
        (agent / "auth.json").write_text(
            json.dumps({"openai-codex": _pi_cred(_blob(A, "ra-1"))}))
        monkeypatch.setenv("PI_CODING_AGENT_DIR", str(agent))

        pool.switch_to("3", json_output=True)

        assert json.loads((agent / "auth.json").read_text())["openai-codex"]["refresh"] == "rb-1"

    @pytest.mark.skipif(sys.platform == "win32", reason="POSIX modes only")
    def test_the_rewritten_file_is_owner_only(self, pool, temp_home):
        _write_pi(temp_home, {"openai-codex": _pi_cred(_blob(A, "ra-1"))})

        pool.switch_to("3", json_output=True)

        assert _pi_file(temp_home).stat().st_mode & 0o777 == 0o600

    def test_the_store_switch_moves_pi_too(self, store, temp_home):
        store.ensure_dirs()
        store._write_sequence({"accounts": {
            "1": {"email": A[0], "accountId": A[1]},
            "2": {"email": B[0], "accountId": B[1]},
        }, "activeAccountNumber": 1})
        store.write_credential("1", A[0], _blob(A, "ra-1"))
        store.write_credential("2", B[0], _blob(B, "rb-1"))
        store.write_live(_blob(A, "ra-1"))
        _write_pi(temp_home, {"openai-codex": _pi_cred(_blob(A, "ra-2", LONG))})

        store.switch("2")

        assert _slot_refresh(store, "1", A[0]) == "ra-2"
        assert _pi_refresh(temp_home) == "rb-1"


class TestAPollKeepsEveryCopyCurrent:
    def test_pis_renewal_is_used_instead_of_a_second(self, pool, temp_home, store):
        store.write_credential("2", A[0], _blob(A, "ra-1", expires_in=-60))
        store.write_live(_blob(A, "ra-1", expires_in=-60))
        _write_pi(temp_home, {"openai-codex": _pi_cred(_blob(A, "ra-2"))})
        calls = []

        record, seen = _poll(pool, "2", A[0], _no_refresh(calls))

        assert calls == []
        assert record.usage is not None
        assert seen == ["ra-2"]
        # The Codex CLI reads the file, so the file must hold the renewal too.
        assert _live_refresh(store) == "ra-2"

    def test_a_codex_cli_renewal_reaches_pi(self, pool, temp_home, store):
        _write_pi(temp_home, {"openai-codex": _pi_cred(_blob(A, "ra-1"))})
        # The Codex CLI writes its file itself, without cswap.
        store.live_path().write_text(_blob(A, "ra-2", LONG))

        _poll(pool, "2", A[0], _no_refresh([]))

        assert _pi_refresh(temp_home) == "ra-2"
        assert _slot_refresh(store, "2", A[0]) == "ra-2"

    def test_an_older_copy_never_lands_on_a_newer_one(self, pool, temp_home, store):
        """Slot expired, pi a little behind, live newest: all must end on live's."""
        store.write_credential("2", A[0], _blob(A, "ra-0", expires_in=-60))
        _write_pi(temp_home, {"openai-codex": _pi_cred(_blob(A, "ra-1"))})
        store.live_path().write_text(_blob(A, "ra-2", LONG))
        info = (2, A[0], "", "", False, store.read_credential("2", A[0]), "")
        calls = []

        with patch.object(codex, "try_refresh", _no_refresh(calls)), \
                patch.object(codex, "fetch_usage", lambda _b: {"seven_day": {"pct": 1.0}}):
            pool._fetch_account_usage(info)

        assert calls == []
        assert _live_refresh(store) == "ra-2"
        assert _pi_refresh(temp_home) == "ra-2"
        assert _slot_refresh(store, "2", A[0]) == "ra-2"

    def test_cswaps_renewal_reaches_pi_under_pis_lock(self, pool, temp_home, store):
        expired = _blob(A, "ra-1", expires_in=-60)
        store.write_credential("2", A[0], expired)
        store.write_live(expired)
        _write_pi(temp_home, {"openai-codex": _pi_cred(expired)})
        lock = _pi_file(temp_home).with_name("auth.json.lock")
        held = []

        def refresh(blob, *_a, **_k):
            held.append(lock.is_dir())
            return RefreshOutcome(_blob(A, "ra-2"), None)

        record, seen = _poll(pool, "2", A[0], refresh)

        assert held == [True]
        assert seen == ["ra-2"]
        assert _pi_refresh(temp_home) == "ra-2"
        assert _live_refresh(store) == "ra-2"
        assert not lock.exists()

    def test_pi_on_an_account_that_is_not_live_gets_its_renewal(
        self, pool, temp_home, store
    ):
        """pi logged in to slot 3's account itself; live is slot 2."""
        expired = _blob(B, "rb-1", expires_in=-60)
        store.write_credential("3", B[0], expired)
        _write_pi(temp_home, {"openai-codex": _pi_cred(expired)})

        _poll(pool, "3", B[0], lambda *a, **k: RefreshOutcome(_blob(B, "rb-2"), None))

        assert _pi_refresh(temp_home) == "rb-2"
        assert _live_refresh(store) == "ra-1"

    def test_a_busy_pi_skips_the_poll(self, pool, temp_home, store, monkeypatch):
        monkeypatch.setattr(pi_auth, "WAIT_S", 0.1)
        store.write_live(_blob(A, "ra-1", expires_in=-60))
        _write_pi(temp_home, {"openai-codex": _pi_cred(_blob(A, "ra-1", expires_in=-60))})
        _pi_file(temp_home).with_name("auth.json.lock").mkdir()
        calls = []

        record, _seen = _poll(pool, "2", A[0], _no_refresh(calls))

        assert calls == []
        assert record.error == "transient"

    @pytest.mark.skipif(sys.platform == "win32" or os.geteuid() == 0,
                        reason="POSIX permissions")
    def test_a_lock_that_cannot_be_made_does_not_break_the_poll(
        self, pool, temp_home, store
    ):
        """pi cannot make that lock either, so it cannot renew meanwhile."""
        expired = _blob(A, "ra-1", expires_in=-60)
        store.write_credential("2", A[0], expired)
        store.write_live(expired)
        _write_pi(temp_home, {"openai-codex": _pi_cred(expired)})
        agent = _pi_file(temp_home).parent
        agent.chmod(0o500)
        try:
            record, seen = _poll(
                pool, "2", A[0], lambda *a, **k: RefreshOutcome(_blob(A, "ra-2"), None))
        finally:
            agent.chmod(0o700)

        assert seen == ["ra-2"]
        assert record.usage is not None

    def test_the_store_poll_uses_pis_renewal_too(self, store, temp_home):
        store.ensure_dirs()
        store._write_sequence({"accounts": {"1": {"email": A[0], "accountId": A[1]}},
                               "activeAccountNumber": 1})
        store.write_credential("1", A[0], _blob(A, "ra-1", expires_in=-60))
        store.write_live(_blob(A, "ra-1", expires_in=-60))
        _write_pi(temp_home, {"openai-codex": _pi_cred(_blob(A, "ra-2"))})
        calls = []

        with patch.object(codex, "try_refresh", _no_refresh(calls)), \
                patch.object(codex, "fetch_usage", lambda _b: {"seven_day": {"pct": 1.0}}):
            store.collect_usage(force=True)

        assert calls == []
        assert _live_refresh(store) == "ra-2"


class TestTheRouterRenewsItsOwnAccount:
    """CLIProxyAPI renews the account it serves every 15 minutes. A second
    renewer would spend the token the backend still holds."""

    @pytest.fixture
    def served(self, pool, temp_home, store):
        from claude_swap.router import cliproxy
        from claude_swap.router.mode import RouterMode, write_mode

        write_mode(RouterMode(provider="codex", slot="2", pinned=False))
        cliproxy.auth_dir().mkdir(parents=True, exist_ok=True)
        (cliproxy.auth_dir() / "codex.json").write_text(json.dumps({
            "type": cliproxy.AUTH_TYPE, "account_id": A[1]}))
        return pool

    def test_pi_gets_the_token_but_never_renews_it(self, served, temp_home, store):
        _write_pi(temp_home, {"openai-codex": _pi_cred(_blob(A, "ra-1"))})
        store.write_live(_blob(A, "ra-2", LONG))

        with patch("claude_swap.router.switching.sync_back", lambda *a, **k: ""):
            _poll(served, "2", A[0], _no_refresh([]))

        cred = _read_pi(temp_home)["openai-codex"]
        assert cred["refresh"] == "ra-2"
        assert cred["expires"] == pi_auth.NEVER_MS

    def test_pi_renews_again_once_the_router_lets_go(self, served, temp_home, store):
        from claude_swap.router.mode import RouterMode, write_mode

        cred = _pi_cred(_blob(A, "ra-1"))
        _write_pi(temp_home, {"openai-codex": {**cred, "expires": pi_auth.NEVER_MS}})
        write_mode(RouterMode(provider="claude", slot=None, pinned=False))

        _poll(served, "2", A[0], _no_refresh([]))

        assert _read_pi(temp_home)["openai-codex"]["expires"] == cred["expires"]


class TestTheLiveServerRefreshTakesTurnsWithPi:
    @pytest.fixture(autouse=True)
    def _registry(self, pool):
        return pool

    def test_a_renewal_pi_made_is_served_without_a_second(self, store, temp_home):
        from claude_swap.codex_live.credentials import CredentialSource

        store.write_live(_blob(A, "ra-1", expires_in=-60))
        _write_pi(temp_home, {"openai-codex": _pi_cred(_blob(A, "ra-2"))})
        calls = []

        with patch.object(codex, "try_refresh", _no_refresh(calls)):
            served = CredentialSource().read()

        assert calls == []
        assert served.access_token == _pi_cred(_blob(A, "ra-2"))["access"]
        assert _live_refresh(store) == "ra-2"

    def test_its_own_renewal_reaches_pi(self, store, temp_home):
        from claude_swap.codex_live.credentials import CredentialSource

        expired = _blob(A, "ra-1", expires_in=-60)
        store.write_live(expired)
        _write_pi(temp_home, {"openai-codex": _pi_cred(expired)})

        with patch.object(codex, "try_refresh",
                          lambda *a, **k: RefreshOutcome(_blob(A, "ra-2"), None)):
            CredentialSource().read()

        assert _pi_refresh(temp_home) == "ra-2"


class TestPisLock:
    def _lock(self, home: Path) -> Path:
        return _pi_file(home).with_name("auth.json.lock")

    def test_an_abandoned_lock_is_broken(self, temp_home):
        _write_pi(temp_home, {})
        lock = self._lock(temp_home)
        lock.mkdir()
        old = time.time() - 60
        os.utime(lock, (old, old))

        with pi_auth.locked():
            pass

        assert not lock.exists()

    def test_a_lock_pi_still_holds_is_not_broken(self, temp_home, monkeypatch):
        """pi's async lock is touched only every 15 seconds while held."""
        monkeypatch.setattr(pi_auth, "WAIT_S", 0.1)
        _write_pi(temp_home, {})
        lock = self._lock(temp_home)
        lock.mkdir()
        recent = time.time() - 15
        os.utime(lock, (recent, recent))

        with pytest.raises(pi_auth.Busy), pi_auth.locked():
            pass

        assert lock.exists()

    def test_a_held_lock_is_kept_fresh(self, temp_home, monkeypatch):
        """pi's sync lock breaks a lock untouched for 10 seconds."""
        monkeypatch.setattr(pi_auth, "TOUCH_S", 0.02)
        _write_pi(temp_home, {})
        lock = self._lock(temp_home)

        with pi_auth.locked():
            old = time.time() - 60
            os.utime(lock, (old, old))
            time.sleep(0.2)
            assert time.time() - lock.stat().st_mtime < 5

    @pytest.mark.skipif(sys.platform == "win32", reason="symlinks")
    def test_a_symlinked_auth_file_is_locked_at_both_paths(self, temp_home, monkeypatch):
        """pi 0.x locks the path as given, pi 1.x the resolved one."""
        monkeypatch.setattr(pi_auth, "WAIT_S", 0.1)
        target = temp_home / "dotfiles" / "pi-auth.json"
        target.parent.mkdir(parents=True)
        target.write_text("{}")
        _pi_file(temp_home).parent.mkdir(parents=True)
        _pi_file(temp_home).symlink_to(target)

        for held_by_pi in (target.with_name("pi-auth.json.lock"), self._lock(temp_home)):
            held_by_pi.mkdir()
            with pytest.raises(pi_auth.Busy), pi_auth.locked():
                pass
            held_by_pi.rmdir()

        with pi_auth.locked():
            assert target.with_name("pi-auth.json.lock").is_dir()
            assert self._lock(temp_home).is_dir()

    @pytest.mark.skipif(sys.platform == "win32", reason="symlinks")
    def test_a_symlinked_agent_dir_has_one_lock(self, temp_home, monkeypatch):
        """Both pi versions land in the one directory the link resolves to."""
        monkeypatch.setattr(pi_auth, "WAIT_S", 0.1)
        real = temp_home / "dotfiles" / "pi-agent"
        real.mkdir(parents=True)
        (real / "auth.json").write_text("{}")
        (temp_home / ".pi").mkdir()
        (temp_home / ".pi" / "agent").symlink_to(real)

        with pi_auth.locked():
            assert (real / "auth.json.lock").is_dir()
        (real / "auth.json.lock").mkdir()
        with pytest.raises(pi_auth.Busy), pi_auth.locked():
            pass

    @pytest.mark.skipif(sys.platform == "win32", reason="symlinks")
    def test_a_symlinked_auth_file_stays_a_symlink(self, temp_home):
        target = temp_home / "dotfiles" / "pi-auth.json"
        target.parent.mkdir(parents=True)
        target.write_text(json.dumps({"openai-codex": _pi_cred(_blob(A, "ra-1"))}))
        _pi_file(temp_home).parent.mkdir(parents=True)
        _pi_file(temp_home).symlink_to(target)

        with pi_auth.locked():
            pi_auth.put(_blob(A, "ra-2"))

        assert _pi_file(temp_home).is_symlink()
        assert json.loads(target.read_text())["openai-codex"]["refresh"] == "ra-2"
