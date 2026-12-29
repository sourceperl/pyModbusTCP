Modbus/TCP server
=================

:class:`~pyModbusTCP.server.ModbusServer` answers the requests of Modbus/TCP clients (SCADA, HMI, PLC...). Each
client connection is served by its own thread.

Start and stop
--------------

.. code-block:: python

    from pyModbusTCP.server import ModbusServer

    server = ModbusServer(host='localhost', port=5020)
    # blocks until the server is stopped (by a signal handler, another thread or ctrl+c)
    server.start()

With ``no_block=True``, :meth:`~.ModbusServer.start` starts the server in a background thread and returns at once,
so the application keeps running:

.. code-block:: python

    server = ModbusServer(host='localhost', port=5020, no_block=True)
    host, port = server.start()
    print('listening on %s:%d' % (host, port))
    ...
    server.stop()

:meth:`~.ModbusServer.start` returns the address the server listens on: with ``port=0``, the operating system chooses
a free port. It raises :class:`~pyModbusTCP.server.errors.NetworkError` if the server can't listen (port already in
use, bad address...). :attr:`~.ModbusServer.is_running` tells if the server runs, :attr:`~.ModbusServer.active_sessions`
lists the connected clients.

:meth:`~.ModbusServer.stop` waits for the end of the requests being processed: once it returns, no client writes in the
data store anymore (to save it, for example). It waits 2 s at most: a slower function handler can still write later, a
warning is logged.

.. note::

    Port 502, the standard Modbus/TCP port, is a privileged port on Unix systems. Don't run the server as root to
    listen on it: use a port above 1023, or see "Listen on the standard Modbus port 502 without root" in the
    `examples README <https://github.com/sourceperl/pyModbusTCP/tree/master/examples>`_.

The data store
--------------

The server reads and writes the 4 Modbus data spaces in a data store, available as ``server.store``. The default one
is a :class:`~pyModbusTCP.server.MemoryStore`. The application accesses it with ``server.store.app``, at any time
(the access is thread-safe):

.. code-block:: python

    app = server.store.app

    # values seen by the clients
    app.input_registers.write(0, [230, 231, 229])
    app.discrete_inputs.write(0, [True, False])

    # values written by the clients
    set_point = app.holding_registers.read(10)[0]
    cmd = app.coils.read(0, 4)

.. list-table::
   :header-rows: 1
   :widths: 25 20 55

   * - Data space
     - Client access
     - Application access
   * - Coils (bits)
     - read and write
     - ``app.coils.read()``, ``app.coils.write()``
   * - Discrete inputs (bits)
     - read only
     - ``app.discrete_inputs.read()``, ``app.discrete_inputs.write()``
   * - Holding registers (16 bits)
     - read and write
     - ``app.holding_registers.read()``, ``app.holding_registers.write()``
   * - Input registers (16 bits)
     - read only
     - ``app.input_registers.read()``, ``app.input_registers.write()``

A register is a 16 bits unsigned int: a value out of 0 to 65535 raises a ``ValueError``, a value that is not an int
(a str, a float) a ``TypeError``. An address out of the space raises
:class:`~pyModbusTCP.server.IllegalDataAddress`, and nothing is written.

Each space has 65536 addresses by default. The sizes and the startup values are arguments of
:class:`~pyModbusTCP.server.MemoryStore`. A space takes a number of addresses from 0, or a ``range`` of addresses
when it doesn't start at 0:

.. code-block:: python

    from pyModbusTCP.server import MemoryStore, ModbusServer

    # 100 holding registers only (0 to 99): a client request beyond gets an "illegal data address" exception
    store = MemoryStore(0, holding_registers=100)
    server = ModbusServer(port=5020, store=store, no_block=True)

    # the holding registers 40000 to 40999 only, nothing else
    store = MemoryStore(0, holding_registers=range(40_000, 41_000))
    store.app.holding_registers.write(40_000, [1, 2, 3])

The addresses are always the Modbus ones, for the clients and the application (``store.addresses(space)`` gives the
range of a space). A device documentation in the Modicon notation (``40001`` for the first holding register) means
the addresses from 0: ``40001`` to ``41000`` is ``holding_registers=1000``.

