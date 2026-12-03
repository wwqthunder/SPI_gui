"""SPI links: the NI USB-8452 adapter, Raspberry Pi Pico W boards over TCP, and a simulator.

Every link reads, writes and resets one chip of a profile (chip select, and the chip
address under the CA protocol).  The frame encoding is the tested code in
ni845x_if.py and TCPclient.py; this module only manages connections.
"""
import copy
import datetime
import os
import socket
import threading
import time
from collections import OrderedDict

from spi_model import CA
import spi_protocol as wire

CLOCKS_KHZ = [25, 32, 40, 50, 80, 100, 125, 160, 200, 250, 400, 500, 625, 800, 1000, 1250, 2500, 3125,
              4000, 5000, 6250, 10000, 12500, 20000, 25000, 33330, 50000]
VOLTAGES = [3.3, 2.5, 1.8, 1.5, 1.2]
DISCOVERY_PORT = 5006
DISCOVERY_MESSAGE = wire.DISCOVERY_MESSAGE


class LinkError(Exception):
    pass


class TransferLog:
    """Every SPI transfer as one line, appended to a file per day and passed to listeners.

    Written from the IO thread: listeners must be safe to call there (the window emits a Qt
    signal, which queues the line to the GUI thread).  A log problem never stops a transfer."""

    def __init__(self, folder):
        self.folder = folder
        self.listeners = []
        self._lock = threading.Lock()

    def path(self, day=None):
        return os.path.join(self.folder, 'spi-%s.log' % (day or time.strftime('%Y-%m-%d')))

    def write(self, text):
        line = '%s  %s' % (datetime.datetime.now().strftime('%H:%M:%S.%f')[:-3], text)
        with self._lock:
            try:
                os.makedirs(self.folder, exist_ok=True)
                with open(self.path(), 'a', encoding='utf-8') as f:
                    f.write(line + '\n')
            except OSError:
                pass
        for fn in list(self.listeners):
            try:
                fn(line)
            except Exception:           # a closed window must not break the transfer
                pass
        return line


def transfer_line(op, link, chip, reg, value=None, frame=None, error=None):
    """'W    NI    SS0    A3    0x14  0b10100          20   tx C0 74 | rx 00 00'"""
    text = '%-4s %-5s %-6s' % (op, link, chip.label)
    if reg is not None:
        text += ' A%-4d' % reg.addr
        if value is not None:
            text += ' 0x%0*X  %-15s %5d' % ((reg.width + 3) // 4, value, '0b' + format(value, '0%db' % reg.width),
                                           value)
    if error is not None:
        text += '  FAILED: %s' % (str(error) or type(error).__name__)
    elif frame:
        tx, rx = frame
        text += '   tx %s | rx %s' % (' '.join('%02X' % b for b in tx), ' '.join('%02X' % b for b in rx))
    return text


class SimBackend:
    """In-memory chips; registers never written read back a fixed pseudo-random value."""

    def __init__(self):
        self.mem = {}

    def open(self):
        pass

    def close(self):
        pass

    def read(self, chip, reg, protocol):
        key = (chip.ss, chip.caddr, reg.addr)
        if key not in self.mem:
            self.mem[key] = (reg.addr * 37 + chip.ss * 11 + 5) % (1 << min(reg.width, 10))
        return self.mem[key]

    def write(self, chip, reg, value, protocol):
        if not reg.ro:
            self.mem[(chip.ss, chip.caddr, reg.addr)] = value & reg.full

    def reset(self, chip, protocol):
        for key in [x for x in self.mem if x[:2] == (chip.ss, chip.caddr)]:
            del self.mem[key]


