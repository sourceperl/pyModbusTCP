Command line tools
==================

pyModbusTCP comes with 5 command line tools, built on the library:

.. list-table::
   :header-rows: 1
   :widths: 22 33 45

   * - Command
     - Without pyModbusTCP-cli
     - Role
   * - ``mbtcp-server``
     - ``python -m pyModbusTCP.tools server``
     - Modbus/TCP server: test a client, a SCADA, a gateway...
   * - ``mbtcp-client``
     - ``python -m pyModbusTCP.tools client``
     - Modbus/TCP client: read and write requests from the command line, also to a Modbus/RTU slave on a serial
       line (``--serial``).
   * - ``mbtcp-tcp2rtu``
     - ``python -m pyModbusTCP.tools tcp2rtu``
     - Gateway: Modbus/TCP clients to Modbus/RTU slaves on a serial line.
   * - ``mbtcp-rtu2tcp``
     - ``python -m pyModbusTCP.tools rtu2tcp``
     - Gateway: a Modbus/RTU master on a serial line to a Modbus/TCP server.
   * - ``mbtcp-rtu-scan``
     - ``python -m pyModbusTCP.tools rtu-scan``
     - Find the serial settings and the address of Modbus/RTU slaves.

Installation
------------

The tools are part of the library: ``python -m pyModbusTCP.tools`` runs them without any other package. The
serial tools (the gateways, mbtcp-rtu-scan and ``mbtcp-client --serial``) need pyserial, an optional dependency:

.. code-block:: bash

    pip install "pyModbusTCP[serial]==0.4.0rc1"

A plain ``pip install pyModbusTCP`` puts no command in the PATH. The ``mbtcp-*`` commands come with the
pyModbusTCP-cli package (it contains no code, only the commands and pyserial):

.. code-block:: bash

    # as isolated command line tools (recommended)
    pipx install pyModbusTCP-cli

    # or in a virtual environment, with the library
    pip install "pyModbusTCP[cli]==0.4.0rc1"

pyModbusTCP-cli always has the version of the library it requires.

.. note::

    The tools are new in version 0.4.0, only available as a pre-release (release candidate) for now: only
    fixes are expected before the final release. ``pip install "pyModbusTCP[cli]"`` (or ``[serial]``) without a
    version installs the stable 0.3.1, without the tools: give the version, like above (or ``--pre``).

Examples
--------

.. code-block:: bash

    # server on localhost:5020, log every change of the clients, without limit of size: rotate this log if it's kept
    # (the default port 502 needs a privilege on Linux)
    mbtcp-server -p 5020 --log-changes
    # or on a free port chosen by the system, given by the log: "Listening on 127.0.0.1:PORT"
    mbtcp-server -p 0

    # read 4 holding registers from address 0, write some values
    mbtcp-client -p 5020 read-holding 0 -n 4
    # the same with the function code
    mbtcp-client -p 5020 fc3 0 -n 4
    mbtcp-client -p 5020 write-registers 0 100 200 0x1234
    # write 3 registers from address 0, then read 4 registers from address 0, in one request (function 0x17)
    mbtcp-client -p 5020 write-read 0 20 22 1 -n 4
    mbtcp-client -p 5020 write-coil 10 on

    # float32 values on 2 registers, the first register holds the least significant word (CDAB)
    mbtcp-client -p 5020 write-registers 20 3.14 -2.5 -T float32 -B CDAB
    mbtcp-client -p 5020 read-holding 20 -n 2 -T float32 -B CDAB

    # read a device every second, show the frames of the last request below the table
    mbtcp-client -H 192.168.1.10 --frames read-input 0 -n 2 -i 1

    # the same requests to the Modbus/RTU slave 5 of /dev/ttyUSB0, at 19200 baud 8E1 (no gateway)
    mbtcp-client --serial /dev/ttyUSB0 -b 19200 --parity E -u 5 read-holding 0 -n 4

    # TCP clients of the 192.168.1.0/24 network can read (only) the RTU slaves of /dev/ttyUSB0
    mbtcp-tcp2rtu -H 0.0.0.0 -A 192.168.1.0/24 --read-only -b 19200 --parity E /dev/ttyUSB0
    # the same for the IPv6 clients of 2001:db8:1:2::/64, the gateway listens on its IPv6 address (-6)
    mbtcp-tcp2rtu -6 -H 2001:db8:1:2::10 -A 2001:db8:1:2::/64 --read-only -b 19200 --parity E /dev/ttyUSB0

    # an RTU master on /dev/ttyUSB0 reads the Modbus/TCP server 192.168.1.10 (the gateway is the RTU slave 30)
    mbtcp-rtu2tcp -a 30 -H 192.168.1.10 /dev/ttyUSB0

    # find the baud rate, the format and the address of the RTU slaves of /dev/ttyUSB0
    mbtcp-rtu-scan --all /dev/ttyUSB0

