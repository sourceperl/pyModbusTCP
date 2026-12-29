""" pyModbusTCP server: the data store, where the server reads and writes the Modbus data.

Every request of a client runs in a transaction of the store::

    with store.transaction(ctx) as tx:
        tx.write(Space.HOLDING_REGISTERS, 10, [1, 2])
        values = tx.read(Space.HOLDING_REGISTERS, 0, 4)

A transaction is atomic: no other request (or application access) can run during it, and if an exception is raised
inside it, every value it wrote is restored. The changes are notified to the listeners (see DataStore.subscribe())
once the transaction is committed.

The application accesses the store with store.app (no request context): store.app.holding_registers.write(0, [1]).
"""

from __future__ import annotations

import itertools
import logging
import operator
import queue
import threading
import time
from abc import ABC, abstractmethod
from collections.abc import Callable, Generator, Iterable, Sequence
from contextlib import AbstractContextManager, contextmanager
from dataclasses import dataclass, field
from enum import Enum
from typing import Any, NamedTuple

from ..codec import ByteOrder, ByteOrder64, Codec, DataType, Number
from ..utils import _to_bool_list, _to_int_list, _validate_bool
from ._common import LogThrottle, logger
from .errors import IllegalDataAddress, SlaveDeviceBusy, SlaveDeviceFailure
from .session import ClientInfo


class Space(Enum):
    """The 4 Modbus data spaces."""

    COILS = 'coils'
    DISCRETE_INPUTS = 'discrete_inputs'
    HOLDING_REGISTERS = 'holding_registers'
    INPUT_REGISTERS = 'input_registers'

    @property
    def is_bit(self) -> bool:
        """True for the spaces of bits (coils and discrete inputs), False for the spaces of 16 bits registers."""
        return self in (Space.COILS, Space.DISCRETE_INPUTS)

    def check_values(self, values: Iterable[Any]) -> list[Any]:
        """Return values as a list of bool (space of bits) or of 16 bits int (space of registers).

        :raises TypeError: if an item is not a bool/int (str, float...)
        :raises ValueError: if a register value is out of the 0 to 65535 range
        """
        if self.is_bit:
            return _to_bool_list(values, 'values')
        words = _to_int_list(values, 'values')
        if words and (min(words) < 0 or max(words) > 0xFFFF):
            raise ValueError('a register value must be between 0 and 65535')
        return words


def _checked_space(space: Any) -> Space:
    """Return space if it is a Space, else raise TypeError with the right form.

    A space given by its text ('coils') or by a typo would fail later with an error that doesn't tell why (KeyError,
    AttributeError), or never match a rule: it is refused at once, with the Space to use.
    """
    if isinstance(space, Space):
        return space
    hint = ''
    if isinstance(space, str) and space in {member.value for member in Space}:
        hint = f' (Space({space!r}) for its value)'
    raise TypeError(f'space must be a Space (like Space.COILS), not {space!r}{hint}')


@dataclass(frozen=True)
class RequestContext:
    """Where a request comes from: given to the transactions, the store wrappers and the change listeners.

    The application accesses the store without context (None).
    """

    client: ClientInfo = field(default_factory=ClientInfo)
    unit_id: int = 0
    function_code: int = 0


class Change(NamedTuple):
    """A value changed by a transaction."""

    space: Space
    address: int
    old: Any
    new: Any


class WrittenRange(NamedTuple):
    """A range of addresses written in memory by a transaction: the values before and after the write.

    Some values of the range may be unchanged (written with the value they had): see ChangeEvent.changes.
    """

    space: Space
    address: int
    old: tuple[Any, ...]
    new: tuple[Any, ...]

    def count_changed(self) -> int:
        """The number of values of the range that changed (computed at C speed)."""
        return sum(map(operator.ne, self.old, self.new))


class ChangeEvent:
    """The changes of one committed transaction (one client request, or one application access).

    The event keeps the ranges written by the transaction (writes); the changes, value by value, are only computed
    when a listener reads them (changes, of()), once: the store never pays for a detail nobody reads.
    """

    __slots__ = ('_changes', 'ctx', 'writes')

    def __init__(self, ctx: RequestContext | None, changes: Iterable[Change] | None = None, *,
                 writes: Iterable[WrittenRange] = ()) -> None:
        """
        :param ctx: the context of the client request, None for the application
        :param changes: the changes value by value (default: computed from writes when they are read)
        :param writes: the ranges written, in the order of the transaction
        """
        self.ctx = ctx
        self.writes: tuple[WrittenRange, ...] = tuple(writes)
        self._changes: tuple[Change, ...] | None = None if changes is None else tuple(changes)

    def __repr__(self) -> str:
        return f'ChangeEvent(ctx={self.ctx!r}, changes={self.changes!r})'

    @property
    def by_client(self) -> bool:
        """True for the changes of a client request, False for an application write."""
        return self.ctx is not None

    @property
    def changes(self) -> tuple[Change, ...]:
        """The values changed by the transaction, each address at most once (its value before the transaction and
        after it), in the order of their first change. A value written back to its first value is not a change."""
        if self._changes is None and len(self.writes) == 1:
            # the usual case (every standard function): one range, each address once, the changed ones found at C speed
            space, address, olds, news = self.writes[0]
            self._changes = tuple(Change(space, address + i, olds[i], news[i])
                                  for i in itertools.compress(range(len(news)), map(operator.ne, olds, news)))
        if self._changes is None:
            first_last: dict[tuple[Space, int], list[Any]] = {}
            for space, address, olds, news in self.writes:
                for i, (old, new) in enumerate(zip(olds, news, strict=True)):
                    entry = first_last.get((space, address + i))
                    if entry is not None:
                        entry[1] = new
                    elif old != new:
                        first_last[(space, address + i)] = [old, new]
            # (a race of two threads computes it twice, with the same result)
            self._changes = tuple(Change(space, address, old, new)
                                  for (space, address), (old, new) in first_last.items() if old != new)
        return self._changes

    @property
    def size(self) -> int:
        """The number of values that the event holds (written values, or changes): its weight in memory."""
        if self.writes:
            return sum(len(written.new) for written in self.writes)
        return len(self.changes)

    def of(self, space: Space) -> tuple[Change, ...]:
        """The changes in a data space."""
        space = _checked_space(space)
        return tuple(change for change in self.changes if change.space is space)


