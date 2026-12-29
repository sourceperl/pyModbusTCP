"""
mbtcp-server: a Modbus/TCP server
=================================

Run it as "mbtcp-server" (pyModbusTCP-cli package) or "python -m pyModbusTCP.tools server".

A Modbus/TCP server with the default data store of pyModbusTCP (65536 coils, discrete inputs, holding registers
and input registers, all set to 0 at startup). Useful to test a Modbus client, a SCADA, a gateway...

SECURITY
--------
Modbus/TCP has no authentication: any client that can reach the server can read and write its data.
- The server listens on localhost by default. Use -H with the address of the network interface that needs it
  (or 0.0.0.0 for every IPv4 interface, only if every network of the host is trusted). With -6, -H :: is every
  IPv6 interface only, on every system: add --dual-stack to also accept the IPv4 clients.
- -A/--allow (repeatable) restricts the clients to some IP addresses or networks.
- --read-only refuses every write request (functions 0x05, 0x06, 0x0F, 0x10, 0x15, 0x16 and 0x17).
- --max-connections-per-host (default 16) keeps a single client host from taking every connection of
  --max-connections (default 128). An IPv6 client host is a /64 network (--ipv6-host-prefix). With
  --max-connections reached, a new client takes the place of the most idle session (one that never sent a
  request first), never of a session processing a request; --no-evict-idle refuses it instead.
- The default port is 502, the standard Modbus/TCP port. On Linux, a port below 1024 needs a privilege: never run
  this command as root (or with sudo) to listen on it. Use a free port (-p 5020), or give the CAP_NET_BIND_SERVICE
  capability to the Python interpreter of a dedicated virtual environment (see the pyModbusTCP examples README).

USAGE
-----
$ mbtcp-server                                       # localhost, port 502 (Linux: the capability, see above)
$ mbtcp-server -p 5020                               # a port that needs no privilege
$ mbtcp-server -p 0                                  # a free port chosen by the system (see "Listening on" in the log)
$ mbtcp-server -H 192.168.1.10 -A 192.168.1.0/24 --read-only --log-changes

EXIT STATUS
-----------
0 normal stop (Ctrl-C or SIGTERM), 2 invalid parameter, or the server can't listen (port already in use, port 502
without the privilege...).
"""

import argparse
import logging
import sys
import threading
from typing import Any

from ..constants import MODBUS_PORT
from ..server import ChangeEvent, MemoryStore, ModbusServer, Space, WrittenRange
from ._common import (
    DUAL_STACK_HELP,
    PORT_502_HELP,
    add_ipv6_host_prefix_arg,
    add_log_args,
    add_version_arg,
    check_listen_args,
    idle_timeout,
    ip_or_network,
    listen_port,
    positive_int,
    setup_logging,
    stop_on_sigterm,
)

logger = logging.getLogger('mbtcp-server')

# the standard Modbus/TCP port, like the clients (mbtcp-client): a clear message without the privilege of Linux
DEFAULT_PORT = MODBUS_PORT


# --log-changes: the changes of a range of more values than this are logged on one line (a write of 1968 coils would be
# 1968 lines), all of them
LOG_CHANGES_DETAIL_MAX = 8
_LOGGED_SPACES = {Space.COILS: 'Coil', Space.HOLDING_REGISTERS: 'Holding register'}


def _changes_text(written: WrittenRange) -> str:
    """Every change of a range, the neighbours with the same values together: '@0..9: False -> True, @12: ...'."""
    # [first address, last address, old value, new value]
    groups: list[list[Any]] = []
    for address, (old, new) in enumerate(zip(written.old, written.new, strict=True), written.address):
        if old == new:
            continue
        if groups and groups[-1][1:] == [address - 1, old, new]:
            groups[-1][1] = address
        else:
            groups.append([address, address, old, new])
    return ', '.join(f'@{first}: {old} -> {new}' if first == last else f'@{first}..{last}: {old} -> {new}'
                     for first, last, old, new in groups)


def log_changes(event: ChangeEvent) -> None:
    """Change listener: log the coils and holding registers changed by a client request, all of them.

    One line per changed value of a small range, one line for a range of more than LOG_CHANGES_DETAIL_MAX values.
    """
    assert event.ctx is not None
    client = event.ctx.client.address
    for written in event.writes:
        kind = _LOGGED_SPACES.get(written.space)
        if kind is None:
            continue
        if len(written.new) > LOG_CHANGES_DETAIL_MAX:
            logger.info('%ss @%d..%d: %d written, %d changed (from %s) %s', kind, written.address,
                        written.address + len(written.new) - 1, len(written.new), written.count_changed(), client,
                        _changes_text(written))
            continue
        for offset, (old, new) in enumerate(zip(written.old, written.new, strict=True)):
            if old != new:
                logger.info('%s @%d: %s -> %s (from %s)', kind, written.address + offset, old, new, client)