Functions relayed by mbtcp-tcp2rtu
----------------------------------

By default, the gateway only relays the standard functions that read and write data: 0x01 to 0x06, 0x0F, 0x10,
0x16, 0x17 and the read device identification (0x2B/0x0E). The other functions get exception 0x01 (illegal function)
and never reach the serial line: the diagnostics 0x08 (a sub-function restarts a slave, another one makes it silent
until a power cycle), the file records 0x14 and 0x15, the other MEI types of 0x2B, the functions of a vendor
(programming, firmware update...).

``--functions`` sets the list, in decimal or hexadecimal, with the MEI type for 0x2B (``0x2B`` alone is
``0x2B/0x0E``). ``--read-only`` is a shortcut for the read functions (0x01 to 0x04, 0x2B/0x0E) that also refuses the
broadcasts: the two options are exclusive. The log shows the relayed functions at startup.

A request of a standard function (0x01 to 0x07, 0x0B, 0x0C, 0x0F to 0x11, 0x14 to 0x18, 0x2B/0x0E) is relayed only if
it has exactly the size of its fields, with ``--functions all`` too: else it gets exception 0x03 (illegal data value).
``mbtcp-rtu2tcp`` applies the same rule, for a server that is itself a gateway to another serial line.
Bytes after a request would be on the bus in the same frame, and a slave that ends a frame by its size (not by the
silence of 3.5 chars) would take them for another request, of any function (see :doc:`../security`).

.. code-block:: bash

    # the reads, and the writes of registers only
    mbtcp-tcp2rtu --functions 1,2,3,4,6,16 /dev/ttyUSB0
    # the default list, plus the diagnostics of the slaves
    mbtcp-tcp2rtu --functions 1,2,3,4,5,6,15,16,22,23,8,0x2B /dev/ttyUSB0
    # every function, like before 0.4.0a3 (a warning is logged at startup)
    mbtcp-tcp2rtu --functions all /dev/ttyUSB0

``mbtcp-rtu2tcp`` has the same ``--functions`` and ``--read-only`` options, with the same default list: any device
wired on the serial line can talk to the Modbus/TCP server through it. A function out of the list gets exception 0x01
from the gateway and never reaches the server; a frame with an invalid function code is ignored; a broadcast (with
``--allow-broadcast``) is only relayed for a write function of the list.

Old writes in mbtcp-tcp2rtu
---------------------------

A request can wait for its turn on the serial line, behind slaves that time out. So that a write is never executed long
after its client gave up, the gateway checks each request just before it is written on the line:

- its client has closed the TCP connection (a pyModbusTCP client does it after a timeout): the request is dropped.
- ``--write-max-age S`` (default 10 s, up to 3600): a write that waited longer gets exception 0x0A (gateway path
  unavailable), the slave never received it. Set it close to the timeout of the clients, for the ones that give up
  without closing their connection. With a long serial timeout (``-t``), a write behind a request to a silent slave can
  need a longer value.

The reads have no max age, and a broadcast has its own (``--broadcast-max-age``, see below). A request already on the
line can't be cancelled: after a timeout, read the value back to know if the write was executed.

.. code-block:: bash

    mbtcp-tcp2rtu -t 0.5 --write-max-age 3 /dev/ttyUSB0

Broadcast through mbtcp-tcp2rtu
-------------------------------

