""" pyModbusTCP client: shared internals (loggers, Modbus limits). """

import logging

from ..constants import (
    MAX_READ_BITS,
    MAX_READ_REGS,
    MAX_WRITE_BITS,
    MAX_WRITE_READ_REGS,
    MAX_WRITE_REGS,
)

__all__ = ['MAX_READ_BITS', 'MAX_READ_REGS', 'MAX_WRITE_BITS', 'MAX_WRITE_READ_REGS', 'MAX_WRITE_REGS',
           'frames_logger', 'logger']

# all the client modules log under the historical name "pyModbusTCP.client" (used by applications to tune it)
logger = logging.getLogger('pyModbusTCP.client')
# the frames sent and received only (DEBUG): a child, its level can be set apart from the other messages
frames_logger = logging.getLogger('pyModbusTCP.client.frames')