class NiBackend:
    """NI USB-8452 through ni845x_if (same set-up sequence as the old GUI)."""

    def __init__(self, clock_khz=1000, voltage=2.5):
        self.clock_khz = clock_khz
        self.voltage = voltage
        self.ni = None

    def open(self):
        import ni845x_if
        ni = ni845x_if.ni845x_if()
        if not ni.dll_flag:
            raise LinkError('NI-845x driver not found (Ni845x.dll).')
        try:
            name = ni.ni845xFindDevice()
            if ni.status_code < 0 or not ni.number_found:
                raise LinkError('No NI USB-8452 found.')
            ni.ni845xOpen(name)
            ni.ni845xSetIoVoltageLevel(int(round(self.voltage * 10)))
            ni.ni845xSpiConfigurationOpen()
            ni.ni845xSpiConfigurationSetClockRate(int(self.clock_khz))
            ni.ni845xSpiConfigurationSetClockPolarity(0)
            ni.ni845xSpiConfigurationSetClockPhase(0)
            ni.ni845xCloseFindDeviceHandle()
            self.ni = ni
        except Exception as e:
            for close in (ni.ni845xSpiConfigurationClose, ni.ni845xClose, ni.ni845xCloseFindDeviceHandle):
                try:
                    close()
                except Exception:
                    pass
            raise LinkError('NI connection failed: %s' % e) from e

    def close(self):
        if self.ni is not None:
            try:
                try:
                    self.ni.ni845xSpiConfigurationClose()
                finally:
                    self.ni.ni845xClose()
            finally:
                self.ni = None

    def _call(self, fn, *args):
        from ni845x_if import Ni845xError
        try:
            return fn(*args)
        except Ni845xError as e:
            raise LinkError(str(e))

    def describe(self):
        return '%d kHz, %.1f V' % (self.clock_khz, self.voltage)

    def take_frame(self):
        """(bytes sent, bytes received) of the last transfer, then forget them."""
        frame = getattr(self.ni, 'last_frame', None)
        if self.ni is not None:
            self.ni.last_frame = None
        return frame

    def read(self, chip, reg, protocol):
        if protocol == CA:
            return self._call(self.ni.read_reg, chip.ss, chip.caddr or 0, reg.addr)
        return self._call(self.ni.spi_read, chip.ss, reg.addr, reg.width)

    def write(self, chip, reg, value, protocol):
        if protocol == CA:
            self._call(self.ni.write_reg, chip.ss, chip.caddr or 0, reg.addr, value)
        else:
            self._call(self.ni.spi_write, chip.ss, reg.addr, value, reg.width)

    def reset(self, chip, protocol):
        if protocol == CA:
            self._call(self.ni.spi_reset_new, chip.ss, chip.caddr or 0)
        else:
            self._call(self.ni.spi_reset, chip.ss)


class PicoBackend:
    """Raspberry Pi Pico W over TCP, frames by TCPclient.TCPClient."""

    def __init__(self, name, ip=None, port=None, clock_khz=1000):
        self.name = name
        self.ip = ip
        self.port = port
        self.clock_khz = clock_khz
        self.client = None
        self.asked_hz = None        # clock this connection asked for; clock_khz may change later
        self.actual_hz = None       # SPI clock the board reports after its divider rounding

    def open(self):
        if not self.ip:
            raise LinkError('Pico %s has not been discovered yet. Use Discover first.' % self.name)
        from TCPclient import TCPTransport
        sock = None
        client = TCPTransport()
        try:
            sock = socket.create_connection((self.ip, self.port), timeout=5)
            sock.settimeout(5)
            sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)    # small request/reply frames
            client.connections[self.name] = sock
            asked = int(self.clock_khz) * 1000
            actual = client.configure(self.name, asked)
        except (OSError, ValueError) as e:
            if sock is not None:
                sock.close()
            raise LinkError('Cannot connect to Pico %s at %s:%s (%s).' % (self.name, self.ip, self.port, e))
        self.client = client
        self.asked_hz = asked
        self.actual_hz = actual or None

    def close(self):
        self.asked_hz = self.actual_hz = None
        if self.client is not None:
            sock = self.client.connections.pop(self.name, None)
            self.client = None
            if sock is not None:
                sock.close()

    def _call(self, fn, *args):
        try:
            return fn(self.name, *args)
        except (OSError, IndexError) as e:
            raise LinkError('Pico %s: transfer failed (%s).' % (self.name, e or 'no reply'))

    def describe(self):
        return '%s:%s, %d kHz' % (self.ip, self.port, self.clock_khz)

    def take_frame(self):
        """(bytes sent, bytes received) of the last transfer, then forget them."""
        frame = getattr(self.client, 'last_frame', None)
        if self.client is not None:
            self.client.last_frame = None
        return frame

    def read(self, chip, reg, protocol):
        if protocol == CA:
            return self._call(self.client.read_reg, chip.ss, chip.caddr or 0, reg.addr)
        return self._call(self.client.spi_read, chip.ss, reg.addr, reg.width)

    def write(self, chip, reg, value, protocol):
        if protocol == CA:
            self._call(self.client.write_reg, chip.ss, chip.caddr or 0, reg.addr, value)
        else:
            self._call(self.client.spi_write, chip.ss, reg.addr, value, reg.width)

    def reset(self, chip, protocol):
        if protocol == CA:
            self._call(self.client.spi_reset_new, chip.ss, chip.caddr or 0)
        else:
            self._call(self.client.spi_reset, chip.ss)