The unit id 0 is the broadcast address of the serial line: every slave executes the request, none of them answers.
With ``--allow-broadcast``, the gateway queues a broadcast request for the bus and answers the TCP client at once with
the normal response of the function (the echo of the request for 0x05, 0x06, 0x15 and 0x16, the address and the
quantity for 0x0F and 0x10): a client never waits for a timeout. The bus then stays silent for
``--broadcast-delay`` seconds (default 0.1), so that the slaves execute the request before the next frame.

A broadcast of another function (a read), or of a function out of ``--functions`` (like 0x15, not in the default list),
is refused with exception 0x01, and a broadcast is never relayed with ``--read-only``. The response only means "queued
for the bus": no slave confirms a broadcast. An invalid broadcast (a coil value other than 0x0000 or 0xFF00, a quantity
of 0x0F or 0x10 out of range or that doesn't match its byte count, a range of addresses beyond 65535...) gets the
exception that a slave would answer (0x03, or 0x02 for the range), and is never written on the bus.

The response comes as soon as the broadcast is in the queue of the bus, in turn with the other requests of its client
host (a request after a broadcast is never written before it). A few broadcasts can wait for the bus:

- ``--broadcast-buffer N`` (default 4, up to 8): with N broadcasts waiting, the next one gets exception 0x06 (slave
  device busy) at once.
- ``--broadcast-max-age S`` (default 10 s, up to 60): a broadcast that waited longer for the bus (slaves that time
  out, a serial port lost) is dropped, never written, and logged.

A client that sends broadcasts too fast never builds a long backlog: an old write is never applied long after it
stopped (a pyModbusTCP client spaces its broadcasts by ``broadcast_interval``, 0.15 s by default). A broadcast lost on
the gateway (dropped, or a serial port lost) is never reported to the client: it already got its response. It is only
logged on the gateway.

.. code-block:: bash

    mbtcp-tcp2rtu --allow-broadcast --broadcast-delay 0.2 --broadcast-buffer 8 -b 19200 /dev/ttyUSB0

Modbus/RTU with mbtcp-client --serial
-------------------------------------

With ``--serial DEVICE``, ``mbtcp-client`` is a Modbus/RTU master: it sends its requests to a slave of the serial
line, without a gateway, and every command works the same way (reads, writes, device identification, typed
values, the output formats, ``-i``). ``-u`` is then the address of the slave (1 to 247), ``-t`` its response time from
the end of the request. The serial format is set by ``-b``/``--baudrate`` (default 9600), ``--parity`` (N) and
``--stopbits`` (1), with 8 data bits; ``-e`` is the silence that ends a frame (default: 3.5 chars of the baud rate, at
least 0.020 s), and the RS-485 options are the ones of the gateways.

A frame of another slave, or that is not the response of the request (a late response, another master on the line), is
ignored until the timeout; a frame with a bad CRC fails the request ("bad CRC or size of the frame received"). An adapter that
returns each frame sent (the local echo of some RS-485 adapters) needs ``--echo``: the echo is then skipped before the
response. Without ``--echo`` (the default), there is no echo: it is never detected, since the response of
``write-coil`` and ``write-register`` is a copy of the request. ``-H``, ``-p``, ``-4`` and ``-6`` are refused with
``--serial``, the serial options without it. A broadcast (address 0) is not available: use ``mbtcp-tcp2rtu
--allow-broadcast``.

With ``-i``, a port lost while running (an USB adapter unplugged, "Input/output error") doesn't stop the reads: each one
tries to reopen the port until the device is back. The port must be openable at startup. On Linux, an adapter plugged
again can get another name (``/dev/ttyUSB1``): its link in ``/dev/serial/by-id/`` always has the same.

Find the settings of a slave with mbtcp-rtu-scan
------------------------------------------------

For a slave whose settings are unknown, ``mbtcp-rtu-scan`` is a Modbus/RTU master that sends a read request (holding
register 0, ``-F`` for coils, discrete inputs or input registers) with each baud rate and serial format, to each slave
address in ascending order (1 to 247). Any valid answer gives the settings, an exception included (a slave without
holding register 0 answers "illegal data address"); the tool prints them with the ``mbtcp-tcp2rtu`` and
``mbtcp-client --serial`` commands that use them. The slaves of a bus share the serial settings: ``--all`` then reads
every address with these settings, to list the other slaves.

