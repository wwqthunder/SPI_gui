import os
import socket
import network
import time
import gc
import select
import errno
import machine
from machine import SPI, Pin
import spi_protocol as wire

try:
    from wifi_config import SSID, PASSWORD      # copied to the board only; not in the repository
except ImportError:
    raise ImportError('Copy wifi_config.py (SSID, PASSWORD) to the board next to main.py')

NUM = '#0'              # board name; the GUI routes chips by it (Term column), so keep it unique
UDP_PORT = 5006
CS_PINS_LIST = [4,5,6,7,9,10,11,12]
# SPI0 pins of this board as (SCK, MOSI, MISO), e.g. (18, 19, 16).  None keeps the MicroPython
# default, which depends on the firmware release; print(SPI(0)) on the board shows it.
# Only SPI0 pins work (SCK 2/6/18/22, MOSI 3/7/19, MISO 0/4/16/20); MicroPython rejects others.
SPI_PINS = None
WDT_MS = 8000                  # the RP2040 watchdog allows at most about 8.3 s
NO_WATCHDOG_FILE = 'nowdt'      # create this file on the board to keep the watchdog off while editing
RESET_AFTER_FAILURES = 5        # consecutive failed network start-ups before machine.reset()
WIFI_PM_NONE = 0xa11140         # CYW43 power saving off: no wake-up delay on the first request


def check_pins(cs_pins, spi_pins):
    shared = sorted(set(cs_pins) & set(spi_pins))
    if shared or len(set(cs_pins)) != len(cs_pins):
        raise ValueError('Chip select pins must be unique and unused by SPI (shared: %s)' % shared)


def reported(obj, key):
    """Number after 'key=' in str(obj), e.g. baudrate or sck of an SPI; None if it does not say."""
    text = str(obj)
    start = text.find(key + '=')
    if start < 0:
        return None
    digits = ''
    for ch in text[start + len(key) + 1:]:
        if not ch.isdigit():
            break
        digits += ch
    return int(digits) if digits else None


def open_spi():
    """SPI0 on SPI_PINS, or on the firmware default.  The pins the SPI object reports are
    checked against the chip selects, so a default that lands on a chip select stops here."""
    if SPI_PINS is None:
        spi = SPI(0)
    else:
        sck, mosi, miso = SPI_PINS
        spi = SPI(0, sck=Pin(sck), mosi=Pin(mosi), miso=Pin(miso))
    pins = [reported(spi, key) for key in ('sck', 'mosi', 'miso')]
    check_pins(CS_PINS_LIST, [p for p in pins if p is not None] or list(SPI_PINS or ()))
    return spi


CS = [Pin(_, mode=Pin.OUT, value=1) for _ in CS_PINS_LIST]