class Link:
    def __init__(self, link_id, name, short, kind, backend, addr=''):
        self.id = link_id
        self.name = name
        self.short = short
        self.kind = kind            # 'ni', 'pico' or 'sim'
        self.backend = backend
        self.addr = addr            # shown in the links panel
        self.connected = False
        self.changed = lambda _id, forget=False: None
        self.log = lambda text: None    # the transfer log (LinkSet.add connects it)

    def connect(self):
        if self.connected:
            return
        self.backend.open()
        self.connected = True
        describe = getattr(self.backend, 'describe', None)
        self.log('#    %s connected%s' % (self.name, ' · ' + describe() if describe else ''))
        self.changed(self.id)

    def disconnect(self):
        was = self.connected
        try:
            self.backend.close()
        finally:
            self.connected = False
            if was:
                self.log('#    %s disconnected' % self.name)
            self.changed(self.id)

    def _check(self):
        if not self.connected:
            raise LinkError('%s is not connected.' % self.name)

    def read(self, chip, reg, protocol):
        return self._transfer('R', chip, reg, None, lambda: self.backend.read(chip, reg, protocol) & reg.full)

    def write(self, chip, reg, value, protocol):
        value &= reg.full
        self._transfer('W', chip, reg, value, lambda: self.backend.write(chip, reg, value, protocol))

    def reset(self, chip, protocol):
        self._transfer('RST', chip, None, None, lambda: self.backend.reset(chip, protocol))

    def _transfer(self, op, chip, reg, value, call):
        """One transfer, logged with its value: what was written, or what a read brought back."""
        self._check()
        take = getattr(self.backend, 'take_frame', None)
        if take is not None:
            take()                          # forget the frame of an earlier transfer
        try:
            result = call()
        except Exception as e:
            self.log(transfer_line(op, self.short, chip, reg, value, error=e))
            # Never retry an uncertain write. Reconnect before the next transfer.
            try:
                self.disconnect()
            except Exception:
                pass
            raise
        self.log(transfer_line(op, self.short, chip, reg, result if op == 'R' else value,
                               take() if take is not None else None))
        return result


def discover_picos(timeout=1.5):
    """Discover only boards speaking the framed v2 protocol."""
    found = OrderedDict()
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM, socket.IPPROTO_UDP)
    try:
        s.setsockopt(socket.SOL_SOCKET, socket.SO_BROADCAST, 1)
        s.settimeout(0.25)
        s.sendto(DISCOVERY_MESSAGE, ('255.255.255.255', DISCOVERY_PORT))
        end = time.monotonic() + timeout
        while time.monotonic() < end:
            try:
                raw, addr = s.recvfrom(1024)
            except socket.timeout:
                continue
            try:
                name, port = wire.parse_discovery(raw)
                found[(name, addr[0])] = port           # boards sharing a name all stay visible
            except ValueError:
                continue
    finally:
        s.close()
    return [(name, ip, port) for (name, ip), port in found.items()]