class ChangeLogger:
    """--log-changes: log every change of the clients, in the order of the writes, without losing any.

    Two listeners on each event. A threaded one logs it: the store gives it the events in the order of the writes. A
    synchronous one, in the thread of the client, waits for an event to be logged before the response is sent. So a
    client can't write faster than the log: the queue of the store holds one event per client session at most, its
    limits (over them, the events are dropped) are useless and removed.
    """

    def __init__(self, store: MemoryStore) -> None:
        self._store = store
        # one release per event logged, one acquire per event committed: whatever the event that a client waits for,
        # the events not logged are never more than the clients that wait
        self._logged = threading.Semaphore(0)
        store.notify_queue_size = store.notify_queue_values = sys.maxsize
        store.subscribe(self._log, threaded=True)
        store.subscribe(self._wait_logged)

    def _log(self, event: ChangeEvent) -> None:
        try:
            log_changes(event)
        finally:
            self._logged.release()

    def _wait_logged(self, _event: ChangeEvent) -> None:
        self._logged.acquire()

    def join(self) -> None:
        """Wait for the last events (when the server stops, the requests in progress may have written)."""
        self._store.join_notifications()


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog='mbtcp-server', description='Modbus/TCP server',
                                     epilog='Port 502 without root: ' + PORT_502_HELP)
    parser.add_argument('-H', '--host', default='localhost',
                        help='listen address (default: localhost), 0.0.0.0 for every IPv4 interface')
    parser.add_argument('-p', '--port', type=listen_port, default=DEFAULT_PORT,
                        help=f'TCP port, 0 for a free port chosen by the system, given by the "Listening on" log '
                             f'(default: {DEFAULT_PORT})')
    parser.add_argument('-6', '--ipv6', action='store_true', help='use IPv6 (like -6 -H ::1)')
    parser.add_argument('--dual-stack', action='store_true', help=DUAL_STACK_HELP)
    parser.add_argument('-A', '--allow', action='append', type=ip_or_network, metavar='IP_OR_NETWORK',
                        help='allowed client IP address or network (like 10.0.0.0/24), repeatable '
                             '(default: every client)')
    parser.add_argument('--read-only', action='store_true', help='refuse every write request')
    parser.add_argument('--max-connections', type=positive_int, default=128,
                        help='max number of simultaneous clients (default: 128), when reached a new client takes '
                             'the place of the most idle one')
    parser.add_argument('--no-evict-idle', dest='evict_idle', action='store_false',
                        help='refuse the new clients when --max-connections is reached (default: close the most '
                             'idle session for them)')
    parser.add_argument('--max-connections-per-host', type=positive_int, default=16,
                        help='max number of simultaneous connections of a client host (default: 16)')
    add_ipv6_host_prefix_arg(parser)
    parser.add_argument('--idle-timeout', type=idle_timeout, default=300.0,
                        help='close a client session without request after this delay in s, at most 14400 (4 h) '
                             '(default: 300)')
    parser.add_argument('--log-changes', action='store_true',
                        help='log every change of the coils and holding registers done by the clients (a write of more '
                             f'than {LOG_CHANGES_DETAIL_MAX} values: one line for all its changes). A write is '
                             'answered once logged, and the size of the log has no limit: rotate it')
    add_log_args(parser)
    add_version_arg(parser)
    return parser


def serve(server: ModbusServer) -> int:
    """Run the server until Ctrl-C or SIGTERM, return the exit status.

    SIGTERM (systemd, docker stop, kill...) stops the server cleanly, like Ctrl-C, like for the gateways: its previous
    handler is restored on return, and serve() can run in another thread than the main one (no handler set there).
    """
    stop_asked = False

    def stop() -> None:
        nonlocal stop_asked
        stop_asked = True
        server.stop()

    # start() returns once the server runs, wait() blocks: a SIGTERM just before start() is seen between them
    server.no_block = True
    with stop_on_sigterm(stop, logger):
        try:
            server.start()
            if stop_asked:
                server.stop()
            # returns when the server is stopped
            server.wait()
        except ModbusServer.NetworkError as e:
            # the message gives the address, the reason and the way out (see listen_error_text())
            logger.critical('%s', e)
            return 2
        except KeyboardInterrupt:
            logger.info('Interrupted, shutting down')
            server.stop()
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    check_listen_args(parser, args)
    setup_logging(logger, debug=args.debug, frames=args.frames)
    store = MemoryStore()
    change_logger = ChangeLogger(store) if args.log_changes else None
    try:
        server = ModbusServer(host=args.host, port=args.port, ipv6=args.ipv6, dual_stack=args.dual_stack, store=store,
                              allowed_hosts=args.allow, read_only=args.read_only,
                              max_connections=args.max_connections,
                              max_connections_per_host=args.max_connections_per_host,
                              evict_idle=args.evict_idle,
                              ipv6_host_prefix=args.ipv6_host_prefix,
                              idle_timeout=args.idle_timeout)
    except (TypeError, ValueError) as e:
        logger.critical('Invalid parameter: %s', e)
        return 2
    if args.allow:
        logger.info('Allowed clients: %s', ', '.join(server.allowed_hosts or []))
    if args.read_only:
        logger.info('Read-only mode: write requests are refused')
    try:
        return serve(server)
    finally:
        if change_logger:
            change_logger.join()


if __name__ == '__main__':
    sys.exit(main())
