#!/usr/bin/env python3
"""Host side of the simulator: the board's devices on esp-emu's co-simulation bus
(`--cosim-tcp`, sim/cosim.py), wired like the real PCBs, around the device models of
sim/devices.py. The firmware runs its real drivers against them.

  python3 sim/bus.py run --hw v3 --bin target/sim-v3/sim.bin --elf ...   # interactive device
  python3 sim/bus.py nvs <image.bin> [ws_url]                           # seed Wi-Fi into NVS

Interactive commands: btn <1-4> [ms] | card <uid> | bat <0-100> | screen | lcd|oled raw |
lcd glitch|drop|reset|stats | rfid error [n] | i2c nack <addr hex> [n]; anything else
(state, heap, wifi off|on) goes to the firmware's console.
"""
import argparse
import os
import shutil
import signal
import socket
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path

import cosim
from devices import AXP2101, BQ27441, MFRC522, SSD1309, Card, Chain595, HD44780

ROOT = Path(__file__).resolve().parent.parent
EMU = shutil.which("esp-emu") or str(Path.home() / ".local/bin/esp-emu")
CARD_IN_FIELD_S = 3.0
PRESS_LEAD_NS = 5_000_000  # a v4 press starts this far ahead of the emulated clock, to land on time
NVS_OFFSET, NVS_SIZE = 0x9000, 0x4000  # partitions.csv
NVS_TOOL = os.environ.get("SIM_NVS_TOOL", str(Path.home() / "projects/esp-nvs/target/debug/esp-nvs-partition-tool"))

# v4: buttons on GPIO0-3 (high while pressed), I2C on SCL 9 / SDA 8
V4_SCL, V4_SDA = 9, 8
I2C_DEVICES = {0x3C: "oled", 0x55: "gauge", 0x28: "rfid"}
V5_DEVICES = {0x3C: "oled", 0x34: "gauge", 0x28: "rfid"}  # AXP2101 instead of the BQ27441
# v3: 74HC595 chain (data/clock/latch), the button matrix's column, SPI, battery divider
SR_DATA, SR_CLOCK, SR_LATCH = 10, 21, 1
MATRIX_IN = 3
MATRIX_ACK = 7  # unconnected on the PCB: the sim build's handshake for each matrix row
SPI_SCK, SPI_MISO, SPI_MOSI = 4, 5, 6
BATTERY_PAD = 2  # ADC1 channel 2


# ── boards ──────────────────────────────────────────────────────────────────────────────────

