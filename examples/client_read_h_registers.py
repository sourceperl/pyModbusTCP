#!/usr/bin/env python3

""" Read 10 holding registers and print result on stdout. """

import time

from pyModbusTCP.client import ModbusClient

# init modbus client
c = ModbusClient(auto_open=True)

try:
    # main read loop
    while True:
        # read 10 registers at address 0, store result in regs list
        regs = c.read_holding_registers(0, 10)

        # if success display registers
        if regs:
            print(f'reg ad #0 to 9: {regs}')
        else:
            print('unable to read registers')

        # sleep 2s before next polling
        time.sleep(2)
except KeyboardInterrupt:
    pass
finally:
    c.close()
