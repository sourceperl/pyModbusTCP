#!/usr/bin/env python3

"""
Modbus/TCP server with access rules of the application (Guard)
~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~

A Guard wraps the data store with a function of the application, called for
each access of a client: guard_check(ctx, access, space, address, count). It returns
True to allow the access, False to refuse it ("illegal data address", 0x02), or
raises a ModbusException for another exception code.

The rules of this process controller:

- every client reads everything;
- the set points (holding registers 0 to 99) are written by the clients of the
  engineering networks only (one IPv4, one IPv6), and by this host (127.0.0.1
  or ::1) to try the example: remove the loopback networks from ENGINEERING on
  a real server, a local process would get the rights of the engineering;
- the measurements (holding registers 100 to 199) are written by the
  application only (a thread here), never by a client;
- the maintenance coil (coil 0) is written from this host only (127.0.0.1 or
  ::1): in maintenance, a write of a set point gets "slave device busy" (0x06);
- any other write is refused.

A rule on the client tests ctx.client.ip, an ipaddress object, with "in" for a
network: never the text of ctx.client.address (an IPv6 address has several
texts). An IPv4 client of a dual-stack server is an IPv4 address there, so one
rule written for IPv4 works on every listening mode:

- IPv4 only (default);
- IPv6 only (-6): an IPv6 server accepts no IPv4 client, on every system;
- IPv4 and IPv6 on one socket (-6 --host :: --dual-stack).

A network test is False for an address of the other version (an IPv4 client is
never in an IPv6 network): list a network of each version for the clients that
come by both.

A refused access raises an exception in the transaction of the request:
everything the request wrote is restored (a write and read 0x17 of a set point
and a measurement writes nothing). The application (store.app) is never
checked.

Port 502 (the default Modbus/TCP port) is a privileged port on Unix systems.
Never run this script as root (or with sudo) to listen on it: give the
CAP_NET_BIND_SERVICE capability to the interpreter of a dedicated virtual
environment, or use a port above 1023 (-p 5020).
See "Listen on the standard Modbus port 502 without root" in examples/README.md.

The server listens on localhost by default. Add "--host" with the address of a
network interface to accept remote clients (or 0.0.0.0 for all IPv4 interfaces,
only if every network of the host is trusted).
$ ./server_guard.py --host 192.168.1.10 --port 5020
$ ./server_guard.py -6 --host 2001:db8:1::10 --port 5020        # IPv6 only
$ ./server_guard.py -6 --host :: --dual-stack --port 5020       # every IPv4 and IPv6 interface

Try it from this host (localhost: an engineering client here):
$ mbtcp-client -p 5020 read-holding 100 -n 2         # measurements: read always allowed
$ mbtcp-client -p 5020 write-register 100 1          # measurement: exception 0x02 -> application only
$ mbtcp-client -p 5020 write-register 10 42          # set point: allowed
$ mbtcp-client -p 5020 write-coil 0 1                # maintenance on: allowed from localhost
$ mbtcp-client -p 5020 write-register 10 43          # set point in maintenance: 0x06
$ mbtcp-client -p 5020 write-coil 0 0                # maintenance off
A client of another host, out of the engineering networks, gets 0x02 for any write.
"""

import argparse
import math
import time
from ipaddress import ip_network

from pyModbusTCP.server import (
    Access,
    Guard,
    MemoryStore,
    ModbusServer,
    RequestContext,
    SlaveDeviceBusy,
    Space,
)

# the clients allowed to write the set points: a network of each IP version, and this host to try the example
ENGINEERING = (ip_network('192.168.1.0/28'), ip_network('2001:db8:1::/64'),
               ip_network('127.0.0.0/8'), ip_network('::1/128'))
# the address ranges of the process image
SET_POINTS = range(100)
MEASUREMENTS = range(100, 200)
MAINTENANCE_COIL = 0

# the data store of the application: the Guard wraps it, the application uses it directly (never checked)
memory = MemoryStore()