The order of the tries, from the most common to the least common:

- baud rates (``-b``): 9600, 19200, 38400, 115200, 57600, 4800, 2400, 1200, 14400, 28800, 76800, 230400 (a rate
  refused by the serial port is skipped);
- serial formats (``--parity``, ``--stopbits``): 8N1, 8E1 (the default of the Modbus serial line spec), 8O1, then 8N2
  (2 stop bits are only tried with no parity, unless ``--stopbits`` is given).

Each baud rate and format with all the addresses takes about 2.5 minutes with the default timeout (``-t``, 0.6 s),
every setting about 2 hours: give what you know.

.. code-block:: bash

    # at 9600 or 19200 baud, even parity only, slaves 1 to 10, then the other slaves of the bus
    mbtcp-rtu-scan -b 9600,19200 --parity E -a 1-10 --all /dev/ttyUSB0

On a terminal, the address in test is shown on the line of its setting. When no slave is found, the answers with a
bad CRC or from another address are listed: something answers, with other settings, or the line is noisy.
``--frames`` shows every frame. Exit status: 0 a slave is found, 1 no slave found or serial error, 2 invalid parameter,
130 interrupted.

.. warning::

    The tool only sends read requests, but it is a master: stop the usual master of the bus (PLC, SCADA, gateway)
    while it runs, two masters collide. The tries at a wrong baud rate also put meaningless bytes on the line.

RS-485 mode of the serial tools
-------------------------------

An USB-RS485 adapter switches its transceiver between send and receive by itself: nothing to set. The UART of an
embedded board often drives the transceiver with its RTS line: ``--rs485`` enables the RS-485 mode of the serial
driver (Linux), the kernel switches RTS around each frame with an exact timing.

- ``--rs485-rts-tx {high,low}``: RTS level while sending;
- ``--rs485-rts-rx {high,low}``: RTS level while receiving;
- ``--rs485-delay-before-tx S`` and ``--rs485-delay-before-rx S``: delays around a frame, 0 to 0.1 s (default: the
  value of the driver).

The RTS levels are logical: ``high`` is RTS asserted, which is a low voltage on the nRTS pin of most UARTs. A level
not given on the command line keeps the one of the driver when its RS-485 mode is already set (like by the
``rs485-rts-active-low`` property of the device tree): ``--rs485`` alone respects the configuration of the board.
Otherwise, the default is RTS high to send and low to receive (the only levels accepted on Windows). The log shows
the levels used, with ``(driver)`` for a level kept from the driver.

.. code-block:: bash

    # a board whose transceiver sends while RTS is not asserted (nRTS pin wired directly to the DE input)
    mbtcp-tcp2rtu --rs485 --rs485-rts-tx low --rs485-rts-rx high /dev/ttyRS485

``mbtcp-rtu-scan`` has the same options. The mode is applied again when a lost port is reopened. A driver
without RS-485 support (a pseudo-terminal, most USB adapters) refuses it at startup: the tool exits with the code 2.
On Windows, only the default levels and delays are accepted; macOS has no RS-485 mode. Without these options, the
RS-485 mode of the driver is not changed.

Stop of the gateways
--------------------

On SIGTERM (systemd, ``docker stop``), a gateway stops within about 5 s, even with a longer timeout ``-t``:

- ``mbtcp-tcp2rtu``: the request in progress on the serial line has 5 s at most to end. The waiting requests are never
  written on the line: their clients get exception 0x0A, a waiting broadcast is dropped and logged;
- ``mbtcp-rtu2tcp``: the broadcasts still waiting for the server are sent during these 5 s, the others are dropped and
  logged.

Ctrl-C is the same, except that ``mbtcp-tcp2rtu`` doesn't wait for the request in progress.

A serial port is for one tool at a time
---------------------------------------

