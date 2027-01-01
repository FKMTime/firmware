#!/usr/bin/env python3
"""Host side of the simulator: the board's devices on esp-emu's co-simulation bus
(`--cosim-tcp`, sim/cosim.py), wired like the real PCBs, around the device models of
sim/devices.py. The firmware runs its real drivers against them.

  python3 sim/bus.py run --hw v3 --bin target/sim-v3/sim.bin --elf ... [esp-emu args]   # device
  python3 sim/bus.py nvs <image.bin> [ws_url]                           # seed Wi-Fi into NVS

Interactive commands: btn <1-4> [ms] | card <uid> | bat <0-100> | usb on|off (v4/v5) |
sw1 [ms] (v5 power key) | screen | lcd|oled raw | lcd glitch|drop|reset|stats (v3) |
rfid error [n] | i2c nack <addr hex> [n]; anything else (state, heap, wifi off|on) goes to the
firmware's console.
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
# esp-emu and esp-nvs-partition-tool: on PATH, in ~/.local/bin, or (the tool) an esp-nvs checkout
TOOL_PATH = os.pathsep.join([os.environ.get("PATH", ""), str(Path.home() / ".local/bin"),
                             str(Path.home() / "projects/esp-nvs/target/debug")])
EMU = shutil.which("esp-emu", path=TOOL_PATH) or "esp-emu"
# On the emulated clock, which lags the host's when the machine is busy: a card in the field and a
# press last what the firmware should see, and a press of a button still down (sent faster than
# the emulator runs) starts once it is let go, as a finger's would (a gap over the 30 ms debounce)
CARD_IN_FIELD_NS = 3_000_000_000
PRESS_LEAD_NS = 5_000_000  # a v4/v5 press starts this far ahead of the emulated clock, to land on time
PRESS_GAP_NS = 50_000_000
NVS_OFFSET, NVS_SIZE = 0x9000, 0x4000  # partitions.csv
NVS_TOOL = os.environ.get("SIM_NVS_TOOL") or shutil.which("esp-nvs-partition-tool", path=TOOL_PATH) \
    or "esp-nvs-partition-tool"

# v4/v5: buttons on GPIO0-3 (high while pressed), I2C on SCL 9 / SDA 8, the buzzer on LEDC
# (GPIO4), the OLED's reset on GPIO7
V4_SCL, V4_SDA = 9, 8
I2C_DEVICES = {0x3C: "oled", 0x55: "gauge", 0x28: "rfid"}
V5_DEVICES = {0x3C: "oled", 0x34: "gauge", 0x28: "rfid"}  # AXP2101 instead of the BQ27441
BUZZER, OLED_RST = 4, 7
# v5: the AXP2101's IRQ (open drain, R4 pull-up); a power key press this long turns it on
PMIC_IRQ = 5
SW1_ON_NS = 128_000_000  # REG 27H as the firmware sets it
# v3: 74HC595 chain (data/clock/latch), the button matrix's column, SPI, battery divider
SR_DATA, SR_CLOCK, SR_LATCH = 10, 21, 1
MATRIX_IN = 3
MATRIX_ACK = 7  # unconnected on the PCB: the sim build's handshake for each matrix row
SPI_SCK, SPI_MISO, SPI_MOSI = 4, 5, 6
BATTERY_PAD = 2  # ADC1 channel 2
# v3: the chip runs this far, then waits until the host has read every edge up to there. Bit-banging
# the shift registers makes more edges than the host can follow, and the emulator drops the rest.
V3_QUANTUM_NS = 500_000


# ── boards ──────────────────────────────────────────────────────────────────────────────────

class Board:
    """Device models + the wiring of one hardware revision. All calls hold `lock`; `send` puts
    messages on the bus."""

    def __init__(self, hw: str, emit):
        self.hw, self.emit, self.lock = hw, emit, threading.Lock()
        self.send = lambda *msgs: None
        self.now = 0  # emulated ns, as of the last message from the bus
        self.raw, self.last_print, self.printed = False, 0.0, None
        self.held = {}  # button 1-4 → [(start ns, end ns)] presses on the emulated clock
        self.battery = 100
        self.rfid = MFRC522()
        self.card_until = 0  # emulated ns
        self.cards = {}  # uid → Card: what was written to a card stays on it
        self.nack = {}  # i2c address → NACKs left
        self.driven = {}  # pin → the level last driven on it
        if hw == "v3":
            self.chain, self.lcd, self.levels, self.cs_low = Chain595(2), HD44780(), {}, False
        else:
            self.oled, self.gauge = SSD1309(), AXP2101() if hw == "v5" else BQ27441()
            self.i2c_devices = V5_DEVICES if hw == "v5" else I2C_DEVICES
            self.buzzer = None  # (Hz, duty %) while it sounds
            self.sw1 = None  # v5 power key: [start ns, end ns, press reported]
            # v5 off: the PMIC off, the chip held in reset (EN low); SW1 then on the host's clock,
            # [start s, end s] (esp-emu (1.7.0) runs the emulated clock unpaced while EN is low)
            self.en_low, self.sw1_off = False, None

    def claims(self) -> list:
        if self.hw != "v3":
            drive = [0, 1, 2, 3] + ([PMIC_IRQ] if self.hw == "v5" else [])
            return ([cosim.gpio_claim(drive=drive, watch=[OLED_RST], pwm=[BUZZER])]
                    + [cosim.i2c_claim(a, V4_SCL, V4_SDA) for a in self.i2c_devices]
                    + ([cosim.en_claim()] if self.hw == "v5" else []))  # the PMIC makes VCC
        # The SPI controller puts no chip select on a pad (the MFRC522's is a shift register
        # output), so the emulator routes its transfers by a GPIO chip select's level: the latch
        # pad, low outside the latch pulse, stands in for it, and the chain's CS output decides.
        return [cosim.gpio_claim(drive=[MATRIX_IN, MATRIX_ACK], watch=[SR_DATA, SR_CLOCK, SR_LATCH]),
                cosim.spi_claim(SR_LATCH, SPI_SCK, SPI_MOSI, SPI_MISO),
                cosim.analog_claim(BATTERY_PAD), cosim.time_claim()]

    def attached(self, pin_levels: int):
        if self.hw == "v3":
            self.levels = {p: pin_levels >> p & 1 for p in (SR_DATA, SR_CLOCK, SR_LATCH)}
            self.drive(MATRIX_IN, False)
            self.send(cosim.analog_drive(BATTERY_PAD, self.battery_pad_mv()))
        elif self.hw == "v5":
            self.irq_line()

    def chip_reset(self, pin_levels: int, t_ns: int):
        """The MCU reset, the board did not. The emulator dropped what was scheduled, so held
        buttons are let go; the emulated clock starts again (at `t_ns`)."""
        if self.hw != "v3":
            self.send(*(cosim.gpio_drive(0, b - 1, False) for b in self.held))
            if self.sw1:  # still held: same press on the new timeline
                self.sw1[:2] = [x - self.now + t_ns for x in self.sw1[:2]]
        else:
            self.levels = {p: pin_levels >> p & 1 for p in (SR_DATA, SR_CLOCK, SR_LATCH)}
            self.lcd.busy_until = 0
        self.held.clear()
        self.card_until += t_ns - self.now  # the card stays in the field

    def held_mask(self):
        return sum(1 << (b - 1) for b, presses in self.held.items() if any(self.now < e for _, e in presses))

    def press(self, b: int, ms: int):
        """Button `b` down for `ms` of emulated time (0: let go of a press held open, e.g.
        `btn 1 600000`). v4/v5: GPIO0..3 high while pressed, scheduled in the emulator."""
        start = self.now + PRESS_LEAD_NS if self.hw != "v3" else self.now
        presses = [p for p in self.held.get(b, []) if p[1] > self.now]
        if ms == 0:
            presses = [(s, min(e, start)) if s < start else (s, e) for s, e in presses]
            if self.hw != "v3":
                self.send(cosim.gpio_drive(start, b - 1, False))
        else:
            if presses:
                start = max(start, presses[-1][1] + PRESS_GAP_NS)
            end = start + ms * 1_000_000
            presses.append((start, end))
            if self.hw != "v3":
                self.send(cosim.gpio_drive(start, b - 1, True), cosim.gpio_drive(end, b - 1, False))
        self.held[b] = presses

    def power_on(self) -> bool:
        """Power cycle: the peripherals reset with the MCU (v5: as if SW1 turned it off and on).
        True when that let go of EN (v5 was off), which restarts the chip by itself."""
        self.rfid.soft_reset()
        if self.hw == "v3":
            self.lcd.reset()
            self.chain = Chain595(2)
            return False
        self.oled = SSD1309()
        if self.hw != "v5":
            return False
        was_off, self.en_low = self.en_low, False
        self.gauge.power_on(AXP2101.PWRON_KEY)
        self.sw1 = self.sw1_off = None
        self.irq_line()
        if was_off:
            self.send(cosim.en_drive(0, True))
            self.emit("@power on")
        return was_off

    def power_off(self):
        """v5: the firmware turned the PMIC off. Every rail goes: the chip is held in reset
        (EN low) until SW1, the OLED and the MFRC522 lose power."""
        if self.en_low:
            return
        self.en_low = True
        self.send(cosim.en_drive(0, False))
        if self.buzzer:
            self.emit("@buzzer off")
        self.oled, self.buzzer, self.sw1 = SSD1309(), None, None  # a held key must be pressed again
        self.sw1_off = None
        self.rfid.soft_reset()
        self.emit("@power off")
        self.emit("power: off (AXP2101 REG 10H); `sw1` turns it on")

    def drive(self, pin: int, level: bool):
        if self.driven.get(pin) != level:
            self.driven[pin] = level
            self.send(cosim.gpio_drive(0, pin, level))  # (a time passed: at once)

    def irq_line(self):
        """v5: the AXP2101's IRQ low while an enabled IRQ is pending (else R4 pulls it up)."""
        self.drive(PMIC_IRQ, not self.gauge.irq_low())

    def press_sw1(self, ms: int):
        """v5's power key, `ms` long (0: let go of a press held open, e.g. `sw1 600000`)."""
        if self.en_low:
            t = time.monotonic()
            if ms:
                self.sw1_off = [t, t + ms / 1000]
            elif self.sw1_off:
                self.sw1_off[1] = min(self.sw1_off[1], t)
            return self.off_tick()
        if ms:
            self.sw1 = [self.now, self.now + ms * 1_000_000, False]
        elif self.sw1:
            self.sw1[1] = min(self.sw1[1], self.now)
        self.advance()

    def off_tick(self):
        """v5 off: a press of SW1 long enough turns the PMIC on, which lets go of EN."""
        if not self.sw1_off:
            return
        start, end = self.sw1_off
        now, on_s = time.monotonic(), SW1_ON_NS / 1e9
        if end - start >= on_s and now >= start + on_s:
            rest = int((end - now) * 1e9)
            self.power_on()
            self.sw1 = [self.now, self.now + rest, True]  # the press that turned it on raises no IRQ
        elif now >= end:
            self.sw1_off = None  # too short

    # bus traffic
    def advance(self):
        """The emulated clock moved (`now`): v5's power key on it."""
        if self.hw != "v5" or self.sw1 is None or self.en_low:
            return
        start, end, reported = self.sw1
        if not reported and self.now >= start:
            self.gauge.key(True)
            self.sw1[2] = True
        if self.now >= end:
            self.gauge.key(False)
            self.sw1 = None
        self.irq_line()

    def level(self, pin: int, high: bool, t_ns: int):
        """A watched pin's edge (v3: the shift register chain; v4/v5: the OLED's reset)."""
        if self.hw != "v3":
            if pin == OLED_RST and not high:
                self.oled.reset()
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

    def pwm(self, pin: int, period_ns: int, high_ns: int):
        """v4/v5: the LEDC waveform on the buzzer pad; it sounds while the pad toggles."""
        if pin != BUZZER:
            return
        beep = (round(1e9 / period_ns), round(100 * high_ns / period_ns)) if 0 < high_ns < period_ns else None
        if beep != self.buzzer:
            self.buzzer = beep
            self.emit(f"@buzzer on freq={beep[0]} duty={beep[1]}" if beep else "@buzzer off")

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
            self.drive(MATRIX_IN, any(s <= t_ns < e for s, e in self.held.get(b, ())))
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
            data = self.gauge.read(read_len)
            if self.hw == "v5":
                if self.gauge.off:
                    self.power_off()
                else:
                    self.irq_line()  # a write may have cleared what was pending
            return True, data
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
        # 1 mV more, as the firmware truncates the percent
        return round((mv - 66.6103) / 1.69874) + 1

    # host commands
    def command(self, line: str) -> bool:
        w = line.split()
        if not w:
            return False
        num = lambda i, d=None: int(w[i], 0) if len(w) > i and w[i].lstrip("-").isdigit() else d
        if w[0] == "btn" and num(1) in (1, 2, 3, 4) and num(2, 150) >= 0:
            self.press(num(1), num(2, 150))
        elif w[0] == "sw1" and self.hw == "v5" and num(1, 150) >= 0:
            self.press_sw1(num(1, 150))
        elif w[0] == "card" and num(1) is not None:
            uid = num(1) & ((1 << 56) - 1)
            self.rfid.card = self.cards.setdefault(uid, Card(uid))
            self.rfid.card.state = "idle"
            self.card_until = self.now + CARD_IN_FIELD_NS
        elif w[0] == "bat" and num(1) is not None and 0 <= num(1) <= 100:
            self.battery = num(1)
            if self.hw == "v5":
                self.gauge.set_percent(num(1))
                self.irq_line()
            elif self.hw == "v4":
                self.gauge.percent = num(1)
            else:
                self.send(cosim.analog_drive(BATTERY_PAD, self.battery_pad_mv()))
        elif w[0] == "usb" and self.hw != "v3" and w[1:2] in (["on"], ["off"]):
            if self.hw == "v5":
                self.gauge.set_usb(w[1] == "on")
                self.irq_line()
            else:
                self.gauge.usb = w[1] == "on"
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
        if self.rfid.card and self.now >= self.card_until:
            self.rfid.card = None
        if self.hw == "v5" and self.en_low:
            self.off_tick()
        self.print_display()

    def frame(self):
        if self.hw == "v3":
            bl = bool(self.chain.reg(1) & 0x40)
            return (tuple(bytes(r) for r in self.lcd.visible()), self.lcd.cursor_pos(), bl)
        return bytes(self.oled.gram), self.oled.on, self.oled.contrast

    def print_display(self, force=False):
        now = time.monotonic()
        if not force and now - self.last_print < (0.02 if self.raw else 0.2):
            return
        f = self.frame()
        if f == self.printed and not force:
            return
        self.printed, self.last_print = f, now
        if self.hw != "v3":
            gram, on, contrast = f
            if self.raw:
                return self.emit(f"@oled {gram.hex()} on={int(on)} contrast={contrast}")
            if not on:
                return self.emit("OLED: display off")
            self.emit("┌" + "─" * 128 + "┐" + (f" (contrast {contrast:#04x})" if contrast < 0x40 else ""))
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
        self.due = 0.0  # v3: when, on the host's clock, the chip may run its next quantum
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
            if 41 in m:  # TimeWaiting
                self.grant()
                continue
            with b.lock:
                if 9 in m:  # ChipReset: a new timeline from `t`
                    b.chip_reset(cosim.decode(m[9]).get(1, 0), t)
                b.now = t
                b.advance()
                if 3 in m:  # GpioLevel
                    lv = cosim.decode(m[3])
                    b.level(lv.get(1, 0), bool(lv.get(2, 0)), t)
                elif 7 in m:  # BusRequest
                    self.request(cosim.decode(m[7]))
                elif 12 in m:  # PwmState
                    pwm = cosim.decode(m[12])
                    b.pwm(pwm.get(1, 0), pwm.get(2, 0), pwm.get(3, 0))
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

    def grant(self):
        """v3: lets the chip run one more quantum, at most at real time (the emulator does not pace
        a clock somebody else holds)."""
        now = time.monotonic()
        self.due = max(self.due + V3_QUANTUM_NS / 1e9, now - 0.02)  # catches up 20 ms at most
        if self.due > now:
            time.sleep(self.due - now)
        self.send(cosim.time_grant(V3_QUANTUM_NS))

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

    def __init__(self, bin_: Path, elf: Path, ports: dict, log: Path, efuse: Path = None, hw: str = "v4",
                 emu_args=()):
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
             "--log-file", str(log.with_suffix(".emu.log")), *extra, *emu_args],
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
        """Adds what only the host knows: held buttons, v4/v5 USB plugged in, and on v3 how long
        (emulated ms) the LCD has shown something else than the firmware wrote (`lcdtext`)."""
        kv = dict(x.split("=", 1) for x in line[7:].split() if "=" in x)
        with self.board.lock:
            line += f" held={self.board.held_mask()}"
            if self.board.hw != "v3":
                line += f" usb={int(self.board.gauge.usb)}"
            if "lcdtext" in kv and self.board.hw == "v3":
                shown = b"".join(bytes(r) for r in self.board.lcd.visible()).hex()
                now = int(kv.get("up", 0)) / 1000  # the firmware's clock: emulated s
                if shown == kv["lcdtext"]:
                    self.lcd_bad_since = None
                elif self.lcd_bad_since is None or not 0 <= now - self.lcd_sampled <= 3.0:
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
            restarted = self.board.power_on()
        if not restarted:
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
    a, emu_args = p.parse_known_args()  # run: the rest goes to esp-emu (e.g. --timeout 60s)
    if emu_args and a.cmd != "run":
        p.error(f"unrecognized arguments: {' '.join(emu_args)}")
    if a.cmd == "nvs":
        seed_image(Path(a.image), a.ws_url)
        return
    log = ROOT / "target" / f"sim-{a.hw}.log"
    emu = Emu(Path(a.bin), Path(a.elf), dict(http=a.http, uart1=a.uart1, control=a.control, cosim=a.cosim),
              log, hw=a.hw, emu_args=emu_args)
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