Typed values
~~~~~~~~~~~~

The registers have a typed access for the values on several registers, with a :ref:`Codec <utils-codec>` (any type
and byte order), or with shortcuts for the common types, with a byte order (default ``ByteOrder.ABCD``: the first
register holds the most significant word):

.. code-block:: python

    from pyModbusTCP.codec import ByteOrder, Codec, DataType

    VOLTS = Codec(DataType.FLOAT32, ByteOrder.CDAB)
    regs = server.store.app.input_registers
    regs.write_values(20, [230.4, 231.0, 229.8], VOLTS)    # registers 20 to 25, atomic
    volts = regs.read_values(20, VOLTS, 3)

    regs.write_uint16(31, 500)            # unsigned 16 bits, register 31 (like write(31, [500]))
    regs.write_int16(30, -40)             # signed 16 bits, register 30
    regs.write_float32(0, 230.4)          # IEEE 754 single precision, registers 0 and 1
    regs.write_int32(2, -1500)            # 2's complement, registers 2 and 3
    regs.write_uint32(4, 123456, ByteOrder.CDAB)     # the least significant word first
    regs.write_uint64(6, 12_345_678_901)  # 64 bits counter, registers 6 to 9
    total = regs.read_float64(10)         # double precision, registers 10 to 13

There is a shortcut for each type of :class:`~pyModbusTCP.codec.DataType`. The 16 bits ones (``read_uint16()``,
``write_int16()``...) have no byte order: a 16 bits value is on 1 register (for a register with its bytes swapped, use
``read_values()`` with ``Codec(DataType.INT16, ByteOrder.BADC)``).

Transactions
------------

Every request of a client runs in a transaction of the store: no other request (or application access) can run
during it, and if it fails, every value it wrote is restored. The function "write/read multiple registers" (0x17)
writes then reads in one transaction: its response contains its own write, and if the read fails (an invalid
address), the values written in memory are restored (not what the ``write`` function of a mapped range did, see
"Computed values").

The application uses a transaction to change several values at once, even in several spaces: a client never sees a
part of the update.

.. code-block:: python

    with server.store.app.transaction() as tx:
        tx.write(Space.INPUT_REGISTERS, 0, [voltage, current])
        tx.write(Space.DISCRETE_INPUTS, 0, [alarm])

A transaction holds the lock of the store: keep it short. An exception raised in the ``with`` block restores the
values written in it, then goes on.

A transaction opened in another one, in the same thread, is a part of it: the listeners get a single event, after the
outer one. If the nested one fails and the outer one catches its exception, only the values written in the nested one
are restored. If the outer one fails, everything is restored.

Watch the changes
-----------------

Three ways to follow what the clients write, from the lightest to the most detailed:

- **React to a command** (a set point, a start order, a reset): map its address with a ``write`` function (see
  `Computed values`_). It runs in the request, for these addresses only, and can refuse the value with a
  :class:`~pyModbusTCP.server.ModbusException`. See the :doc:`../examples/server_mailbox` example.
- **Keep the application in sync** (a scan loop, like a PLC): read the values with ``store.app`` at each cycle. The
  server does nothing more for it.
- **Log or audit the writes**, or react to any change: subscribe a listener, below. A store without listener builds
  no event at all: the notifications cost nothing until something subscribes.

A listener is called once per request that changed some values, after the transaction is committed, with a
:class:`~pyModbusTCP.server.ChangeEvent`: the request context (client, unit id, function code), the ranges written
(``event.writes``, a :class:`~pyModbusTCP.server.WrittenRange` per range: its values before and after) and the
changes value by value (``event.changes``, ``event.of(space)``), computed from the ranges the first time a listener
reads them.

.. code-block:: python

    from pyModbusTCP.server import ChangeEvent, MemoryStore, Space

    def on_change(event: ChangeEvent) -> None:
        for change in event.of(Space.HOLDING_REGISTERS):
            print(f'register {change.address}: {change.old} -> {change.new} (by {event.ctx.client.address})')

    store = MemoryStore()
    store.subscribe(on_change)