Two masters on the same serial line mix their frames. The gateways, ``mbtcp-rtu-scan`` and ``mbtcp-client --serial``
open their port for themselves only: with a port already used by one of them, the next one stops with the error "is
already used by another program" and the exit code 1. A gateway, or ``mbtcp-client`` with ``-i``, that lost its port
(USB adapter unplugged) tries again until the port is free.

On Linux and macOS, this is a lock (``flock``) on the device: it doesn't stop a program that never takes this lock. On
Windows, the system refuses any second program.

Frames and debug messages
-------------------------

Two options, the same for every tool, write on the standard error:

- ``--frames`` (or ``-x``, like ``tcpdump -x``): the frames sent (Tx) and received (Rx), in hexadecimal,
  Modbus/TCP and Modbus/RTU;
- ``--debug`` (or ``-d``): the debug messages (sessions, refused requests, reconnections...), without the frames.

``-xd`` gives both. The frames contain the values read and written: check a log before you share it.

Commands of mbtcp-client and function codes
-------------------------------------------

``fc`` and the function code is the short name of a command, in decimal like in many device manuals:
``mbtcp-client fc3 0 -n 4`` (or ``fc03``) is ``mbtcp-client read-holding 0 -n 4``.

.. list-table::
   :header-rows: 1
   :widths: 20 12 38 30

   * - Function code
     - Short name
     - Command
     - Python method
   * - 1 (0x01)
     - ``fc1``
     - ``read-coils``
     - :meth:`~pyModbusTCP.client.ModbusClient.read_coils`
   * - 2 (0x02)
     - ``fc2``
     - ``read-discrete``
     - :meth:`~pyModbusTCP.client.ModbusClient.read_discrete_inputs`
   * - 3 (0x03)
     - ``fc3``
     - ``read-holding``
     - :meth:`~pyModbusTCP.client.ModbusClient.read_holding_registers`
   * - 4 (0x04)
     - ``fc4``
     - ``read-input``
     - :meth:`~pyModbusTCP.client.ModbusClient.read_input_registers`
   * - 5 (0x05)
     - ``fc5``
     - ``write-coil``
     - :meth:`~pyModbusTCP.client.ModbusClient.write_single_coil`
   * - 6 (0x06)
     - ``fc6``
     - ``write-register``
     - :meth:`~pyModbusTCP.client.ModbusClient.write_single_register`
   * - 15 (0x0F)
     - ``fc15``
     - ``write-coils``
     - :meth:`~pyModbusTCP.client.ModbusClient.write_multiple_coils`
   * - 16 (0x10)
     - ``fc16``
     - ``write-registers``
     - :meth:`~pyModbusTCP.client.ModbusClient.write_multiple_registers`
   * - 23 (0x17)
     - ``fc23``
     - ``write-read``
     - :meth:`~pyModbusTCP.client.ModbusClient.write_read_multiple_registers`
   * - 43 (0x2B/0x0E)
     - ``fc43``
     - ``read-device-id``
     - :meth:`~pyModbusTCP.client.ModbusClient.read_device_identification`

Output of mbtcp-client
----------------------

On a terminal, ``mbtcp-client`` prints a header and a table: the offset from the first address and the addresses
in decimal and hexadecimal, the registers in hexadecimal, unsigned, signed, binary and ASCII, the bits in a grid of
10 per row, the device identification objects with their names:

.. code-block:: none

    $ mbtcp-client -p 5020 read-holding 10 -n 3
    read-holding (FC 03) · localhost:5020 · unit 1 · 3 holding registers @ 10..12 · 2.8 ms

      Offset  Address  Addr hex     Hex  Unsigned  Signed  Binary               ASCII
      ──────  ───────  ────────  ──────  ────────  ──────  ───────────────────  ─────
           0       10    0x000A  0x0001         1       1  0000 0000 0000 0001  ..
           1       11    0x000B  0xFFFE     65534      -2  1111 1111 1111 1110  ..
           2       12    0x000C  0x4142     16706   16706  0100 0001 0100 0010  AB

    $ mbtcp-client -p 5020 read-coils 100 -n 15
    read-coils (FC 01) · localhost:5020 · unit 1 · 15 coils @ 100..114 · 4.6 ms

      Offset  Address  Addr hex  +0 +1 +2 +3 +4  +5 +6 +7 +8 +9
      ──────  ───────  ────────  ──────────────────────────────
           0      100    0x0064   1  0  1  1  0   0  0  0  0  0
          10      110    0x006E   0  0  0  0  1

      4 on, 11 off