def in_range(address: int, count: int, addresses: range) -> bool:
    """Return True if the whole access (count values from address) is in addresses."""
    return address in addresses and address + count - 1 in addresses


def guard_check(ctx: RequestContext, access: Access, space: Space, address: int, count: int) -> bool:
    """
    Guard rule, called for each access of a client: True to allow it,
    False to refuse it (the server returns illegal data address, 0x02),
    or a ModbusException raised for another exception code.

    The rules are checked in order, the first one that matches decides.
    """
    # rule 1: every client reads everything (process image, set points, maintenance state)
    if access is Access.READ:
        return True
    # from here, a write: the client as an ipaddress object (None if its address is not an IP address), an IPv4
    # client of a dual-stack server as an IPv4Address
    client = ctx.client.ip
    client_is_loopback = client is not None and client.is_loopback
    # rule 2: the maintenance coil, written from this host only (127.0.0.0/8 or ::1): an operator on the
    # controller itself, never a remote client
    if space is Space.COILS and address == MAINTENANCE_COIL and count == 1 and client_is_loopback:
        return True
    # rule 3: the set points, written by the engineering networks only (an address is never in a network of the
    # other IP version: any() over a network of each version), and never during a maintenance
    if space is Space.HOLDING_REGISTERS and in_range(address, count, SET_POINTS):
        if client is None or not any(client in network for network in ENGINEERING):
            return False
        # the maintenance state read by the application within the transaction of this request: no client can
        # change it between this test and the write (the transaction holds the store)
        if memory.app.read(Space.COILS, MAINTENANCE_COIL)[0]:
            # another exception code than 0x02: the client can retry later (0x06, slave device busy)
            raise SlaveDeviceBusy('set points locked: maintenance in progress')
        return True
    # rule 4: every other write is refused, the measurements included (written by the application only, which is
    # never checked) and an access across two ranges (like the registers 98 to 101)
    return False


def parse_args() -> tuple[argparse.ArgumentParser, argparse.Namespace]:
    """The options of the command line, checked (an error exits with the usage)."""
    # parse args
    parser = argparse.ArgumentParser()
    parser.add_argument('-H', '--host', type=str, default='localhost', help='Host (default: localhost)')
    parser.add_argument('-p', '--port', type=int, default=502, help='TCP port (default: 502)')
    parser.add_argument('-6', '--ipv6', action='store_true', help='use IPv6 (like -6 -H ::1)')
    parser.add_argument('--dual-stack', action='store_true', help='with -6 --host ::, also accept the IPv4 clients')
    args = parser.parse_args()
    if args.dual_stack and not args.ipv6:
        parser.error('--dual-stack needs -6 (an IPv4 socket only takes IPv4 clients)')
    if args.dual_stack and args.host != '::':
        parser.error(f'--dual-stack needs --host :: (on {args.host}, no IPv4 client can reach the server)')
    if ':' in args.host and not args.ipv6:
        parser.error(f'--host {args.host} is an IPv6 address: add -6')
    return parser, args


if __name__ == '__main__':
    parser, args = parse_args()

    # init modbus server with the guarded store and start it (no block: the measurements are updated below)
    try:
        server = ModbusServer(host=args.host, port=args.port, ipv6=args.ipv6, dual_stack=args.dual_stack,
                              store=Guard(memory, guard_check), no_block=True)
    except ValueError as e:
        # the other mistakes of the options, like -6 with an IPv4 --host
        parser.error(str(e))
    try:
        server.start()
    except ModbusServer.NetworkError as e:
        # can't listen: the reason and the way out (like port 502 without the privilege of Linux)
        parser.exit(1, f'{parser.prog}: error: {e}\n')
    try:
        # the application updates its measurements every second (a sine, from 0 to 1000)
        while True:
            value = round(500 + 500 * math.sin(time.time() / 10))
            memory.app.write(Space.HOLDING_REGISTERS, MEASUREMENTS.start, [value, 1000 - value])
            time.sleep(1.0)
    except KeyboardInterrupt:
        pass
    finally:
        server.stop()
