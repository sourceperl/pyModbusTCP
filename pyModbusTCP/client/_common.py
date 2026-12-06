""" pyModbusTCP client: shared internals (logger, Modbus limits). """

import logging

from ..constants import (
    MAX_READ_BITS,
    MAX_READ_REGS,
    MAX_WRITE_BITS,
    MAX_WRITE_READ_REGS,
    MAX_WRITE_REGS,
)

__all__ = ['MAX_READ_BITS', 'MAX_READ_REGS', 'MAX_WRITE_BITS', 'MAX_WRITE_READ_REGS', 'MAX_WRITE_REGS', 'logger']

# all the client modules log under the historical name "pyModbusTCP.client" (used by applications to tune it)
logger = logging.getLogger('pyModbusTCP.client')
