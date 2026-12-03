"""Variable-view operations end to end on the NI USB-8452 path.

Session -> Link -> NiBackend -> ni845x_if (frame encoding, ctypes buffers, status checks) run
unchanged; only the two DLL entry points are replaced by chips that decode the bytes the way
the hardware does (Classic and Chip-Address frames).  No driver or adapter is needed.
"""
import contextlib
import ctypes as c
import io
import json
import os
import sys
import tempfile
import threading
import time
import unittest
from types import SimpleNamespace
from unittest.mock import patch

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

import spi_model as m                   # noqa: E402
from spi_links import LinkSet, TransferLog       # noqa: E402
from ni845x_if import ni845x_if         # noqa: E402

SELECT = c.CFUNCTYPE(c.c_int32, c.c_uint64, c.c_uint32)
XFER = c.CFUNCTYPE(c.c_int32, c.c_uint64, c.c_uint64, c.c_uint32,
                   c.POINTER(c.c_uint8), c.POINTER(c.c_uint32), c.POINTER(c.c_uint8))


class ByteChips:
    """Chips on the adapter's chip selects, answering frames byte by byte.

    Classic: [cmd:3][addr:8][data:5] (cmd 6 write, 2 read), or [cmd:3][addr:8][data:13] for wide
    registers (cmd 5 write, 1 read).  CA: [caddr][cmd:4|addr:9..8][addr:7..0][data:11 as two
    bytes] (cmd 2 write, 1 read).  Replies carry junk in the bits the GUI must mask off."""

    def __init__(self, protocol, ro=(), sticky=None):
        self.protocol = protocol
        self.ro = set(ro)               # addresses whose writes the chip ignores
        self.sticky = sticky or {}      # addr -> bits that never change (a broken register)
        self.mem = {}                   # (cs, caddr, addr) -> value
        self.cs = None
        self.log = []                   # (cs, 'W' | 'R' | 'RST', addr, value)
        self.threads = set()            # threads that called the driver
        self.fail_next = False          # the next transfer returns an error status

    def install(self, ni):
        def select(handle, cs):
            self.cs = cs
            return 0

        def transfer(dev, config, n, tx, nr, rx):
            self.threads.add(threading.get_ident())
            if self.fail_next:
                self.fail_next = False
                return -301
            data = [tx[i] for i in range(n)]
            reply = self.frame(data)
            for i, b in enumerate(reply):
                rx[i] = b
            nr[0] = n
            return 0
        self._keep = (SELECT(select), XFER(transfer))
        ni.i2c = SimpleNamespace(ni845xSpiConfigurationSetChipSelect=self._keep[0],
                                 ni845xSpiWriteRead=self._keep[1],
                                 ni845xSpiConfigurationClose=lambda handle: 0, ni845xClose=lambda handle: 0)

    def _store(self, key, value):
        addr = key[2]
        if addr in self.ro:
            return
        keep = self.sticky.get(addr, 0)
        self.mem[key] = (value & ~keep) | (self.mem.get(key, 0) & keep)

    def frame(self, d):
        rx = [0xE0] * len(d)            # junk in the high bits of every reply byte
        if self.protocol == m.CA:
            caddr, cmd, addr = d[0], d[1] >> 4, (d[1] & 0xF) * 256 + d[2]
            key = (self.cs, caddr, addr)
            if cmd == 2:
                value = (d[3] & 0xF) * 128 + d[4] // 2
                self._store(key, value)
                self.log.append((self.cs, 'W', addr, value))
            elif cmd == 1:
                v = self.mem.get(key, 0)
                rx[3], rx[4] = 0xF0 | (v >> 7), ((v << 1) & 0xFF) | 1
                self.log.append((self.cs, 'R', addr, v))
            elif cmd == 7:
                self.log.append((self.cs, 'RST', None, None))
            return rx
        cmd = d[0] >> 5
        if cmd == 7:
            self.log.append((self.cs, 'RST', None, None))
            return rx
        addr = ((d[0] & 0x1F) << 3) | (d[1] >> 5)
        key = (self.cs, None, addr)
        if cmd == 6:                    # narrow write: data in the low 5 bits of byte 1
            value = d[1] & 0x1F
            self._store(key, value)
            self.log.append((self.cs, 'W', addr, value))
        elif cmd == 5:                  # wide write: 13 bits over bytes 1 and 2
            value = (d[1] & 0x1F) * 256 + d[2]
            self._store(key, value)
            self.log.append((self.cs, 'W', addr, value))
        elif cmd == 2:
            v = self.mem.get(key, 0)
            rx[1] = 0xE0 | (v & 0x1F)
            self.log.append((self.cs, 'R', addr, v))
        elif cmd == 1:
            v = self.mem.get(key, 0)
            rx[1], rx[2] = 0xE0 | (v >> 8), v & 0xFF
            self.log.append((self.cs, 'R', addr, v))
        else:
            raise AssertionError('unexpected command %d in %r' % (cmd, d))
        return rx

    def writes(self, cs=None):
        return [(a, v) for k, op, a, v in self.log if op == 'W' and (cs is None or k == cs)]


