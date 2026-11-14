"""Which Codex processes a live swap can reach.

Remote hosts run this module's source too, inside remote.SCRIPT, so it uses
the standard library only and imports nothing from this package.
"""

import os
import stat

# A process given one of these owns its own credential. Leave it alone.
API_KEY_ENV = ('OPENAI_API_KEY', 'CODEX_API_KEY', 'CODEX_ACCESS_TOKEN')
# One-shot subcommands hold no lasting login.
ONESHOT = {'exec', 'e', 'login', 'logout', 'features', 'mcp', 'mcp-server', 'help',
           'completion', 'debug', 'sandbox', 'apply', 'review', 'cloud', 'app',
           'archive', 'unarchive', 'delete'}
INFO_FLAGS = {'--help', '--version'}


def classify(args, env, selected, home):
    """('listen', socket path), ('unsupported', '') or ('skip', '') for one codex process.

    selected is the process's absolute CODEX_HOME. Remote TUIs are clients,
    not servers, so they are skipped like other homes and API-key processes.
    """
    if any(env.get(key) for key in API_KEY_ENV):
        return 'skip', ''
    if os.path.realpath(selected) != os.path.realpath(home):
        return 'skip', ''
    if '--remote' in args or any(arg.startswith('--remote=') for arg in args):
        return 'skip', ''
    if 'app-server' not in args:
        if ONESHOT.intersection(args[1:]) or INFO_FLAGS.intersection(args):
            return 'skip', ''
        return 'unsupported', ''
    endpoint = next((arg.split('=', 1)[1] for arg in args if arg.startswith('--listen=')), '')
    if '--listen' in args and args.index('--listen') + 1 < len(args):
        endpoint = args[args.index('--listen') + 1]
    if endpoint == 'unix://':
        # The managed daemon names no path. Codex links its control socket
        # here, and every `--remote` TUI dials this link.
        endpoint = 'unix://' + os.path.realpath(
            os.path.join(selected, 'app-server-control', 'app-server-control.sock'))
    if not endpoint.startswith('unix:///'):
        return 'unsupported', ''
    path = endpoint[len('unix://'):]
    try:
        info = os.stat(path)
    except OSError:
        # A server whose socket is gone still holds the old login. Say so.
        return 'unsupported', ''
    if not stat.S_ISSOCK(info.st_mode) or info.st_uid != os.getuid():
        return 'unsupported', ''
    return 'listen', path