# a listener of the changes, see DataStore.subscribe()
Listener = Callable[[ChangeEvent], None]


class Transaction(ABC):
    """The access to the data during a transaction (see DataStore.transaction())."""

    ctx: RequestContext | None

    @abstractmethod
    def read(self, space: Space, address: int, count: int = 1) -> list[Any]:
        """Read count values from address.

        :returns: a list of count bool (space of bits) or int (space of registers)
        :raises ModbusException: like IllegalDataAddress for an address out of the space
        :raises TypeError: if space is not a Space (like a text, 'coils')
        """

    @abstractmethod
    def write(self, space: Space, address: int, values: Iterable[Any]) -> None:
        """Write values from address (nothing is written if a part of the range is invalid).

        :raises ModbusException: like IllegalDataAddress for an address out of the space
        :raises TypeError, ValueError: for an invalid value (see Space.check_values()), TypeError if space is not a
            Space (like a text, 'coils')
        """


class DataStore(ABC):
    """Where the server reads and writes the Modbus data: the base class of every store and store wrapper."""

    @abstractmethod
    def transaction(self, ctx: RequestContext | None = None) -> AbstractContextManager[Transaction]:
        """Return a context manager that runs an atomic transaction (it gives a Transaction object).

        An exception raised in the with block restores the values written in it. A transaction opened in another one
        (same thread) is a part of it: its values are restored if it fails, and also if the outer one fails later.

        :param ctx: the context of a client request, None for the application
        """

    @abstractmethod
    def subscribe(self, listener: Listener, app_writes: bool = False, threaded: bool = False) -> Callable[[], None]:
        """Call listener with a ChangeEvent after each transaction that changed some values.

        :param listener: a function called with the ChangeEvent (its exceptions are logged)
        :param app_writes: also notify the writes of the application (by default, only the client requests)
        :param threaded: call the listener from a thread of the store instead of the thread that committed the
            transaction (the session thread of the client: its response waits for the listener); the events wait
            in a bounded queue, an event that doesn't fit is dropped (and logged). A threaded listener gets the events
            one at a time, in the order of the commits. Without it, the listener is called by the thread of each
            transaction, without the lock of the store: by several threads at once (sessions of several clients),
            and two events can come in another order than their commits (a listener that keeps the last value of an
            address can keep the older one)
        :returns: a function to call to unsubscribe
        :raises TypeError: if listener is not a function, app_writes or threaded not a bool
        :raises RuntimeError: if the thread of the threaded listeners can't be started (no thread left):
            the listener is not registered, a later call tries again
        """

    @property
    def app(self) -> AppAccess:
        """The access of the application to the data (no client context, the wrappers don't apply)."""
        return AppAccess(self)


# --- the in-memory store ---

def _lock_holder(ctx: RequestContext | None) -> str:
    """Who holds the lock of a MemoryStore, for its logs: a client request or the application."""
    if ctx is None:
        return 'the application'
    return f'a request of {ctx.client.address} (unit {ctx.unit_id}, function 0x{ctx.function_code:02X})'


@dataclass
class _Mapping:
    """A range of addresses whose values are computed (see MemoryStore.map())."""

    start: int
    count: int
    read: Callable[[int, int, RequestContext | None], Sequence[Any]]
    write: Callable[[int, list[Any], RequestContext | None], None] | None

    @property
    def end(self) -> int:
        return self.start + self.count


@dataclass(eq=False)  # compared by identity: unsubscribe() only removes its own entry, never an identical one
class _ListenerEntry:
    listener: Listener
    app_writes: bool
    threaded: bool