For ``write-read`` (function 0x17), the table has a ``Written`` column with the value written at each address, and
``!`` marks a register read with another value than the one written (changed by the server in the same request).

With ``-i``, the table is refreshed in place (like ``watch``) and the values that changed are highlighted (and
marked ``*``) for a few seconds. ``--no-color`` (or the ``NO_COLOR`` environment variable) turns the colors off.
With ``--frames``, the frames of the last request are shown below the table; ``2> frames.log`` keeps all of them in a
file instead.

``-f/--format`` chooses another output, for a script:

- ``plain``: one ``address value`` line per item (``--hex`` and ``--signed`` choose the notation of the registers);
- ``csv``: ``timestamp,address,value`` lines, after a header line; a text of ``read-device-id`` that a
  spreadsheet would read as a formula (it starts with ``=``, ``+``, ``-`` or ``@``) gets a leading ``'``, so it is
  shown as text;
- ``json``: one JSON object per read (JSON Lines with ``-i``), with the full name of the command and its function
  code;
- ``auto`` (default): ``table`` on a terminal, ``plain`` otherwise (a pipe, a file), so the output of a script never
  changes.

.. code-block:: bash

    # registers 0 to 9, every 5 s, in a CSV file
    mbtcp-client -H 192.168.1.10 read-holding 0 -n 10 -i 5 -f csv > log.csv

Values on several registers
---------------------------

The Modbus specification only defines 16 bits registers, sent big endian. A 32 or 64 bits value is stored on 2 or 4
consecutive registers, in an order that each device chooses: there is no standard, see the documentation of the
device. ``read-holding``, ``read-input``, ``write-registers`` and ``write-read`` accept:

- ``-T/--type``: ``uint16`` (default), ``int16`` (1 register), ``uint32``, ``int32``, ``float32`` (2 registers),
  ``uint64``, ``int64``, ``float64`` (4 registers, IEEE 754 for the floats);
- ``-B/--byte-order``: the order of the bytes on the registers, in the notation of most Modbus software, ``A``
  being the most significant byte of the value.

==========  ===============================  ===================
Order       Name                             float32 3.14
==========  ===============================  ===================
``ABCD``    big endian (default)             ``4048 F5C3``
``CDAB``    word swap (common on PLCs)       ``F5C3 4048``
``BADC``    byte swap                        ``4840 C3F5``
``DCBA``    little endian                    ``C3F5 4840``
==========  ===============================  ===================

For a 64 bits value, ``CDAB`` reverses the order of the 4 registers (``GH EF CD AB``). With ``-T``, ``-n`` counts
values (``-n 2 -T float32`` reads 4 registers) and the table shows each value with its bits in hexadecimal (in the
``ABCD`` order) and its registers as read: to find the order of a device, read a known value with each order.

.. code-block:: none

    $ mbtcp-client -p 5020 read-holding 20 -n 2 -T float32 -B CDAB
    read-holding (FC 03) · localhost:5020 · unit 1 · 2 float32 CDAB @ 20..23 · 1.9 ms

      Offset  Address  Addr hex  Value         Hex  Registers
      ──────  ───────  ────────  ─────  ──────────  ─────────
           0       20    0x0014   3.14  0x4048F5C3  F5C3 4048
           2       22    0x0016   -2.5  0xC0200000  0000 C020

The ``plain`` and ``csv`` formats give the address of the first register of each value, ``--hex`` the bits of the
value; the ``json`` format adds the type and the byte order (NaN and infinities are the strings ``"nan"``,
``"inf"`` and ``"-inf"``). A negative value in exponent notation (``-1e-3``), ``-inf`` or ``-nan`` looks like an
option: write the values after ``--`` (``write-registers 0 -T float32 -- -1e-3``).

All the tools print their version (the one of pyModbusTCP) with ``-v/--version``.

