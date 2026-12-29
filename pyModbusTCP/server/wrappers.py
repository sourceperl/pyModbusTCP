""" pyModbusTCP server: store wrappers, access rules stacked on a data store.

A wrapper is a data store that checks each access of a client request, then passes it to the store it wraps::

    store = AccessControl(ReadOnly(MemoryStore(), spaces=[Space.COILS]), write_hosts=['192.168.1.20'])

The rules only apply to the client requests: the application (store.app, transactions without context) always has a
full access. A refused access raises a ModbusException (the client gets the exception response).
"""

from __future__ import annotations

from collections.abc import Callable, Generator, Iterable
from contextlib import contextmanager
from enum import Enum
from typing import Any

from . import _validators
from ._common import client_ip
from .errors import IllegalDataAddress, IllegalFunction
from .store import (
    AppAccess,
    DataStore,
    Listener,
    RequestContext,
    Space,
    Transaction,
    _checked_space,
)


class Access(str, Enum):
    """The kind of an access of a client, given to the check of a wrapper (StoreWrapper.check(), the Guard function).

    Test it like a Space: ``access is Access.WRITE``. A str too, equal to its value: the rules written with the text
    (``access == 'read'``) still work, but a typo there is never found (``access == 'wirte'`` is always False), while
    ``Access.WIRTE`` is an AttributeError at once (and an error of the type checker).
    """

    READ = 'read'
    WRITE = 'write'

    def __str__(self) -> str:
        # the value in the messages ('read'), on every Python version (a str mixin gives 'Access.READ' since 3.12)
        return self.value


class _CheckedTransaction(Transaction):
    """A transaction that asks the wrapper before each access."""

    def __init__(self, wrapper: StoreWrapper, tx: Transaction, ctx: RequestContext) -> None:
        # ctx (public, of Transaction) is "RequestContext | None"; _ctx keeps the type of a client request (never
        # None here) for check(), without a narrowed override of ctx (a mutable attribute)
        self.ctx = ctx
        self._ctx = ctx
        self._wrapper = wrapper
        self._tx = tx

    def read(self, space: Space, address: int, count: int = 1) -> list[Any]:
        # checked before the rules: a rule always gets a Space (a text would never match "space is Space.COILS")
        space = _checked_space(space)
        self._wrapper.check(self._ctx, Access.READ, space, address, count)
        return self._tx.read(space, address, count)

    def write(self, space: Space, address: int, values: Iterable[Any]) -> None:
        space = _checked_space(space)
        values = list(values)
        self._wrapper.check(self._ctx, Access.WRITE, space, address, len(values))
        self._tx.write(space, address, values)


class StoreWrapper(DataStore):
    """Base class of the wrappers: override check() to refuse some accesses of the clients.

    The other attributes of the wrapped store (like MemoryStore.map()) are available on the wrapper, and its settings
    (its properties, like MemoryStore.lock_timeout) can be set on the wrapper: they are set on the wrapped store,
    with its checks. A subclass that needs an attribute with the name of one of them declares it in its class.
    """

    def __init__(self, store: DataStore) -> None:
        if not isinstance(store, DataStore):
            raise TypeError('store must be a DataStore')
        self.store = store

    def __repr__(self) -> str:
        return f'{type(self).__name__}({self.store!r})'

    def __getattr__(self, name: str) -> Any:
        # only called for a missing attribute: the extras of the wrapped store (map(), size()...)
        if name == 'store':
            raise AttributeError(name)
        return getattr(self.store, name)

    def __setattr__(self, name: str, value: Any) -> None:
        # a setting of the wrapped store: set there. An attribute of the wrapper with this name would hide it, the store
        # would keep its value without any error
        if self._is_store_setting(name):
            setattr(self.store, name, value)
        else:
            super().__setattr__(name, value)

    def _is_store_setting(self, name: str) -> bool:
        """True if name is a property of the wrapped store (under every wrapper), not declared by this wrapper."""
        # vars(): nothing is wrapped yet at the start of the constructor
        store = vars(self).get('store')
        if store is None or hasattr(type(self), name):
            return False
        while isinstance(store, StoreWrapper):
            store = store.store
        return isinstance(getattr(type(store), name, None), property)

    def check(self, ctx: RequestContext, access: Access, space: Space, address: int, count: int) -> None:
        """Check an access of a client request: raise a ModbusException to refuse it (default: allowed)."""

    @contextmanager
    def transaction(self, ctx: RequestContext | None = None) -> Generator[Transaction, None, None]:
        with self.store.transaction(ctx) as tx:
            yield tx if ctx is None else _CheckedTransaction(self, tx, ctx)

    def subscribe(self, listener: Listener, app_writes: bool = False, threaded: bool = False) -> Callable[[], None]:
        return self.store.subscribe(listener, app_writes, threaded)

    @property
    def app(self) -> AppAccess:
        return self.store.app