- Only the values that really change are notified. A client that writes 5 in a register that already holds 5 gives no
  change for this register, and a request that changes nothing gives no event at all.
- Each address appears at most once in an event, with its value before the request (``old``) and after it (``new``).
  A standard function writes each address once, but a custom function or an application transaction can write the
  same register several times: for 5, then 7, then 9, the event has one change from 5 to 9. If the register ends with
  its value from before the request (5, then 7, then 5 again), there is no change.
- For a large write (up to 1968 coils), the ranges are cheaper than the changes: ``written.count_changed()`` counts the
  values changed in a range at C speed, without a ``Change`` per value.
- ``subscribe(..., app_writes=True)`` also notifies the writes of the application (``event.ctx`` is then ``None``).
- By default, the listener runs in the thread of the client session: the response waits for it, keep it short. The
  sessions of several clients run at once: so can the listener, and two events can come in another order than their
  requests (the listener of the first one may run after the one of the second). A listener that keeps a state (like the
  last value of each register) must be thread-safe, and should rather be threaded. With
  ``subscribe(..., threaded=True)``, it runs in a thread of the store, one event at a time, in the order of the commits,
  and never delays the clients. The events wait in a bounded queue (``MemoryStore.notify_queue_size``, 10000 events, and
  ``MemoryStore.notify_queue_values``, 200000 values written for all of them, about 15 MB at most): if the listener
  can't keep up, the events that don't fit are dropped, with a warning in the log (at most one per 10 s, with the
  count).
- The listener runs without the lock: it can use the store (like writing an acknowledge). The value it writes is not in
  the response of the request that triggered it.
- An exception raised by a listener is logged (with its traceback, one message per 10 s at most with the number of
  errors): the request is committed anyway, the client gets its response.

``subscribe()`` returns a function that unsubscribes the listener.

Computed values
---------------

A range of addresses can be computed at each access instead of being kept in memory (like a clock, or a value kept up
to date by the application):

.. code-block:: python

    def clock(address: int, count: int, ctx) -> list[int]:
        now = time.localtime()
        return [now.tm_hour, now.tm_min, now.tm_sec][address - 100:address - 100 + count]

    store = MemoryStore()
    store.map(Space.INPUT_REGISTERS, 100, 3, read=clock)

``read(address, count, ctx)`` returns the values (``ctx`` is ``None`` for the application). Give a ``write(address,
values, ctx)`` function for a writable range: without it, a write gets an "illegal data address" exception. If the
transaction fails afterwards, the store restores the values in memory, not what the ``write`` function did. A mapped
range can be beyond the size of its space: ``MemoryStore(0)`` is a store with mapped ranges only. A function that
returns a wrong number of values, or an invalid value, gives a "slave device failure" to the client (and an error in
the log). Call ``map()`` out of the transactions of the store (it raises ``RuntimeError`` in one): not in a mapped
function, for example.

The functions run in the transaction, with the lock of the whole store: every other request, of every client, waits
for them. Keep them fast, never wait for a device, a file or the network in them: a device that doesn't answer would
make the whole server mute. Read such a device in a thread of the application, and only return its last value:

.. code-block:: python

    last = {'temperature': 0}

    def poll_device() -> None:
        while True:
            last['temperature'] = read_device_temperature()   # slow, can block: out of the store
            time.sleep(1.0)

    threading.Thread(target=poll_device, daemon=True).start()
    store.map(Space.INPUT_REGISTERS, 200, 1, read=lambda address, count, ctx: [last['temperature']])

A transaction that holds the lock 1 s or more is logged (``MemoryStore.slow_transaction``). ``MemoryStore.lock_timeout``
bounds the wait of a client request for the lock: a request that can't get it in time gets exception 0x06 (slave
device busy) at once, logged, and the server keeps answering the other requests as soon as the lock is free. The
default, 0.5 s, is below the timeout of most clients (often 1 s): they get the exception rather than a timeout. A
transaction in memory holds the lock less than a millisecond, so only user code that blocks reaches it (``None``: no
limit). The application (``store.app``) always waits. The same holds for the check function of a
``Guard``, which also runs in the transaction.

