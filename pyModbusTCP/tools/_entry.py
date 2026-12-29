"""Entry points of the command line tools (console scripts of pyModbusTCP-cli and "python -m pyModbusTCP.tools").

A tool module is only imported when it is run: the serial tools (the gateways, mbtcp-rtu-scan) import pyserial, an
optional dependency, so a missing pyserial must only affect them, and with a clear message (mbtcp-client only imports it
with --serial).
"""

import importlib
import sys
from collections.abc import Callable

# command name -> module of pyModbusTCP.tools
COMMANDS: dict[str, str] = {
    'server': 'server',
    'client': 'client',
    'tcp2rtu': 'tcp_to_rtu_gw',
    'rtu2tcp': 'rtu_to_tcp_gw',
    'rtu-scan': 'rtu_scan',
}


def run_tool(module_name: str, argv: list[str] | None = None) -> int:
    """Import a tool module and run its main(), return the exit status (2 if pyserial is missing)."""
    try:
        module = importlib.import_module('pyModbusTCP.tools.' + module_name)
    except ModuleNotFoundError as e:
        if e.name != 'serial':
            raise
        print(f'error: {e}', file=sys.stderr)
        return 2
    main: Callable[[list[str] | None], int] = module.main
    return main(argv)


def run_server() -> int:
    """Console script mbtcp-server."""
    return run_tool('server')


def run_client() -> int:
    """Console script mbtcp-client."""
    return run_tool('client')


def run_tcp2rtu() -> int:
    """Console script mbtcp-tcp2rtu."""
    return run_tool('tcp_to_rtu_gw')


def run_rtu2tcp() -> int:
    """Console script mbtcp-rtu2tcp."""
    return run_tool('rtu_to_tcp_gw')


def run_rtu_scan() -> int:
    """Console script mbtcp-rtu-scan."""
    return run_tool('rtu_scan')


def main(argv: list[str] | None = None) -> int:
    """python -m pyModbusTCP.tools COMMAND [ARGS...]"""
    args = sys.argv[1:] if argv is None else argv
    commands = ','.join(COMMANDS)
    usage = f'usage: python -m pyModbusTCP.tools [-h] [-v] {{{commands}}} [ARGS...]'
    # like argparse: the help asked for goes to stdout (status 0), a usage error to stderr (status 2)
    if not args:
        print(usage, file=sys.stderr)
        print('error: a command is required', file=sys.stderr)
        return 2
    if args[0] in ('-h', '--help'):
        print(usage)
        print('\nRun a pyModbusTCP command line tool, "COMMAND --help" for its options.')
        print('\noptions:\n  -h, --help     show this help message and exit'
              '\n  -v, --version  show the version of pyModbusTCP and exit')
        return 0
    if args[0] in ('-v', '--version'):
        # imported here: the dispatcher stays light (a tool module is only imported when it is run)
        from ._common import version_text
        print(version_text('python -m pyModbusTCP.tools'))
        return 0
    if args[0] not in COMMANDS:
        print(usage, file=sys.stderr)
        print(f'error: unknown command {args[0]!r}', file=sys.stderr)
        return 2
    return run_tool(COMMANDS[args[0]], args[1:])