class Board:
    """Device models + the wiring of one hardware revision. All calls hold `lock`; `send` puts
    messages on the bus."""

    def __init__(self, hw: str, emit):
        self.hw, self.emit, self.lock = hw, emit, threading.Lock()
        self.send = lambda *msgs: None
        self.now = 0  # emulated ns, as of the last message from the bus
        self.raw, self.last_print, self.printed = False, 0.0, None
        self.held = {}  # button 1-4 → (start ns, end ns) on the emulated clock
        self.battery = 100
        self.rfid = MFRC522()
        self.card_since = 0.0
        self.cards = {}  # uid → Card: what was written to a card stays on it
        self.nack = {}  # i2c address → NACKs left
        if hw == "v3":
            self.chain, self.lcd, self.levels, self.cs_low = Chain595(2), HD44780(), {}, False
            self.driven = {}  # pin → the level last driven on it
        else:
            self.oled, self.gauge = SSD1309(), AXP2101() if hw == "v5" else BQ27441()
            self.i2c_devices = V5_DEVICES if hw == "v5" else I2C_DEVICES

    def claims(self) -> list:
        if self.hw != "v3":
            return [cosim.gpio_claim(drive=range(4))] + [cosim.i2c_claim(a, V4_SCL, V4_SDA) for a in self.i2c_devices]
        # The SPI controller puts no chip select on a pad (the MFRC522's is a shift register
        # output), so the emulator routes its transfers by a GPIO chip select's level: the latch
        # pad, low outside the latch pulse, stands in for it, and the chain's CS output decides.
        return [cosim.gpio_claim(drive=[MATRIX_IN, MATRIX_ACK], watch=[SR_DATA, SR_CLOCK, SR_LATCH]),
                cosim.spi_claim(SR_LATCH, SPI_SCK, SPI_MOSI, SPI_MISO),
                cosim.analog_claim(BATTERY_PAD)]

    def attached(self, pin_levels: int):
        if self.hw == "v3":
            self.levels = {p: pin_levels >> p & 1 for p in (SR_DATA, SR_CLOCK, SR_LATCH)}
            self.drive(MATRIX_IN, False)
            self.send(cosim.analog_drive(BATTERY_PAD, self.battery_pad_mv()))

    def chip_reset(self, pin_levels: int):
        """The MCU reset, the board did not. The emulator dropped what was scheduled, so held
        buttons are let go; the emulated clock starts again."""
        if self.hw != "v3":
            self.send(*(cosim.gpio_drive(0, b - 1, False) for b in self.held))
        else:
            self.levels = {p: pin_levels >> p & 1 for p in (SR_DATA, SR_CLOCK, SR_LATCH)}
            self.lcd.busy_until = 0
        self.held.clear()

    def held_mask(self):
        return sum(1 << (b - 1) for b, (_, end) in self.held.items() if self.now < end)

    def power_on(self):
        """Power cycle: the peripherals reset with the MCU."""
        self.rfid.soft_reset()
        if self.hw == "v3":
            self.lcd.reset()
            self.chain = Chain595(2)

    def drive(self, pin: int, level: bool):
        if self.driven.get(pin) != level:
            self.driven[pin] = level
            self.send(cosim.gpio_drive(0, pin, level))  # (a time passed: at once)

    # bus traffic
    def level(self, pin: int, high: bool, t_ns: int):
        """A watched pin's edge (v3: the shift register chain)."""
        if self.hw != "v3":
            return
        if pin == SR_DATA:
            self.chain.data = high
        elif high and not self.levels.get(pin):
            if pin == SR_CLOCK:
                self.chain.clock()
            elif pin == SR_LATCH:
                self.chain.latch()
                self.latched(t_ns)
        self.levels[pin] = high

    def latched(self, t_ns: int):
        # LCD register: ShifterPin bit b = mask 0x80 >> b: CS, backlight, RS, E, DB4..DB7
        out = self.chain.reg(1)
        db = (out & 1) << 3 | (out >> 1 & 1) << 2 | (out >> 2 & 1) << 1 | (out >> 3 & 1)
        self.lcd.pins(bool(out & 0x20), bool(out & 0x10), db, t_ns / 1000)
        cs_low = not out & 0x80
        if cs_low and not self.cs_low:
            self.rfid.spi_select()
        self.cs_low = cs_low
        # button matrix: the row register selects one button (0x80 = button 1), GPIO3 reads it;
        # the row's parity on GPIO7 then tells the sim build GPIO3 is this row's
        rows = self.chain.reg(0)
        if rows in (0x80, 0x40, 0x20, 0x10):
            b = 9 - rows.bit_length()
            start, end = self.held.get(b, (0, 0))
            self.drive(MATRIX_IN, start <= t_ns < end)
            self.drive(MATRIX_ACK, bool((b - 1) & 1))

    def i2c(self, addr: int, write: bytes, read_len: int):
        """One transaction → (ack, read bytes)."""
        dev = self.i2c_devices.get(addr) if self.hw != "v3" else None
        if self.nack.get(addr):
            self.nack[addr] -= 1
            dev = None
        if dev is None:
            return False, b""
        if write:
            {"oled": self.oled.write, "gauge": self.gauge.write, "rfid": self.rfid.i2c_write}[dev](write)
        if dev == "gauge":
            return True, self.gauge.read(read_len)
        return True, self.rfid.i2c_read(read_len) if dev == "rfid" else bytes(read_len)

    def spi(self, tx: bytes, rx_len: int) -> bytes:
        mosi = tx.ljust(rx_len, b"\0")
        if self.hw == "v3" and self.cs_low:
            return self.rfid.spi(mosi)
        return bytes(len(mosi))

    def battery_pad_mv(self) -> int:
        """v3: the battery divider's voltage at the ADC pad, for the firmware to read the
        battery's (utils::battery::adc_to_mv inverted)."""
        curve = [(3350, 0), (3400, 13), (3450, 19), (3500, 25), (3550, 31), (3600, 38),
                 (3700, 50), (3800, 63), (3900, 75), (4000, 88), (4100, 100)]
        mv = curve[-1][0]
        for (v1, p1), (v2, p2) in zip(curve, curve[1:]):
            if self.battery <= p2:
                mv = v1 + (self.battery - p1) * (v2 - v1) / (p2 - p1)
                break
        read = (mv - 66.6103) / 1.69874
        # esp-emu's conversion with the chip's calibration reads 0.9524 mV + 76 (measured); 1 mV
        # more, as the firmware truncates the percent
        return round((read - 76) / 0.9524) + 1

    # host commands
    def command(self, line: str) -> bool:
        w = line.split()
        if not w:
            return False
        num = lambda i, d=None: int(w[i], 0) if len(w) > i and w[i].lstrip("-").isdigit() else d
        if w[0] == "btn" and num(1) in (1, 2, 3, 4):
            b, ms = num(1), num(2, 150)
            start = self.now + PRESS_LEAD_NS if self.hw != "v3" else self.now
            end = start + ms * 1_000_000
            self.held[b] = (start, end)
            if self.hw != "v3":  # GPIO0..3 high while pressed, timed on the emulated clock
                self.send(cosim.gpio_drive(start, b - 1, ms > 0), cosim.gpio_drive(end, b - 1, False))
        elif w[0] == "card" and num(1) is not None:
            uid = num(1) & ((1 << 56) - 1)
            self.rfid.card = self.cards.setdefault(uid, Card(uid))
            self.rfid.card.state = "idle"
            self.card_since = time.monotonic()
        elif w[0] == "bat" and num(1) is not None and 0 <= num(1) <= 100:
            self.battery = num(1)
            if self.hw != "v3":
                self.gauge.percent = num(1)
            else:
                self.send(cosim.analog_drive(BATTERY_PAD, self.battery_pad_mv()))
        elif w[0] == "screen":
            self.print_display(force=True)
        elif w[0] in ("oled", "lcd") and w[1:2] == ["raw"]:
            self.raw = True
            self.print_display(force=True)
        elif w[0] == "lcd" and self.hw == "v3" and len(w) > 1:
            if w[1] == "glitch":
                self.lcd.skip_edges = 1  # a lost E edge: later bytes pair the wrong nibbles
            elif w[1] == "drop":
                self.lcd.skip_transfers = 1  # one write lost
            elif w[1] == "reset":
                self.lcd.reset()  # module brownout while the MCU runs on
            elif w[1] == "stats":
                self.emit(f"lcd: {self.lcd.busy_drops} writes ignored while busy (last: {self.lcd.last_drop} "
                          f"= (RS, byte, us early)), least slack {self.lcd.min_slack} us (since the last stats)")
                self.lcd.busy_drops, self.lcd.last_drop, self.lcd.min_slack = 0, None, None
            else:
                return False
        elif w[0] == "rfid" and w[1:2] == ["error"]:
            self.rfid.rf_errors = num(2, 1)
        elif w[0] == "i2c" and w[1:2] == ["nack"] and len(w) > 2:
            self.nack[int(w[2], 16)] = num(3, 1)
        else:
            return False
        return True

    # display
    def tick(self):
        if self.rfid.card and time.monotonic() - self.card_since > CARD_IN_FIELD_S:
            self.rfid.card = None
        self.print_display()

    def frame(self):
        if self.hw == "v3":
            bl = bool(self.chain.reg(1) & 0x40)
            return (tuple(bytes(r) for r in self.lcd.visible()), self.lcd.cursor_pos(), bl)
        return bytes(self.oled.gram)

    def print_display(self, force=False):
        now = time.monotonic()
        if not force and now - self.last_print < (0.02 if self.raw else 0.2):
            return
        f = self.frame()
        if f == self.printed and not force:
            return
        self.printed, self.last_print = f, now
        if self.hw != "v3":
            if self.raw:
                return self.emit("@oled " + f.hex())
            self.emit("┌" + "─" * 128 + "┐")
            for row in range(32):
                self.emit("│" + "".join(" ▀▄█"[self.oled.pixel(x, 2 * row) | self.oled.pixel(x, 2 * row + 1) << 1]
                                         for x in range(128)) + "│")
            return self.emit("└" + "─" * 128 + "┘")
        rows, cur, bl = f
        if self.raw:
            c = "-" if cur is None else f"{cur[0]},{cur[1]}"
            return self.emit(f"@lcd {rows[0].hex()}{rows[1].hex()} bl={int(bl)} cur={c} cg={self.lcd.cgram.hex()}")
        glyph = lambda c: chr(c) if 0x20 <= c < 0x7F else "▯" if c < 8 else "▒"
        self.emit("┌" + "─" * 16 + "┐" + ("" if bl else " (backlight off)"))
        for r in rows:
            self.emit("│" + "".join(glyph(c) for c in r) + "│")
        self.emit("└" + "─" * 16 + "┘")


