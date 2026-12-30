""" pyModbusTCP utils functions """

import ipaddress
import operator
import re
import struct
from collections.abc import Iterable, Sequence
from typing import Any


###############
# bits function
###############
def get_bits_from_int(val_int: int, val_size: int = 16) -> list[bool]:
    """Get the list of bits of val_int integer (default size is 16 bits).

    Return bits list, the least significant bit first. Use list.reverse() for msb first.

    :param val_int: integer value
    :type val_int: int
    :param val_size: bit length of integer (word = 16, long = 32) (optional)
    :type val_size: int
    :returns: list of boolean "bits" (the least significant first)
    :rtype: list
    :raises ValueError: if val_size is negative: a size can't be negative, the empty list of a negative
                        size would look like the one of a size of 0
    :raises TypeError: if val_size is not an int
    """
    val_size = _checked_size(val_size, 'val_size', 0)
    bits = []
    # populate bits list with bool items of val_int
    for i in range(val_size):
        bits.append(bool((val_int >> i) & 0x01))
    # return bits list
    return bits


# short alias
int2bits = get_bits_from_int


def byte_length(bit_length: int) -> int:
    """Return the number of bytes needs to contain a bit_length structure.

    :param bit_length: the number of bits
    :type bit_length: int
    :returns: the number of bytes
    :rtype: int
    :raises ValueError: if bit_length is negative: a length can't be negative, the result would be a
                        negative (or zero) number of bytes
    :raises TypeError: if bit_length is not an int
    """
    return (_checked_size(bit_length, 'bit_length', 0) + 7) // 8


def test_bit(value: int, offset: int) -> bool:
    """Test a bit at offset position.

    :param value: value of integer to test
    :type value: int
    :param offset: bit offset (0 is lsb)
    :type offset: int
    :returns: value of bit at offset position
    :rtype: bool
    :raises ValueError: if offset is negative: the bit offsets start at 0 (the lsb)
    :raises TypeError: if offset is not an int
    """
    mask = 1 << _checked_size(offset, 'offset', 0)
    return bool(value & mask)


def set_bit(value: int, offset: int) -> int:
    """Set a bit at offset position.

    :param value: value of integer where set the bit
    :type value: int
    :param offset: bit offset (0 is lsb)
    :type offset: int
    :returns: value of integer with bit set
    :rtype: int
    :raises ValueError: if offset is negative: the bit offsets start at 0 (the lsb)
    :raises TypeError: if offset is not an int
    """
    mask = 1 << _checked_size(offset, 'offset', 0)
    return int(value | mask)


def reset_bit(value: int, offset: int) -> int:
    """Reset a bit at offset position.

    :param value: value of integer where reset the bit
    :type value: int
    :param offset: bit offset (0 is lsb)
    :type offset: int
    :returns: value of integer with bit reset
    :rtype: int
    :raises ValueError: if offset is negative: the bit offsets start at 0 (the lsb)
    :raises TypeError: if offset is not an int
    """
    mask = ~(1 << _checked_size(offset, 'offset', 0))
    return int(value & mask)


def toggle_bit(value: int, offset: int) -> int:
    """Return an integer with the bit at offset position inverted.

    :param value: value of integer where invert the bit
    :type value: int
    :param offset: bit offset (0 is lsb)
    :type offset: int
    :returns: value of integer with bit inverted
    :rtype: int
    :raises ValueError: if offset is negative: the bit offsets start at 0 (the lsb)
    :raises TypeError: if offset is not an int
    """
    mask = 1 << _checked_size(offset, 'offset', 0)
    return int(value ^ mask)


