#!/usr/bin/env python3

"""
An example of basic logging for ModbusClient debugging purposes.

The frames and the debug messages are two separate choices, both off by default:
$ ./client_debug.py --frames          # the frames sent (Tx) and received (Rx)
$ ./client_debug.py --debug           # the other debug messages (of this script and of the client)
$ ./client_debug.py --frames --debug  # both
"""

import argparse
import logging
import time

from pyModbusTCP.client import ModbusClient
from pyModbusTCP.server import ModbusServer

# a logger for this script
logger = logging.getLogger(__name__)

# parse args
parser = argparse.ArgumentParser()
parser.add_argument('-x', '--frames', action='store_true', help='show the frames sent (Tx) and received (Rx), in hex')
parser.add_argument('-d', '--debug', action='store_true',
                    help='show the debug messages (not the frames: see --frames)')
args = parser.parse_args()

# global log conf: sets a default format for all loggers in this application (include pyModbusTCP)
logging.basicConfig(format='%(asctime)s - %(name)-25s - %(levelname)-8s - %(message)s', level=logging.INFO)
# the debug messages of this script and of the client (like a connection error)
if args.debug:
    logger.setLevel(logging.DEBUG)
    logging.getLogger('pyModbusTCP.client').setLevel(logging.DEBUG)
# the frames have their own logger: shown with --frames only, not with --debug
logging.getLogger('pyModbusTCP.client.frames').setLevel(logging.DEBUG if args.frames else logging.WARNING)

# run a modbus server at localhost:5020
ModbusServer(host='localhost', port=5020, no_block=True).start()

# this message is shown
logger.info('app startup')

# init modbus client to connect to localhost:5020
c = ModbusClient(port=5020)

try:
    # main loop
    for i in range(100):
        # this message is only shown with --debug (the global log level is INFO)
        logger.debug(f'run loop #{i}')
        # modbus i/o
        c.read_coils(0)
        time.sleep(2)
except KeyboardInterrupt:
    pass
finally:
    c.close()