# ── the co-simulation connection ────────────────────────────────────────────────────────────

class Bus:
    """The board as one consumer on esp-emu's co-simulation bus: registers its claims, follows
    the emulated clock and the pins it watches, and answers its bus requests."""

    def __init__(self, port: int, board: Board, alive):
        self.board, self.link, self.wlock, self.pending = board, None, threading.Lock(), []
        board.send = self.send
        threading.Thread(target=self.run, args=(port, alive), daemon=True).start()

    def send(self, *msgs: bytes):
        with self.wlock:
            if self.link is None:
                self.pending += msgs  # until the emulator has taken the board
            else:
                self.link.send(*msgs)

    def run(self, port: int, alive):
        try:
            link = cosim.Link(port, alive)
        except OSError:
            return  # the emulator is gone
        b = self.board
        link.send(cosim.register(f"fkm-{b.hw}", b.claims()))
        while (frame := link.recv()) is not None:
            _, t, m = frame
            with b.lock:
                b.now = t
                if 3 in m:  # GpioLevel
                    lv = cosim.decode(m[3])
                    b.level(lv.get(1, 0), bool(lv.get(2, 0)), t)
                elif 7 in m:  # BusRequest
                    self.request(cosim.decode(m[7]))
                elif 9 in m:  # ChipReset
                    b.chip_reset(cosim.decode(m[9]).get(1, 0))
                elif 5 in m:  # RegisterAck
                    ack = cosim.decode(m[5])
                    if not ack.get(5):
                        b.emit(f"bus: the emulator refused the board: {ack.get(6, b'').decode()}")
                        return
                    with self.wlock:
                        self.link = link
                        link.send(*self.pending)
                        self.pending = []
                    b.attached(ack.get(7, 0))

    def request(self, r: dict):
        cid = r.get(1, 0)
        if 2 in r:  # I2cTransaction: always answered, a write too
            t = cosim.decode(r[2])
            ack, data = self.board.i2c(t.get(2, 0), t.get(3, b""), t.get(4, 0))
            self.send(cosim.bus_reply(cid, data, i2c=True, ack=ack))
        elif 3 in r:  # SpiTransfer: a write has completed already and takes no answer
            t = cosim.decode(r[3])
            rx_len = t.get(4, 0)
            miso = self.board.spi(t.get(3, b""), rx_len)
            if rx_len:
                self.send(cosim.bus_reply(cid, miso[:rx_len], i2c=False))