# Patterns from the lab tables: a bus over two registers, a field written low index first next to
# a flag, a whole register, wide read-only readouts joined across registers (one padded with 0s,
# one listing fewer names than its bits), and a wide writable DAC.
CLASSIC = {
    'name': 'ni-vars', 'protocol': 'classic',
    'registers': [
        {'addr': 1, 'width': 5, 'fields': [{'name': 'FCW<0:4>', 'lo': 0, 'width': 5}]},
        {'addr': 2, 'width': 5, 'fields': [{'name': 'FCW<5:9>', 'lo': 0, 'width': 5}]},
        {'addr': 3, 'width': 5, 'fields': [{'name': 'LMS_MU<0:3> LMS_MU_EN', 'lo': 0, 'width': 5}]},
        {'addr': 4, 'width': 5},
        {'addr': 111, 'width': 10, 'ro': True, 'fields': [{'name': '0,0,0,SIN<0:6>', 'lo': 0, 'width': 10}]},
        {'addr': 112, 'width': 10, 'ro': True, 'fields': [{'name': 'SIN<7:9> DLY<0:6>', 'lo': 0, 'width': 10}]},
        {'addr': 114, 'width': 10, 'ro': True, 'fields': [{'name': 'DLY<7>,CLK', 'lo': 0, 'width': 10}]},
        {'addr': 131, 'width': 10, 'fields': [{'name': 'DAC<0:9>', 'lo': 0, 'width': 10}]}],
    'groups': [{'name': 'ctrl', 'range': 'A3[4:1], A4'}]}

CA_PROFILE = {
    'name': 'ni-ca', 'protocol': 'ca',
    'registers': [
        {'addr': 5, 'width': 11, 'fields': [{'name': 'GAIN<0:10>', 'lo': 0, 'width': 11}]},
        {'addr': 6, 'width': 11, 'fields': [{'name': 'GAIN<11:13>', 'lo': 0, 'width': 3},
                                            {'name': 'MODE<1:0>', 'lo': 3, 'width': 2}]},
        {'addr': 300, 'width': 11}]}


def profile_with_chips(profile, chips):
    d = json.loads(json.dumps(profile))
    d['chips'] = [{'label': label, 'link': 'ni', 'ss': ss, 'caddr': ca} if ca is not None
                  else {'label': label, 'link': 'ni', 'ss': ss} for label, ss, ca in chips]
    return m.profile_from_dict(d)


def plug_adapter(links, protocol, **chip_kw):
    """Connect the NI link of links to emulated chips; returns them."""
    ni = object.__new__(ni845x_if)                  # the real class, without loading the DLL
    ni.flag64 = True
    ni.device_handle, ni.spi_handle = c.c_uint64(1), c.c_uint64(2)
    hw = ByteChips(protocol, **chip_kw)
    hw.install(ni)
    ni._setup_prototypes()
    ni._status_message = lambda status: 'status %d' % status
    link = links.get('ni')
    link.backend.ni = ni
    link.connected = True
    return hw


def ni_session(profile, chips=(('SS0', 0, None),), auto=False, verify=False, **chip_kw):
    links = LinkSet(simulate=False)
    hw = plug_adapter(links, m.CA if profile['protocol'] == 'ca' else m.CLASSIC, **chip_kw)
    s = m.Session(links)
    s.load(profile_with_chips(profile, chips))
    s.auto, s.verify = auto, verify
    return s, hw


def var(s, name):
    return next(w for w in s.variables() if w.name == name)


class Quiet(unittest.TestCase):
    """ni845x_if prints every transfer; keep the test output readable."""

    def setUp(self):
        self._quiet = contextlib.redirect_stdout(io.StringIO())
        self._quiet.__enter__()

    def tearDown(self):
        self._quiet.__exit__(None, None, None)