class _MemoryTransaction(Transaction):
    """A transaction of a MemoryStore: runs with the lock of the store, keeps a journal to roll back."""

    def __init__(self, store: MemoryStore, ctx: RequestContext | None) -> None:
        self.ctx = ctx
        self._store = store
        # journal of the memory writes (space, address, previous values, new values): restores the previous values
        # on an exception, gives the ranges written to the listeners once committed (see ChangeEvent)
        self._journal: list[tuple[Space, int, list[Any], list[Any]]] = []

    def read(self, space: Space, address: int, count: int = 1) -> list[Any]:
        space = _checked_space(space)
        values: list[Any] = []
        memory, start = self._store._data[space], self._store._start[space]
        for mapping, seg_address, seg_count in self._store._segments(space, address, count):
            if mapping is None:
                index = seg_address - start
                values.extend(memory[index:index + seg_count])
            else:
                values.extend(self._mapped_read(space, mapping, seg_address, seg_count))
        return values

    def _mapped_read(self, space: Space, mapping: _Mapping, address: int, count: int) -> list[Any]:
        """Call the read function of a mapping, check what it returns (a slave device failure if it's invalid)."""
        try:
            values = space.check_values(mapping.read(address, count, self.ctx))
        except (TypeError, ValueError) as e:
            self._store._mapped_log.event('Mapped read returned an invalid value: %(count)d error(s) (last: %(space)s '
                                          '@%(address)d: %(error)s)', space=space.value, address=address, error=e)
            raise SlaveDeviceFailure() from e
        if len(values) != count:
            self._store._mapped_log.event('Mapped read returned a wrong number of values: %(count)d error(s) (last: '
                                          '%(space)s @%(address)d: %(returned)d value(s), %(expected)d expected)',
                                          space=space.value, address=address, returned=len(values), expected=count)
            raise SlaveDeviceFailure()
        return values

    def write(self, space: Space, address: int, values: Iterable[Any]) -> None:
        space = _checked_space(space)
        values = space.check_values(values)
        if not values:
            return
        # checked first: nothing is written if a part of the range is invalid
        segments = self._store._segments(space, address, len(values))
        for mapping, _, _ in segments:
            if mapping is not None and mapping.write is None:
                raise IllegalDataAddress()
        memory, start = self._store._data[space], self._store._start[space]
        offset = 0
        for mapping, seg_address, seg_count in segments:
            seg_values = values[offset:offset + seg_count]
            offset += seg_count
            if mapping is not None:
                assert mapping.write is not None
                mapping.write(seg_address, seg_values, self.ctx)
                continue
            # the journal and the events give the Modbus addresses, the memory list starts at the first one
            index = seg_address - start
            old_values = memory[index:index + seg_count]
            # compare the whole slice at C speed: skip everything if nothing changes
            if old_values == seg_values:
                continue
            # (no comparison value by value here: done by ChangeEvent.changes, only if a listener reads it)
            self._journal.append((space, seg_address, old_values, seg_values))
            memory[index:index + seg_count] = seg_values

    @contextmanager
    def _nested(self) -> Generator[Transaction, None, None]:
        """A transaction nested in this one: an exception restores the values written in the nested one only, the outer
        one can catch it and go on."""
        savepoint = len(self._journal)
        try:
            yield self
        except BaseException:
            self._rollback(savepoint)
            raise

    def _rollback(self, savepoint: int = 0) -> None:
        """Cancel the writes, the last one first.

        :param savepoint: a length of the journal: only the writes done since are cancelled (default: every write)
        """
        for space, address, old_values, _ in reversed(self._journal[savepoint:]):
            index = address - self._store._start[space]
            self._store._data[space][index:index + len(old_values)] = old_values
        # the cancelled writes are not in the change event either
        del self._journal[savepoint:]

    def _committed_event(self) -> ChangeEvent | None:
        """The change event of the committed transaction, None if it changed nothing."""
        if not self._journal:
            return None
        event = ChangeEvent(self.ctx, writes=(WrittenRange(space, address, tuple(old), tuple(new))
                                              for space, address, old, new in self._journal))
        # a range is only journaled if it changes something: with a single range (every standard function), the
        # event has a change. With several, they may cancel out (a value written back): checked here, rarely
        if len(self._journal) > 1 and not event.changes:
            return None
        return event


def _checked_size(value: object, name: str) -> int:
    """A number of addresses: an int from 0 to 65536."""
    if isinstance(value, bool) or not isinstance(value, int) or not 0 <= value <= 0x10000:
        raise ValueError(f'{name} must be an int between 0 and 65536 (or a range of addresses)')
    return value


def _checked_count(value: object, name: str) -> int:
    """A bound of the notification queue: an int from 1."""
    count = _checked_int(value, name)
    if count < 1:
        raise ValueError(f'{name} must be at least 1')
    return count


def _checked_int(value: object, name: str) -> int:
    """An address or a number of addresses: an int, never a bool (its range is checked by the caller)."""
    if isinstance(value, bool) or not isinstance(value, int):
        raise TypeError(f'{name} must be an int')
    return value


def _checked_default_bit(value: Any) -> bool:
    """The startup value of the bits, like any value of a coil: a bool or an integer.

    Not bool(value): a text (like 'False', read in a configuration file) would set every bit to True.
    """
    try:
        bit: bool = Space.COILS.check_values([value])[0]
    except TypeError:
        raise TypeError(f'default_bit must be a bool, not {value!r}') from None
    return bit


def _checked_addresses(value: object, space: Space) -> range:
    """The addresses of a space: a number of addresses from 0 (int), or a range of addresses in 0 to 65535."""
    if isinstance(value, range):
        if value.step != 1 or not 0 <= value.start <= value.stop <= 0x10000:
            raise ValueError(f'the range of {space.value} must be a range of addresses in 0 to 65535, with a step '
                             f'of 1, not {value!r}')
        return value
    return range(_checked_size(value, f'the size of {space.value}'))