# ── esp-emu with the board ──────────────────────────────────────────────────────────────────

class Emu:
    """esp-emu running a sim image with its board on the co-simulation bus (`ports["cosim"]`).
    The firmware's console is the USB-Serial/JTAG on esp-emu's stdin/stdout; the emulator's
    own log goes to `<log>.emu.log`. `send` takes device commands (card, btn, …) itself and
    passes the rest (state, wifi) to the console."""

    def __init__(self, bin_: Path, elf: Path, ports: dict, log: Path, efuse: Path = None, hw: str = "v4"):
        self.log = open(log, "w", buffering=1)
        self.lines, self.lock = [], threading.Lock()
        self.lcd_bad_since, self.lcd_sampled = None, 0.0
        extra = ["--efuse", str(efuse)] if efuse else []
        # esp-emu serves sockets between instruction batches: smaller batches, quicker replies
        extra += ["--batch-size", os.environ.get("SIM_BATCH", "5000")]
        if os.environ.get("SIM_BLE"):  # e.g. tcp:localhost:9544, a Bumble controller
            extra += ["--ble-hci", os.environ["SIM_BLE"]]
        self.proc = subprocess.Popen(
            [EMU, "--chip", "esp32c3", "--firmware", str(bin_), "--elf", str(elf),
             "--net", f"user,hostfwd=tcp:127.0.0.1:{ports['http']}-:80",
             "--uart1-tcp", f"127.0.0.1:{ports['uart1']}",
             "--cosim-tcp", f"127.0.0.1:{ports['cosim']}",
             "--console", "usb-jtag",
             "--control-tcp", f"127.0.0.1:{ports['control']}",
             "--no-panic-intercept",  # the firmware's own panic handler: backtrace saved, reboot
             "--log-file", str(log.with_suffix(".emu.log")), *extra],
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, bufsize=0)
        self.control = ports["control"]
        self.board = Board(hw, self.add)
        self.bus = Bus(ports["cosim"], self.board, lambda: self.proc.poll() is None)
        threading.Thread(target=self.read, daemon=True).start()
        threading.Thread(target=self.ticker, daemon=True).start()

    def add(self, line: str):
        now = time.monotonic()
        if line.startswith("@state "):
            line = self.annotate(line)
        self.log.write(f"{now:.3f} {line}\n")
        with self.lock:
            self.lines.append((now, line))

    def annotate(self, line: str) -> str:
        """Adds what only the host knows: held buttons, and on v3 how long (ms) the LCD has
        shown something else than the firmware wrote (`lcdtext`)."""
        kv = dict(x.split("=", 1) for x in line[7:].split() if "=" in x)
        with self.board.lock:
            line += f" held={self.board.held_mask()}"
            if "lcdtext" in kv and self.board.hw == "v3":
                shown = b"".join(bytes(r) for r in self.board.lcd.visible()).hex()
                now = time.monotonic()
                if shown == kv["lcdtext"]:
                    self.lcd_bad_since = None
                elif self.lcd_bad_since is None or now - self.lcd_sampled > 3.0:
                    # only back-to-back samples tell it stayed wrong (scrolling rewrites briefly)
                    self.lcd_bad_since = now
                self.lcd_sampled = now
                line += f" lcd={0 if self.lcd_bad_since is None else int((now - self.lcd_bad_since) * 1000)}"
        return line

    def read(self):
        buf = b""
        while True:
            chunk = self.proc.stdout.read(4096)
            if not chunk:
                break
            buf += chunk
            *lines, buf = buf.split(b"\n")
            for raw in lines:
                self.add(raw.decode(errors="replace").rstrip("\r"))

    def ticker(self):
        while self.proc.poll() is None:
            with self.board.lock:
                self.board.tick()
            time.sleep(0.02)

    def send(self, line: str):
        with self.board.lock:
            if self.board.command(line):
                return
        try:
            self.proc.stdin.write((line + "\n").encode())  # firmware console (state, wifi)
        except OSError:
            pass  # the emulator is gone

    def since(self, t0: float) -> list:
        with self.lock:
            return [l for t, l in self.lines if t >= t0]

    def control_cmd(self, cmd: str) -> str:
        with socket.create_connection(("127.0.0.1", self.control), timeout=5) as s:
            s.sendall(cmd.encode() + b"\n")
            return s.makefile().readline().strip()

    def power_cycle(self):
        with self.board.lock:
            self.board.power_on()
        self.control_cmd("reset")

    def reseed(self, nvs_bin: Path):
        """Writes the seeded NVS partition back (after `Reset settings`) and reboots."""
        self.control_cmd(f"write-region {NVS_OFFSET:#x} {nvs_bin}")
        self.power_cycle()

    def stop(self):
        self.proc.send_signal(signal.SIGINT)
        try:
            self.proc.wait(5)
        except subprocess.TimeoutExpired:
            self.proc.kill()