A ``write`` function runs in the transaction of the request, and the store accesses it does join this transaction:
it can compute a result that the same request reads back. With function 0x17, a client writes a command and reads its
result in one request; a ``ModbusException`` raised by the function cancels the whole request: every value it wrote in
memory is restored. What the function did outside the store (or a function already run, if the read of 0x17 fails after
it) is not undone. See the :doc:`../examples/server_mailbox` example.

Access rules
------------

A wrapper is a store stacked on another one, that checks each access of a client:

.. code-block:: python

    from pyModbusTCP.server import Access, AccessControl, Guard, MemoryStore, ReadOnly, Space

    store = MemoryStore()
    store = ReadOnly(store, spaces=[Space.COILS])                   # the clients can't write the coils
    store = AccessControl(store, write_hosts=['192.168.1.20'])      # only the supervisor writes
    store = Guard(store, lambda ctx, access, space, address, count: address + count <= 1000)
    server = ModbusServer(port=5020, store=store)

- :class:`~pyModbusTCP.server.ReadOnly`: the writes of some spaces (default: every space) get an "illegal function"
  exception.
- :class:`~pyModbusTCP.server.AccessControl`: the reads and the writes are allowed to some client addresses or
  networks only ("illegal function" exception). ``read_hosts`` and ``write_hosts`` follow the convention of every
  allow list: ``None`` for every client, ``[]`` for no client at all.
- :class:`~pyModbusTCP.server.Guard`: a function ``check(ctx, access, space, address, count)`` (``access`` is
  :class:`~pyModbusTCP.server.Access` ``READ`` or ``WRITE``, ``space`` a :class:`~pyModbusTCP.server.Space`) returns
  ``True`` to allow an access, ``False`` to refuse it ("illegal data address"), or raises a
  :class:`~pyModbusTCP.server.ModbusException` for another code. Any other result (like ``None``, a forgotten
  ``return``) refuses the access too ("illegal data address").
- The settings of the wrapped store can be set on the wrapper (``store.lock_timeout = 0.2``): they apply to the
  ``MemoryStore`` under it.
- Derive :class:`~pyModbusTCP.server.StoreWrapper` and override its ``check()`` method for other rules.

Test ``access`` like ``space``, with the enum: ``access is Access.WRITE``. ``Access`` is a ``str`` too
(``Access.READ == 'read'``): a rule written with the text still works, but a typo there is never found
(``access == 'wirte'`` is always ``False``, the rule never applies), while ``Access.WIRTE`` fails at once.

A rule on the client tests ``ctx.client.ip`` (an ``ipaddress`` object, ``None`` if the address is not an IP address)
rather than the text of ``ctx.client.address``: an address has several texts (``'2001:DB8:0::1'`` and
``'2001:db8::1'`` are one address, two different ``str``), and a network is tested with ``in``. An IPv4 client of a
dual-stack server is an ``IPv4Address`` there, like for ``allowed_hosts`` and ``AccessControl``:

.. code-block:: python

    from ipaddress import ip_network

    from pyModbusTCP.server import Access, Guard, MemoryStore

    SCADA = ip_network('192.168.1.0/28')

    def check(ctx, access, space, address, count):
        return access is Access.READ or ctx.client.ip in SCADA

    store = Guard(MemoryStore(), check)

The rules only apply to the clients: the application (``store.app``) always has a full access. A refused access
raises an exception in the transaction: everything the request wrote is restored.

A wrapper checks a transaction by its request context: ``store.transaction(ctx)``, what the standard functions and
``req.transaction()`` do. A transaction without a context (``store.transaction()``, ``store.app``) is the access of
the application, never checked: a custom function must use ``req.transaction()`` (see `Custom functions`_).

:class:`~pyModbusTCP.server.AccessControl` and the ``allowed_hosts`` option of the server (see `Restrict the access`_)
both filter on the client address, but at different levels:

