"""Exercise the actual Pico server and PC transport on loopback, with fake SPI/WiFi.

The poll adapter supplies MicroPython's socket-object poll interface on Windows.
No board, WiFi credentials, NI driver or external network is used.
"""
import contextlib
import errno
import importlib.util
import io
import os
import select
import socket
import struct
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from types import SimpleNamespace
from unittest.mock import patch

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
import spi_protocol as wire
from TCPclient import TCPTransport
from spi_links import PicoBackend, LinkError

IN, OUT, ERR, HUP = 1, 4, 8, 16
TICK_PERIOD = 1 << 30


def ticks_diff(a, b):
    return (a - b + TICK_PERIOD // 2) % TICK_PERIOD - TICK_PERIOD // 2


class Poll:
    def __init__(self): self.items = {}
    def register(self, sock, mask): self.items[sock] = mask
    def modify(self, sock, mask): self.items[sock] = mask
    def unregister(self, sock): del self.items[sock]
    def poll(self, timeout):
        read = [s for s, mask in self.items.items() if mask & IN]
        write = [s for s, mask in self.items.items() if mask & OUT]
        r, w, e = select.select(read, write, list(self.items), timeout / 1000.0)
        ready = {}
        for sockets, flag in ((r, IN), (w, OUT), (e, ERR)):
            for s in sockets: ready[s] = ready.get(s, 0) | flag
        return list(ready.items())


class Pin:
    OUT = 1
    def __init__(self, number, mode=None, value=None): self.number, self.value = number, value
    def __call__(self, value): self.value = value


class SPI:
    default = {'sck': 18, 'mosi': 19, 'miso': 16}      # SPI(0) default of recent MicroPython releases
    def __init__(self, *args, **pins):
        self.args, self.given = args, {k: p.number for k, p in pins.items()}
        self.pins = self.given or dict(SPI.default)
        self.calls, self.clocks, self.fail = [], [], False
        self.rounding = lambda hz: hz
    def init(self, baudrate): self.clocks.append(baudrate)
    def __str__(self):       # like MicroPython: the divider-rounded rate and the pins in use
        rate = self.rounding(self.clocks[-1] if self.clocks else 1000000)
        return ('SPI(0, baudrate=%d, polarity=0, phase=0, bits=8, sck=%d, mosi=%d, miso=%d)'
                % (rate, self.pins['sck'], self.pins['mosi'], self.pins['miso']))
    def write_readinto(self, tx, rx):
        self.calls.append(bytes(tx))
        if self.fail: raise OSError('injected SPI failure')
        rx[:] = tx


class WDT:
    def __init__(self, timeout): self.timeout, self.feeds = timeout, 0
    def feed(self): self.feeds += 1


class WLAN:
    def __init__(self): self.online = True; self.ip = '127.0.0.1'; self.settings = {}
    def active(self, on): pass
    def config(self, **settings): self.settings.update(settings)
    def connect(self, *_): self.online = True
    def disconnect(self): self.online = False
    def isconnected(self): return self.online
    def ifconfig(self): return (self.ip,)


class BoardReset(BaseException):
    pass


def machine_reset():
    raise BoardReset()


class MicroByteArray(bytearray):
    """CPython permits slice deletion; MicroPython 1.24's objarray.c rejects it."""
    def __delitem__(self, key): raise TypeError('bytearray does not support item deletion')
    def __getitem__(self, key):
        value = super().__getitem__(key)
        return MicroByteArray(value) if isinstance(key, slice) else value


def load_server(wifi=True):
    board = dict(machine=SimpleNamespace(SPI=SPI, Pin=Pin, WDT=WDT, reset=machine_reset),
                 network=SimpleNamespace(WLAN=lambda _: WLAN(), STA_IF=0))
    if wifi:
        board['wifi_config'] = SimpleNamespace(SSID='lab', PASSWORD='secret')
    with patch.dict(sys.modules, **board):
        spec = importlib.util.spec_from_file_location('pico_under_test', os.path.join(ROOT, 'pico', 'main.py'))
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
    module.select = SimpleNamespace(poll=Poll, POLLIN=IN, POLLOUT=OUT, POLLERR=ERR, POLLHUP=HUP)
    module.bytearray = MicroByteArray
    module.time = SimpleNamespace(ticks_ms=lambda: int(time.monotonic() * 1000) % TICK_PERIOD,
                                  ticks_diff=ticks_diff, sleep_ms=lambda ms: time.sleep(ms / 1000.0))
    return module


def until(predicate, seconds=3):
    end = time.monotonic() + seconds
    while not predicate():
        if time.monotonic() >= end: raise AssertionError('Server state did not settle')
        time.sleep(0.001)


class PicoLoopback(unittest.TestCase):
    def setUp(self):
        self.module = load_server()
        self.module.UDP_PORT = 0
        self.tick_offset = 0
        self.server = self.module.TCPServer(clock=lambda: (int(time.monotonic() * 1000) + self.tick_offset) % TICK_PERIOD)
        self.server.BIND_HOST = '127.0.0.1'
        self.server.TCP_PORT = 0
        self.server.start_network()
        self.server.TCP_PORT = self.server.tcp.getsockname()[1]
        self.udp_port = self.server.udp.getsockname()[1]
        self.stop = threading.Event()
        self.errors = []
        def loop():
            try:
                while not self.stop.is_set(): self.server.poll_once(5)
            except Exception as e:
                self.errors.append(e)
            finally:
                self.server.close()
        self.thread = threading.Thread(target=loop, daemon=True)
        self.thread.start()
        self.sockets = []

    def tearDown(self):
        for sock in self.sockets: sock.close()
        self.stop.set()
        self.thread.join(3)
        self.assertFalse(self.thread.is_alive())
        self.assertEqual(self.errors, [])
        self.assertEqual(self.server.clients, {})
        self.assertEqual(self.server.poller.items, {})
        self.assertTrue(all(pin.value == 1 for pin in self.module.CS))

    def connect(self):
        sock = socket.create_connection(('127.0.0.1', self.server.TCP_PORT), timeout=2)
        sock.settimeout(2)
        self.sockets.append(sock)
        return sock

    def transport(self, hz=1000000):
        client = TCPTransport()
        client.connections['test'] = self.connect()
        client.configure('test', hz)
        return client

    def reply(self, sock):
        deadline = time.monotonic() + 2
        command, req, size = wire.read_header(TCPTransport._recv_exact(sock, 8, deadline))
        return command, req, TCPTransport._recv_exact(sock, size, deadline)

    def discover(self):
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as udp:
            udp.settimeout(2)
            udp.sendto(wire.DISCOVERY_MESSAGE, ('127.0.0.1', self.udp_port))
            return wire.parse_discovery(udp.recvfrom(128)[0])

    def test_gui_clock_is_hz_and_connect_requires_ack(self):
        backend = PicoBackend('#0', '127.0.0.1', self.server.TCP_PORT, clock_khz=1000)
        backend.open()
        try:
            self.assertEqual(self.server.spi.clocks, [1000000])
            self.assertEqual(backend.client.tcp_send(7, [0xc0, 0x20], '#0'), b'\xc0\x20')
        finally:
            backend.close()

    def test_spi_pins_follow_the_board_and_are_checked(self):
        # Default: SPI(0) with the firmware's own pins, as before.
        self.assertEqual((self.server.spi.args, self.server.spi.given), ((0,), {}))
        # Per board: SPI_PINS overrides them.
        self.module.SPI_PINS = (2, 3, 0)
        self.assertEqual(self.module.open_spi().pins, {'sck': 2, 'mosi': 3, 'miso': 0})
        # A default that lands on chip selects (older releases use 6/7/4) stops at start-up.
        self.module.SPI_PINS = None
        with patch.object(SPI, 'default', {'sck': 6, 'mosi': 7, 'miso': 4}):
            with self.assertRaisesRegex(ValueError, r'\[4, 6, 7\]'): self.module.open_spi()
        self.module.SPI_PINS = (6, 19, 16)
        with self.assertRaises(ValueError): self.module.open_spi()
        with self.assertRaises(ValueError): self.module.check_pins([4, 4], (18, 19, 16))
        self.assertEqual(self.module.reported('SPI(0, baudrate=992063, sck=18)', 'sck'), 18)
        self.assertIsNone(self.module.reported('SPI(0)', 'sck'))

    def test_hello_reports_the_rounded_clock(self):
        self.server.spi.rounding = lambda hz: 31250000 if hz == 50000000 else hz
        backend = PicoBackend('#0', '127.0.0.1', self.server.TCP_PORT, clock_khz=50000)
        backend.open()
        try:
            self.assertEqual(backend.actual_hz, 31250000)
            backend.clock_khz = 1000                        # the panel's setting changes later
            self.assertEqual(backend.asked_hz, 50000000)    # this connection still asked for 50 MHz
        finally:
            backend.close()

    def test_invalid_request_reply_says_why(self):
        sock = self.connect()
        sock.sendall(wire.frame(wire.TRANSFER, 5, b'\x00\x40'))
        command, req, payload = self.reply(sock)
        self.assertEqual((command, req), (wire.ERROR, 5))
        self.assertIn(b'HELLO required', payload)

    def test_connect_link_finds_a_moved_or_undiscovered_board_by_name(self):
        from spi_links import LinkSet
        here = ('#0', '127.0.0.1', self.server.TCP_PORT)
        links = LinkSet(simulate=False)
        link = links.ensure('pico:#0')
        with patch('spi_links.discover_picos', return_value=[here]):
            links.connect_link('pico:#0')                   # never discovered in this session
            self.assertTrue(link.connected)
            link.disconnect()
            dead = socket.socket()
            dead.bind(('127.0.0.1', 0))
            dead.listen(1)
            threading.Thread(target=lambda: dead.accept()[0].close(), daemon=True).start()
            link.backend.port = dead.getsockname()[1]       # its old address no longer answers
            links.connect_link('pico:#0')
            dead.close()
            self.assertTrue(link.connected)
            self.assertEqual(link.addr, '127.0.0.1:%d' % self.server.TCP_PORT)
            link.disconnect()
        with patch('spi_links.discover_picos', return_value=[]):
            link.backend.ip = None
            with self.assertRaisesRegex(LinkError, 'no board named #0'):
                links.connect_link('pico:#0')
        twins = [here, ('#0', '127.0.0.2', self.server.TCP_PORT)]
        with patch('spi_links.discover_picos', return_value=twins):
            links.discover()
            self.assertEqual(list(links.name_conflicts()), ['#0'])
            with self.assertRaisesRegex(LinkError, 'own NUM'):
                links.connect_found('#0')
        self.assertFalse(link.connected)

    def test_failed_spi_setup_never_publishes_connected_backend(self):
        def fail(**_): raise OSError('injected setup failure')
        self.server.spi.init = fail
        backend = PicoBackend('#0', '127.0.0.1', self.server.TCP_PORT)
        with self.assertRaises(LinkError): backend.open()
        self.assertIsNone(backend.client)
        until(lambda: not self.server.clients)

    def test_multiple_client_clocks_and_maximum_transfer(self):
        first = self.transport(400000)
        second = self.transport(1000000)
        data = bytes(range(256)) * 4
        self.assertEqual(first.tcp_send(0, data, 'test'), data)
        self.assertEqual(second.tcp_send(1, [1, 2], 'test'), b'\1\2')
        self.assertEqual(self.server.spi.clocks, [400000, 1000000, 400000, 1000000])

    def test_connection_limit_and_reclaim_of_old_idle_sessions(self):
        clients = [self.transport() for _ in range(self.server.MAX_CLIENTS)]
        extra = self.connect()
        command, request_id, message = self.reply(extra)    # told why, then closed
        self.assertEqual((command, request_id), (wire.ERROR, 0))
        self.assertIn(b'Busy', message)
        self.assertEqual(extra.recv(1), b'')
        with self.assertRaisesRegex(LinkError, 'Busy'):
            PicoBackend('#0', '127.0.0.1', self.server.TCP_PORT).open()
        self.assertEqual(len(self.server.clients), self.server.MAX_CLIENTS)
        self.assertEqual(self.discover(), ('#0', self.server.TCP_PORT))
        self.tick_offset += 60001
        fresh = self.transport()
        self.assertEqual(fresh.tcp_send(0, [1, 2], 'test'), b'\1\2')
        self.assertEqual(clients[0].connections['test'].recv(1), b'')
        self.assertEqual(len(self.server.clients), self.server.MAX_CLIENTS)

    def test_fragmented_handshake_and_command_execute_only_when_complete(self):
        sock = self.connect()
        hello = wire.frame(wire.HELLO, 1, wire.clock_payload(400000))
        for b in hello: sock.sendall(bytes([b]))
        self.assertEqual(self.reply(sock), (wire.HELLO | wire.REPLY, 1, wire.hello_reply(400000, 400000)))
        request = wire.frame(wire.TRANSFER, 2, b'\x01\xc0\x20')
        sock.sendall(request[:-1])
        until(lambda: any(len(c['rx']) == len(request) - 1 for c in list(self.server.clients.values())))
        self.assertEqual(self.server.spi.calls, [])
        sock.sendall(request[-1:])
        self.assertEqual(self.reply(sock), (wire.TRANSFER | wire.REPLY, 2, b'\xc0\x20'))
        self.assertEqual(self.server.spi.calls, [b'\xc0\x20'])

    def test_coalesced_frames_stay_separate(self):
        sock = self.connect()
        sock.sendall(wire.frame(wire.HELLO, 1, wire.clock_payload(1000000)) +
                     wire.frame(wire.TRANSFER, 2, b'\0\xc0\x20') +
                     wire.frame(wire.TRANSFER, 3, b'\1\x40\x40'))
        self.assertEqual([self.reply(sock)[1] for _ in range(3)], [1, 2, 3])
        self.assertEqual(self.server.spi.calls, [b'\xc0\x20', b'\x40\x40'])

    def test_discovery_and_reconnect_do_not_depend_on_each_other(self):
        self.assertEqual(self.discover(), ('#0', self.server.TCP_PORT))
        self.assertEqual(self.discover(), ('#0', self.server.TCP_PORT))
        stalled = self.connect()  # this client never completes its handshake
        for _ in range(10):
            c = self.transport()
            self.assertEqual(c.tcp_send(0, [64, 32], 'test'), b'\x40\x20')
            c._drop('test')
            until(lambda: len(self.server.clients) <= 1)
        self.assertEqual(self.discover(), ('#0', self.server.TCP_PORT))
        stalled.close()

    def test_abrupt_tcp_reset_allows_reconnect_on_same_listener(self):
        for _ in range(20):
            client = self.transport()
            self.assertEqual(client.tcp_send(0, [64, 32], 'test'), b'\x40\x20')
            sock = client.connections['test']
            # Force an RST rather than an orderly FIN/close handshake.
            linger = struct.pack('HH' if os.name == 'nt' else 'ii', 1, 0)
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_LINGER, linger)
            sock.close()
            until(lambda: not self.server.clients)
            self.assertEqual(self.discover(), ('#0', self.server.TCP_PORT))
        fresh = self.transport()
        self.assertEqual(fresh.tcp_send(0, [1, 2], 'test'), b'\1\2')

    def test_killed_client_process_does_not_hold_server_connection(self):
        code = '''
import os, socket, sys
sys.path.insert(0, os.getcwd())     # an embedded Python (._pth) leaves the folder out
from TCPclient import TCPTransport
client = TCPTransport()
client.connections['test'] = socket.create_connection(('127.0.0.1', int(sys.argv[1])), timeout=2)
client.configure('test', 1000000)
assert client.tcp_send(0, [64, 32], 'test') == bytes([64, 32])
with open(sys.argv[2], 'w') as f: f.write('ready')
sys.stdin.read()
'''
        with tempfile.TemporaryDirectory() as folder:
            for n in range(3):
                ready = os.path.join(folder, 'ready%d' % n)
                child = subprocess.Popen([sys.executable, '-c', code, str(self.server.TCP_PORT), ready],
                                         cwd=ROOT, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                         stderr=subprocess.PIPE)
                try:
                    until(lambda: os.path.exists(ready) or child.poll() is not None, seconds=5)
                    self.assertTrue(os.path.exists(ready), 'Test client did not establish its connection')
                    self.assertIsNone(child.poll())
                    child.kill()  # bypasses every Python finally/cleanup handler in the child
                    child.wait(timeout=5)
                    until(lambda: not self.server.clients)
                    fresh = self.transport()
                    self.assertEqual(fresh.tcp_send(0, [1, 2], 'test'), b'\1\2')
                    fresh._drop('test')
                    until(lambda: not self.server.clients)
                finally:
                    if child.poll() is None: child.kill()
                    child.communicate(timeout=5)

    def test_listener_restart_reuses_same_tcp_and_udp_ports(self):
        # Stop the background loop so the restart is owned by one thread, as on Pico.
        self.stop.set()
        self.thread.join(3)
        self.assertFalse(self.thread.is_alive())
        self.module.UDP_PORT = self.udp_port
        tcp_port = self.server.TCP_PORT
        for _ in range(20):
            self.server.start_network()
            self.assertEqual(self.server.tcp.getsockname()[1], tcp_port)
            self.assertEqual(self.server.udp.getsockname()[1], self.udp_port)
            sock = self.connect()
            # Poll until ready: one pass can miss a connection not yet in the backlog.
            until(lambda: self.server.poll_once(0) or self.server.clients)
            sock.sendall(wire.frame(wire.HELLO, 1, wire.clock_payload(1000000)))
            until(lambda: self.server.poll_once(0) or select.select([sock], [], [], 0)[0])
            self.assertEqual(self.reply(sock)[0], wire.HELLO | wire.REPLY)
            self.server.close()  # actively close an established connection plus both listeners
            self.assertEqual(sock.recv(1), b'')
            sock.close()
            self.assertEqual(self.server.poller.items, {})

    def test_bad_frames_do_not_stop_service_or_touch_spi(self):
        bad_packets = [b'400000\x00\x00', wire.frame(wire.TRANSFER, 1, b'\0\x40\x20'),
                       wire.frame(wire.HELLO, 1, struct.pack('>I', 1000)),
                       struct.pack('>2sBBHH', wire.MAGIC, wire.VERSION, wire.TRANSFER, 1, 65535)]
        for data in bad_packets:
            with self.subTest(data=data):
                sock = self.connect()
                sock.sendall(data)
                while sock.recv(128): pass  # optional error response, then EOF
                self.assertEqual(self.server.spi.calls, [])
                good = self.transport()
                good._drop('test')
                until(lambda: not self.server.clients)

    def test_invalid_cs_and_spi_failure_are_isolated(self):
        observer = self.transport(400000)
        sock = self.connect()
        sock.sendall(wire.frame(wire.HELLO, 1, wire.clock_payload(1000000)))
        self.reply(sock)
        sock.sendall(wire.frame(wire.TRANSFER, 2, b'\x08\xc0\x20'))
        self.assertEqual(self.reply(sock)[0], wire.ERROR)
        self.assertEqual(self.server.spi.calls, [])
        self.server.spi.fail = True
        with self.assertRaises(ConnectionError): observer.tcp_send(0, [64, 32], 'test')
        self.server.spi.fail = False
        until(lambda: not self.server.clients)
        fresh = self.transport()
        self.assertEqual(fresh.tcp_send(0, [64, 32], 'test'), b'\x40\x20')
        self.assertTrue(all(p.value == 1 for p in self.module.CS))

    def test_partial_request_timeout_does_not_block_another_client(self):
        slow = self.transport()
        slow.connections['test'].sendall(wire.frame(wire.TRANSFER, 2, b'\0\x40\x20')[:-1])
        until(lambda: any(c['rx'] for c in list(self.server.clients.values())))
        good = self.transport()
        self.assertEqual(good.tcp_send(0, [64, 32], 'test'), b'\x40\x20')
        self.tick_offset += self.server.TRANSFER_MS + 1
        until(lambda: len(self.server.clients) == 1)
        self.assertEqual(slow.connections['test'].recv(1), b'')
        self.assertEqual(self.server.spi.calls, [b'\x40\x20'])
        self.assertEqual(good.tcp_send(0, [64, 32], 'test'), b'\x40\x20')

    def test_idle_session_survives_but_unfinished_handshake_expires(self):
        good = self.transport()
        bad = self.connect()
        until(lambda: len(self.server.clients) == 2)
        self.tick_offset += 100000
        until(lambda: len(self.server.clients) == 1)
        self.assertEqual(bad.recv(1), b'')
        self.assertEqual(good.tcp_send(0, [64, 32], 'test'), b'\x40\x20')

    def test_1000_transfers_with_reconnects_and_bounded_buffers(self):
        client = self.transport()
        for n in range(1000):
            payload = bytes([n % 256]) * (n % 17 + 1)
            self.assertEqual(client.tcp_send(n % 8, payload, 'test'), payload)
            if n % 50 == 49:
                self.assertEqual(self.discover(), ('#0', self.server.TCP_PORT))
                client._drop('test')
                until(lambda: not self.server.clients)
                client = self.transport()
            for state in list(self.server.clients.values()):
                self.assertLessEqual(len(state['rx']), wire.MAX_FRAME)
                self.assertLessEqual(len(state['tx']), wire.MAX_FRAME)
        self.assertEqual(len(self.server.spi.calls), 1000)


