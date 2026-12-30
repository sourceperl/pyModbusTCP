""" Test of pyModbusTCP.utils """

import math
import random
import unittest
from collections.abc import Iterator, Sequence
from typing import Any

from pyModbusTCP.utils import (
    _pack_bits,
    _unpack_bits,
    byte_length,
    decode_ieee,
    encode_ieee,
    get_2comp,
    get_bits_from_int,
    get_list_2comp,
    int2bits,
    long_list_to_word,
    longs2words,
    reset_bit,
    set_bit,
    toggle_bit,
    twos_c,
    twos_c_l,
    valid_host,
    word_list_to_long,
    words2longs,
)
from pyModbusTCP.utils import test_bit as get_bit


class TestUtils(unittest.TestCase):
    """ pyModbusTCP.utils function test class. """

    def test_get_bits_from_int(self) -> None:
        """Test function get_bits_from_int and it's short alias int2bits."""
        # default bits list size is 16
        self.assertEqual(len(get_bits_from_int(0)), 16)
        # for 8 size (positional arg)
        self.assertEqual(len(get_bits_from_int(0, 8)), 8)
        # for 32 size (named arg)
        self.assertEqual(len(get_bits_from_int(0, val_size=32)), 32)
        # test binary decode
        self.assertEqual(int2bits(0x0000), [False]*16)
        self.assertEqual(int2bits(0xffff), [True]*16)
        self.assertEqual(int2bits(0xf007), [True]*3 + [False]*9 + [True]*4)
        self.assertEqual(int2bits(6, 4), [False, True, True, False])

    def test_negative_size_and_offset(self) -> None:
        """A negative size, length or bit offset is refused, it is never silently ignored."""
        # a negative size gave the empty list of a size of 0, a negative length a negative byte count
        self.assertRaises(ValueError, get_bits_from_int, 5, -1)
        self.assertRaises(ValueError, byte_length, -9)
        self.assertEqual(get_bits_from_int(5, 0), [])
        self.assertEqual(byte_length(0), 0)
        # a size of 0 (or negative) has no sign bit: the error names the argument, not a shift
        with self.assertRaisesRegex(ValueError, 'val_size = 0: must be at least 1'):
            get_2comp(0, 0)
        self.assertRaises(ValueError, get_2comp, 0, -1)
        self.assertRaises(ValueError, get_list_2comp, [0], 0)
        # the bit offsets start at 0 (the lsb)
        for func in (get_bit, set_bit, reset_bit, toggle_bit):
            with self.subTest(func=func.__name__):
                self.assertRaises(ValueError, func, 1, -1)
        # a size, a length or an offset that is not an int
        self.assertRaises(TypeError, get_bits_from_int, 5, 1.5)
        self.assertRaises(TypeError, byte_length, '8')
        self.assertRaises(TypeError, get_2comp, 0, None)
        self.assertRaises(TypeError, get_bit, 1, 0.5)

    def test_ieee(self) -> None:
        """Test IEEE functions: decode_ieee and encode_ieee."""
        # test IEEE NaN
        self.assertTrue(math.isnan(decode_ieee(0x7fc00000)))
        self.assertEqual(encode_ieee(float('nan')), 0x7fc00000)
        # test +/- infinity
        self.assertTrue(math.isinf(decode_ieee(0xff800000)))
        self.assertTrue(math.isinf(decode_ieee(0x7f800000)))
        # test big and small values
        avogad = 6.022140857e+23
        avo_32 = 0x66ff0c2f
        avo_64 = 0x44dfe185d2f54b67
        planck = 6.62606957e-34
        pla_32 = 0x085c305e
        pla_64 = 0x390b860bb596a559
        # IEEE single or double precision format -> float
        self.assertAlmostEqual(decode_ieee(avo_32), avogad, delta=avogad*1e-7)
        self.assertAlmostEqual(decode_ieee(avo_64, double=True), avogad)
        self.assertAlmostEqual(decode_ieee(pla_32), planck)
        self.assertAlmostEqual(decode_ieee(pla_64, double=True), planck)
        # float -> IEEE single or double precision format
        self.assertAlmostEqual(encode_ieee(avogad), avo_32)
        self.assertAlmostEqual(encode_ieee(avogad, double=True), avo_64)
        self.assertAlmostEqual(encode_ieee(planck), pla_32)
        self.assertAlmostEqual(encode_ieee(planck, double=True), pla_64)

    def test_word_list_to_long(self) -> None:
        """Test function word_list_to_long and it 's short alias words2longs."""
        # empty list, return empty list
        self.assertEqual(word_list_to_long([]), [])
        # a word that is not part of a whole value is an error (it was ignored in silence)
        with self.assertRaisesRegex(ValueError, '3 words'):
            word_list_to_long([0x1, 0x2, 0x3])
        with self.assertRaisesRegex(ValueError, '6 words'):
            word_list_to_long([0x1] * 6, long_long=True)
        # test convert with big and little endian
        l1 = [0xdead, 0xbeef]
        l2 = [0xfeed, 0xface, 0xcafe, 0xbeef]
        big = {'big_endian': True}
        nobig = {'big_endian': False}
        big64 = {'big_endian': True, 'long_long': True}
        nobig64 = {'big_endian': False, 'long_long': True}
        self.assertEqual(words2longs(l1, **big), [0xdeadbeef])
        self.assertEqual(words2longs(l2, **big), [0xfeedface, 0xcafebeef])
        self.assertEqual(words2longs(l1, **nobig), [0xbeefdead])
        self.assertEqual(words2longs(l2, **nobig), [0xfacefeed, 0xbeefcafe])
        self.assertEqual(words2longs(l1*2, **big64), [0xdeadbeefdeadbeef])
        self.assertEqual(words2longs(l2*2, **big64), [0xfeedfacecafebeef]*2)
        self.assertEqual(words2longs(l1*2, **nobig64), [0xbeefdeadbeefdead])
        self.assertEqual(words2longs(l2*2, **nobig64), [0xbeefcafefacefeed]*2)

    def test_word_list_to_long_checks_words(self) -> None:
        """A word out of 16 bits would overlap its neighbor (0x10000, 1 gave 0x100000001): ValueError, never a value
        of more than 32 bits; a word that is not an int: TypeError."""
        for words in ([0x10000, 1], [-1, 1], [0, 0, 0, 0x10000]):
            with self.subTest(words=words), self.assertRaisesRegex(ValueError, 'a word is a 16 bits value'):
                word_list_to_long(words, long_long=len(words) == 4)
        bad_words: list[list[Any]] = [['1', 2], [1.0, 2]]
        for bad in bad_words:
            with self.subTest(words=bad), self.assertRaisesRegex(TypeError, 'val_list items must be an int'):
                word_list_to_long(bad)
        self.assertEqual(word_list_to_long([0xFFFF, 0xFFFF]), [0xFFFFFFFF])

    def test_long_list_to_word_checks_values(self) -> None:
        """A value out of 32 bits (64 with long_long), signed or not, lost its upper bits (2**32 + 1 gave [0, 1]):
        ValueError. A negative value in range is written in two's complement."""
        for values, long_long in (([2 ** 32 + 1], False), ([-2 ** 31 - 1], False), ([2 ** 64], True),
                                  ([-2 ** 63 - 1], True)):
            with self.subTest(values=values), self.assertRaisesRegex(ValueError, 'not a (32|64) bits value'):
                long_list_to_word(values, long_long=long_long)
        with self.assertRaisesRegex(TypeError, 'val_list items must be an int'):
            long_list_to_word([1.5])  # type: ignore[list-item]
        self.assertEqual(long_list_to_word([-1]), [0xFFFF, 0xFFFF])
        self.assertEqual(long_list_to_word([-2 ** 31, 2 ** 32 - 1]), [0x8000, 0, 0xFFFF, 0xFFFF])
        self.assertEqual(long_list_to_word([-2], long_long=True), [0xFFFF, 0xFFFF, 0xFFFF, 0xFFFE])
        # round trip through the two's complement
        self.assertEqual(get_2comp(word_list_to_long(long_list_to_word([-123456]))[0], 32), -123456)

    def test_ieee_checks(self) -> None:
        """encode_ieee: a float out of the range of the format gives ValueError (not an undocumented OverflowError),
        not a number TypeError; decode_ieee: an int that is not an unsigned 32 (64) bits value, ValueError."""
        with self.assertRaisesRegex(ValueError, 'out of the range of a 32 bits float'):
            encode_ieee(1e40)
        self.assertEqual(decode_ieee(encode_ieee(1e40, double=True), double=True), 1e40)
        with self.assertRaisesRegex(TypeError, 'val_float must be a number, not str'):
            encode_ieee('1.0')  # type: ignore[arg-type]
        self.assertTrue(math.isinf(decode_ieee(encode_ieee(float('inf')))))
        for val_int, double in ((-1, False), (2 ** 32, False), (2 ** 64, True)):
            with self.subTest(val_int=val_int), self.assertRaisesRegex(ValueError, 'unsigned value'):
                decode_ieee(val_int, double=double)
        with self.assertRaisesRegex(TypeError, 'val_int must be an int'):
            decode_ieee(1.5)  # type: ignore[arg-type]

    def test_long_list_to_word(self) -> None:
        """Test function long_list_to_word and short alias longs2words."""
        # empty list, return empty list
        self.assertEqual(long_list_to_word([]), [])
        # test convert with big and little endian
        l1 = [0xdeadbeef]
        l1_big = [0xdead, 0xbeef]
        l1_nobig = [0xbeef, 0xdead]
        l1_big64 = [0x0000, 0x0000, 0xdead, 0xbeef]
        l1_nobig64 = [0xbeef, 0xdead, 0x0000, 0x0000]
        l2 = [0xfeedface, 0xcafebeef]
        l2_big = [0xfeed, 0xface, 0xcafe, 0xbeef]
        l2_nobig = [0xface, 0xfeed, 0xbeef, 0xcafe]
        l3 = [0xfeedfacecafebeef]
        l3_big64 = [0xfeed, 0xface, 0xcafe, 0xbeef]
        l3_nobig64 = [0xbeef, 0xcafe, 0xface, 0xfeed]
        big = {'big_endian': True}
        nobig = {'big_endian': False}
        big64 = {'big_endian': True, 'long_long': True}
        nobig64 = {'big_endian': False, 'long_long': True}
        self.assertEqual(longs2words(l1, **big), l1_big)
        self.assertEqual(longs2words(l2, **big), l2_big)
        self.assertEqual(longs2words(l1, **nobig), l1_nobig)
        self.assertEqual(longs2words(l2, **nobig), l2_nobig)
        self.assertEqual(longs2words(l1*2, **big64), l1_big64*2)
        self.assertEqual(longs2words(l3*2, **big64), l3_big64*2)
        self.assertEqual(longs2words(l1*4, **nobig64), l1_nobig64*4)
        self.assertEqual(longs2words(l3*4, **nobig64), l3_nobig64*4)

    def test_get_2comp(self) -> None:
        """Test function get_2comp and it's short alias twos_c."""
        # check if ValueError exception is raised
        self.assertRaises(ValueError, get_2comp, 0x10000)
        self.assertRaises(ValueError, get_2comp, -0x8001)
        self.assertRaises(ValueError, twos_c, 0x100000000, val_size=32)
        self.assertRaises(ValueError, twos_c, -0x80000001, val_size=32)
        # 2's complement of 16bits values (default)
        self.assertEqual(get_2comp(0x0001), 0x0001)
        self.assertEqual(get_2comp(0x8000), -0x8000)
        self.assertEqual(get_2comp(-0x8000), 0x8000)
        self.assertEqual(get_2comp(0xffff), -0x0001)
        self.assertEqual(get_2comp(-0x0001), 0xffff)
        self.assertEqual(get_2comp(-0x00fa), 0xff06)
        self.assertEqual(get_2comp(0xff06), -0x00fa)
        # 2's complement of 32bits values
        self.assertEqual(twos_c(0xfffffff, val_size=32), 0xfffffff)
        self.assertEqual(twos_c(-1, val_size=32), 0xffffffff)
        self.assertEqual(twos_c(0xffffffff, val_size=32), -1)
        self.assertEqual(twos_c(125, val_size=32), 0x0000007d)
        self.assertEqual(twos_c(0x0000007d, val_size=32), 125)
        self.assertEqual(twos_c(-250, val_size=32), 0xffffff06)
        self.assertEqual(twos_c(0xffffff06, val_size=32), -250)
        self.assertEqual(twos_c(0xfffea2a5, val_size=32), -89435)
        self.assertEqual(twos_c(-89435, val_size=32), 0xfffea2a5)

    def test_get_list_2comp(self) -> None:
        """Test get_list_2comp and it's short alias twos_c_l."""
        self.assertEqual(get_list_2comp([0x8000], 16), [-32768])
        in_l = [0x8000, 0xffff, 0x0042]
        out_l = [-0x8000, -0x0001, 0x42]
        self.assertEqual(twos_c_l(in_l, val_size=16), out_l)
        in_l = [0x8000, 0xffffffff, 0xfffea2a5]
        out_l = [0x8000, -0x0001, -89435]
        self.assertEqual(twos_c_l(in_l, val_size=32), out_l)

    def test_pack_unpack_bits(self) -> None:
        """Bits codec (private helpers of client and server) must give the same result as a loop with set_bit()."""
        def ref_pack(bits: Sequence[Any]) -> bytes:
            byte_l = [0] * byte_length(len(bits))
            for i, item in enumerate(bits):
                if item:
                    byte_l[i // 8] = set_bit(byte_l[i // 8], i % 8)
            return bytes(byte_l)

        rnd = random.Random(1234)
        for nb in list(range(1, 70)) + [125, 1968, 1999, 2000]:
            for _ in range(10):
                bits = [rnd.random() < 0.5 for _ in range(nb)]
                packed = _pack_bits(bits)
                self.assertEqual(packed, ref_pack(bits))
                self.assertEqual(_unpack_bits(packed, nb), bits)
                # unpack: more bytes than needed and unused bits set to 1 in the last byte
                raw = bytes(rnd.randrange(256) for _ in range(byte_length(nb) + rnd.randrange(3)))
                self.assertEqual(_unpack_bits(raw, nb), [get_bit(raw[i // 8], i % 8) for i in range(nb)])
        # items are evaluated as bool, like in a loop with 'if item'
        mixed: list[Any] = [1, 0, 'x', None, 5, 0.0, [], [0]]
        self.assertEqual(_pack_bits(mixed), ref_pack(mixed))
        # no bits, no bytes
        self.assertEqual(_pack_bits([]), b'')
        self.assertEqual(_unpack_bits(b'', 0), [])

    def test_pack_bits_not_a_sequence(self) -> None:
        """A sized iterable that can't be reversed (no __reversed__ nor indexing) is still accepted."""
        class IterOnly:
            def __init__(self, items: list[bool]) -> None:
                self._items = items

            def __len__(self) -> int:
                return len(self._items)

            def __iter__(self) -> Iterator[bool]:
                return iter(self._items)

        bits = [True, False, True, True, False, False, False, False, True]
        self.assertEqual(_pack_bits(IterOnly(bits)), _pack_bits(bits))  # type: ignore[arg-type]

    def test_valid_host(self) -> None:
        """valid_host() always returns a bool: an empty host or a NUL char are invalid (and raise nothing)."""
        for host in ['localhost', '127.0.0.1', '::1', 'example.com', 'a-b.c_d.example.', 'x' * 63]:
            self.assertIs(valid_host(host), True, host)
        for host in ['', '\x00', 'a\x00b', 'host\x00', 'wrong@host', '-bad.example.com', 'x' * 64, 'a' * 256]:
            self.assertIs(valid_host(host), False, repr(host))

    def test_valid_host_legacy_ipv4_forms(self) -> None:
        """The legacy IPv4 forms that the resolver reads as another address are refused (S-08), and so is a name whose
        last label is a number; a hostname is at most 253 chars (final dot excluded)."""
        for host in ('192.168.1',          # 192.168.0.1
                     '192.168.010.1',      # 192.168.8.1 (octal)
                     '192.168.1.010',      # 192.168.1.8
                     '10.1', '127.1',      # 10.0.0.1, 127.0.0.1
                     '0x7f.1', '0x7f', '0X7F.0.0.1', '127.0.0.0x1',
                     '2130706433', '017700000001',   # 127.0.0.1
                     '999.1.1.1', '1.2.3.4.5', 'plc.1', 'host.0x10', '192.168.1.'):
            self.assertIs(valid_host(host), False, host)
        # the standard forms, and the names with digits (not their last label alone)
        for host in ('192.168.1.10', '10.0.0.1', '::1', '::ffff:10.0.0.1', 'plc-01', 'plc1.local', '1plc.example',
                     '1.example.com', 'host.x1', 'host.1a', '0xcafe.example', 'example.com.'):
            self.assertIs(valid_host(host), True, host)
        # 253 chars (a final dot allowed), 254 refused
        name = '.'.join(['a' * 63] * 3 + ['a' * 61])
        self.assertEqual(len(name), 253)
        self.assertIs(valid_host(name), True)
        self.assertIs(valid_host(name + '.'), True)
        self.assertIs(valid_host('a' + name), False)

    def test_valid_host_link_local(self) -> None:
        """A link-local IPv6 address (fe80::/10) is valid with its interface only, and an interface only on such an
        address."""
        from pyModbusTCP.utils import link_local_without_zone
        for host in ('fe80::1%eth0', 'fe80::1%2', 'FE80::A%enp0s31f6', 'febf::1%eth0', 'fe80::1%br-lan.10'):
            self.assertIs(valid_host(host), True, host)
        for host in ('fe80::1', 'febf::1',                         # no interface: ambiguous target
                     '2001:db8::1%eth0', '::1%lo', 'fec0::1%eth0',  # interface on another address
                     '127.0.0.1%eth0', 'plc.local%eth0',
                     'fe80::1%', 'fe80::1%eth 0', 'fe80::1%eth0\n', 'fe80::1%a/b', 'fe80::1%' + 'a' * 16,
                     'fe80::1%eth0%eth1'):
            self.assertIs(valid_host(host), False, repr(host))
        self.assertTrue(link_local_without_zone('fe80::1'))
        for host in ('fe80::1%eth0', '::1', '2001:db8::1', '127.0.0.1', 'plc.local', '::ffff:169.254.0.1'):
            self.assertFalse(link_local_without_zone(host), host)
        # an IPv4-mapped link-local address is an IPv4 one, without interface: the same result on every Python release
        # (IPv6Address.is_link_local is True for it in some releases, False in others: it isn't used)
        self.assertIs(valid_host('::ffff:169.254.0.1'), True)
        self.assertIs(valid_host('::ffff:169.254.0.1%eth0'), False)

    def test_valid_host_doesnt_depend_on_the_os(self) -> None:
        """The addresses are checked by the ipaddress module, never by socket.inet_pton(): the inet_pton() of macOS
        takes "192.168.010.1" (a leading zero), the one of Linux refuses it (CI failure on macOS only)."""
        from unittest import mock

        from pyModbusTCP.server import ModbusServer

        with mock.patch('socket.inet_pton', side_effect=AssertionError('socket.inet_pton() must not be used')):
            for host in ('192.168.010.1', '127.000.000.001', '0'):
                self.assertIs(valid_host(host), False, host)
                with self.assertRaises(ValueError):
                    ModbusServer(host=host)
            for host in ('192.168.10.1', '::1', 'plc.local'):
                self.assertIs(valid_host(host), True, host)
            self.assertEqual(ModbusServer(host='fe80::1%eth0', ipv6=True).host, 'fe80::1%eth0')

    def test_valid_host_rejects_trailing_newline(self) -> None:
        self.assertTrue(valid_host('example.com'))
        for bad in ('example.com\n', 'example.com\r\n', '\nexample.com', 'exa mple.com'):
            self.assertFalse(valid_host(bad), repr(bad))

    def test_valid_host_idn(self) -> None:
        """An internationalized domain name is valid in its ASCII form (punycode) only: the application encodes it."""
        for host in ('xn--caf-dma.fr', 'www.xn--bcher-kva.example', 'xn--80akhbyknj4f.xn--p1ai', 'XN--CAF-DMA.FR',
                     'café.fr'.encode('idna').decode()):
            self.assertIs(valid_host(host), True, host)
        for host in ('café.fr', 'bücher.example', 'пример.рф'):
            self.assertIs(valid_host(host), False, host)

    def test_valid_host_is_ascii_only(self) -> None:
        """Non-ASCII chars are never a valid hostname, even those that a case-insensitive match takes for a letter.

        With re.IGNORECASE alone, "\u212a" (Kelvin sign) matches "k" and "\u0130" matches "i": the IDNA codec of the
        resolver may then encode a label beyond 63 chars and raise a UnicodeError at connect time.
        """
        for bad in ('\u212a', 'exa\u017fmple.com', '\u0130' * 40, 'a' * 50 + '\u0130' * 13, 'caf\u00e9.example',
                    '\uff41.example'):
            self.assertIs(valid_host(bad), False, repr(bad))


class IntLike:
    """An int-like object: it implements __index__."""

    def __init__(self, value: int) -> None:
        self.value = value

    def __index__(self) -> int:
        return self.value


class FloatLike:
    """A float-like object: __float__ and __bool__, no __index__."""

    def __init__(self, value: float) -> None:
        self.value = value

    def __float__(self) -> float:
        return float(self.value)

    def __bool__(self) -> bool:
        return bool(self.value)


class TestArgConversion(unittest.TestCase):
    """The internal conversions of the arguments (bool and int)."""

    def test_python_values(self) -> None:
        from pyModbusTCP.utils import _to_bool, _to_bool_list, _to_int, _to_int_list
        self.assertIs(_to_bool(1, 'v'), True)
        self.assertIs(_to_bool(False, 'v'), False)
        self.assertEqual(_to_bool_list([True, 0, 2], 'v'), [True, False, True])
        self.assertEqual(_to_bool_list(iter([1, 0]), 'v'), [True, False])
        self.assertEqual(_to_int(True, 'v'), 1)
        # an address, a count or an id: never a bool
        from pyModbusTCP.utils import _to_index
        self.assertEqual(_to_index(7, 'v'), 7)
        self.assertEqual(_to_index(IntLike(65535), 'v'), 65535)
        for value in (True, False, 1.0, '1', None):
            with self.subTest(func='_to_index', value=value), self.assertRaises(TypeError):
                _to_index(value, 'v')
        self.assertEqual(_to_int_list([1, True, 65535], 'v'), [1, 1, 65535])
        for func, value in ((_to_bool, 1.0), (_to_bool, '1'), (_to_bool, None), (_to_int, 1.5), (_to_int, '1')):
            with self.subTest(func=func.__name__, value=value), self.assertRaises(TypeError):
                func(value, 'v')
        for list_func, values in ((_to_bool_list, [True, 1.0]), (_to_bool_list, [None]), (_to_int_list, [1, '2'])):
            with self.subTest(func=list_func.__name__, values=values), self.assertRaises(TypeError):
                list_func(values, 'v')

    def test_int_like_values(self) -> None:
        """Any object with __index__ is accepted, a float-like one is refused."""
        from pyModbusTCP.utils import _to_bool, _to_bool_list, _to_int, _to_int_list
        self.assertIs(_to_bool(IntLike(0), 'v'), False)
        self.assertIs(_to_bool(IntLike(3), 'v'), True)
        self.assertEqual(_to_bool_list([IntLike(1), IntLike(0), True], 'v'), [True, False, True])
        self.assertEqual(_to_int(IntLike(65535), 'v'), 65535)
        self.assertEqual(_to_int_list((IntLike(1), 2, IntLike(3)), 'v'), [1, 2, 3])
        for func, value in ((_to_bool, FloatLike(1.0)), (_to_int, FloatLike(2.0))):
            with self.subTest(func=func.__name__), self.assertRaises(TypeError):
                func(value, 'v')
        for list_func in (_to_bool_list, _to_int_list):
            with self.subTest(func=list_func.__name__), self.assertRaises(TypeError):
                list_func([1, FloatLike(1.0)], 'v')


if __name__ == '__main__':
    unittest.main()