########################
# Word convert functions
########################
def word_list_to_long(val_list: list[int], big_endian: bool = True, long_long: bool = False) -> list[int]:
    """Word list (16 bits) to long (32 bits) or long long (64 bits) list.

    By default, word_list_to_long() use big endian order. For use little endian, set
    big_endian param to False. Output format could be long long with long_long.
    option set to True.

    :param val_list: list of 16 bits int value
    :type val_list: list
    :param big_endian: True for big endian/False for little (optional)
    :type big_endian: bool
    :param long_long: True for long long 64 bits, default is long 32 bits (optional)
    :type long_long: bool
    :returns: list of 32 bits int value (64 bits with long_long)
    :rtype: list
    :raises ValueError: if the number of words is not a multiple of 2 (4 with long_long): an extra word was ignored,
                        or if a word is not a 16 bits value (0 to 65535, like a register): it would overlap its
                        neighbor (a negative word: mask it, value & 0xFFFF)
    :raises TypeError: if a word is not an int
    """
    long_list = []
    block_size = 4 if long_long else 2
    if len(val_list) % block_size:
        raise ValueError(f'{len(val_list)} words: a {16 * block_size} bits value takes {block_size} words')
    val_list = _to_int_list(val_list, 'val_list')
    for index, word in enumerate(val_list):
        if not 0 <= word <= 0xFFFF:
            raise ValueError(f'val_list[{index}] = {word}: a word is a 16 bits value, between 0 and 65535')
    # populate long_list (len is half or quarter of 16 bits val_list) with 32 or 64 bits value
    for index in range(len(val_list) // block_size):
        start = block_size * index
        long = 0
        if big_endian:
            if long_long:
                long += (val_list[start] << 48) + (val_list[start + 1] << 32)
                long += (val_list[start + 2] << 16) + (val_list[start + 3])
            else:
                long += (val_list[start] << 16) + val_list[start + 1]
        else:
            if long_long:
                long += (val_list[start + 3] << 48) + (val_list[start + 2] << 32)
            long += (val_list[start + 1] << 16) + val_list[start]
        long_list.append(long)
    # return long list
    return long_list


# short alias
words2longs = word_list_to_long


def long_list_to_word(val_list: list[int], big_endian: bool = True, long_long: bool = False) -> list[int]:
    """Long (32 bits) or long long (64 bits) list to word (16 bits) list.

    By default long_list_to_word() use big endian order. For use little endian, set
    big_endian param to False. Input format could be long long with long_long
    param to True.

    A negative value is written in two's complement (-1 gives 0xFFFF, 0xFFFF): a value is an unsigned or a signed
    32 bits value (64 bits with long_long).

    :param val_list: list of 32 bits int value (64 bits with long_long)
    :type val_list: list
    :param big_endian: True for big endian/False for little (optional)
    :type big_endian: bool
    :param long_long: True for long long 64 bits, default is long 32 bits (optional)
    :type long_long: bool
    :returns: list of 16 bits int value
    :rtype: list
    :raises ValueError: if a value doesn't fit in 32 bits (64 bits with long_long), signed or not: its upper bits
                        would be lost
    :raises TypeError: if a value is not an int
    """
    size = 64 if long_long else 32
    val_list = _to_int_list(val_list, 'val_list')
    for index, val in enumerate(val_list):
        if not -(1 << size - 1) <= val < (1 << size):
            raise ValueError(f'val_list[{index}] = {val}: not a {size} bits value '
                             f'(from {-(1 << size - 1)} to {(1 << size) - 1})')
    word_list = []
    # populate 16 bits word_list with 32 or 64 bits value of val_list
    for val in val_list:
        word_block = [val & 0xffff, (val >> 16) & 0xffff]
        if long_long:
            word_block.append((val >> 32) & 0xffff)
            word_block.append((val >> 48) & 0xffff)
        if big_endian:
            word_block.reverse()
        word_list.extend(word_block)
    # return long list
    return word_list


# short alias
longs2words = long_list_to_word


##########################
# 2's complement functions
##########################
def get_2comp(val_int: int, val_size: int = 16) -> int:
    """Get the 2's complement of Python int val_int.

    :param val_int: int value to apply 2's complement
    :type val_int: int
    :param val_size: bit size of int value (word = 16, long = 32) (optional)
    :type val_size: int
    :returns: 2's complement result
    :rtype: int
    :raises ValueError: if mismatch between val_int and val_size, or if val_size is not at least 1:
                        a value has at least 1 bit (its sign bit)
    :raises TypeError: if val_size is not an int
    """
    val_size = _checked_size(val_size, 'val_size', 1)
    # avoid overflow
    if not (-1 << val_size - 1) <= val_int < (1 << val_size):
        err_msg = 'could not compute two\'s complement for %i on %i bits'
        err_msg %= (val_int, val_size)
        raise ValueError(err_msg)
    # test negative int
    if val_int < 0:
        val_int += 1 << val_size
    # test MSB (do two's comp if set)
    elif val_int & (1 << (val_size - 1)):
        val_int -= 1 << val_size
    return val_int


# short alias
twos_c = get_2comp


def get_list_2comp(val_list: list[int], val_size: int = 16) -> list[int]:
    """Get the 2's complement of Python list val_list.

    :param val_list: list of int value to apply 2's complement
    :type val_list: list
    :param val_size: bit size of int value (word = 16, long = 32) (optional)
    :type val_size: int
    :returns: 2's complement result
    :rtype: list
    """
    return [get_2comp(val, val_size) for val in val_list]


# short alias
twos_c_l = get_list_2comp


###############################
# IEEE floating-point functions
###############################
def decode_ieee(val_int: int, double: bool = False) -> float:
    """Decode Python int (32 or 64 bits integer) as an IEEE single or double precision format.

    Support NaN.

    :param val_int: a 32 or 64 bits integer as an int Python value
    :type val_int: int
    :param double: set to decode as a 64 bits double precision,
                   default is 32 bits single (optional)
    :type double: bool
    :returns: float result
    :rtype: float
    :raises ValueError: if val_int is not a 32 bits (64 bits with double) unsigned value, like a result of
                        word_list_to_long()
    :raises TypeError: if val_int is not an int
    """
    val_int = _to_int(val_int, 'val_int')
    size = 64 if double else 32
    if not 0 <= val_int < (1 << size):
        raise ValueError(f'val_int = {val_int}: not a {size} bits unsigned value (from 0 to {(1 << size) - 1})')
    # the same explicit byte order on both sides (never the native one): the bits of val_int are the bits of the float
    if double:
        return float(struct.unpack('>d', struct.pack('>Q', val_int))[0])
    else:
        return float(struct.unpack('>f', struct.pack('>I', val_int))[0])


def encode_ieee(val_float: float, double: bool = False) -> int:
    """Encode Python float to int (32 or 64 bits integer) as an IEEE single or double precision format.

    Support NaN.

    :param val_float: float value to convert
    :type val_float: float
    :param double: set to encode as a 64 bits double precision,
                   default is 32 bits single (optional)
    :type double: bool
    :returns: IEEE 32 bits (single precision) or 64 bits (double precision) as Python int
    :rtype: int
    :raises ValueError: if val_float is out of the range of a single precision float (about 3.4e38: double=True
                        for more), never an infinity in its place (an infinity or a NaN is encoded as is)
    :raises TypeError: if val_float is not a number (an int is converted)
    """
    try:
        if double:
            return int(struct.unpack('>Q', struct.pack('>d', val_float))[0])
        else:
            return int(struct.unpack('>I', struct.pack('>f', val_float))[0])
    except OverflowError:
        raise ValueError(f'{val_float!r} out of the range of a {64 if double else 32} bits float') from None
    except struct.error:
        raise TypeError(f'val_float must be a number, not {type(val_float).__name__}') from None


################
# misc functions
################
def crc16(frame: bytes) -> int:
    """Compute CRC16.

    :param frame: frame
    :type frame: bytes
    :returns: CRC16
    :rtype: int
    """
    crc = 0xFFFF
    for byte in frame:
        crc = _crc16_update(crc, byte)
    return crc


def _crc16_update(crc: int, byte: int) -> int:
    """The CRC16 of a frame with one more byte (0xFFFF: the one of an empty frame)."""
    crc ^= byte
    for _ in range(8):
        crc = (crc >> 1) ^ 0xA001 if crc & 1 else crc >> 1
    return crc


# one label of a hostname (1 to 63 chars: letters, digits, "-" or "_", no leading/trailing "-")
# re.ASCII: with re.IGNORECASE alone, [a-z] also matches some non-ASCII chars (like "K", the Kelvin sign, or
# "İ"), that the IDNA codec of the resolver may expand beyond 63 chars (UnicodeError at connect time)
_RE_HOST_PART_OK = re.compile('(?!-)[a-z0-9_-]{1,63}(?<!-)', re.IGNORECASE | re.ASCII)
# the last label of a hostname that is a number (decimal, octal or hexadecimal): the name is not a name, the resolver
# reads it as a legacy IPv4 address (inet_aton(): "192.168.1" is 192.168.0.1, "192.168.010.1" is 192.168.8.1,
# "2130706433" or "0x7f.1" is 127.0.0.1); a real top-level domain is never numeric (RFC 3696, section 2)
_RE_NUMERIC_LABEL = re.compile('[0-9]+|0x[0-9a-f]*', re.IGNORECASE | re.ASCII)
# max length of a hostname, without its final dot (RFC 1035: 255 bytes on the wire, 253 chars as text)
_HOSTNAME_MAX_LEN = 253
# the zone id of a link-local IPv6 address ("eth0" in "fe80::1%eth0"): an interface name (15 chars at most on Linux
# and the BSDs) or index (Windows)
_RE_ZONE_ID = re.compile('[a-z0-9_.-]{1,15}', re.IGNORECASE | re.ASCII)


def valid_host(host_str: str) -> bool:
    """Validate a host string.

    Can be an IPv4/6 address or a valid hostname. An IPv4 address is in its standard form only ("192.168.1.10"):
    a legacy form that the resolver would read as another address is refused, like a missing byte ("192.168.1" is
    192.168.0.1), a leading zero (octal: "192.168.010.1" is 192.168.8.1), a number or a hexadecimal value
    ("2130706433" and "0x7f.1" are 127.0.0.1). So is any name whose last label is a number. A hostname is at most
    253 chars (a final dot excluded) and ASCII only.

    A link-local IPv6 address (fe80::/10) is valid with its interface only ("fe80::1%eth0", "fe80::1%2"): every
    interface has an address in fe80::/64, the interface tells which link is meant. Without it, the target is
    ambiguous (refused), and an interface on another address is a configuration error (refused too).

    An internationalized domain name
    (IDN) is valid in its ASCII form (punycode, like ``'xn--caf-dma.fr'``), not in its Unicode form (``'café.fr'``).
    The conversion is left to the application: the codec of the standard library (``str.encode('idna')``) follows
    IDNA 2003, which differs from the current IDNA 2008 for some names (``'faß.de'`` would become ``'fass.de'``, another
    domain), the idna package of PyPI follows IDNA 2008.

    :param host_str: the host string to test
    :type host_str: str
    :returns: True if host_str is valid
    :rtype: bool
    """
    # an empty host or a NUL char (rejected by the system resolver functions) can't be valid
    if not host_str or '\x00' in host_str:
        return False
    # IPv4 or IPv6 valid address ?
    # the ipaddress module, not socket.inet_pton(): its result depends on the OS (the inet_pton() of macOS takes
    # "192.168.010.1", with a leading zero, that the resolver may read in octal), ipaddress is strict everywhere
    # (no leading zero since Python 3.9.5)
    address, sep, zone_id = host_str.partition('%')
    if sep:
        # an interface: only for a link-local IPv6 address
        ip = _ipv6_address(address)
        return ip is not None and _is_link_local(ip) and bool(_RE_ZONE_ID.fullmatch(zone_id))
    try:
        ipaddress.IPv4Address(host_str)
        return True
    except ValueError:
        pass
    ip = _ipv6_address(host_str)
    if ip is not None:
        # a link-local address needs its interface (see link_local_without_zone())
        return not _is_link_local(ip)
    # valid hostname ?
    # strip final dot, if present
    if host_str[-1] == '.':
        host_str = host_str[:-1]
    if not 0 < len(host_str) <= _HOSTNAME_MAX_LEN:
        return False
    # validate each part of the hostname (part_1.part_2.part_3)
    # fullmatch: a "$" anchor would accept a trailing newline (like "example.com\n")
    parts = host_str.split('.')
    if not all(_RE_HOST_PART_OK.fullmatch(part) for part in parts):
        return False
    # a numeric last label: a legacy form of IPv4 address for the resolver (another address than it looks like)
    return not _RE_NUMERIC_LABEL.fullmatch(parts[-1])


def link_local_without_zone(host_str: str) -> bool:
    """Return True for a link-local IPv6 address without its interface (like "fe80::1"): refused by valid_host(),
    a caller can give a specific error message for it."""
    ip = _ipv6_address(host_str)
    return ip is not None and _is_link_local(ip)


####################
# internal functions
####################

# the link-local IPv6 addresses: their interface (zone id) tells which link is meant
_IPV6_LINK_LOCAL = ipaddress.IPv6Network('fe80::/10')


def _is_link_local(ip: ipaddress.IPv6Address) -> bool:
    """True for a link-local IPv6 address (fe80::/10), the only ones with a zone id.

    Not IPv6Address.is_link_local: it is also True for an IPv4-mapped link-local address (::ffff:169.254.x.y) in some
    Python releases (3.13, the last security releases of 3.11), False in others (3.12.0 to 3.12.3): such an
    address is an IPv4 one, it has no zone id, and valid_host() gives the same result on every Python release.
    """
    return ip in _IPV6_LINK_LOCAL


def _ipv6_address(text: str) -> ipaddress.IPv6Address | None:
    """An IPv6 address without zone id ("%..."), None if text is not one."""
    if '%' in text:
        return None
    try:
        return ipaddress.IPv6Address(text)
    except ValueError:
        return None


# a byte -> its 8 bits as bool (LSB first)
_BYTE_TO_BITS = tuple(tuple(bool(byte >> bit & 1) for bit in range(8)) for byte in range(256))
# translation table for _pack_bits: '\x00'/'\x01' bytes -> '0'/'1' ascii digits
_BITS_TO_DIGITS = bytes.maketrans(b'\x00\x01', b'01')


def _pack_bits(bits: Sequence[Any]) -> bytes:
    """Pack a sequence of bits in bytes, with the modbus order (LSB first in each byte).

    Each item is evaluated as a bool (truthiness). Same result as a loop with set_bit(), but about 5x faster.

    :param bits: bits to pack
    :type bits: sequence
    :returns: bits packed in bytes (the last byte is padded with zeros)
    :rtype: bytes
    """
    try:
        bits_rev = reversed(bits)
    except TypeError:
        # a sized iterable that isn't a sequence (like a set)
        bits_rev = reversed(list(bits))
    # bit i of the integer is bits[i]: build its binary string from the last bit to the first one
    digits = bytes(map(bool, bits_rev)).translate(_BITS_TO_DIGITS)
    return int(digits, 2).to_bytes(byte_length(len(digits)), 'little') if digits else b''


def _unpack_bits(data: bytes, count: int) -> list[bool]:
    """Unpack the first count bits of bytes (modbus order: LSB first in each byte) as a list of bool.

    :param data: bytes with the bits (can be longer than needed)
    :type data: bytes
    :param count: number of bits to unpack
    :type count: int
    :returns: list of count bool
    :rtype: list
    """
    bits: list[bool] = []
    for byte in data[:byte_length(count)]:
        bits.extend(_BYTE_TO_BITS[byte])
    return bits[:count]


def _validate_bool(value: object, name: str) -> bool:
    """A flag (a setting of the client or the server, an option of a request): a bool only.

    0/1, a numpy bool, a string or None are refused (TypeError): a flag is never guessed from another type. The coil
    values are data, not flags: they also accept integers, like 0 and 1 (see _to_bool()).
    """
    if not isinstance(value, bool):
        raise TypeError(f'{name} must be a bool')
    return value


def _to_bool(value: Any, name: str) -> bool:
    """Return value as bool from a boolean-like integer (bool, int or any object with __index__).

    :raises TypeError: if value cannot be interpreted as a boolean
    """
    try:
        return bool(operator.index(value))
    except TypeError:
        raise TypeError(f"{name} must be a bool or an integer") from None


def _to_int(value: Any, name: str) -> int:
    """Return value as an int, accept only int-like objects (int, bool or any object with __index__).

    :raises TypeError: if value can't be used as an integer (str, float...)
    """
    try:
        return operator.index(value)
    except TypeError:
        raise TypeError(f"{name} must be an int") from None


def _to_index(value: Any, name: str) -> int:
    """Return value as an int for an address, a number of items or an id (like _to_int), a bool is refused.

    True would be the address (or the count) 1: a flag given in place of an address, by mistake. The values written
    (data, like a register value) keep _to_int, they accept a bool.

    :raises TypeError: for a bool, or a value that can't be used as an integer (str, float...)
    """
    if isinstance(value, bool):
        raise TypeError(f"{name} must be an int, not a bool")
    return _to_int(value, name)


def _to_bool_list(values: Iterable[Any], name: str) -> list[bool]:
    """Return values as a list of bool from boolean-like integers (bool, int or any object with __index__).

    :raises TypeError: if an item cannot be interpreted as a boolean
    """
    try:
        # Python bools (the usual case) are taken as is, without a function call
        return [val if type(val) is bool else bool(operator.index(val)) for val in values]
    except TypeError:
        raise TypeError(f"{name} items must be a bool or an integer") from None


def _to_int_list(values: Iterable[Any], name: str) -> list[int]:
    """Return values as a list of int, accept only int-like items (int, bool or any object with __index__).

    :raises TypeError: if an item can't be used as an integer (str, float...)
    """
    try:
        return list(map(operator.index, values))
    except TypeError:
        raise TypeError(f"{name} items must be an int") from None


def _checked_size(value: Any, name: str, minimum: int) -> int:
    """Return value as an int, a size, a length or an offset of at least minimum.

    A negative size is refused (ValueError), like the other out of range values of this module: it would
    silently give an empty list or a negative number of bytes, or fail later with the "negative shift count"
    of a shift by a negative number, that doesn't say which argument is wrong.

    :raises TypeError: if value can't be used as an integer (str, float...)
    :raises ValueError: if value is lower than minimum
    """
    value = _to_int(value, name)
    if value < minimum:
        raise ValueError(f'{name} = {value}: must be at least {minimum}')
    return value