# ── Wi-Fi seeding ───────────────────────────────────────────────────────────────────────────

def nvs_partition(ws_url: str, out: Path) -> Path:
    """The NVS partition with the emulator's Wi-Fi (myssid/mypassword) and the server url, as
    the wifimanager stores it after provisioning (`SIM_PROVISION=1` builds skip it)."""
    data = '{"mdns":false,"ws_url":"%s"}' % ws_url if ws_url else '{"mdns":true,"ws_url":null}'
    with tempfile.TemporaryDirectory() as d:
        Path(d, "wifi.txt").write_text('{"ssid":"myssid","psk":"mypassword","data":%s}' % data)
        Path(d, "nvs.csv").write_text("key,type,encoding,value\nwifimanager,namespace,,\nWIFI_SETUP,file,string,wifi.txt\n")
        subprocess.run([NVS_TOOL, "generate", str(Path(d, "nvs.csv")), str(out), "--size", hex(NVS_SIZE)],
                       check=True, stdout=subprocess.DEVNULL)
    return out


def seed_image(image: Path, ws_url: str) -> Path:
    """Splices the seeded NVS partition into a merged flash image; returns the partition file."""
    part = nvs_partition(ws_url, image.with_suffix(".nvs"))
    with open(image, "r+b") as f:
        f.seek(NVS_OFFSET)
        f.write(part.read_bytes())
    return part