class LinkSet:
    """All links the GUI knows.  With simulate on, every link talks to in-memory chips."""

    def __init__(self, simulate=False, clock_khz=1000, voltage=2.5):
        self.simulate = simulate
        self.clock_khz = clock_khz
        self.voltage = voltage
        self.links = OrderedDict()
        self._subs = []
        self.found = []             # [(name, ip, port)] from the last discovery, not connected yet
        self.logger = None          # a TransferLog (the window sets one): every transfer as a line
        self.add(Link('ni', 'NI USB-8452', 'NI', 'ni', self._backend('ni')))

    def _backend(self, kind, name=None, ip=None, port=None):
        if self.simulate:
            return SimBackend()
        if kind == 'ni':
            return NiBackend(self.clock_khz, self.voltage)
        return PicoBackend(name, ip, port, self.clock_khz)

    def add(self, link):
        link.changed = self._changed
        link.log = self._log_line
        self.links[link.id] = link
        return link

    def _log_line(self, text):
        if self.logger is not None:
            self.logger.write(text)

    def note(self, text):
        """A line of context in the transfer log: what was done, a read-back mismatch."""
        self._log_line('#    ' + text)

    def subscribe(self, fn):
        self._subs.append(fn)

    def _changed(self, link_id, forget=False):
        """forget: what the chips were seen to hold no longer applies (simulation switched)."""
        for fn in list(self._subs):
            fn(link_id, forget)

    def fork(self):
        """Copy metadata for a single worker job; only that worker may use backends."""
        other = copy.copy(self)
        other.links, other._subs = OrderedDict(), []
        other.found = list(self.found)
        for link in self.all():
            other.add(copy.copy(link))
        return other

    def accept(self, other):
        """Publish finished worker metadata on the GUI thread, preserving link identities."""
        self.simulate, self.clock_khz, self.voltage = other.simulate, other.clock_khz, other.voltage
        self.found = list(other.found)
        for result in other.all():
            link = self.get(result.id)
            if link is None:
                self.add(copy.copy(result))
            else:
                link.backend, link.connected, link.addr = result.backend, result.connected, result.addr

    def get(self, link_id):
        return self.links.get(link_id)

    def all(self):
        return list(self.links.values())

    def ensure(self, link_id):
        """Links named by a profile but unknown so far are added, not connected."""
        if link_id in self.links:
            return self.links[link_id]
        if link_id.startswith('pico:'):
            name = link_id[5:]
            return self.add(Link(link_id, 'Pico ' + name, name, 'pico', self._backend('pico', name)))
        if link_id == 'sim':
            return self.add(Link('sim', 'Simulator', 'Sim', 'sim', SimBackend()))
        return self.add(Link(link_id, link_id, link_id, 'ni', self._backend('ni')))

    def set_simulate(self, on):
        for link in self.links.values():
            if link.connected:
                link.disconnect()
        self.simulate = bool(on)
        for link in self.links.values():
            if link.kind == 'pico':
                # Addresses do not carry across: a simulated board has none, and a real address
                # may be stale by the time simulation ends.  Connect finds the board by name.
                link.backend = self._backend('pico', link.short)
                link.addr = ''
            elif link.kind == 'ni':
                link.backend = self._backend('ni')
            self._changed(link.id, forget=True)

    def configure_ni(self, clock_khz, voltage):
        self.clock_khz = clock_khz
        self.voltage = voltage
        for link in self.links.values():
            if isinstance(link.backend, NiBackend):
                link.backend.clock_khz = clock_khz
                link.backend.voltage = voltage
            elif isinstance(link.backend, PicoBackend):
                link.backend.clock_khz = clock_khz

    def discover(self, timeout=1.5):
        if self.simulate:
            replies = [('#0', '192.168.1.21', 5000), ('#1', '192.168.1.22', 5000), ('#2', '192.168.1.23', 5000)]
        else:
            replies = discover_picos(timeout)
        self.found = []
        for name, ip, port in replies:
            link = self.links.get('pico:' + name)
            if link is not None and link.connected and link.addr == '%s:%d' % (ip, port):
                continue
            self.found.append((name, ip, port))
        return list(self.found)

    def name_conflicts(self):
        """{name: [addresses]} for names answered by more than one board (found or connected)."""
        seen = OrderedDict()
        for link in self.all():
            if link.kind == 'pico' and link.connected:
                seen.setdefault(link.short, []).append(link.addr)
        for name, ip, port in self.found:
            seen.setdefault(name, []).append('%s:%d' % (ip, port))
        return OrderedDict((n, a) for n, a in seen.items() if len(a) > 1)

    def connect_found(self, name):
        clash = self.name_conflicts().get(name)
        if clash:
            raise LinkError('%d boards answer as Pico %s (%s). Chips are routed by this name: give each '
                            'board its own NUM in main.py.' % (len(clash), name, ', '.join(clash)))
        for n, ip, port in self.found:
            if n == name:
                link = self.ensure('pico:' + name)
                if isinstance(link.backend, PicoBackend):
                    link.backend.ip, link.backend.port = ip, port
                link.addr = '%s:%d' % (ip, port)
                link.connect()
                self.found = [x for x in self.found if x[0] != name]
                return link
        raise LinkError('Pico %s was not found by the last Discover.' % name)

    def connect_link(self, link_id):
        """Connect; a Pico that does not answer at its last address is looked up by name once."""
        link = self.get(link_id)
        try:
            link.connect()
        except LinkError as e:
            if link.kind != 'pico' or self.simulate:
                raise
            first = '%s ' % e if getattr(link.backend, 'ip', None) else ''
        else:
            return link
        # It may have rebooted with a new address, or was never discovered in this session.
        self.discover()
        if not any(x[0] == link.short for x in self.found):
            raise LinkError('%sDiscover found no board named %s.' % (first, link.short))
        return self.connect_found(link.short)
