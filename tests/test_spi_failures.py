"""Fault injection for register integrity, protocol framing and native ABI calls."""
import contextlib
import ctypes as c
import io
import json
import os
import socket
import sys
import tempfile
import threading
import unittest
from types import SimpleNamespace
from unittest.mock import patch

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

import spi_model as m
from spi_links import LinkSet, LinkError, NiBackend
from TCPclient import TCPTransport
import spi_protocol as wire
from ni845x_if import ni845x_if, Ni845xError


def session(chips=1, readonly=False):
    links = LinkSet(simulate=True)
    s = m.Session(links)
    s.load(m.Profile('test', m.CLASSIC, [m.Chip('SS%d' % k, 'ni', k) for k in range(chips)],
                     [m.Register(1, 5), m.Register(2, 5, ro=readonly)]))
    links.get('ni').connect()
    return s, links.get('ni').backend


class StateFailures(unittest.TestCase):
    def test_preset_preserves_partial_mask(self):
        s, sim = session()
        sim.mem[(0, None, 1)] = 0b10110
        s.set_value(0, 1, mask=3)
        self.assertIsNone(s.save_preset())
        s.discard()
        s.apply_preset(0)
        self.assertEqual(s.touched[0][0], 3)
        s.write_all()
        self.assertEqual(sim.mem[(0, None, 1)], 0b10101)

    def test_values_file_roundtrip_and_legacy(self):
        s, sim = session()
        s.set_value(0, 1, mask=3)
        with tempfile.TemporaryDirectory() as folder:
            path = os.path.join(folder, 'values.json')
            m.save_values(s, path)
            s.discard()
            s.apply_values(m.load_values(path))
            self.assertEqual((s.val[0][0], s.touched[0][0]), (1, 3))
            with open(path, 'w') as f:
                json.dump({'format': 'spi-values/1', 'chips': {'SS0': {'1': 17}}}, f)
            s.apply_values(m.load_values(path))
            self.assertEqual(s.val[0][0], 17)

    def test_readonly_values_cannot_be_restored_as_edits(self):
        s, sim = session(readonly=True)
        sim.mem[(0, None, 2)] = 7
        s.read_all()
        s.save_preset()
        s.apply_preset(0)
        s.apply_values({'SS0': {'2': 7}})  # older saved files can include read-only values
        sim.mem[(0, None, 2)] = 9
        s.read_all()
        self.assertEqual(s.val[0][1], 9)
        self.assertEqual(s.touched[0][1], 0)

    def test_reconnect_preserves_only_unsent_bits(self):
        s, sim = session()
        sim.mem[(0, None, 1)] = 22
        s.read_one(0)
        s.set_value(0, 1, mask=3)
        s.links.get('ni').disconnect()
        self.assertIsNone(s.chipv[0][0])
        sim.mem[(0, None, 1)] = 6
        s.links.get('ni').connect()
        s.write_one(0)
        self.assertEqual(sim.mem[(0, None, 1)], 5)

    def test_simulation_switch_drops_observations(self):
        s, sim = session()
        s.read_all()
        s.links.set_simulate(False)
        self.assertEqual(s.val[0], [None, None])
        self.assertEqual(s.pending_count(), 0)

    def test_simulation_round_trip_forgets_pico_addresses(self):
        links = LinkSet(simulate=False)
        pico = links.ensure('pico:#1')
        pico.backend.ip, pico.backend.port, pico.addr = '10.0.0.5', 8080, '10.0.0.5:8080'
        links.set_simulate(True)
        links.set_simulate(False)
        self.assertEqual(pico.addr, '')                 # the panel shows what Connect will use
        self.assertIsNone(pico.backend.ip)              # Connect looks the board up by name

    def test_dropped_link_keeps_last_known_values(self):
        s, sim = session()
        s.read_all()
        seen = s.val[0][0]
        s.links.get('ni').disconnect()
        self.assertEqual(s.val[0][0], seen)
        self.assertIsNone(s.chipv[0][0])
        self.assertEqual(s.pending_count(), 0)              # a last known value is not an edit
        s.links.get('ni').connect()
        s.save_group('g', 'A1')
        s.write_group(0)
        self.assertIn('1 unconfirmed', s.status)            # nothing confirmed to resend
        s.toggle_bit(0, 0)
        sim.mem[(0, None, 1)] = 0b10000
        s.write_all()                                       # read-modify-write of the edited bit only
        self.assertEqual(sim.mem[(0, None, 1)], 0b10000 | (seen ^ 1) & 1)
        s.links.get('ni').disconnect()
        s.set_value(0, 3)
        s.discard()
        self.assertIsNone(s.val[0][0])                      # edited and unconfirmed: unknown again

    def test_reset_failure_invalidates_already_reset_chips(self):
        s, sim = session(chips=2)
        s.read_all()
        real_reset = sim.reset
        def reset(chip, protocol):
            if chip.ss == 1:
                raise LinkError('reset failed')
            real_reset(chip, protocol)
        sim.reset = reset
        with self.assertRaises(LinkError):
            s.reset_chips()
        self.assertTrue(all(v is None for row in s.chipv for v in row))
        self.assertFalse(s.online(0))

    def test_failed_write_keeps_unsent_edit_and_disconnects(self):
        s, sim = session()
        s.set_value(0, 17)
        with patch.object(sim, 'write', side_effect=LinkError('write failed')):
            with self.assertRaises(LinkError):
                s.write_all()
        self.assertEqual(s.val[0][0], 17)
        self.assertIsNone(s.chipv[0][0])
        self.assertTrue(s.pending(0, 0))
        self.assertFalse(s.online(0))

    def test_cancel_stops_before_next_transfer(self):
        s, sim = session()
        s.cancel_event = threading.Event()
        read = sim.read
        calls = []
        def cancel_after_read(chip, reg, protocol):
            calls.append(reg.addr)
            s.cancel_event.set()
            return read(chip, reg, protocol)
        sim.read = cancel_after_read
        with self.assertRaises(m.OperationCancelled):
            s.read_all()
        self.assertEqual(calls, [1])
        self.assertIsNotNone(s.chipv[0][0])
        self.assertIsNone(s.chipv[0][1])

    def test_invalid_values_and_profile_leave_session_unchanged(self):
        s, sim = session()
        s.set_value(0, 3)
        original = s.profile
        with self.assertRaises(ValueError):
            s.apply_values({'SS0': {'1': 9, '2': 99}})
        self.assertEqual(s.val[0], [3, None])
        with self.assertRaises(ValueError):
            s.load(m.Profile('empty', chips=[m.Chip('SS0')]))
        self.assertIs(s.profile, original)
        for d in ({'registers': [{'addr': 1, 'width': 14}]},
                  {'protocol': 'wrong', 'registers': [{'addr': 1}]},
                  {'registers': [{'addr': 1}], 'watches': [{'name': 'bad', 'range': 'A2[0]'}]}):
            with self.assertRaises(ValueError):
                m.profile_from_dict(d)

    def test_failed_save_preserves_previous_file(self):
        s, sim = session()
        with tempfile.TemporaryDirectory() as folder:
            path = os.path.join(folder, 'profile.json')
            m.save_profile(s.profile, path)
            with open(path, 'rb') as f:
                before = f.read()
            s.profile.name = 'changed'
            with patch.object(m.os, 'replace', side_effect=PermissionError('denied')):
                with self.assertRaises(PermissionError):
                    m.save_profile(s.profile, path)
            with open(path, 'rb') as f:
                self.assertEqual(f.read(), before)
            self.assertEqual(os.listdir(folder), ['profile.json'])

    def test_watch_toggle_preserves_other_unknown_bits(self):
        s, sim = session()
        s.profile.watches.append(m.Watch('w', [(1, 0), (1, 1), (2, 0)]))
        sim.mem[(0, None, 1)] = 0b10110
        self.assertFalse(s.watch_known(s.profile.watches[0]))
        s.toggle_watch_bit(0, 0)
        s.write_all()
        self.assertEqual(sim.mem[(0, None, 1)], 0b10111)
        self.assertIsNone(s.val[0][1])

    def test_copy_to_all_preserves_partial_mask(self):
        s, sim = session(chips=2)
        sim.mem[(1, None, 1)] = 22
        s.set_value(0, 1, mask=3)
        s.copy_to_all(0)
        s.write_all()
        self.assertEqual(sim.mem[(1, None, 1)], 21)

    def test_deleted_and_edited_detected_watches_stay_changed(self):
        d = {'registers': [{'addr': 1, 'width': 5, 'fields': [{'name': 'BUS<0>', 'lo': 0},
                                                              {'name': 'BUS<1>', 'lo': 1}]}]}
        s, _ = session()
        s.load(m.profile_from_dict(d))
        s.start_pick(0)
        s.pick_rename('custom')
        s.save_pick()
        restored = m.profile_from_dict(m.profile_to_dict(s.profile))
        self.assertEqual([w.name for w in restored.watches], ['custom'])
        s.load(m.profile_from_dict(d))
        s.delete_watch(0)
        self.assertEqual(m.profile_from_dict(m.profile_to_dict(s.profile)).watches, [])