def _validate_spaces(spaces: Iterable[Space] | None) -> frozenset[Space]:
    """The read-only spaces of a ReadOnly: every space for None, else Space members only.

    A space given by its text ('coils') would never match the Space of an access: the wrapper would protect nothing,
    without any error. So anything but a Space is refused (TypeError), like a single str (read char by char).
    """
    if spaces is None:
        return frozenset(Space)
    if isinstance(spaces, (str, bytes)):
        raise TypeError(f'spaces must be an iterable of Space (like [Space.COILS]) or None, not a str: {spaces!r}')
    try:
        items = list(spaces)
    except TypeError:
        raise TypeError(f'spaces must be an iterable of Space (like [Space.COILS]) or None, not {spaces!r}') from None
    for item in items:
        if not isinstance(item, Space):
            hint = f' (Space({item!r}) for its value)' if item in {space.value for space in Space} else ''
            raise TypeError(f'spaces items must be Space members (like Space.COILS), not {item!r}{hint}')
    return frozenset(items)


class ReadOnly(StoreWrapper):
    """Refuse the client writes ("illegal function" exception), in every space or in some of them."""

    def __init__(self, store: DataStore, spaces: Iterable[Space] | None = None) -> None:
        """
        :param store: the wrapped store
        :param spaces: the read-only spaces, Space members (like [Space.COILS]); default: every space. Anything else
            (a space by its text, 'coils') raises TypeError: it would never match an access, the wrapper would protect
            nothing. An empty iterable protects no space.
        """
        super().__init__(store)
        self.spaces = _validate_spaces(spaces)

    def check(self, ctx: RequestContext, access: Access, space: Space, address: int, count: int) -> None:
        # == and not "is": a direct call of check() with the text ('write') is still right
        if access == Access.WRITE and space in self.spaces:
            raise IllegalFunction(f'{space.value} are read-only')


class AccessControl(StoreWrapper):
    """Allow the reads and the writes only to some client addresses or networks ("illegal function" exception).

    This filters on the source IP address, it's not an authentication.
    """

    def __init__(self, store: DataStore, read_hosts: Iterable[str] | None = None,
                 write_hosts: Iterable[str] | None = None) -> None:
        """
        :param store: the wrapped store
        :param read_hosts: IP addresses or networks allowed to read (like ['192.168.1.0/24']), None for every client,
            an empty list for no client
        :param write_hosts: IP addresses or networks allowed to write, None for every client, an empty list for no
            client
        """
        super().__init__(store)
        self._read_networks = _validators.validate_allowed_hosts(read_hosts, 'read_hosts')
        self._write_networks = _validators.validate_allowed_hosts(write_hosts, 'write_hosts')

    def check(self, ctx: RequestContext, access: Access, space: Space, address: int, count: int) -> None:
        # == and not "is": a direct call of check() with the text ('read') is still right
        networks = self._read_networks if access == Access.READ else self._write_networks
        if networks is None:
            return
        ip = client_ip((ctx.client.address, ctx.client.port))
        if ip is None or not any(ip in network for network in networks):
            raise IllegalFunction(f'{access} not allowed for {ctx.client.address}')


class Guard(StoreWrapper):
    """Check each client access with a function: check(ctx, access, space, address, count).

    access is an Access (Access.READ or Access.WRITE), space a Space. The function returns True to allow the access,
    False to refuse it ("illegal data address" exception), or raises a ModbusException for another exception code.
    Any other result than True (like None, a forgotten return, or 1) refuses the access too.
    """

    def __init__(self, store: DataStore, check: Callable[[RequestContext, Access, Space, int, int], bool]) -> None:
        super().__init__(store)
        # checked now: else every access of the clients would only fail with a "slave device failure" exception
        if not callable(check):
            raise TypeError('check must be a function: check(ctx, access, space, address, count)')
        self._check = check

    def check(self, ctx: RequestContext, access: Access, space: Space, address: int, count: int) -> None:
        allowed = self._check(ctx, access, space, address, count)
        if allowed is True:
            return
        raise IllegalDataAddress(f'{access} of {space.value} @{address} refused')
