#!/usr/bin/env python3

"""
Modbus/TCP server with a device identification
~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~

Answer the "Read Device Identification" function (0x2B/0x0E): the server
publishes some objects (bytes), read by the clients by category:

- basic (read code 1): VendorName, ProductCode, MajorMinorRevision (0x00 to 0x02)
- regular (read code 2): VendorUrl, ProductName, ModelName, UserApplicationName
  (0x03 to 0x06, up to 0x7F)
- extended (read code 3): private objects of the vendor (0x80 to 0xFF)
- one object (read code 4): any object, by its id

Every client can read these objects: never publish anything sensitive.

Run the server, then read its identification with the client of pyModbusTCP:
$ ./server_device_id.py --port 5020
$ python -m pyModbusTCP.tools client -p 5020 read-device-id       # basic
$ python -m pyModbusTCP.tools client -p 5020 read-device-id -c 2  # regular
$ python -m pyModbusTCP.tools client -p 5020 read-device-id -c 3  # extended
$ python -m pyModbusTCP.tools client -p 5020 read-device-id -c 4 -o 0x81

Port 502 (the default Modbus/TCP port) is a privileged port on Unix systems.
Never run this script as root (or with sudo) to listen on it: give the
CAP_NET_BIND_SERVICE capability to the interpreter of a dedicated virtual
environment, or use a port above 1023 (-p 5020).
See "Listen on the standard Modbus port 502 without root" in examples/README.md.

The server listens on localhost by default. Add "--host" with the address of a
network interface to accept remote clients (or 0.0.0.0 for all IPv4 interfaces,
only if every network of the host is trusted).
$ ./server_device_id.py --host 192.168.1.10 --port 5020
"""

import argparse
import logging
from datetime import datetime

from pyModbusTCP.server import DeviceIdentification, ModbusServer

logger = logging.getLogger('server_device_id')


def build_device_id() -> DeviceIdentification:
    """The objects of the device identification (always bytes, at most 244 bytes each)."""
    return DeviceIdentification(
        # basic objects (mandatory in the specification)
        vendor_name=b'MyCompany',
        product_code=b'PLC-001',
        major_minor_revision=b'1.2',
        # regular objects (optional)
        vendor_url=b'https://www.example.com',
        product_name=b'Super PLC',
        model_name=b'X1',
        user_application_name=b'Firmware V04.10.44',
        # extended (private) objects: a dict {object id: value}, ids 0x80 to 0xFF
        objects_by_id={
            0x80: b'foo',
            0x81: f'started at {datetime.now():%Y-%m-%d %H:%M:%S}'.encode(),
        },
    )


def parse_args() -> tuple[argparse.ArgumentParser, argparse.Namespace]:
    """The options of the command line, checked (an error exits with the usage)."""
    # parse args
    parser = argparse.ArgumentParser(description='Modbus/TCP server with a device identification')
    parser.add_argument('-H', '--host', type=str, default='localhost', help='Host (default: localhost)')
    parser.add_argument('-p', '--port', type=int, default=502, help='TCP port (default: 502)')
    parser.add_argument('-6', '--ipv6', action='store_true', help='use IPv6 (like -6 -H ::1)')
    parser.add_argument('--dual-stack', action='store_true',
                        help='with -6 --host ::, also accept the IPv4 clients')
    parser.add_argument('-x', '--frames', action='store_true',
                        help='show the frames received (Rx) and sent (Tx), in hex')
    parser.add_argument('-d', '--debug', action='store_true',
                        help='show the debug messages (not the frames: see --frames)')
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
    # logging setup
    logging.basicConfig(level=logging.INFO)
    if args.debug:
        logging.getLogger('pyModbusTCP.server').setLevel(logging.DEBUG)
    # the frames have their own logger: shown with --frames only, not with --debug
    logging.getLogger('pyModbusTCP.server.frames').setLevel(logging.DEBUG if args.frames else logging.WARNING)

    # init modbus server and start it
    device_id = build_device_id()
    try:
        server = ModbusServer(host=args.host, port=args.port, ipv6=args.ipv6, dual_stack=args.dual_stack,
                              device_id=device_id)
    except ValueError as e:
        # the other mistakes of the options, like -6 with an IPv4 --host
        parser.error(str(e))
    # the objects can also be changed while the server runs (from another thread, DeviceIdentification is
    # thread-safe), like: device_id.user_application_name = b'new name' or device_id[0x82] = b'value'
    try:
        server.start()
    except ModbusServer.NetworkError as e:
        # can't listen: the reason and the way out (like port 502 without the privilege of Linux)
        parser.exit(1, f'{parser.prog}: error: {e}\n')
    except KeyboardInterrupt:
        pass