class ClassicFrames(Quiet):
    def test_read_all_masks_reply_junk_narrow_and_wide(self):
        s, hw = ni_session(CLASSIC, ro=[111, 112, 114])
        values = {1: 0b10110, 2: 0b00101, 3: 0b11011, 4: 7, 111: 0b0001011010, 112: 0b1010110011,
                  114: 0b1100000000, 131: 900}
        for a, v in values.items():
            hw.mem[(0, None, a)] = v
        s.read_all()
        for a, v in values.items():
            self.assertEqual(s.chipv[0][s.profile.index(a)], v, 'A%d' % a)
        self.assertEqual(s.watch_raw(var(s, 'FCW')), (0b00101 << 5) | 0b10110)
        self.assertEqual(s.watch_raw(var(s, 'LMS_MU<3:0>')), 0b1101)
        self.assertEqual(s.watch_raw(var(s, 'SIN')), (0b101 << 7) | 0b1011010)     # A112[9:7], A111[6:0]
        self.assertEqual(s.watch_raw(var(s, 'DLY')), (1 << 7) | 0b0110011)          # A114[9], A112[6:0]
        self.assertEqual(s.watch_raw(var(s, 'CLK')), 1)
        self.assertEqual(s.watch_raw(var(s, 'DAC<9:0>')), 900)

    def test_bus_across_registers_unsent_then_written(self):
        s, hw = ni_session(CLASSIC)
        s.read_all()
        hw.log.clear()
        fcw = var(s, 'FCW')
        s.set_var(fcw, 0x2A5)                       # auto-write off: nothing on the wire
        self.assertEqual(hw.log, [])
        self.assertTrue(s.var_pending(fcw))
        s.write_var(fcw)
        self.assertEqual(sorted(hw.writes()), [(1, 0x2A5 & 31), (2, 0x2A5 >> 5)])
        self.assertFalse(s.var_pending(fcw))
        s.read_var(fcw)
        self.assertEqual(s.watch_raw(fcw), 0x2A5)

    def test_auto_write_one_field_keeps_its_neighbour(self):
        s, hw = ni_session(CLASSIC, auto=True)
        hw.mem[(0, None, 3)] = 0b00001              # LMS_MU_EN on, never read by the GUI
        s.set_var(var(s, 'LMS_MU<3:0>'), 9)
        self.assertEqual(hw.mem[(0, None, 3)], (9 << 1) | 1)        # read-modify-write
        self.assertEqual([op for _cs, op, a, _v in hw.log], ['R', 'W'])
        s.toggle_var_bit(var(s, 'LMS_MU_EN'), 0)
        self.assertEqual(hw.mem[(0, None, 3)], 9 << 1)
        s.step_var(var(s, 'LMS_MU<3:0>'), 1)
        self.assertEqual(hw.mem[(0, None, 3)], 10 << 1)
        self.assertIsNone(s.type_var(var(s, 'A4'), '0x1F'))
        self.assertEqual(hw.mem[(0, None, 4)], 31)

    def test_wide_register_uses_the_13_bit_frame(self):
        s, hw = ni_session(CLASSIC, auto=True)
        s.read_all()
        hw.log.clear()
        s.set_var(var(s, 'DAC<9:0>'), 1000)
        self.assertEqual(hw.writes(), [(131, 1000)])
        self.assertEqual(hw.mem[(0, None, 131)], 1000)

    def test_read_only_readouts_are_never_written(self):
        s, hw = ni_session(CLASSIC, auto=True, ro=[111, 112, 114])
        s.read_all()
        s.set_vars_text([var(s, 'SIN'), var(s, 'FCW')], '5')        # SIN read-only: skipped
        s.set_bits([(s.profile.index(111), 0x3FF), (s.profile.index(1), 31)], True)
        s.write_all()
        self.assertFalse([a for a, _v in hw.writes() if a in (111, 112, 114)])
        self.assertEqual(hw.mem[(0, None, 1)], 31)

    def test_group_bits_and_preset_write(self):
        s, hw = ni_session(CLASSIC, auto=True)
        s.read_all()
        hw.log.clear()
        s.set_group_bits(0, True)
        self.assertEqual(hw.mem[(0, None, 3)] >> 1, 0b1111)
        self.assertEqual(hw.mem[(0, None, 4)], 31)
        self.assertNotIn(1, [a for a, _v in hw.writes()])
        s.save_preset('all on', 0)
        s.set_group_bits(0, False)
        self.assertEqual(hw.mem[(0, None, 4)], 0)
        s.auto = False
        s.apply_preset(0, write=True)
        self.assertEqual(hw.mem[(0, None, 4)], 31)
        self.assertEqual(hw.mem[(0, None, 3)] >> 1, 0b1111)

    def test_sweep_writes_each_value_reads_back_and_restores(self):
        s, hw = ni_session(CLASSIC, ro=[111, 112, 114])
        hw.mem[(0, None, 131)] = 77
        s.read_all()
        hw.log.clear()
        rows = s.sweep(var(s, 'DAC<9:0>'), 0, 40, 10, 0, var(s, 'SIN'), 'restore')
        self.assertEqual([v for _t, v, _r in rows], [0, 10, 20, 30, 40])
        self.assertEqual([v for a, v in hw.writes()], [0, 10, 20, 30, 40, 77])
        reads = [a for _cs, op, a, _v in hw.log if op == 'R']
        self.assertEqual(sorted(set(reads)), [111, 112])
        self.assertEqual(hw.mem[(0, None, 131)], 77)

    def test_read_back_after_each_write(self):
        s, hw = ni_session(CLASSIC, auto=True, verify=True, sticky={4: 0b00100})
        s.read_all()
        hw.log.clear()
        s.set_var(var(s, 'FCW'), 3)                 # write, then one read back
        self.assertEqual([op for _cs, op, _a, _v in hw.log], ['W', 'R'])
        hw.log.clear()
        s.set_var(var(s, 'A4'), 31)                 # bit 2 is stuck at 0 on the chip: once, no retry
        self.assertEqual([(op, a, v) for _cs, op, a, v in hw.log], [('W', 4, 31), ('R', 4, 0b11011)])
        self.assertEqual(s.watch_raw(var(s, 'A4')), 0b11011)

    def test_chips_on_their_own_chip_select(self):
        s, hw = ni_session(CLASSIC, chips=(('SS0', 0, None), ('SS1', 1, None)), auto=True)
        s.read_all()
        hw.log.clear()
        s.set_chip(1)
        s.set_var(var(s, 'FCW'), 0x3FF)
        self.assertEqual(hw.writes(0), [])
        self.assertEqual(sorted(hw.writes(1)), [(1, 31), (2, 31)])