class MemoryStore(DataStore):
    """The default data store: the 4 Modbus data spaces in memory, thread-safe.

    Each space has size addresses from 0 (65536 by default). A space can have its own size, or its own range of
    addresses: MemoryStore(0, holding_registers=range(40_000, 41_000)) is a store with the holding registers 40000 to
    40999 only (a request out of this range gets an "illegal data address" exception). A range of addresses can also
    be computed at each access (see map()), even out of the addresses of its space.
    """

    # defaults of the settings below (properties, checked when set)
    _notify_queue_size: int = 10_000
    _notify_queue_values: int = 200_000
    _lock_timeout: float | None = 0.5
    _slow_transaction: float = 1.0

    @property
    def notify_queue_size(self) -> int:
        """Max number of change events waiting for the threaded listeners (default 10000): a slow listener can't
        make the memory grow without limit (with clients that write faster than it), the events that don't fit are
        dropped and logged. An int from 1: the queue of the threaded listeners is created at the first
        subscribe(..., threaded=True), with the value set at that time.

        :raises TypeError: if not an int
        :raises ValueError: if less than 1 (0 would be a queue without limit)
        """
        return self._notify_queue_size

    @notify_queue_size.setter
    def notify_queue_size(self, value: int) -> None:
        self._notify_queue_size = _checked_count(value, 'notify_queue_size')

    @property
    def notify_queue_values(self) -> int:
        """Max number of values (ChangeEvent.size, of all these events together) waiting for the threaded listeners
        (default 200000): an event holds up to 1968 values (a write of coils), so the number of events alone doesn't
        bound the memory. An event that doesn't fit is dropped and logged, like above; an event larger than this
        limit is only queued when nothing else waits. An int from 1, applied at once.

        :raises TypeError: if not an int
        :raises ValueError: if less than 1
        """
        return self._notify_queue_values

    @notify_queue_values.setter
    def notify_queue_values(self, value: int) -> None:
        self._notify_queue_values = _checked_count(value, 'notify_queue_values')

    @property
    def lock_timeout(self) -> float | None:
        """Max time (s) that a client request waits for the lock of the store (default 0.5 s), None to wait without
        limit.

        A transaction holds the lock of the whole store (every space, every client): a mapped function or a check
        that blocks (a device that doesn't answer) would make every request of every client wait with it, the server
        would answer nothing. With a limit, a request that can't get the lock in time gets exception 0x06 (slave
        device busy) at once, logged. The application (store.app) always waits. Only a limit: the transaction that
        blocks still holds the lock, until its function returns. A number from 0 (a single try) to
        threading.TIMEOUT_MAX, or None.

        The default is below the timeout of most clients (often 1 s): they get exception 0x06 rather than a timeout
        (and its retries, which would wait behind the lock too). A transaction in memory holds the lock less than a
        millisecond: the limit is only reached by user code that blocks (keep it shorter than half the shortest
        timeout of the clients).

        :raises TypeError: if not a number or None
        :raises ValueError: if negative, NaN or over threading.TIMEOUT_MAX
        """
        return self._lock_timeout

    @lock_timeout.setter
    def lock_timeout(self, value: float | None) -> None:
        if value is not None:
            if isinstance(value, bool) or not isinstance(value, (int, float)):
                raise TypeError('lock_timeout must be a number or None')
            if not 0 <= value <= threading.TIMEOUT_MAX:  # NaN fails too
                raise ValueError(f'lock_timeout must be between 0 and {threading.TIMEOUT_MAX:g} s '
                                 '(threading.TIMEOUT_MAX), or None to wait without limit')
            value = float(value)
        self._lock_timeout = value

    @property
    def slow_transaction(self) -> float:
        """A transaction that holds the lock of the store this time (s) or more is logged (default 1.0; a warning,
        one message per 10 s at most): a mapped function or a check too slow, which delays every other request.
        A number greater than 0 (math.inf: never logged).

        :raises TypeError: if not a number
        :raises ValueError: if 0 or less, or NaN
        """
        return self._slow_transaction

    @slow_transaction.setter
    def slow_transaction(self, value: float) -> None:
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            raise TypeError('slow_transaction must be a number')
        if not value > 0:  # NaN fails too
            raise ValueError('slow_transaction must be greater than 0 (math.inf to never log)')
        self._slow_transaction = float(value)

    def __init__(self, size: int = 0x10000, *, coils: int | range | None = None,
                 discrete_inputs: int | range | None = None, holding_registers: int | range | None = None,
                 input_registers: int | range | None = None,
                 default_bit: bool = False, default_word: int = 0) -> None:
        """Constructor

        :param size: number of addresses of each space, from 0 (default 65536, 0 for a store with mapped ranges only)
        :param coils: the coils, if different from size: their number (from address 0), or their addresses as a
            range (like range(100, 200): the coils 100 to 199)
        :param discrete_inputs: the discrete inputs, if different from size (a number or a range, like coils)
        :param holding_registers: the holding registers, if different from size (a number or a range, like coils)
        :param input_registers: the input registers, if different from size (a number or a range, like coils)
        :param default_bit: startup value of the coils and the discrete inputs (default False)
        :param default_word: startup value of the registers (default 0)
        :raises TypeError: if default_bit is not a bool (like the text 'False'), or default_word not an int
        :raises ValueError: if size, coils, discrete_inputs, holding_registers or input_registers is not an int between
            0 and 65536 (a value of another type too), nor a range in 0 to 65535 for the last four, or if default_word
            is out of 0 to 65535
        """
        sizes = {Space.COILS: coils, Space.DISCRETE_INPUTS: discrete_inputs,
                 Space.HOLDING_REGISTERS: holding_registers, Space.INPUT_REGISTERS: input_registers}
        default_bit = _checked_default_bit(default_bit)
        default_word = Space.HOLDING_REGISTERS.check_values([default_word])[0]
        self._data: dict[Space, list[Any]] = {}
        # the address of the first value of each space in memory (self._data[space][0])
        self._start: dict[Space, int] = {}
        for space, addresses in sizes.items():
            if addresses is None:
                addresses = range(_checked_size(size, 'size'))
            else:
                addresses = _checked_addresses(addresses, space)
            self._start[space] = addresses.start
            self._data[space] = [default_bit if space.is_bit else default_word] * len(addresses)
        self._maps: dict[Space, list[_Mapping]] = {space: [] for space in Space}
        self._lock = threading.Lock()
        # the transaction in progress in the current thread (a nested transaction joins it)
        self._local = threading.local()
        self._listeners: list[_ListenerEntry] = []
        self._listeners_lock = threading.Lock()
        self._notify_queue: queue.Queue[tuple[Listener, ChangeEvent]] | None = None
        # number of values in the events of the queue (see notify_queue_values), and its lock
        self._queued_values = 0
        self._queued_values_lock = threading.Lock()
        # dropped events: the first one is logged at once, then one message per 10 s at most
        self._dropped_log = LogThrottle(logger)
        # errors of the listeners (called on each write of a client): one message per 10 s at most
        self._listener_error_log = LogThrottle(logger, level=logging.ERROR)
        # invalid results of the mapped functions (called on each request of a client): one message per 10 s at most
        self._mapped_log = LogThrottle(logger, level=logging.ERROR)
        # the time the lock was taken (time.monotonic()), by whom (see _lock_holder()), and the logs of the slow
        # transactions and of the requests refused by lock_timeout
        self._locked_at = 0.0
        self._locked_by = ''
        self._slow_log = LogThrottle(logger)
        self._busy_log = LogThrottle(logger)

    def __repr__(self) -> str:
        # a space from 0 by its size, another one by its range of addresses (like the constructor arguments)
        spaces = ', '.join(f'{space.value}={self.addresses(space) if self._start[space] else self.size(space)}'
                           for space in Space)
        return f'MemoryStore({spaces})'

    def size(self, space: Space) -> int:
        """The number of addresses of a space in memory (the mapped ranges are not counted)."""
        return len(self._data[_checked_space(space)])

    def addresses(self, space: Space) -> range:
        """The addresses of a space in memory, like range(0, 65536) (the mapped ranges are not counted)."""
        space = _checked_space(space)
        start = self._start[space]
        return range(start, start + len(self._data[space]))

    # transactions

    @contextmanager
    def transaction(self, ctx: RequestContext | None = None) -> Generator[Transaction, None, None]:
        current: _MemoryTransaction | None = getattr(self._local, 'tx', None)
        if current is not None:
            # nested in the same thread (like a mapped function that uses the store): part of the same transaction
            with current._nested() as tx_nested:
                yield tx_nested
            return
        event: ChangeEvent | None = None
        sync_listeners: list[_ListenerEntry] = []
        self._acquire_lock(ctx)
        try:
            tx = _MemoryTransaction(self, ctx)
            self._local.tx = tx
            try:
                yield tx
            except BaseException:
                tx._rollback()
                raise
            finally:
                self._local.tx = None
            # committed; no listener (the usual case): no event at all. The threaded listeners get the event now,
            # with the lock: their queue has the events in the order of the commits (queued after the lock, a
            # transaction committed later could pass it)
            if self._listeners:
                event = tx._committed_event()
                if event is not None:
                    sync_listeners = self._notify_threaded(event)
        finally:
            self._release_lock()
        # the other listeners: in this thread, without the lock (they can use the store)
        if event is not None:
            for entry in sync_listeners:
                _call_listener(entry.listener, event, self._listener_error_log)

    def _acquire_lock(self, ctx: RequestContext | None) -> None:
        """Take the lock of the store for a transaction: a client request waits lock_timeout at most.

        :raises SlaveDeviceBusy: if a client request can't get the lock within lock_timeout
        """
        # before the lock is taken: an invalid ctx (like client=None) raises here, the lock would never be released
        locked_by = _lock_holder(ctx)
        timeout = self.lock_timeout
        if ctx is None or timeout is None:
            self._lock.acquire()
        elif not self._lock.acquire(timeout=timeout):
            # read without the lock: the transaction that holds it can end meanwhile (only a log)
            held, holder = time.monotonic() - self._locked_at, self._locked_by
            self._busy_log.event('Store busy: %(count)d request(s) refused (exception 0x06) after %(timeout)g s '
                                 '(lock_timeout), the lock held for %(held).1f s by %(holder)s: a mapped function or '
                                 'a check that blocks?', timeout=timeout, held=held, holder=holder)
            raise SlaveDeviceBusy()
        self._locked_at = time.monotonic()
        self._locked_by = locked_by

    def _release_lock(self) -> None:
        """Release the lock of the store, log a transaction that held it slow_transaction or more."""
        held, holder = time.monotonic() - self._locked_at, self._locked_by
        self._lock.release()
        if held >= self.slow_transaction:
            self._slow_log.event('Slow transaction: %(count)d transaction(s) held the lock of the store %(slow)g s or '
                                 'more (last: %(held).1f s, %(holder)s), every other request waited: a mapped function '
                                 'or a check too slow?', slow=self.slow_transaction, held=held, holder=holder)

    def _segments(self, space: Space, address: int, count: int) -> list[tuple[_Mapping | None, int, int]]:
        """Split a range in memory and mapped parts: [(mapping or None, address, count), ...].

        :raises IllegalDataAddress: if a part of the range is neither in memory nor mapped
        """
        if address < 0 or count < 0 or address + count > 0x10000:
            raise IllegalDataAddress()
        memory_start = self._start[space]
        memory_end = memory_start + len(self._data[space])
        maps = self._maps[space]
        # usual case: no mapped range in this space
        if not maps:
            if address < memory_start or address + count > memory_end:
                raise IllegalDataAddress()
            return [(None, address, count)]
        segments: list[tuple[_Mapping | None, int, int]] = []
        current, end = address, address + count
        while current < end:
            mapping = next((m for m in maps if m.start <= current < m.end), None)
            if mapping is not None:
                seg_end = min(end, mapping.end)
            else:
                if not memory_start <= current < memory_end:
                    raise IllegalDataAddress()
                # memory, until the end of the memory or the next mapped range
                next_start = min((m.start for m in maps if m.start > current), default=end)
                seg_end = min(end, memory_end, next_start)
            segments.append((mapping, current, seg_end - current))
            current = seg_end
        return segments

    # computed values

    def map(self, space: Space, address: int, count: int,
            read: Callable[[int, int, RequestContext | None], Sequence[Any]],
            write: Callable[[int, list[Any], RequestContext | None], None] | None = None) -> None:
        """Compute the values of a range of addresses at each access, instead of keeping them in memory.

        The functions run in the transaction (with the lock of the store): keep them fast. A mapped range can be
        beyond the size of its space (MemoryStore(size=0) for a store with mapped ranges only).

        Not in a transaction of this store (so not in a mapped function or a check of Guard either): map the ranges
        before the server starts, or between two transactions.

        :param space: the data space
        :param address: first address of the range
        :param count: number of addresses
        :param read: read(address, count, ctx) returns the count values from address (ctx is None for the
            application)
        :param write: write(address, values, ctx) for a writable range, None for a read-only range (a write gets an
            "illegal data address" exception). The store can't restore what this function did if the transaction
            fails afterwards: only the values in memory are restored.
        :raises ValueError: if the range overlaps another mapped range, or is out of 0 to 65535
        :raises TypeError: if space is not a Space (like a text, 'coils'), address or count not an int, read or write
            not a function
        :raises RuntimeError: if this thread is in a transaction of the store
        """
        space = _checked_space(space)
        address, count = _checked_int(address, 'address'), _checked_int(count, 'count')
        # checked now: these functions are only called by the first request on the range
        if not callable(read):
            raise TypeError('read must be a function')
        if write is not None and not callable(write):
            raise TypeError('write must be a function or None')
        if getattr(self._local, 'tx', None) is not None:
            # this thread holds the lock (not reentrant): to wait for it here would block the whole store forever
            raise RuntimeError("map() can't be called in a transaction of the store")
        if address < 0 or count < 1 or address + count > 0x10000:
            raise ValueError('a mapped range must be in the 0 to 65535 address range')
        new = _Mapping(address, count, read, write)
        with self._lock:
            if any(m.start < new.end and new.start < m.end for m in self._maps[space]):
                raise ValueError('a mapped range must not overlap another one')
            self._maps[space].append(new)
            self._maps[space].sort(key=lambda m: m.start)

    # notifications

    def subscribe(self, listener: Listener, app_writes: bool = False, threaded: bool = False) -> Callable[[], None]:
        # checked now: the listener is only called after the first change, and its errors are only logged
        if not callable(listener):
            raise TypeError('listener must be a function')
        entry = _ListenerEntry(listener, _validate_bool(app_writes, 'app_writes'), _validate_bool(threaded, 'threaded'))
        with self._listeners_lock:
            if threaded and self._notify_queue is None:
                notify_queue: queue.Queue[tuple[Listener, ChangeEvent]] = queue.Queue(maxsize=self.notify_queue_size)
                # the thread first: if it can't be started (RuntimeError, no thread left), nothing is registered and
                # a later subscribe() tries again (a queue without its thread would never call a listener)
                threading.Thread(target=self._notify_loop, args=(notify_queue,), daemon=True,
                                 name='MemoryStore notifications').start()
                self._notify_queue = notify_queue
            self._listeners.append(entry)

        def unsubscribe() -> None:
            with self._listeners_lock:
                if entry in self._listeners:
                    self._listeners.remove(entry)

        return unsubscribe

    def join_notifications(self) -> None:
        """Wait until the threaded listeners have processed every change event (useful in tests)."""
        notify_queue = self._notify_queue
        if notify_queue is not None:
            notify_queue.join()

    def _notify_threaded(self, event: ChangeEvent) -> list[_ListenerEntry]:
        """Queue the event for the threaded listeners (called with the lock of the store, never blocks).

        :returns: the other listeners of the event, to call in the thread of the transaction, without the lock
        """
        with self._listeners_lock:
            entries = list(self._listeners)
        sync_listeners: list[_ListenerEntry] = []
        for entry in entries:
            if not event.by_client and not entry.app_writes:
                continue
            if entry.threaded and self._notify_queue is not None:
                if not self._enqueue(self._notify_queue, entry.listener, event):
                    # never block the client: the listener is too slow, this event is lost
                    self._dropped_log.event('Threaded listener too slow: %(count)d change event(s) dropped (queue '
                                            'full: %(events)d events or %(values)d values at most)',
                                            events=self.notify_queue_size, values=self.notify_queue_values)
            else:
                sync_listeners.append(entry)
        return sync_listeners

    def _enqueue(self, notify_queue: queue.Queue[tuple[Listener, ChangeEvent]], listener: Listener,
                 event: ChangeEvent) -> bool:
        """Queue an event for a threaded listener, False if the queue is full (in events or in values)."""
        size = event.size
        with self._queued_values_lock:
            # an event larger than the limit alone: only when nothing else waits (else it could never be delivered)
            if self._queued_values and self._queued_values + size > self.notify_queue_values:
                return False
            try:
                notify_queue.put_nowait((listener, event))
            except queue.Full:
                return False
            self._queued_values += size
            return True

    def _notify_loop(self, notify_queue: queue.Queue[tuple[Listener, ChangeEvent]]) -> None:
        # this thread serves every threaded listener of the store, for the life of the store: it never ends on an
        # error of one of them. _call_listener() logs an Exception; a BaseException (like a sys.exit() in a listener)
        # ended the thread, without a log of the store: the next events of every threaded listener were never
        # delivered (once the queue full, dropped), and join_notifications() never returned
        while True:
            listener, event = notify_queue.get()
            try:
                _call_listener(listener, event, self._listener_error_log)
            except BaseException:  # noqa: BLE001
                self._listener_error_log.event('Error in a change listener: %(count)d error(s) (last: %(listener)r)',
                                               listener=listener, exc_info=True)
            finally:
                with self._queued_values_lock:
                    self._queued_values -= event.size
                notify_queue.task_done()


