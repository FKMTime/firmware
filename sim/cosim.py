"""esp-emu's co-simulation bus (`--cosim-tcp`), the few messages of its esp_cosim.proto the
board in sim/bus.py needs, encoded by hand (no protobuf library). Frames are `[len u32 LE]`
then, from the emulator, `[topic_len u16 LE][topic][EmulatorMessage]`, to it a bare
EmulatorMessage. Field numbers are the .proto's; a field at its default is not on the wire."""
import socket
import struct
import time

PROTO_VERSION = 1


def varint(n: int) -> bytes:
    out = bytearray()
    while n > 0x7F:
        out.append(n & 0x7F | 0x80)
        n >>= 7
    out.append(n)
    return bytes(out)


def num(field: int, n: int) -> bytes:
    return varint(field << 3) + varint(n) if n else b""


def sub(field: int, inner: bytes) -> bytes:
    return varint(field << 3 | 2) + varint(len(inner)) + inner


def decode(buf: bytes) -> dict:
    """{field: value} (the last of a repeated field); varints as int, the rest as bytes."""
    out, i, n = {}, 0, len(buf)
    while i < n:
        tag, i = _varint(buf, i)
        wire = tag & 7
        if wire == 0:
            v, i = _varint(buf, i)
        elif wire == 2:
            ln, i = _varint(buf, i)
            v, i = buf[i:i + ln], i + ln
        elif wire == 1:
            v, i = buf[i:i + 8], i + 8
        elif wire == 5:
            v, i = buf[i:i + 4], i + 4
        else:
            raise ValueError(f"wire type {wire}")
        out[tag >> 3] = v
    return out


def _varint(buf: bytes, i: int):
    v = shift = 0
    while True:
        b = buf[i]
        i += 1
        v |= (b & 0x7F) << shift
        if b < 0x80:
            return v, i
        shift += 7


# ── claims (Register.claims) ────────────────────────────────────────────────────────────────

def mask(pins) -> int:
    return sum(1 << p for p in pins)


def gpio_claim(drive=(), watch=(), pwm=()) -> bytes:
    """`watch`: every edge (GpioLevel); `pwm`: the waveform a PWM block puts on it (PwmState)."""
    return sub(1, num(1, mask(drive)) + num(2, mask(watch)) + num(3, mask(pwm)))


def i2c_claim(addr: int, scl: int, sda: int) -> bytes:
    # scl/sda are `optional`: sent even when 0
    return sub(2, num(1, addr) + varint(2 << 3) + varint(scl) + varint(3 << 3) + varint(sda))


def spi_claim(cs: int, clk: int, mosi: int, miso: int) -> bytes:
    # the pads are `optional`: sent even when 0
    return sub(3, b"".join(varint(f << 3) + varint(p) for f, p in ((1, cs), (2, clk), (3, mosi), (4, miso))))


def analog_claim(pin: int) -> bytes:
    return sub(5, num(1, pin))


def en_claim() -> bytes:
    """The chip's EN (CHIP_PU): while a consumer holds it low the chip is in reset, runs nothing."""
    return sub(19, b"")


def time_claim() -> bytes:
    """The chip's clock: it runs only as far as this consumer's `time_grant`s reach, and tells it
    (TimeWaiting) when it stands still. Everything sent before that stop has been read by then."""
    return sub(23, b"")


# ── to the emulator ─────────────────────────────────────────────────────────────────────────

def register(name: str, claims) -> bytes:
    return sub(4, num(1, PROTO_VERSION) + sub(2, name.encode()) + b"".join(sub(3, c) for c in claims))


def gpio_drive(at_ns: int, pin: int, level: bool) -> bytes:
    """`pin` to `level` at emulated `at_ns` (one in the past applies at once)."""
    return num(1, at_ns) + sub(6, num(1, pin) + num(2, int(level)))


def en_drive(at_ns: int, level: bool) -> bytes:
    """EN low holds the chip in reset; letting go starts it as from power-on (a ChipReset)."""
    return num(1, at_ns) + sub(34, num(1, int(level)))


def analog_drive(pin: int, millivolts: int) -> bytes:
    return sub(13, num(1, pin) + num(2, millivolts))


def time_grant(ns: int) -> bytes:
    return sub(40, num(1, ns))


def bus_reply(correlation_id: int, data: bytes, i2c: bool, ack=True) -> bytes:
    return sub(8, num(1, correlation_id) + num(2, int(ack)) + sub(3, data) + num(4, 1 if i2c else 2))


# ── the socket ──────────────────────────────────────────────────────────────────────────────

class Link:
    """One consumer's connection: `recv` gives (topic, sim_time_ns, EmulatorMessage fields)."""

    def __init__(self, port: int, alive=lambda: True):
        while True:
            try:
                self.sock = socket.create_connection(("127.0.0.1", port), timeout=1)
                break
            except OSError:
                if not alive():
                    raise
                time.sleep(0.01)
        self.sock.settimeout(None)
        self.sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
        self.rx = self.sock.makefile("rb")

    def send(self, *msgs: bytes):
        self.sock.sendall(b"".join(struct.pack("<I", len(m)) + m for m in msgs))

    def recv(self):
        """The next frame, or None once the emulator has gone."""
        try:
            head = self.rx.read(4)
            n = struct.unpack("<I", head)[0] if len(head) == 4 else -1
            frame = self.rx.read(n) if n >= 2 else b""
        except OSError:
            return None
        if len(frame) < max(n, 2):
            return None
        tl = struct.unpack_from("<H", frame)[0]
        msg = decode(frame[2 + tl:])
        return frame[2:2 + tl].decode(), msg.get(1, 0), msg

    def close(self):
        try:
            self.sock.shutdown(socket.SHUT_RDWR)
        except OSError:
            pass