The exit status of ``mbtcp-client`` is 0 on success, 1 if the request failed, 2 for an invalid parameter and 130 for
a request interrupted by Ctrl-C (Ctrl-C is the normal end of a read repeated with ``-i``: 0): it can be used in a
shell script. The one of ``mbtcp-server`` and of the gateways is 0 for a normal stop (Ctrl-C or SIGTERM), 1 if the
serial port can't be opened at startup (gateways only) and 2 for an invalid parameter, or if the server can't listen
(``mbtcp-server`` and ``mbtcp-tcp2rtu``).

Security
--------

Modbus/TCP has no authentication and no encryption: any host that can reach a server can read and write its data.
The server and the TCP to RTU gateway are designed to be safe by default:

- they listen on ``localhost`` by default: use ``-H`` with the address of the network interface that needs it
  (``0.0.0.0`` only if every network of the host is trusted);
- they listen on port 502 by default, the standard Modbus/TCP port, like the clients. On Linux, a port below 1024
  needs a privilege: never run them as root (or with sudo), use a free port (``-p 5020``) or see
  `Port 502 without root`_. Without the privilege, the error says so;
- ``-A/--allow`` restricts the clients to some IP addresses or networks, ``--read-only`` refuses every write;
- the TCP to RTU gateway only relays the standard data functions by default (no diagnostics, file records or vendor
  functions), ``--functions`` sets the list;
- the TCP to RTU gateway refuses broadcast requests (unit id 0) unless ``--allow-broadcast`` is set (and then only
  for the write functions);
- ``--max-connections-per-host`` (default 16) keeps a single client host from taking every connection, and the
  TCP to RTU gateway shares the serial line between the client hosts: their requests are served in turn (round
  robin), with at most 2 requests per host waiting for the line or in progress;
- the TCP to RTU gateway never writes a request with an invalid function code (0, or 0x80 to 0xFF) on the bus, nor
  a request of a standard function with a byte missing or bytes after its fields (a hidden frame for some slaves);
- the RTU to TCP gateway applies the same function list (``--functions``, ``--read-only``) to the frames of the serial
  line, and never relays to the server an invalid function code, nor a request of a standard function with a byte
  missing or bytes after its fields (exception 0x03, a broadcast is dropped);
- the delays (``-t``, ``-i``...) must be greater than 0 and less than an hour (3600 s), the rule of the
  ``ModbusClient`` timeout; ``--idle-timeout``, at most 4 h (14400 s); the end of frame delay ``-e``, at most 1 s; the
  serial rate greater than 0.

See also :doc:`../security`.

Port 502 without root
---------------------

.. include:: ../../examples/README.md
   :parser: myst_parser.sphinx_
   :start-after: ## Listen on the standard Modbus port 502 without root
   :end-before: ### In every case

.. note::

    This does not work with pipx, whose environments use links to the system interpreter (``setcap`` refuses them):
    install pyModbusTCP-cli in a dedicated virtual environment created with ``--copies``, then run
    ``venv/bin/mbtcp-server``. A command of the environment runs the interpreter of its first line (``python``,
    ``python3`` or ``python3.x``, depending on how pip was run): give the capability to the three of them.

Options
-------

The ``--help`` of each tool, as of this version. For the commands of ``mbtcp-client``, run
``mbtcp-client COMMAND --help`` (like ``mbtcp-client read-holding --help``).

mbtcp-server
~~~~~~~~~~~~

.. literalinclude:: ../_generated/help_server.txt
   :language: none

mbtcp-client
~~~~~~~~~~~~

.. literalinclude:: ../_generated/help_client.txt
   :language: none

mbtcp-tcp2rtu
~~~~~~~~~~~~~

.. literalinclude:: ../_generated/help_tcp2rtu.txt
   :language: none

mbtcp-rtu2tcp
~~~~~~~~~~~~~

.. literalinclude:: ../_generated/help_rtu2tcp.txt
   :language: none

mbtcp-rtu-scan
~~~~~~~~~~~~~~

.. literalinclude:: ../_generated/help_rtu-scan.txt
   :language: none
