#!/usr/bin/env python3

"""
Modbus/TCP server with virtual data
~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~

Map the system date and time to @ 0 to 5 on the "holding registers" space.
Only the reading of these registers in this address space is authorized. All
other requests return an illegal data address exception.

The store has no memory (size 0): the only addresses are the mapped range,
computed at each request. A mapped range can also be added to a regular store,
next to the values kept in memory.

Port 502 (the default Modbus/TCP port) is a privileged port on Unix systems.
Never run this script as root (or with sudo) to listen on it: give the
CAP_NET_BIND_SERVICE capability to the interpreter of a dedicated virtual
environment, or use a port above 1023 (-p 5020).
See "Listen on the standard Modbus port 502 without root" in examples/README.md.

The server listens on localhost by default. Add "--host" with the address of a
network interface to accept remote clients (or 0.0.0.0 for all IPv4 interfaces,
only if every network of the host is trusted).
$ ./server_virtual_data.py --host 192.168.1.10 --port 5020
"""

import argparse
from datetime import datetime

from pyModbusTCP.server import MemoryStore, ModbusServer, RequestContext, Space


def date_and_time(address: int, count: int, ctx: RequestContext | None) -> list[int]:
    """Read the virtual registers 0 to 5: day, month, year, hour, minute, second."""
    now = datetime.now()
    values = [now.day, now.month, now.year, now.hour, now.minute, now.second]
    return values[address:address + count]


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

    # a store without memory, with 6 read-only holding registers computed at each request
    store = MemoryStore(size=0)
    store.map(Space.HOLDING_REGISTERS, 0, 6, read=date_and_time)

    # init modbus server and start it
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