class FakeSocket:
    def __init__(self, chunks):
        self.chunks = list(chunks)
        self.timeout = 1
        self.closed = False
        self.sent = []

    def gettimeout(self):
        return self.timeout

    def settimeout(self, value):
        self.timeout = value

    def sendall(self, data):
        self.sent.append(data)

    def recv(self, size):
        chunk = self.chunks.pop(0)
        if isinstance(chunk, Exception):
            raise chunk
        result, rest = chunk[:size], chunk[size:]
        if rest:
            self.chunks.insert(0, rest)
        return result

    def close(self):
        self.closed = True


class TcpFailures(unittest.TestCase):
    def make(self, chunks):
        client = TCPTransport()
        sock = FakeSocket(chunks)
        client.connections['test'] = sock
        return client, sock

    def test_split_classic_reply(self):
        reply = wire.frame(wire.TRANSFER | wire.REPLY, 1, b'\x00\x15')
        client, sock = self.make([bytes([b]) for b in reply])
        with contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(client.spi_read('test', 0, 1, 5), 21)
        self.assertEqual(sock.sent, [wire.frame(wire.TRANSFER, 1, bytes([0, 64, 32]))])
        self.assertEqual(sock.timeout, 1)

    def test_eof_ca_write_is_failure(self):
        client, sock = self.make([b''])
        with contextlib.redirect_stdout(io.StringIO()), self.assertRaises(ConnectionError):
            client.write_reg('test', 0, 0, 1, 7)
        self.assertTrue(sock.closed)
        self.assertNotIn('test', client.connections)

    def test_timeout_drops_partial_frame(self):
        client, sock = self.make([b'\x00', socket.timeout('timeout')])
        with self.assertRaises(socket.timeout):
            client.tcp_send(0, [64, 32], 'test')
        self.assertTrue(sock.closed)
        with self.assertRaises(ConnectionError):
            client.tcp_send(0, [64, 32], 'test')
        self.assertEqual(len(sock.sent), 1)

    def test_split_ca_reply(self):
        reply = wire.frame(wire.TRANSFER | wire.REPLY, 1, b'\0\0\0\x03\x02')
        client, sock = self.make([reply[:3], reply[3:9], reply[9:]])
        self.assertEqual(client.read_reg('test', 0, 0, 1), 385)

    def test_mismatched_replies_close_without_retry(self):
        replies = [wire.frame(wire.TRANSFER | wire.REPLY, 2, b'ab'),
                   wire.frame(wire.HELLO | wire.REPLY, 1, b'ab'),
                   wire.frame(wire.TRANSFER | wire.REPLY, 1, b'abc'),
                   b'BAD!' + b'\0' * 4,
                   wire.frame(wire.ERROR, 1, b'SPI operation failed')]
        for reply in replies:
            with self.subTest(reply=reply):
                client, sock = self.make([reply])
                with self.assertRaises(ConnectionError): client.tcp_send(0, [64, 32], 'test')
                self.assertTrue(sock.closed)
                self.assertEqual(len(sock.sent), 1)
                self.assertNotIn('test', client.connections)

    def test_clock_ack_must_match_before_connection_is_usable(self):
        client, sock = self.make([wire.frame(wire.HELLO | wire.REPLY, 1, wire.clock_payload(400000))])
        with self.assertRaises(ConnectionError): client.configure('test', 1000000)
        self.assertTrue(sock.closed)
        self.assertNotIn('test', client.connections)


