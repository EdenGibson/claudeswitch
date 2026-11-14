"""Supervised auth helper. Its connections outlive the switch command."""

from __future__ import annotations

import asyncio
import json
import time

from claude_swap import paths
from claude_swap.locking import FileLock
from claude_swap.settings import atomic_write_json

from . import live_hosts, state_dir
from .credentials import CredentialSource
from .discovery import discover
from .remote import Remotes
from .rpc import AuthClient


async def watch() -> None:
    source = CredentialSource()
    clients: dict[str, AuthClient] = {}
    # A remote server that failed to connect waits this long before the next
    # ssh relay, so a dead pid in the discovery cache cannot spawn one per tick.
    retry_at: dict[str, float] = {}
    remotes = Remotes()
    refreshing: dict[str, asyncio.Task] = {}
    state = state_dir()
    last_request = None
    try:
        while (state / 'request.json').exists():
            request = json.loads((state / 'request.json').read_text())
            hosts = live_hosts()
            remotes.keep(hosts)
            for host in hosts:
                if host in refreshing or not remotes.due(host):
                    continue
                task = refreshing[host] = asyncio.create_task(asyncio.to_thread(remotes.refresh, host))
                task.add_done_callback(lambda _t, host=host: refreshing.pop(host, None))
                if host not in remotes.found and host not in remotes.errors:
                    await task  # The first answer belongs in the first report.
            local, unsupported = await asyncio.to_thread(discover, paths.get_codex_home())
            listeners = local + remotes.listeners()
            wanted = {listener.key for listener in listeners}
            for key in list(clients):
                if key not in wanted:
                    await clients.pop(key).close()
            try:
                credential = await asyncio.to_thread(source.read)
                error = None
            except (OSError, ValueError) as exc:
                credential, error = None, str(exc)

            async def update(listener):
                row = {'pid': listener.pid, 'status': 'failed'}
                if listener.host:
                    row['host'] = listener.host
                if error:
                    row['error'] = error
                    return row
                client = clients.get(listener.key)
                if client and client.listener != listener:
                    await clients.pop(listener.key).close()
                    client = None
                if client is None:
                    if time.monotonic() < retry_at.get(listener.key, 0):
                        row['error'] = 'not reachable; retrying'
                        return row
                    client = clients[listener.key] = AuthClient(listener, source)
                try:
                    await client.apply(credential, verify=request['id'] != last_request)
                    row.update(status='updated', email=credential.email)
                    retry_at.pop(listener.key, None)
                except Exception as exc:
                    # Never persist server error bodies or token-bearing frames.
                    row['error'] = type(exc).__name__ + ': auth update was not confirmed'
                    await clients.pop(listener.key).close()
                    if listener.host:
                        retry_at[listener.key] = time.monotonic() + Remotes.TTL
                        remotes.invalidate(listener.host)
                return row

            rows = await asyncio.gather(*(update(listener) for listener in listeners))
            atomic_write_json(state / 'status.json', {
                'requestId': request['id'], 'checkedAt': time.time(),
                'accountId': credential.account_id if credential else None,
                'servers': rows, 'unsupported': unsupported + remotes.unsupported(),
                'error': error, 'remoteErrors': list(remotes.errors.values()),
            })
            last_request = request['id']
            if not listeners and not refreshing and not remotes.errors:
                return  # No external-auth clients remain to serve.
            await asyncio.sleep(1)
    finally:
        for task in refreshing.values():
            task.cancel()
        await asyncio.gather(*(client.close() for client in clients.values()), return_exceptions=True)


def main() -> None:
    # Also excludes an accidental manual launch beside the supervised service.
    lock = FileLock(state_dir() / 'daemon.lock', timeout=0)
    if not lock.acquire():
        return
    try:
        asyncio.run(watch())
    finally:
        lock.release()


if __name__ == '__main__':
    main()
