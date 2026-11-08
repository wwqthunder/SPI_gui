"""SPI/TCP v2 wire format. Copy this file alongside main.py on the Pico.

No Qt or CPython-only dependencies: both endpoints use these bounds and encodings.
"""
import struct

MAGIC = b'SP'
VERSION = 2
HEADER_SIZE = 8
HELLO = 1
TRANSFER = 2
PING = 3
REPLY = 0x80
ERROR = 0xff
MAX_SPI_BYTES = 1024
MAX_PAYLOAD = MAX_SPI_BYTES + 1
MAX_FRAME = HEADER_SIZE + MAX_PAYLOAD
MIN_CLOCK_HZ = 25000
MAX_CLOCK_HZ = 50000000
DISCOVERY_MESSAGE = b'DISCOVER_PICO_V2'
DISCOVERY_PREFIX = 'SPI2'


def frame(command, request_id, payload=b''):
    if len(payload) > MAX_PAYLOAD:
        raise ValueError('SPI frame is too large')
    return struct.pack('>2sBBHH', MAGIC, VERSION, command, request_id, len(payload)) + bytes(payload)


def read_header(header):
    if len(header) != HEADER_SIZE:
        raise ValueError('Incomplete SPI header')
    magic, version, command, request_id, size = struct.unpack('>2sBBHH', header)
    if magic != MAGIC or version != VERSION:
        raise ValueError('SPI protocol mismatch: update both GUI and Pico to v2')
    if size > MAX_PAYLOAD:
        raise ValueError('SPI frame is too large')
    return command, request_id, size


def clock_payload(clock_hz):
    clock_hz = int(clock_hz)
    if not MIN_CLOCK_HZ <= clock_hz <= MAX_CLOCK_HZ:
        raise ValueError('SPI clock must be 25000..50000000 Hz')
    return struct.pack('>I', clock_hz)


def read_clock(payload):
    if len(payload) != 4:
        raise ValueError('Clock payload must be four bytes in Hz')
    clock_hz, = struct.unpack('>I', payload)
    clock_payload(clock_hz)
    return clock_hz


def hello_reply(requested_hz, actual_hz):
    """HELLO reply: the requested clock echoed, then the clock the board reports (0: unknown)."""
    return clock_payload(requested_hz) + struct.pack('>I', max(0, int(actual_hz)))


def read_hello_reply(payload):
    if len(payload) != 8:
        raise ValueError('Clock reply must be eight bytes')
    return struct.unpack('>II', payload)


def discovery_reply(name, port):
    return ('%s|%s|%d' % (DISCOVERY_PREFIX, name, port)).encode()


def parse_discovery(raw):
    prefix, name, port = raw.decode().split('|')
    port = int(port)
    if prefix != DISCOVERY_PREFIX or not name or len(name) > 64 or not 1 <= port <= 65535:
        raise ValueError('Not a SPI/TCP v2 device')
    return name, port