def _call_listener(listener: Listener, event: ChangeEvent, error_log: LogThrottle) -> None:
    """Call a listener: the transaction is committed, an error of the listener can't change it, it's logged."""
    try:
        listener(event)
    except Exception:  # noqa: BLE001
        error_log.event('Error in a change listener: %(count)d error(s) (last: %(listener)r)', listener=listener,
                        exc_info=True)


# --- the access of the application ---

class SpaceAccess:
    """The access of the application to one data space: store.app.coils, store.app.holding_registers..."""

    def __init__(self, store: DataStore, space: Space) -> None:
        self.store = store
        self.space = _checked_space(space)

    def __repr__(self) -> str:
        return f'{type(self).__name__}({self.space.value})'

    def read(self, address: int, count: int = 1) -> list[Any]:
        """Read count values from address.

        :raises IllegalDataAddress: if the range is out of the space
        """
        with self.store.transaction() as tx:
            return list(tx.read(self.space, address, count))

    def write(self, address: int, values: Iterable[Any]) -> None:
        """Write values from address (all or nothing).

        :raises IllegalDataAddress: if the range is out of the space
        :raises TypeError, ValueError: for an invalid value (a register is a 16 bits unsigned int)
        """
        with self.store.transaction() as tx:
            tx.write(self.space, address, values)