.. list-table::
   :header-rows: 1
   :widths: 22 39 39

   * -
     - ``allowed_hosts`` (ModbusServer)
     - :class:`~pyModbusTCP.server.AccessControl` (store wrapper)
   * - Checks
     - the TCP connection
     - each access to the data
   * - A refused client
     - is disconnected at once, before any request
     - stays connected, each refused request gets an "illegal function" exception
   * - Granularity
     - all or nothing
     - reads and writes apart
   * - Covers
     - every function: device identification, custom functions, fallback
     - only the functions that use the store
   * - Sessions
     - a refused client takes no session
     - a refused client takes a session (see ``max_connections``)

Use them together: ``allowed_hosts`` for the clients that can connect, ``AccessControl`` for what each of them can do
(like ``write_hosts`` for the ones that can write). See the :doc:`../examples/server_allow` example. Neither is an
authentication: both trust the source IP address, a firewall is still needed.

Custom functions
----------------

The server routes each request to the handler of its function code, in ``server.functions``. A handler takes a
:class:`~pyModbusTCP.server.Request` and returns the response PDU (bytes, the function code first). It raises a
:class:`~pyModbusTCP.server.ModbusException` (like :class:`~pyModbusTCP.server.IllegalDataAddress`) to answer with an
exception:

.. code-block:: python

    from pyModbusTCP.server import ModbusServer, Request, Space

    server = ModbusServer(port=5020)

    @server.function(0x41)
    def sum_of_two_registers(req: Request) -> bytes:
        (address,) = req.unpack('>H', 1, 3)             # a short request: "illegal data value"
        with req.transaction() as tx:                   # the store of the unit id, with the request context
            values = tx.read(Space.HOLDING_REGISTERS, address, 2)
        return req.reply('>I', sum(values))             # function code + a 32 bits unsigned int

- Open the transaction of a handler with ``req.transaction()``, never with ``req.store.transaction()`` or
  ``req.store.app``. ``req.transaction()`` carries the context of the request: the wrappers of the store
  (``ReadOnly``, ``AccessControl``, ``Guard``) check each access of the client, and ``MemoryStore.lock_timeout`` and
  the log of the slow transactions apply to it. Without a context, a transaction is the access of the application:
  any client could write through it what the wrappers refuse, and it waits for the lock without limit. Use the access
  of the application in a handler only for a value that the application writes on purpose (a counter of requests),
  never for a value or an address that comes from the client:

  .. code-block:: python

      with req.transaction() as tx:              # checked: the wrappers see this client
          tx.write(Space.HOLDING_REGISTERS, address, [value])

      with req.store.transaction() as tx:        # NOT checked: the access of the application, for any client
          tx.write(Space.HOLDING_REGISTERS, address, [value])

- A handler that makes a request wait (for another bus, a lock...) tests ``req.client_connected()`` just before it acts:
  ``False`` once the client has closed the connection, it no longer waits for the response. The call never blocks.
- ``req.unpack()`` and ``req.reply()`` use the byte order prefix of their :mod:`struct` format (``'<HH'`` for the
  little endian data of a private function...). Without prefix, a format is big endian, the byte order of Modbus
  (not the native order of :mod:`struct`). The function code of ``reply()`` is a single byte, before the fields.
- The response of a handler has 2 to 253 bytes and starts with the function code of the request (or this code + 0x80,
  an exception of exactly 2 bytes): a response with the function code alone (``req.reply()`` without field), a longer
  exception, or the response of another function, would be refused by the client. It is never sent, the client gets a
  "slave device failure" instead.
- The standard functions refuse a request that is not exactly the size of its fields (a missing byte, or a byte
  after them): "illegal data value", nothing is executed. A handler of the application gets the whole PDU:
  ``req.unpack()`` decodes a part of it and ignores the bytes after this part, so a handler checks the size itself
  (``if len(req.pdu) != 3: raise IllegalDataValue()``), above all a fallback that relays the request to a serial
  line.
- A standard function can be replaced, and called from the new handler (``STANDARD_FUNCTIONS[0x06](req)``). Don't
  limit the written values there: 0x10 and 0x17 write the same registers. Do it in the store, for every function (a
  ``write`` function of :meth:`~pyModbusTCP.server.MemoryStore.map`).
