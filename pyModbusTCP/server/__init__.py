""" pyModbusTCP Server

The server is split in modules, but everything is imported from here (``from pyModbusTCP.server import ...``):

- modbus_server: ModbusServer, configuration, start/stop and request routing
- store: the data store (MemoryStore), its transactions, the change notifications and the access of the application
- wrappers: access rules stacked on a store (ReadOnly, AccessControl, Guard)
- functions: the Modbus functions as handlers of a registry (Request, STANDARD_FUNCTIONS)
- errors: the Modbus exceptions to raise (IllegalDataAddress...) and the errors of the server
- device_id: DeviceIdentification, objects of the read device identification function
- _transport: TCP layer (threaded TCP server, per connection request handler)
- _validators: checks of the ModbusServer constructor arguments
- session, frames: containers for the session data (ClientInfo: the client of a request) and the Modbus/TCP
  frames (MBAP, PDU)
"""

from typing import NoReturn

from ._common import logger
from .device_id import DeviceIdentification
from .errors import (
    GatewayPathUnavailable,
    GatewayTargetFailed,
    IllegalDataAddress,
    IllegalDataValue,
    IllegalFunction,
    ModbusException,
    SlaveDeviceBusy,
    SlaveDeviceFailure,
)
from .functions import STANDARD_FUNCTIONS, FunctionHandler, Request
from .modbus_server import ModbusServer
from .session import ClientInfo
from .store import (
    AppAccess,
    Change,
    ChangeEvent,
    DataStore,
    MemoryStore,
    RegistersAccess,
    RequestContext,
    Space,
    SpaceAccess,
    Transaction,
    WrittenRange,
)
from .wrappers import Access, AccessControl, Guard, ReadOnly, StoreWrapper

__all__ = ['STANDARD_FUNCTIONS', 'Access', 'AccessControl', 'AppAccess', 'Change', 'ChangeEvent', 'ClientInfo',
           'DataStore', 'DeviceIdentification', 'FunctionHandler', 'GatewayPathUnavailable', 'GatewayTargetFailed',
           'Guard', 'IllegalDataAddress', 'IllegalDataValue', 'IllegalFunction', 'MemoryStore', 'ModbusException',
           'ModbusServer', 'ReadOnly', 'RegistersAccess', 'Request', 'RequestContext', 'SlaveDeviceBusy',
           'SlaveDeviceFailure', 'Space', 'SpaceAccess', 'StoreWrapper', 'Transaction', 'WrittenRange', 'logger']

# names of the server of 0.3.x, removed in 0.4.0: an import gets an error that names the replacement and the guide
# (an ImportError, an AttributeError would be replaced by the generic "cannot import name" of Python)
_REMOVED = {
    'DataBank': 'MemoryStore',
    'DataHandler': 'a function handler or a store wrapper (AccessControl, Guard, ReadOnly, StoreWrapper)',
}


def __getattr__(name: str) -> NoReturn:
    if name in _REMOVED:
        raise ImportError(f'{name} was removed in pyModbusTCP 0.4.0, use {_REMOVED[name]} instead: see "Migrating '
                          f'from DataBank and DataHandler" in https://pymodbustcp.readthedocs.io/ (or pin '
                          f'pyModbusTCP<0.4)', name=__name__)
    raise AttributeError(f'module {__name__!r} has no attribute {name!r}')