class RegistersAccess(SpaceAccess):
    """The access of the application to a space of registers, with typed values on 1, 2 or 4 registers.

    read_values() and write_values() take a :class:`~pyModbusTCP.codec.Codec` (any type and byte order). The
    shortcuts have one method per type: read_uint16(), write_int16()... on 1 register, read_uint32(),
    write_float64()... on 2 or 4 registers, with a :class:`~pyModbusTCP.codec.ByteOrder` (default ``ABCD``: the first
    register holds the most significant word). The 64 bits shortcuts also take a
    :class:`~pyModbusTCP.codec.ByteOrder64`, for the rare orders of 8 bytes; the 32 bits ones refuse it (ValueError).
    """

    def read_values(self, address: int, codec: Codec, count: int = 1) -> list[Number]:
        """Read count values of the type of codec (count * codec.words registers from address).

        :raises IllegalDataAddress: if a register is out of the space
        """
        return codec.decode(self.read(address, count * codec.words))

    def write_values(self, address: int, values: Sequence[Number], codec: Codec) -> None:
        """Write values of the type of codec from address (atomic: all the registers or nothing).

        :raises TypeError, ValueError: for a value that is not a value of the type (nothing is written)
        :raises IllegalDataAddress: if a register is out of the space
        """
        self.write(address, codec.encode(values))

    def read_uint16(self, address: int) -> int:
        """Read an unsigned 16 bits int on 1 register (like read(address)[0])."""
        return int(self.read_values(address, _UINT16)[0])

    def write_uint16(self, address: int, value: int) -> None:
        """Write an unsigned 16 bits int on 1 register (ValueError out of 0 to 65535)."""
        self.write_values(address, [value], _UINT16)

    def read_int16(self, address: int) -> int:
        """Read a signed 16 bits int (2's complement) on 1 register."""
        return int(self.read_values(address, _INT16)[0])

    def write_int16(self, address: int, value: int) -> None:
        """Write a signed 16 bits int (2's complement) on 1 register (ValueError out of -32768 to 32767)."""
        self.write_values(address, [value], _INT16)

    def read_uint32(self, address: int, byte_order: ByteOrder = ByteOrder.ABCD) -> int:
        """Read an unsigned 32 bits int on 2 registers."""
        return int(self.read_values(address, Codec(DataType.UINT32, byte_order))[0])

    def write_uint32(self, address: int, value: int, byte_order: ByteOrder = ByteOrder.ABCD) -> None:
        """Write an unsigned 32 bits int on 2 registers (ValueError out of 0 to 2**32 - 1)."""
        self.write_values(address, [value], Codec(DataType.UINT32, byte_order))

    def read_int32(self, address: int, byte_order: ByteOrder = ByteOrder.ABCD) -> int:
        """Read a signed 32 bits int (2's complement) on 2 registers."""
        return int(self.read_values(address, Codec(DataType.INT32, byte_order))[0])

    def write_int32(self, address: int, value: int, byte_order: ByteOrder = ByteOrder.ABCD) -> None:
        """Write a signed 32 bits int (2's complement) on 2 registers (ValueError out of -2**31 to 2**31 - 1)."""
        self.write_values(address, [value], Codec(DataType.INT32, byte_order))

    def read_float32(self, address: int, byte_order: ByteOrder = ByteOrder.ABCD) -> float:
        """Read an IEEE 754 single precision float on 2 registers."""
        return float(self.read_values(address, Codec(DataType.FLOAT32, byte_order))[0])

    def write_float32(self, address: int, value: float, byte_order: ByteOrder = ByteOrder.ABCD) -> None:
        """Write an IEEE 754 single precision float on 2 registers."""
        self.write_values(address, [value], Codec(DataType.FLOAT32, byte_order))

    def read_uint64(self, address: int, byte_order: ByteOrder | ByteOrder64 = ByteOrder.ABCD) -> int:
        """Read an unsigned 64 bits int on 4 registers."""
        return int(self.read_values(address, Codec(DataType.UINT64, byte_order))[0])

    def write_uint64(self, address: int, value: int, byte_order: ByteOrder | ByteOrder64 = ByteOrder.ABCD) -> None:
        """Write an unsigned 64 bits int on 4 registers (ValueError out of 0 to 2**64 - 1)."""
        self.write_values(address, [value], Codec(DataType.UINT64, byte_order))

    def read_int64(self, address: int, byte_order: ByteOrder | ByteOrder64 = ByteOrder.ABCD) -> int:
        """Read a signed 64 bits int (2's complement) on 4 registers."""
        return int(self.read_values(address, Codec(DataType.INT64, byte_order))[0])

    def write_int64(self, address: int, value: int, byte_order: ByteOrder | ByteOrder64 = ByteOrder.ABCD) -> None:
        """Write a signed 64 bits int (2's complement) on 4 registers (ValueError out of -2**63 to 2**63 - 1)."""
        self.write_values(address, [value], Codec(DataType.INT64, byte_order))

    def read_float64(self, address: int, byte_order: ByteOrder | ByteOrder64 = ByteOrder.ABCD) -> float:
        """Read an IEEE 754 double precision float on 4 registers."""
        return float(self.read_values(address, Codec(DataType.FLOAT64, byte_order))[0])

    def write_float64(self, address: int, value: float, byte_order: ByteOrder | ByteOrder64 = ByteOrder.ABCD) -> None:
        """Write an IEEE 754 double precision float on 4 registers."""
        self.write_values(address, [value], Codec(DataType.FLOAT64, byte_order))


# a 16 bits value is on 1 register: no word order (a byte swapped register: read_values() with a Codec)
_UINT16 = Codec(DataType.UINT16)
_INT16 = Codec(DataType.INT16)


class AppAccess:
    """The access of the application to a store (store.app): no client context, the wrappers don't apply."""

    def __init__(self, store: DataStore) -> None:
        self.store = store
        self.coils = SpaceAccess(store, Space.COILS)
        self.discrete_inputs = SpaceAccess(store, Space.DISCRETE_INPUTS)
        self.holding_registers = RegistersAccess(store, Space.HOLDING_REGISTERS)
        self.input_registers = RegistersAccess(store, Space.INPUT_REGISTERS)

    def transaction(self) -> AbstractContextManager[Transaction]:
        """An atomic transaction of the application, to change several values (of several spaces) at once."""
        return self.store.transaction(None)

    def read(self, space: Space, address: int, count: int = 1) -> list[Any]:
        """Read count values of a space from address."""
        return SpaceAccess(self.store, space).read(address, count)

    def write(self, space: Space, address: int, values: Iterable[Any]) -> None:
        """Write values in a space from address."""
        SpaceAccess(self.store, space).write(address, values)