- ``del server.functions[code]`` removes a function ("illegal function" exception).
- ``ModbusServer(functions={})`` starts without any function, ``fallback=handler`` handles the function codes without
  handler (like a gateway that relays every request).
- An unexpected exception of a handler is logged, the client gets a "slave device failure" and its session goes on.
  The first error is logged at once with its traceback, then one message per 10 s at most, with the number of errors
  and the traceback of the last one: a client that triggers the same bug in a loop can't fill the disk.
- ``read_only=True`` only refuses the standard write functions: it doesn't know what a handler of the application does.
  A handler that writes data (a new function, or a standard one replaced) tests the mode itself, at each call (the
  mode can change while the server runs):

  .. code-block:: python

      from pyModbusTCP.server import IllegalFunction

      @server.function(0x42)
      def set_register(req: Request) -> bytes:
          if server.read_only:
              raise IllegalFunction()
          (address, value) = req.unpack('>HH', 1, 5)
          with req.transaction() as tx:
              tx.write(Space.HOLDING_REGISTERS, address, [value])
          return req.reply('>HH', address, value)

  A store wrapped in :class:`~pyModbusTCP.server.ReadOnly` refuses every write of the clients instead, whatever the
  function (see `Access rules`_).

See the :doc:`../examples/server_custom_function` example.

Several devices
---------------

To simulate several devices behind one address (like a gateway), give one store per unit id. A request for another
unit id gets a "gateway path unavailable" exception:

.. code-block:: python

    meter, valve = MemoryStore(), MemoryStore()
    server = ModbusServer(port=5020, store={1: meter, 2: valve})
    meter.app.input_registers.write_float32(0, 230.0)

``server.stores`` gives the stores by unit id (``server.store`` is only available with a single store). See the
:doc:`../examples/server_multi_unit` example.

Restrict the access
-------------------

The server has several protections, all set in the :class:`~pyModbusTCP.server.ModbusServer` constructor:

.. code-block:: python

    server = ModbusServer(
        host='192.168.1.10',                  # listen on this interface only (default: localhost)
        port=502,
        allowed_hosts=['192.168.1.0/24'],     # other clients are disconnected at once
        read_only=True,                       # the standard write functions get an "illegal function" exception
        max_connections=16,                   # simultaneous clients (default: 128)
        evict_idle=True,                      # when full, close the most idle session for a new client (default)
        max_connections_per_host=4,           # simultaneous connections of one client host (default: 16)
        ipv6_host_prefix=64,                  # an IPv6 client host is a /64 network (default), 128: by address
        idle_timeout=60,                      # close a session without request for 60 s (default: 300)
    )

When ``max_connections`` is reached, a new client takes the place of the most idle session (``evict_idle=True``, the
default): a session that never sent a whole request first (the oldest one), else the one with the oldest last request,
never a session processing a request. Connections held open without requests can't keep the real clients out until
``idle_timeout``. ``max_connections_per_host`` is checked before: a host at its limit is refused, it never closes the
sessions of the others. A client that keeps a connection open between rare requests can find it closed when the server
is full, and must reconnect (``ModbusClient`` does it with ``auto_open``, the default). ``evict_idle=False`` refuses
the new clients instead.

Like every allow list of pyModbusTCP, ``allowed_hosts`` is ``None`` for every client (the default) and ``[]`` for no
client at all: the server then refuses every connection, and logs a warning at startup (an empty list from a
configuration is often a mistake).

The arguments after ``no_block`` are keyword-only: ``ModbusServer('192.168.1.10', 502, read_only=True)``. A flag
(``no_block``, ``ipv6``, ``dual_stack``, ``read_only``, ``evict_idle``) is a ``bool`` only (``TypeError`` for ``1``,
``0`` or ``None``), like the flags of the client.

An IPv6 server (``ipv6=True``) only accepts IPv6 clients, on every system: on ``'::'``, it listens on every IPv6
interface and never on the IPv4 ones (the option ``IPV6_V6ONLY`` of its socket is always set, never left to the system
default, which is a dual stack on Linux). ``dual_stack=True`` accepts the IPv4 clients too, as IPv4-mapped addresses
(``::ffff:192.168.1.10``):