class TCPServer:
    """Bounded, nonblocking network loop. SPI transfers execute serially here."""
    HANDSHAKE_MS = 5000
    TRANSFER_MS = 3000
    WIFI_CONNECT_MS = 15000
    WIFI_CHECK_MS = 1000        # how often the loop asks the WiFi driver for the link and address
    MAX_CLIENTS = 4
    BIND_HOST = '0.0.0.0'

    def __init__(self, spi=None, wlan=None, poller=None, clock=None):
        self.spi = spi if spi is not None else open_spi()
        self.wlan = wlan if wlan is not None else network.WLAN(network.STA_IF)
        self.poller = poller if poller is not None else select.poll()
        self.now = clock if clock is not None else time.ticks_ms
        self.TCP_PORT = 8080
        self.udp = self.tcp = None
        self.clients = {}
        self.current_clock = None
        self.watchdog = None

    @staticmethod
    def _would_block(error):
        return error.args and error.args[0] in (errno.EAGAIN, getattr(errno, 'EWOULDBLOCK', errno.EAGAIN), 10035)

    def start_watchdog(self):
        """Reset the board if this loop stops running, e.g. inside a stuck WiFi driver call.

        Started after the first successful start-up, so an interrupt right after boot
        still reaches the REPL.  Once running it cannot be stopped until the next reset.
        """
        if self.watchdog is None and NO_WATCHDOG_FILE not in os.listdir():
            self.watchdog = machine.WDT(timeout=WDT_MS)

    def _feed(self):
        if self.watchdog is not None:
            self.watchdog.feed()

    def _sleep(self, ms):
        while ms > 0:
            step = min(ms, 1000)
            time.sleep_ms(step)
            self._feed()
            ms -= step

    def connect_wifi(self):
        self.wlan.active(True)
        try:
            self.wlan.config(pm=WIFI_PM_NONE)
        except (TypeError, ValueError, OSError):
            pass                # firmware without the pm option keeps its default
        if not self.wlan.isconnected():
            self.wlan.connect(SSID, PASSWORD)
        start = self.now()
        while not self.wlan.isconnected():
            if time.ticks_diff(self.now(), start) >= self.WIFI_CONNECT_MS:
                self.wlan.disconnect()
                raise OSError('WiFi connection timed out')
            time.sleep_ms(200)
            self._feed()
        return self.wlan.ifconfig()[0]

    def start_network(self):
        """Bind once to fixed ports. On failure close partial resources and retry later."""
        self.close()
        try:
            self.udp = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
            self.udp.setblocking(False)
            self.udp.bind((self.BIND_HOST, UDP_PORT))
            self.tcp = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
            self.tcp.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            self.tcp.setblocking(False)
            self.tcp.bind((self.BIND_HOST, self.TCP_PORT))
            self.tcp.listen(self.MAX_CLIENTS)
            self.poller.register(self.udp, select.POLLIN)
            self.poller.register(self.tcp, select.POLLIN)
        except Exception:
            self.close()
            raise

    def _close_socket(self, sock):
        if sock is not None:
            try:
                self.poller.unregister(sock)
            except (KeyError, OSError):
                pass
            try:
                sock.close()
            except OSError:
                pass

    def drop_client(self, sock):
        self.clients.pop(sock, None)
        self._close_socket(sock)

    def close(self):
        for sock in list(self.clients):
            self.drop_client(sock)
        self._close_socket(self.udp)
        self._close_socket(self.tcp)
        self.udp = self.tcp = None

    def _accept(self):
        """Take one connection.  Its errors end that connection only, never the service."""
        try:
            conn, _addr = self.tcp.accept()
        except OSError:
            return              # nothing waiting, or the peer gave up during the handshake
        try:
            now = self.now()
            if len(self.clients) >= self.MAX_CLIENTS:
                # Reclaim one old, idle session only when capacity is needed. Normal idle
                # sessions have no periodic timeout; a forgotten TCP peer cannot lock out reconnects.
                for old, state in list(self.clients.items()):
                    if not state['rx'] and not state['tx'] and time.ticks_diff(now, state['active']) >= 60000:
                        self.drop_client(old)
                        break
            if len(self.clients) >= self.MAX_CLIENTS:
                self._refuse(conn)
                return
            conn.setblocking(False)
            self.poller.register(conn, select.POLLIN)
            self.clients[conn] = {'rx': bytearray(), 'tx': b'', 'offset': 0, 'clock': None,
                                  'accepted': now, 'active': now, 'rx_start': None,
                                  'tx_start': None, 'closing': False}
        except Exception as error:
            print('Connection dropped:', type(error).__name__)
            self.drop_client(conn)

    @staticmethod
    def _refuse(conn):
        """Tell the client why before closing (request ID 0: not an answer to a request).

        Its HELLO is read first: closing with unread input resets the connection, and the
        client would lose the message.  Waits at most 0.2 s, only while all slots are taken.
        """
        try:
            conn.settimeout(0.2)
            conn.recv(wire.MAX_FRAME)
        except OSError:
            pass
        try:
            message = 'Busy: all %d connections are in use' % TCPServer.MAX_CLIENTS
            conn.send(wire.frame(wire.ERROR, 0, message.encode()))
        except OSError:
            pass
        conn.close()

    def _discover(self):
        try:
            message, addr = self.udp.recvfrom(128)
            if message == wire.DISCOVERY_MESSAGE:
                self.udp.sendto(wire.discovery_reply(NUM, self.TCP_PORT), addr)
        except OSError:
            pass                # a lost request or reply: the PC asks again; connections keep running

    def _queue(self, sock, state, command, request_id, payload, closing=False):
        state['tx'] = wire.frame(command, request_id, payload)
        state['offset'] = 0
        state['tx_start'] = self.now()
        state['closing'] = closing
        self.poller.modify(sock, select.POLLOUT)

    def _set_clock(self, clock_hz):
        if clock_hz != self.current_clock:
            self.spi.init(baudrate=clock_hz)
            self.current_clock = clock_hz

    def actual_clock(self):
        """Baud rate the SPI object reports after the divider rounding; 0 if it says nothing."""
        return reported(self.spi, 'baudrate') or 0

    def _process(self, sock, state):
        if state['tx'] or len(state['rx']) < wire.HEADER_SIZE:
            return
        command, request_id, size = wire.read_header(state['rx'][:wire.HEADER_SIZE])
        end = wire.HEADER_SIZE + size
        if len(state['rx']) < end:
            return
        payload = bytes(state['rx'][wire.HEADER_SIZE:end])
        # MicroPython bytearray does not implement slice deletion.
        state['rx'] = state['rx'][end:]
        state['rx_start'] = self.now() if state['rx'] else None
        try:
            if command == wire.HELLO:
                if state['clock'] is not None:
                    raise ValueError('Already configured; reconnect to change clock')
                clock_hz = wire.read_clock(payload)
                self._set_clock(clock_hz)
                state['clock'] = clock_hz
                reply = wire.hello_reply(clock_hz, self.actual_clock())
            elif state['clock'] is None:
                raise ValueError('HELLO required before SPI transfers')
            elif command == wire.TRANSFER:
                if not 2 <= len(payload) <= wire.MAX_PAYLOAD or payload[0] >= len(CS):
                    raise ValueError('Invalid chip select or SPI length')
                self._set_clock(state['clock'])
                reply = self.spi_write_read(payload)
            elif command == wire.PING and not payload:
                reply = b''
            else:
                raise ValueError('Unknown command or invalid payload')
        except Exception as error:
            # Fail this session only. No automatic replay of a possibly executed write.
            if isinstance(error, ValueError):
                message = ('Invalid request: %s' % error).encode()[:120]    # our own texts, e.g. HELLO required
            else:
                self.current_clock = None
                message = b'SPI operation failed'
            self._queue(sock, state, wire.ERROR, request_id, message, closing=True)
            return
        self._queue(sock, state, command | wire.REPLY, request_id, reply)

    def _receive(self, sock, state):
        room = wire.MAX_FRAME - len(state['rx'])
        if room <= 0:
            raise ValueError('Receive buffer limit reached')
        try:
            data = sock.recv(room)
        except OSError as error:
            if self._would_block(error):
                return
            raise
        if not data:
            self.drop_client(sock)
            return
        if not state['rx']:
            state['rx_start'] = self.now()
        state['rx'].extend(data)
        state['active'] = self.now()

    def _send(self, sock, state):
        try:
            n = sock.send(memoryview(state['tx'])[state['offset']:])
        except OSError as error:
            if self._would_block(error):
                return
            raise
        if not n:
            raise OSError('Peer stopped receiving')
        state['offset'] += n
        state['active'] = self.now()
        if state['offset'] == len(state['tx']):
            state['tx'] = b''
            state['tx_start'] = None
            if state['closing']:
                self.drop_client(sock)
            else:
                self.poller.modify(sock, select.POLLIN)

    def _expired(self, state):
        now = self.now()
        return ((state['clock'] is None and time.ticks_diff(now, state['accepted']) >= self.HANDSHAKE_MS)
                or (state['rx_start'] is not None and time.ticks_diff(now, state['rx_start']) >= self.TRANSFER_MS)
                or (state['tx_start'] is not None and time.ticks_diff(now, state['tx_start']) >= self.TRANSFER_MS))

    def _advance_clients(self):
        for sock, state in list(self.clients.items()):
            try:
                if self._expired(state):
                    self.drop_client(sock)
                    continue
                self._process(sock, state)
                if state['tx']:
                    self._send(sock, state)
            except Exception:
                self.drop_client(sock)

    def poll_once(self, timeout_ms=250):
        self._feed()
        # Process frames already buffered by a previous recv, including coalesced frames.
        self._advance_clients()
        for event in self.poller.poll(timeout_ms):
            sock, flags = event[0], event[1]
            if (sock is self.udp or sock is self.tcp) and flags & (select.POLLERR | getattr(select, 'POLLNVAL', 0)):
                raise OSError('Listening socket failed')        # rebuilt by socket_listen
            if sock is self.udp:
                self._discover()
            elif sock is self.tcp:
                self._accept()
            elif sock in self.clients:
                state = self.clients[sock]
                try:
                    if flags & (select.POLLERR | select.POLLHUP | getattr(select, 'POLLNVAL', 0)):
                        self.drop_client(sock)
                    elif flags & select.POLLIN and not state['tx']:
                        self._receive(sock, state)
                    elif flags & select.POLLOUT and state['tx']:
                        self._send(sock, state)
                except Exception:
                    self.drop_client(sock)
        self._advance_clients()

    def socket_listen(self):
        retry_ms = 1000
        failures = 0
        try:
            while True:
                up = False
                try:
                    ip = self.connect_wifi()
                    self.start_network()
                    up = True
                    failures = 0
                    self.start_watchdog()
                    print('SPI/TCP v2 ready on %s:%d, %s' % (ip, self.TCP_PORT, self.spi))
                    retry_ms = 1000
                    checked = self.now()
                    while True:
                        self.poll_once()
                        # Not every pass: each ifconfig() call allocates and goes to the WiFi driver.
                        if time.ticks_diff(self.now(), checked) >= self.WIFI_CHECK_MS:
                            checked = self.now()
                            if not (self.wlan.isconnected() and self.wlan.ifconfig()[0] == ip):
                                break
                except Exception as error:
                    print('Network service restarting:', type(error).__name__)
                finally:
                    self.close()
                    gc.collect()
                if not up:
                    failures += 1
                    if failures >= RESET_AFTER_FAILURES:
                        # A full reset also restarts the WiFi chip, which a reconnect does not.
                        print('Network did not start %d times; resetting the board' % failures)
                        machine.reset()
                self._sleep(retry_ms)
                retry_ms = min(retry_ms * 2, 10000)
        finally:
            self.close()

    def spi_write_read(self, txdata):
        if not 2 <= len(txdata) <= wire.MAX_PAYLOAD or txdata[0] >= len(CS):
            raise ValueError('Invalid SPI request')
        ss = txdata[0]
        tbuf = memoryview(txdata)[1:]
        rxdata = bytearray(len(tbuf))
        try:
            CS[ss](0)
            self.spi.write_readinto(tbuf, rxdata)
        finally:
            CS[ss](1)
        return rxdata
    

if __name__ == '__main__':
    main = TCPServer()
    main.socket_listen()