class ChipAddressFrames(Quiet):
    def test_11_bit_bus_across_registers_and_a_9_bit_address(self):
        s, hw = ni_session(CA_PROFILE, chips=(('C3', 0, 3), ('C9', 0, 9)), auto=True)
        hw.mem[(0, 3, 6)] = 0b10 << 3             # MODE = 2 on chip 3
        hw.mem[(0, 3, 300)] = 1234
        s.read_all()
        self.assertEqual(s.chipv[0][s.profile.index(300)], 1234)
        gain = var(s, 'GAIN')
        self.assertEqual(gain.width, 14)
        hw.log.clear()
        s.set_var(gain, 0x2ABC)
        self.assertEqual(sorted(hw.writes()), [(5, 0x2ABC & 0x7FF), (6, (0b10 << 3) | (0x2ABC >> 11))])
        self.assertEqual(hw.mem.get((0, 9, 5)), None)          # the other chip address untouched
        s.read_var(gain)
        self.assertEqual(s.watch_raw(gain), 0x2ABC)
        s.set_var(var(s, 'A300'), 2047)
        self.assertEqual(hw.mem[(0, 3, 300)], 2047)


class WindowAndWorker(Quiet):
    """The path of a click in the variables view: the window's run() -> IO thread -> NI driver."""

    def setUp(self):
        super().setUp()
        os.environ.setdefault('QT_QPA_PLATFORM', 'offscreen')
        from PyQt5 import QtTest, QtWidgets
        import SpiControl
        self.QtTest = QtTest
        self.app = QtWidgets.QApplication.instance() or QtWidgets.QApplication([])
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        for p in (patch.dict(os.environ, SPICONTROL_INI=os.path.join(folder.name, 's.ini'),
                             SPICONTROL_BACKUPS=os.path.join(folder.name, 'backups'),
                             SPICONTROL_LOGS=os.path.join(folder.name, 'logs')),
                  patch.object(QtWidgets.QMessageBox, 'critical', lambda *a: self.dialogs.append(a[-1]))):
            p.start()
            self.addCleanup(p.stop)
        self.dialogs = []
        self.win = SpiControl.MainWindow()
        self.win.s.load(profile_with_chips(CLASSIC, (('SS0', 0, None),)))
        self.hw = plug_adapter(self.win.links, m.CLASSIC, ro=[111, 112, 114])
        self.win.s.set_auto(True)

    def idle(self):
        end = time.monotonic() + 5
        while self.win.runner.busy:
            self.assertLess(time.monotonic(), end, 'the IO thread did not finish')
            self.QtTest.QTest.qWait(1)

    def tearDown(self):
        self.win.s.dirty = False
        self.win.close()
        end = time.monotonic() + 5
        while not self.win._closed and time.monotonic() < end:
            self.QtTest.QTest.qWait(1)
        super().tearDown()

    def test_variable_edits_go_out_from_the_io_thread(self):
        win, s, hw = self.win, self.win.s, self.hw
        hw.mem[(0, None, 131)] = 500
        win.run(s.read_all)
        self.idle()
        self.assertEqual(s.chipv[0][s.profile.index(131)], 500)          # published back to the window
        win.run(s.set_var, var(s, 'FCW'), 0x155)
        self.idle()
        self.assertEqual((hw.mem[(0, None, 1)], hw.mem[(0, None, 2)]), (0x155 & 31, 0x155 >> 5))
        win.run(s.step_var, var(s, 'DAC<9:0>'), 1)
        self.idle()
        self.assertEqual(hw.mem[(0, None, 131)], 501)
        win.run(s.toggle_var_bit, var(s, 'LMS_MU_EN'), 0)
        self.idle()
        self.assertEqual(hw.mem[(0, None, 3)] & 1, 1)
        win.run(s.sweep, var(s, 'DAC<9:0>'), 0, 20, 10, 0, var(s, 'SIN'), 'keep')
        self.idle()
        self.assertEqual([v for a, v in hw.writes() if a == 131][-3:], [0, 10, 20])
        self.assertEqual(s.watch_raw(var(s, 'DAC<9:0>')), 20)
        self.assertNotIn(threading.get_ident(), hw.threads)               # never from the GUI thread
        self.assertEqual(len(hw.threads), 1)                               # one thread owns the adapter
        self.assertEqual(self.dialogs, [])
        self.assertFalse([a for a, _v in hw.writes() if a in (111, 112, 114)])
        # Read back is on by default: every write above was read back, and all of it is in the log.
        self.assertTrue(s.verify)
        self.QtTest.QTest.qWait(20)                                       # queued log lines reach the view
        shown = win.rail.log_view.toPlainText()
        self.assertRegex(shown, r'W +NI +SS0 +A131 +0x014')                 # DAC 20, the last sweep step
        self.assertRegex(shown, r'R +NI +SS0 +A131 +0x014')                 # ... and its read-back
        self.assertIn('tx ', shown)
        with open(win.transfer_log.path(), encoding='utf-8') as f:
            self.assertEqual(f.read().splitlines(), shown.splitlines())