.. code-block:: python

    server = ModbusServer(host='::', port=5020, ipv6=True)                    # every IPv6 interface, no IPv4
    server = ModbusServer(host='::', port=5020, ipv6=True, dual_stack=True)   # every IPv6 and IPv4 interface

``dual_stack=True`` needs ``host='::'``: an IPv4 client only reaches an IPv6 socket bound to the wildcard address
(or, on Linux, to an IPv4-mapped address like ``'::ffff:192.168.1.10'``). With another host, like ``'::1'`` or
``'localhost'`` (``::1`` with ``ipv6=True``), it is refused (``ValueError``): no IPv4 client could reach the server.
For the loopback in IPv4 and IPv6, start two servers (``'127.0.0.1'`` and ``'::1'`` with ``ipv6=True``) on the same
store.

A host given as an IP address must be of the IP version of the socket: an IPv6 address needs ``ipv6=True``, an IPv4
address (``'127.0.0.1'``, ``'0.0.0.0'``) is refused with it (``ValueError``, ``NetworkError`` from ``start()`` if
``host`` or ``ipv6`` was changed after the constructor). A hostname is resolved in the IP version of the socket
(``'localhost'`` is ``127.0.0.1`` by default, ``::1`` with ``ipv6=True``).

An IPv6 client host is a /64 network by default: a host usually gets a whole /64 and can use any of its addresses,
so counting by address (``ipv6_host_prefix=128``) only fits a network where a host can't choose its addresses (static
addresses, no SLAAC, source address filtering on the switches). The clients of one IPv6 LAN share a /64, like the
clients behind a NAT: raise ``max_connections_per_host`` for them.

These settings can also be changed later, even while the server runs: ``allowed_hosts``, ``read_only``,
``max_connections``, ``evict_idle``, ``max_connections_per_host``, ``ipv6_host_prefix``, ``request_timeout`` and
``idle_timeout`` are properties, a new value is checked like the constructor argument (``ValueError`` or ``TypeError``,
nothing changed) and applies at once. A new ``allowed_hosts`` filters the next connections and closes the sessions of
the clients it no longer allows; a lower ``max_connections`` only refuses (or evicts for) the next connections, the
sessions over it are kept. ``allowed_hosts`` is a tuple: set a new value, never change it in place. ``host``, ``port``,
``no_block``, ``ipv6`` and ``dual_stack`` are properties too, checked the same way, but applied by the next ``start()``.

.. code-block:: python

    server.allowed_hosts = ['192.168.1.0/24', '10.0.0.5']    # applied at once, other clients disconnected
    server.read_only = True                                   # from the next request

``allowed_hosts`` filters on the source IP address: it's not an authentication. See :doc:`../security` for the
deployment recommendations and the limits of these protections.

Device identification
---------------------

To answer the "Read Device Identification" function (0x2B/0x0E), give a
:class:`~pyModbusTCP.server.DeviceIdentification` to the server:

.. code-block:: python

    from pyModbusTCP.server import DeviceIdentification, ModbusServer

    device_id = DeviceIdentification(vendor_name=b'ACME', product_code=b'PLC-42', major_minor_revision=b'1.0',
                                     objects_by_id={0x80: b'serial 1234'})  # extended objects, ids 0x80 to 0xFF
    server = ModbusServer(port=5020, device_id=device_id)

``objects_by_id`` has the name of the dictionary of the client response
(:class:`~pyModbusTCP.client.DeviceIdentificationResponse`); its former name ``objects_id`` still works, with a
``DeprecationWarning``.

Every object of the device identification can be read by any client: don't publish more than needed.

Without a ``device_id``, the server doesn't support this function: a read device identification gets the exception 0x01
(illegal function), like the other MEI types of the function 0x2B. An unknown read device id code gets 0x03 (illegal
data value), an unknown object in an individual access (read device id code 4) gets 0x02 (illegal data address), a
stream access (codes 1 to 3) from an unknown object restarts at object 0, as the spec requires. The stream levels are
cumulative, as in the spec: code 1 reads the basic objects (0x00 to 0x02), code 2 the basic and the regular ones (0x00
to 0x7F), code 3 all of them (0x00 to 0xFF).