def main():
    p = argparse.ArgumentParser()
    sub = p.add_subparsers(dest="cmd", required=True)
    r = sub.add_parser("run")
    r.add_argument("--hw", choices=["v3", "v4", "v5"], default="v4")
    r.add_argument("--bin", required=True)
    r.add_argument("--elf", required=True)
    r.add_argument("--http", type=int, default=18080)
    r.add_argument("--uart1", type=int, default=5556)
    r.add_argument("--control", type=int, default=5557)
    r.add_argument("--cosim", type=int, default=5558)
    n = sub.add_parser("nvs")
    n.add_argument("image")
    n.add_argument("ws_url", nargs="?", default="")
    a = p.parse_args()
    if a.cmd == "nvs":
        seed_image(Path(a.image), a.ws_url)
        return
    log = ROOT / "target" / f"sim-{a.hw}.log"
    emu = Emu(Path(a.bin), Path(a.elf), dict(http=a.http, uart1=a.uart1, control=a.control, cosim=a.cosim),
              log, hw=a.hw)
    seen = 0

    def echo():
        nonlocal seen
        while emu.proc.poll() is None:
            with emu.lock:
                new = emu.lines[seen:]
                seen += len(new)
            for _, l in new:
                print(l, flush=True)
            time.sleep(0.05)

    threading.Thread(target=echo, daemon=True).start()
    print(__doc__.split("Interactive commands:")[1].strip(), flush=True)
    try:
        for line in sys.stdin:
            emu.send(line.strip())
    except KeyboardInterrupt:
        pass
    finally:
        emu.stop()


if __name__ == "__main__":
    main()