class TransferLogLines(Quiet):
    def setUp(self):
        super().setUp()
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.log = TransferLog(folder.name)
        self.lines = []
        self.log.listeners.append(self.lines.append)

    def test_every_transfer_with_value_bytes_and_read_back_notes(self):
        s, hw = ni_session(CLASSIC, verify=True, auto=True, sticky={4: 0b00100})
        s.links.logger = self.log
        hw.mem[(0, None, 3)] = 0b11011
        s.read_reg(0, s.profile.index(3))
        self.assertRegex(self.lines[-1], r'^\d\d:\d\d:\d\d\.\d{3}  R    NI    SS0    A3    0x1B  0b11011 +27   '
                                         r'tx 40 60 \| rx E0 FB$')
        s.set_var(var(s, 'DAC<9:0>'), 900)          # a wide register: the 13-bit frame, then its read-back
        self.assertRegex(self.lines[-3], r'W +NI +SS0 +A131 +0x384 +0b1110000100 +900 +tx B0 63 84 \| rx ')
        self.assertRegex(self.lines[-2], r'R +NI +SS0 +A131 +0x384 ')
        self.assertIn('#    W  SS0  DAC<9:0> = 900  (1 register)  ok', self.lines[-1])
        s.set_var(var(s, 'A4'), 31)                 # bit 2 stuck at 0: the read-back line says so
        self.assertRegex(self.lines[-3], r'W +NI +SS0 +A4 +0x1F ')
        self.assertRegex(self.lines[-2], r'R +NI +SS0 +A4 +0x1B ')
        with open(self.log.path(), encoding='utf-8') as f:
            self.assertEqual(f.read().splitlines(), self.lines)

    def test_a_failed_transfer_is_logged_and_the_link_dropped(self):
        s, hw = ni_session(CLASSIC)
        s.links.logger = self.log
        hw.fail_next = True
        with self.assertRaises(Exception):
            s.read_reg(0, s.profile.index(1))
        self.assertIn('R    NI    SS0    A1     FAILED: ', self.lines[-2])
        self.assertIn('#    NI USB-8452 disconnected', self.lines[-1])


if __name__ == '__main__':
    unittest.main()
