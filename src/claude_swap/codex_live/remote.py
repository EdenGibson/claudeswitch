"""Codex app servers on other machines, reached over ssh.

The devbox stays the only refresh owner. A remote server gets access tokens
through the same auth connection a local one does, and asks back here when a
token expires. Its own auth.json is never written: a second copy of the
refresh token would rotate under the pool and strand it.
"""

from __future__ import annotations

import inspect
import json
import shlex
import socket
import subprocess
import time

from . import rules
from .discovery import Listener, connect_socket

# Runs under the remote's system python3, after the source of rules.py. It
# lists this user's Codex listeners, or relays one socket over stdio after it
# checks the peer, so no credential enters a connection to an impostor.
_MAIN = r'''
import json, re, select, socket, struct, subprocess, sys
HOME = os.path.expanduser('~/.codex')
ENV = re.compile(r'^([A-Z_][A-Z0-9_]*)=(.*)$')

def processes():
    """(pid, args, env, CODEX_HOME) for this user's codex processes."""
    if os.path.isdir('/proc/self'):
        for pid in filter(str.isdecimal, os.listdir('/proc')):
            base = '/proc/' + pid + '/'
            try:
                if os.stat(base).st_uid != os.getuid():
                    continue
                if os.path.basename(os.path.realpath(base + 'exe')).replace(' (deleted)', '') != 'codex':
                    continue
                args = open(base + 'cmdline', 'rb').read().decode().split('\0')
                env = dict(item.split('=', 1) for item in
                           open(base + 'environ', 'rb').read().decode().split('\0') if '=' in item)
                selected = env.get('CODEX_HOME') or os.path.join(env['HOME'], '.codex')
                yield int(pid), args, env, os.path.join(os.path.realpath(base + 'cwd'), selected)
            except (OSError, ValueError, KeyError, UnicodeError):
                continue
        return
    # macOS: no /proc. `ps -x` lists only this user's processes, and `ps -E`
    # appends the environment to the arguments, space-separated.
    ps = lambda *a: subprocess.run(['ps', *a], capture_output=True, text=True).stdout
    for line in ps('-xo', 'pid=,comm=').splitlines():
        pid, _, comm = line.strip().partition(' ')
        if os.path.basename(comm.strip()) != 'codex':
            continue
        words = ps('-E', '-o', 'command=', '-p', pid).split()
        env = dict(m.groups() for m in map(ENV.match, words) if m)
        yield int(pid), words, env, os.path.expanduser(env.get('CODEX_HOME') or HOME)

def listeners():
    rows, unsupported = [], []
    for pid, args, env, selected in processes():
        kind, path = classify(args, env, selected, HOME)
        if kind == 'listen':
            rows.append([pid, path])
        elif kind == 'unsupported':
            unsupported.append(pid)
    print(json.dumps({'listeners': rows, 'unsupported': unsupported}))

def peer(sock):
    """(pid, uid) of the process on the other end."""
    if sys.platform == 'darwin':
        pid = struct.unpack('i', sock.getsockopt(0, 2, 4))[0]  # SOL_LOCAL, LOCAL_PEERPID
        _version, uid = struct.unpack_from('Ii', sock.getsockopt(0, 1, 76))  # LOCAL_PEERCRED
        return pid, uid
    pid, uid, _gid = struct.unpack('3i', sock.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, 12))
    return pid, uid

def relay(path, pid):
    sock = socket.socket(socket.AF_UNIX)
    sock.settimeout(3)
    sock.connect(path)
    if peer(sock) != (int(pid), os.getuid()):
        sys.exit(3)
    sock.settimeout(None)
    while True:
        ready, _, _ = select.select([0, sock], [], [])
        if 0 in ready:
            data = os.read(0, 65536)
            if not data:
                return
            sock.sendall(data)
        if sock in ready:
            data = sock.recv(65536)
            if not data:
                return
            os.write(1, data)

if sys.argv[1] == 'list':
    listeners()
else:
    relay(sys.argv[2], sys.argv[3])
'''
SCRIPT = inspect.getsource(rules) + _MAIN

SSH = ['ssh', '-T', '-o', 'BatchMode=yes', '-o', 'ConnectTimeout=5', '-o', 'LogLevel=ERROR',
       '-o', 'ServerAliveInterval=15', '-o', 'ServerAliveCountMax=3']


def command(host: str, *args: str) -> list[str]:
    # ssh joins the words into one remote shell line, so quote each of them.
    line = ' '.join(shlex.quote(word) for word in ('python3', '-c', SCRIPT, *args))
    return [*SSH, host, '--', line]


def discover_host(host: str) -> tuple[list[Listener], list[str]]:
    result = subprocess.run(command(host, 'list'), capture_output=True, text=True, timeout=15)
    if result.returncode:
        raise OSError(f'{host}: ssh exited {result.returncode}')
    data = json.loads(result.stdout)
    listeners = [Listener(int(pid), str(path), host) for pid, path in data['listeners']]
    return listeners, [f'{host}:{pid}' for pid in data['unsupported']]


class Remotes:
    """The helper's view of each host, refreshed every TTL seconds.

    A failed refresh keeps the last good answer. Losing ssh for a moment, or a
    sleeping laptop, must not close working connections or end the helper:
    a server cut off from its refresh owner loses its login.
    """

    TTL = 10.0

    def __init__(self) -> None:
        self.found: dict[str, tuple[list[Listener], list[str]]] = {}
        self.errors: dict[str, str] = {}
        self.checked: dict[str, float] = {}

    def due(self, host: str) -> bool:
        return time.monotonic() - self.checked.get(host, float('-inf')) > self.TTL

    def refresh(self, host: str) -> None:
        self.checked[host] = time.monotonic()
        try:
            self.found[host] = discover_host(host)
            self.errors.pop(host, None)
        except (OSError, ValueError, KeyError, TypeError, subprocess.SubprocessError) as exc:
            self.errors[host] = f'{host}: Codex discovery failed ({type(exc).__name__})'

    def invalidate(self, host: str) -> None:
        """Rediscover on the next tick, say after a server stopped answering."""
        self.checked.pop(host, None)

    def keep(self, hosts: tuple[str, ...]) -> None:
        for table in (self.found, self.errors, self.checked):
            for host in set(table) - set(hosts):
                del table[host]

    def listeners(self) -> list[Listener]:
        return [listener for found, _ in self.found.values() for listener in found]

    def unsupported(self) -> list[str]:
        return [key for _, skipped in self.found.values() for key in skipped]


def open_listener(listener: Listener) -> tuple[socket.socket, subprocess.Popen | None]:
    """A connected socket to the server, plus the ssh relay behind it, if any."""
    if not listener.host:
        return connect_socket(listener), None
    ours, theirs = socket.socketpair()
    try:
        proc = subprocess.Popen(command(listener.host, 'relay', listener.path, str(listener.pid)),
                                stdin=theirs, stdout=theirs, stderr=subprocess.DEVNULL)
    except BaseException:
        ours.close()
        raise
    finally:
        theirs.close()
    ours.setblocking(False)
    return ours, proc