class NativeFailures(unittest.TestCase):
    def make(self, size=None, status=0):
        ni = object.__new__(ni845x_if)
        ni.flag64 = True
        ni.device_handle, ni.spi_handle = c.c_uint64(1), c.c_uint64(2)
        select = c.CFUNCTYPE(c.c_int32, c.c_uint64, c.c_uint32)(lambda *a: 0)
        def transfer(dev, config, n, tx, nr, rx):
            self.assertEqual(list(tx[:n]), [64, 32])
            rx[0], rx[1] = 0, 21
            nr[0] = n if size is None else size
            return status
        xfer = c.CFUNCTYPE(c.c_int32, c.c_uint64, c.c_uint64, c.c_uint32,
                          c.POINTER(c.c_uint8), c.POINTER(c.c_uint32), c.POINTER(c.c_uint8))(transfer)
        ni.i2c = SimpleNamespace(ni845xSpiConfigurationSetChipSelect=select, ni845xSpiWriteRead=xfer)
        ni._setup_prototypes()
        ni._status_message = lambda s: 'injected error'
        return ni

    def test_ctypes_real_signature_accepts_buffers(self):
        self.assertEqual(self.make().SpiWriteRead(0, [64, 32], 2), [0, 21])

    def test_ca_multi_register_write_reads_back_every_byte(self):
        ni = object.__new__(ni845x_if)
        calls = []
        ni.SpiWriteRead = lambda cs, data, n: calls.append((len(data), n)) or [0] * n
        with contextlib.redirect_stdout(io.StringIO()):
            ni.write_reg(0, 1, 2, [5, 6, 7])
            self.assertEqual(ni.read_reg(0, 1, 2), 0)
            self.assertEqual(ni.read_reg(0, 1, 2, read_num=3), [0, 0, 0])
        self.assertEqual(calls[0], (9, 9))      # full duplex: one byte back per byte sent

    def test_native_short_reply_and_error_are_not_values(self):
        for ni in (self.make(size=1), self.make(status=-100)):
            with self.assertRaises(Ni845xError):
                ni.SpiWriteRead(0, [64, 32], 2)

    def test_setup_error_cleans_up_and_does_not_connect(self):
        ni = object.__new__(ni845x_if)
        ni.flag64, ni.dll_flag = True, True
        ni.device_handle, ni.spi_handle, ni.find_device_handle = 0, 0, None
        ni._status_message = lambda s: 'injected error'
        ni.ni845xFindDevice = lambda: b'fake'
        ni.status_code, ni.number_found = 0, 1
        ni.i2c = SimpleNamespace(ni845xOpen=lambda *a: -100)
        backend = NiBackend()
        with patch('ni845x_if.ni845x_if', return_value=ni):
            with self.assertRaises(LinkError):
                backend.open()
        self.assertIsNone(backend.ni)

    def test_configuration_failure_releases_native_handles(self):
        for fail_at in ('voltage', 'clock'):
            ni = object.__new__(ni845x_if)
            ni.flag64, ni.dll_flag = True, True
            ni.device_handle, ni.spi_handle, ni.find_device_handle = 0, 0, None
            ni._status_message = lambda status: 'injected error'
            ni.status_code, ni.number_found = 0, 1
            ni.ni845xFindDevice = lambda: b'fake'
            calls = []
            def open_device(name, out):
                out._obj.value = 123
                return 0
            def open_config(out):
                out._obj.value = 456
                return 0
            def close_device(handle):
                calls.append('device')
                return 0
            def close_config(handle):
                calls.append('config')
                return 0
            ni.i2c = SimpleNamespace(ni845xOpen=open_device, ni845xClose=close_device,
                                     ni845xSetIoVoltageLevel=lambda *a: -1 if fail_at == 'voltage' else 0,
                                     ni845xSpiConfigurationOpen=open_config,
                                     ni845xSpiConfigurationClose=close_config,
                                     ni845xSpiConfigurationSetClockRate=lambda *a: -1)
            backend = NiBackend()
            with patch('ni845x_if.ni845x_if', return_value=ni), contextlib.redirect_stdout(io.StringIO()):
                with self.assertRaises(LinkError):
                    backend.open()
            self.assertEqual(calls, ['device'] if fail_at == 'voltage' else ['config', 'device'])
            self.assertIsNone(backend.ni)


if __name__ == '__main__':
    unittest.main()