class PicoStateMachine(unittest.TestCase):
    def setUp(self):
        self.module = load_server()
        self.tick = TICK_PERIOD - 100
        self.server = self.module.TCPServer(clock=lambda: self.tick)

    def state(self, sock):
        state = {'rx': bytearray(), 'tx': b'', 'offset': 0, 'clock': 1000000,
                 'accepted': self.tick, 'active': self.tick, 'rx_start': None,
                 'tx_start': None, 'closing': False}
        self.server.clients[sock] = state
        self.server.poller.register(sock, IN)
        return state

    def test_short_writes_and_tick_wrap_timeout(self):
        class ShortSocket:
            def __init__(self): self.output = bytearray(); self.blocked = False; self.closed = False
            def send(self, data):
                if self.blocked: raise OSError(errno.EAGAIN, 'again')
                self.output.extend(data[:2])
                return min(2, len(data))
            def close(self): self.closed = True
        sock = ShortSocket()
        state = self.state(sock)
        expected = wire.frame(wire.TRANSFER | wire.REPLY, 3, b'12345')
        self.server._queue(sock, state, wire.TRANSFER | wire.REPLY, 3, b'12345')
        while state['tx']: self.server._send(sock, state)
        self.assertEqual(sock.output, expected)
        self.server._queue(sock, state, wire.TRANSFER | wire.REPLY, 4, b'abc')
        sock.blocked = True
        self.server._advance_clients()
        self.tick = (self.tick + self.server.TRANSFER_MS + 1) % TICK_PERIOD
        self.server._advance_clients()
        self.assertTrue(sock.closed)
        self.assertEqual(self.server.clients, {})

    def test_bind_failure_closes_resources_without_changing_port(self):
        sockets = []
        class BrokenSocket:
            def __init__(self): self.closed = False; self.binds = 0; sockets.append(self)
            def setblocking(self, value): pass
            def setsockopt(self, *args): pass
            def bind(self, addr):
                self.binds += 1
                if len(sockets) == 2: raise OSError('address unavailable')
            def close(self): self.closed = True
        with patch.object(self.module.socket, 'socket', side_effect=lambda *a: BrokenSocket()):
            with self.assertRaises(OSError): self.server.start_network()
        self.assertEqual(self.server.TCP_PORT, 8080)
        self.assertEqual([s.binds for s in sockets], [1, 1])
        self.assertTrue(all(s.closed for s in sockets))

    def test_wifi_timeout_and_network_restart_are_bounded(self):
        wlan = self.server.wlan
        wlan.online = False
        wlan.connect = lambda *a: None
        self.module.time.sleep_ms = lambda ms: setattr(self, 'tick', (self.tick + ms) % TICK_PERIOD)
        with self.assertRaises(OSError): self.server.connect_wifi()
        self.assertFalse(wlan.online)
        class Stop(BaseException): pass
        starts, closed, sleeps = [], [], []
        self.server.connect_wifi = lambda: '127.0.0.1'
        wlan.online = True
        def start():
            starts.append(1)
            if len(starts) == 1: raise OSError('temporary bind failure')
        self.server.start_network = start
        self.server.close = lambda: closed.append(1)
        self.server.poll_once = lambda: (_ for _ in ()).throw(Stop())
        self.module.time.sleep_ms = lambda ms: sleeps.append(ms)
        with contextlib.redirect_stdout(io.StringIO()), self.assertRaises(Stop): self.server.socket_listen()
        self.assertEqual(len(starts), 2)
        self.assertEqual(sleeps, [1000])
        self.assertGreaterEqual(len(closed), 2)

    def test_wifi_power_saving_off_and_watchdog_after_start(self):
        self.module.time.sleep_ms = lambda ms: None
        self.server.connect_wifi()
        self.assertEqual(self.server.wlan.settings['pm'], self.module.WIFI_PM_NONE)
        self.assertIsNone(self.server.watchdog)                 # not before the service is up
        with patch.object(self.module.os, 'listdir', return_value=['main.py', 'nowdt']):
            self.server.start_watchdog()
        self.assertIsNone(self.server.watchdog)
        self.server.start_watchdog()
        self.assertEqual(self.server.watchdog.timeout, self.module.WDT_MS)
        self.server.poller = SimpleNamespace(poll=lambda ms: [])
        self.server.poll_once()
        self.server._sleep(2500)                                # long waits are fed too
        self.assertEqual(self.server.watchdog.feeds, 4)

    def test_board_resets_after_repeated_start_failures(self):
        attempts = []
        def fail():
            attempts.append(1)
            raise OSError('WiFi connection timed out')
        self.server.connect_wifi = fail
        self.module.time.sleep_ms = lambda ms: None
        with contextlib.redirect_stdout(io.StringIO()), self.assertRaises(BoardReset):
            self.server.socket_listen()
        self.assertEqual(len(attempts), self.module.RESET_AFTER_FAILURES)

    def test_ip_change_restarts_listeners_and_keeps_fixed_port(self):
        class Stop(BaseException): pass
        starts, closes = [], []
        wlan = self.server.wlan
        self.server.connect_wifi = lambda: wlan.ip
        self.server.start_network = lambda: starts.append(wlan.ip)
        self.server.close = lambda: closes.append(1)
        self.module.time.sleep_ms = lambda _: None
        def change_ip():
            self.tick = (self.tick + 400) % TICK_PERIOD     # WiFi is checked once a second, not every pass
            if len(starts) == 1: wlan.ip = '127.0.0.2'
            elif len(starts) == 2: raise Stop()
        self.server.poll_once = change_ip
        with contextlib.redirect_stdout(io.StringIO()), self.assertRaises(Stop): self.server.socket_listen()
        self.assertEqual(starts, ['127.0.0.1', '127.0.0.2'])
        self.assertGreaterEqual(len(closes), 2)
        self.assertEqual(self.server.TCP_PORT, 8080)

    def test_one_bad_accept_or_discovery_does_not_stop_the_service(self):
        class Conn:
            closed = False
            def setblocking(self, value): raise OSError(errno.ENOMEM, 'no memory')
            def close(self): self.closed = True
        conn = Conn()
        arrivals = iter([OSError(errno.ECONNABORTED, 'aborted'), (conn, ('pc', 50000))])
        def accept():
            item = next(arrivals)
            if isinstance(item, Exception): raise item
            return item
        self.server.tcp = SimpleNamespace(accept=accept)
        self.server._accept()                               # handshake aborted by the PC: ignored
        with contextlib.redirect_stdout(io.StringIO()):
            self.server._accept()                           # a connection that fails is closed alone
        self.assertTrue(conn.closed)
        self.assertEqual(self.server.clients, {})
        def sendto(*args): raise OSError(errno.ENOMEM, 'no memory')
        self.server.udp = SimpleNamespace(recvfrom=lambda n: (wire.DISCOVERY_MESSAGE, ('pc', 5006)), sendto=sendto)
        self.server._discover()                             # lost discovery reply: ignored
        # A listening socket in an error state restarts the service instead.
        self.server.poller = SimpleNamespace(poll=lambda ms: [(self.server.tcp, ERR)])
        with self.assertRaises(OSError): self.server.poll_once()

    def test_missing_wifi_config_stops_with_a_hint(self):
        with patch.dict(sys.modules, wifi_config=None):
            with self.assertRaisesRegex(ImportError, 'wifi_config.py'):
                load_server(wifi=False)


if __name__ == '__main__':
    unittest.main()
