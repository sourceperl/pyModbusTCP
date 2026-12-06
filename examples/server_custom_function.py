#!/usr/bin/env python3

"""
Modbus/TCP server with a custom function
~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~

The server routes each request to the handler of its function code
(server.functions). A handler takes the request and returns the response PDU,
or raises a Modbus exception. Here:

- a new function 0x41 (in the user defined range 0x41 to 0x48) returns the
  uptime of the server in seconds and the number of requests served, as two
  32 bits unsigned ints;
- the standard function "write single register" (0x06) is replaced to refuse
  a setpoint out of 0 to 100 (illegal data value) and keeps the standard
  behavior otherwise;
- a fallback handler logs the requests of unsupported functions.

Test it with a client:
$ ./server_custom_function.py --port 5020
$ python3 -c "from pyModbusTCP.client import ModbusClient; print(ModbusClient(port=5020).custom_request(b'\\x41'))"

Port 502 (the default Modbus/TCP port) is a privileged port on Unix systems.
Never run this script as root (or with sudo) to listen on it: give the
CAP_NET_BIND_SERVICE capability to the interpreter of a dedicated virtual
environment, or use a port above 1023 (-p 5020).
See "Listen on the standard Modbus port 502 without root" in examples/README.md.

The server listens on localhost by default. Add "--host" with the address of a
network interface to accept remote clients (or 0.0.0.0 for all IPv4 interfaces,
only if every network of the host is trusted).
"""

import argparse
import logging
import time

from pyModbusTCP.server import (
    STANDARD_FUNCTIONS,
    IllegalDataValue,
    IllegalFunction,
    ModbusServer,
    Request,
)

START = time.monotonic()
served = 0

logger = logging.getLogger(__name__)


def server_status(req: Request) -> bytes:
    """Function 0x41: uptime (s) and requests served, 2 x uint32."""
    global served
    served += 1
    return req.reply('>II', int(time.monotonic() - START), served)


def write_setpoint(req: Request) -> bytes:
    """Function 0x06 with a limit: the registers are setpoints from 0 to 100."""
    (_address, value) = req.unpack('>HH', 1, 5)
    if value > 100:
        raise IllegalDataValue(f'setpoint {value} out of 0 to 100')
    return STANDARD_FUNCTIONS[0x06](req)


def unsupported(req: Request) -> bytes:
    """Fallback: the function codes without handler."""
    logger.warning('unsupported function 0x%02X from %s', req.function_code, req.ctx.client.address)
    raise IllegalFunction()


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
    logging.basicConfig(level=logging.INFO)

    try:
        server = ModbusServer(host=args.host, port=args.port, ipv6=args.ipv6, dual_stack=args.dual_stack,
                              fallback=unsupported)
    except ValueError as e:
        # the other mistakes of the options, like -6 with an IPv4 --host
        parser.error(str(e))
    # register a new function, replace a standard one (server.function() can also be used as a decorator)
    server.function(0x41)(server_status)
    server.function(0x06)(write_setpoint)
    try:
        server.start()
    except ModbusServer.NetworkError as e:
        # can't listen: the reason and the way out (like port 502 without the privilege of Linux)
        parser.exit(1, f'{parser.prog}: error: {e}\n')
    except KeyboardInterrupt:
        pass
