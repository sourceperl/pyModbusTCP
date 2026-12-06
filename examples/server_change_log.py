#!/usr/bin/env python3

"""
An example of Modbus/TCP server with a change logger.

A listener of the data store gets one event per request that changed some
values (after the request is committed): here, it logs every coil and holding
register changed by a client. threaded=True: the log runs in a thread of the
store, it never delays the response to the client.

Port 502 (the default Modbus/TCP port) is a privileged port on Unix systems.
Never run this script as root (or with sudo) to listen on it: give the
CAP_NET_BIND_SERVICE capability to the interpreter of a dedicated virtual
environment, or use a port above 1023 (-p 5020).
See "Listen on the standard Modbus port 502 without root" in examples/README.md.

The server listens on localhost by default. Add "--host" with the address of a
network interface to accept remote clients (or 0.0.0.0 for all IPv4 interfaces,
only if every network of the host is trusted).
$ ./server_change_log.py --host 192.168.1.10 --port 5020
"""

import argparse
import logging

from pyModbusTCP.server import ChangeEvent, MemoryStore, ModbusServer

logger = logging.getLogger(__name__)


def log_changes(event: ChangeEvent) -> None:
    """Called once per client request that changed some values."""
    assert event.ctx is not None
    for change in event.changes:
        logger.info('change in %-17s [%5r > %5r] at @ 0x%04X from ip: %-15s (function 0x%02X)',
                    change.space.value, change.old, change.new, change.address, event.ctx.client.address,
                    event.ctx.function_code)


if __name__ == '__main__':
    # parse args
    parser = argparse.ArgumentParser()
    parser.add_argument('-H', '--host', type=str, default='localhost', help='Host (default: localhost)')
    parser.add_argument('-p', '--port', type=int, default=502, help='TCP port (default: 502)')
    parser.add_argument('-6', '--ipv6', action='store_true', help='use IPv6 (like -6 -H ::1)')
    parser.add_argument('--dual-stack', action='store_true',
                        help='with -6 --host ::, also accept the IPv4 clients')
    args = parser.parse_args()
    if args.dual_stack and not args.ipv6:
        parser.error('--dual-stack needs -6 (an IPv4 socket only takes IPv4 clients)')
    if args.dual_stack and args.host != '::':
        parser.error(f'--dual-stack needs --host :: (on {args.host}, no IPv4 client can reach the server)')
    if ':' in args.host and not args.ipv6:
        parser.error(f'--host {args.host} is an IPv6 address: add -6')

    # logging setup
    logging.basicConfig(format='%(asctime)s %(message)s', level=logging.INFO)

    # init modbus server and start it
    store = MemoryStore()
    store.subscribe(log_changes, threaded=True)
    try:
        server = ModbusServer(host=args.host, port=args.port, ipv6=args.ipv6, dual_stack=args.dual_stack, store=store)
    except ValueError as e:
        # the other mistakes of the options, like -6 with an IPv4 --host
        parser.error(str(e))
    try:
        server.start()
    except ModbusServer.NetworkError as e:
        # can't listen: the reason and the way out (like port 502 without the privilege of Linux)
        parser.exit(1, f'{parser.prog}: error: {e}\n')
    except KeyboardInterrupt:
        pass
