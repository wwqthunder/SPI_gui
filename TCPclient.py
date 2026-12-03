import socket
import asyncio
import time
from PyQt5 import QtCore
import spi_protocol as wire

BROADCAST_IP = "255.255.255.255"
UDP_PORT = 5006
DISCOVERY_MESSAGE = wire.DISCOVERY_MESSAGE


class TCPTransport:
    """Socket/protocol layer without Qt objects; owned by the communication thread."""
    def __init__(self):
        self.connections = {}
        self._request_ids = {}

    def _notify(self, name, state):
        pass

    async def connect(self, baudrate):
        udp_client = socket.socket(socket.AF_INET, socket.SOCK_DGRAM, socket.IPPROTO_UDP)
        udp_client.setsockopt(socket.SOL_SOCKET, socket.SO_BROADCAST, 1)
        udp_client.settimeout(5)
        try:
            udp_client.sendto(DISCOVERY_MESSAGE, (BROADCAST_IP, UDP_PORT))
            raw, addr = udp_client.recvfrom(1024)
            name, tcp_port = wire.parse_discovery(raw)
            print(f"Discovered device at {addr[0]} {tcp_port} {name}")
        except (socket.timeout, ValueError):
            print("No responses.")
            return
        finally:
            udp_client.close()
        tcp_client = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        tcp_client.settimeout(20)
        try:
            tcp_client.connect((addr[0], tcp_port))
            tcp_client.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
            self._drop(name)
            self.connections[name] = tcp_client
            self.configure(name, int(baudrate))  # legacy GUI already supplies Hz
        except (OSError, ValueError):
            self._drop(name)
            tcp_client.close()
            raise
        self._notify(name, 'open')

    def tcp_send(self, cs, data, name):
        if not 0 <= cs < 8 or not 1 <= len(data) <= wire.MAX_SPI_BYTES:
            raise ValueError('Invalid SPI chip select or transfer length')
        reply = self._exchange(name, wire.TRANSFER, bytes([cs]) + bytes(data), len(data))
        self.last_frame = (list(data), list(reply))         # for the transfer log
        return reply

    def configure(self, name, clock_hz):
        """Set the session's SPI clock.  Returns the clock the board reports in Hz (0: unknown)."""
        payload = wire.clock_payload(clock_hz)
        requested, actual = wire.read_hello_reply(self._exchange(name, wire.HELLO, payload, 8))
        if requested != int(clock_hz):
            self._drop(name)
            raise ConnectionError('Pico did not acknowledge the requested SPI clock')
        return actual

    def _drop(self, name):
        sock = self.connections.pop(name, None)
        self._request_ids.pop(name, None)
        if sock is not None:
            try:
                sock.close()
            except OSError:
                pass
            self._notify(name, 'close')

    @staticmethod
    def _recv_exact(sock, size, deadline):
        response = bytearray()
        while len(response) < size:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise socket.timeout('Incomplete SPI/TCP v2 reply')
            sock.settimeout(remaining)
            chunk = sock.recv(size - len(response))
            if not chunk:
                raise ConnectionError('Pico closed the connection before its complete reply')
            response.extend(chunk)
        return bytes(response)

    def _exchange(self, name, command, payload, expected_size):
        sock = self.connections.get(name)
        if sock is None:
            raise ConnectionError('Pico %s is not connected.' % name)
        timeout = sock.gettimeout() or 5.0
        deadline = time.monotonic() + timeout
        request_id = self._request_ids.get(name, 0) % 65535 + 1
        self._request_ids[name] = request_id
        try:
            sock.sendall(wire.frame(command, request_id, payload))
            reply_command, reply_id, size = wire.read_header(self._recv_exact(sock, wire.HEADER_SIZE, deadline))
            if reply_command == wire.ERROR and reply_id in (request_id, 0):     # 0: refused, e.g. busy
                message = self._recv_exact(sock, size, deadline).decode('ascii', errors='replace')
                raise ConnectionError('Pico rejected the request: %s' % message)
            if reply_id != request_id:
                raise ValueError('Pico response ID does not match the request')
            if reply_command != command | wire.REPLY or size != expected_size:
                raise ValueError('Unexpected SPI response type or length')
            response = self._recv_exact(sock, size, deadline)
            sock.settimeout(timeout)
            return response
        except ValueError as error:
            self._drop(name)
            raise ConnectionError(str(error)) from error
        except OSError:
            # An uncertain write is never retried, even on a fresh connection.
            self._drop(name)
            raise

    async def tcp_close(self, name):
        self._drop(name)

    def spi_read(self, name, cs, add, size):
        if size < 6:
            cmd = 2
            ret = self.tcp_send(cs, [((cmd << 5) + (add >> 3)) % 256, (add << 5) % 256], name)
            print("Addr:" + str(add) + "_Rd:" + str(ret[1] % 32))
            return ret[1] % 32
        else:
            cmd = 1
            ret = self.tcp_send(cs, [((cmd << 5) + (add >> 3)) % 256, (add << 5) % 256, 0], name)
            print("Addr:" + str(add) + "_Rd:" + str((ret[1] % 32) * 256 + ret[2] % 256))
            return (ret[1] % 32) * 256 + ret[2] % 256

    def spi_write(self, name, cs, add, data, size):
        if size < 6:
            cmd = 6
            ret = self.tcp_send(cs, [((cmd << 5) + (add >> 3)) % 256, ((add << 5) + data) % 256], name)
            print('Wr:' + str(data) + "_Rd:" + str(ret[1] % 32))
        else:
            cmd = 5
            ret = self.tcp_send(cs, [((cmd << 5) + (add >> 3)) % 256, ((add << 5) + (data >> 8)) % 256,
                                                 data % 256], name)
            print('Wr:' + str(data) + "_Rd:" + str((ret[1] % 32) * 256 + ret[2] % 256))

    def write_reg(self, name, cs, caddr, addr, data):
        """
        NO OVERFLOW PROTECTION!!!
        caddr: 6 bits chip address, addr: 9 bits address, data: 11 bits data or list[].
        addr is designed to start from "0" in HW, but for consistency with conventional okada lab spi protocol,
        parameter _addr is employed making addr starts from "1".
        table.csv also must start from "1"
        """
        cmd = 2
        write_data = [caddr, (cmd * 2 ** 4) + int(addr / 256), addr % 256]
        if type(data) == list:
            for _ in data:
                write_data = write_data + [int(_ / 128), (_ * 2) % 256]
        else:
            write_data = write_data + [int(data / 128), (data * 2) % 256]
        print(write_data)
        ret = self.tcp_send(cs, write_data, name)

    def read_reg(self, name, cs, caddr, addr, read_num=1):
        """
        NO OVERFLOW PROTECTION!!!
        caddr: 6 bits chip address, addr: 9 bits address, read_num: number of addr to read, return: 11 bits list.
        addr is designed to start from "0" in HW, but for consistency with conventional okada lab spi protocol,
        parameter _addr is employed making addr starts from "1".
        table.csv also must start from "1"
        """
        cmd = 1
        write_data = [caddr, (cmd * 2**4)+int(addr/256), addr%256]
        write_data = write_data + 2*read_num*[0]
        raw_data = self.tcp_send(cs, write_data, name)[3:]
        read_data_list = []
        for _ in range(read_num):
            read_data_list.append((raw_data[2*_]%16)*(2**7) + int(raw_data[2*_+1]/2))
        return read_data_list[0] if read_num == 1 else read_data_list

    def spi_reset(self, name, cs):
        cmd = 7
        writeline = [(cmd << 5) % 256]
        ret = self.tcp_send(cs, writeline, name)

    def spi_reset_new(self, name, cs, caddr):
        cmd = 7
        write_data = [caddr, (cmd * 2**4), 0, 0, 0]
        ret = self.tcp_send(cs, write_data, name)

class TCPClient(QtCore.QObject, TCPTransport):
    """Legacy GUI adapter; the new GUI uses TCPTransport in its worker."""
    tcp_signal = QtCore.pyqtSignal(str, str)

    def __init__(self):
        QtCore.QObject.__init__(self)
        TCPTransport.__init__(self)

    def _notify(self, name, state):
        self.tcp_signal.emit(name, state)


if __name__ == '__main__':
    tcp_client = TCPClient()
    asyncio.run(tcp_client.connect("400000"))
    time.sleep(2)
    tcp_client.tcp_send(0, [12, 23, 35, 45], "#0")
    time.sleep(2)
    tcp_client.tcp_send(0, [12, 23, 35, 45], "#0")
    time.sleep(2)
    asyncio.run(tcp_client.tcp_close("#0"))