Logs
----

The server logs on the ``pyModbusTCP.server`` logger: the listen address at the ``INFO`` level, the refused
connections at the ``WARNING`` level, the errors of user code at the ``ERROR`` level, and the session events (new
client, refused or malformed request) at the ``DEBUG`` level.

.. code-block:: python

    import logging

    logging.basicConfig(level=logging.INFO)
    logging.getLogger('pyModbusTCP.server').setLevel(logging.DEBUG)

The frames received (Rx) and sent (Tx) are logged at the ``DEBUG`` level on a child logger,
``pyModbusTCP.server.frames``, with the address of the client, the MBAP header (in brackets) and the PDU::

    DEBUG:pyModbusTCP.server.frames:(192.168.1.20:52318) Rx [8F 8A 00 00 00 06 01] 03 00 00 00 02
    DEBUG:pyModbusTCP.server.frames:(192.168.1.20:52318) Tx [8F 8A 00 00 00 07 01] 03 04 00 00 00 00

Its level can be set apart, for the frames only or for everything but the frames:

.. code-block:: python

    # the frames only
    logging.getLogger('pyModbusTCP.server.frames').setLevel(logging.DEBUG)

    # the session events without the frames
    logging.getLogger('pyModbusTCP.server').setLevel(logging.DEBUG)
    logging.getLogger('pyModbusTCP.server.frames').setLevel(logging.WARNING)

The frames contain the values read and written, and there are two lines per request, without limit: only log them for a
diagnosis, and check a log before you share it.

Migrating from DataBank and DataHandler
---------------------------------------

The data model of the server changed in 0.4.0, without compatibility with the previous versions:

.. list-table::
   :header-rows: 1
   :widths: 45 55

   * - Before
     - Now
   * - ``ModbusServer(data_bank=DataBank())``
     - ``ModbusServer(store=MemoryStore())``
   * - ``server.data_bank.set_holding_registers(0, [1, 2])``
     - ``server.store.app.holding_registers.write(0, [1, 2])``
   * - ``server.data_bank.get_coils(0, 4)``
     - ``server.store.app.coils.read(0, 4)``
   * - ``DataBank(h_regs_size=100, coils_size=0, ...)``
     - ``MemoryStore(0, holding_registers=100)``
   * - A method returning ``None`` for an address out of the space
     - :class:`~pyModbusTCP.server.IllegalDataAddress` is raised
   * - ``DataBank.on_holding_registers_change()`` (one call per register)
     - ``store.subscribe(listener)`` (one :class:`~pyModbusTCP.server.ChangeEvent` per request)
   * - ``DataBank(virtual_mode=True)`` with an overridden ``get_*()`` method
     - ``MemoryStore(0)`` and ``store.map(space, address, count, read)``
   * - A ``DataHandler`` subclass that filters the clients
     - :class:`~pyModbusTCP.server.AccessControl`, :class:`~pyModbusTCP.server.ReadOnly`,
       :class:`~pyModbusTCP.server.Guard` or a :class:`~pyModbusTCP.server.StoreWrapper` subclass
   * - ``DataHandler.Return(exp_code=EXP_DATA_ADDRESS)``
     - ``raise IllegalDataAddress()``
   * - ``srv_info.client.address``
     - ``ctx.client.address`` (a :class:`~pyModbusTCP.server.RequestContext`, also with the unit id and the function
       code)
   * - ``ext_engine=engine(session_data)``
     - ``functions={}, fallback=handler(request)`` (a handler returns the response PDU, raises a
       :class:`~pyModbusTCP.server.ModbusException`)

Two behaviors changed: an exception of a change listener no longer gives a "slave device failure" to the client (the
request is committed, the error is logged), and ``read_only=True`` now also applies to a fallback handler.

.. seealso::

    - :class:`~pyModbusTCP.server.ModbusServer` in the API reference, for all the options.
    - The server :doc:`examples <../examples/index>`.
    - ``mbtcp-server``, a ready to use :doc:`command line server <tools>`.
