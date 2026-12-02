"""Device models on the board of sim/bus.py (pure: no I/O, host-tested by the
self-check at the bottom). They see what the real chips see: pin edges, I2C/SPI bytes."""

# ── HD44780 character LCD (v3) ──────────────────────────────────────────────────────────────

EXEC_US, EXEC_DATA_US, EXEC_CLEAR_US = 37, 41, 1520  # datasheet, fosc = 270 kHz
LINE = 40


class HD44780:
    """The controller as seen from RS/E/DB7..DB4: 8-bit power-on state, 4-bit nibble pairing,
    DDRAM/CGRAM, entry mode/shift, and transfers that start while it is busy are lost (the
    datasheet allows no writes while BF = 1). Faults: `skip_edges` (lost E edge → nibble
    desync), `skip_transfers` (lost write), `reset()` (module brownout)."""

    def __init__(self):
        self.busy_drops, self.last_drop, self.min_slack = 0, None, None
        self.skip_edges = self.skip_transfers = 0
        self.reset()

    def reset(self):
        self.ddram = [bytearray(b" " * LINE) for _ in range(2)]
        self.cgram = bytearray(64)
        self.ac, self.cgram_mode, self.eight_bit, self.two_lines = 0, False, True, False
        self.display_on = self.cursor = self.blink = False
        self.increment, self.shift_on_write, self.shift = True, False, 0
        self.high, self.en, self.busy_until = None, False, 0

    def pins(self, rs: bool, en: bool, db: int, now_us: int):
        """Pin levels at `now_us`; data latches on E's falling edge. db = DB7..DB4 as bits 3..0."""
        falling = self.en and not en
        self.en = en
        if not falling:
            return
        if self.skip_edges:
            self.skip_edges -= 1
            return
        busy = None
        if self.high is None:
            slack = now_us - self.busy_until
            self.min_slack = slack if self.min_slack is None else min(self.min_slack, slack)
            busy = -slack if slack < 0 else None
        if self.eight_bit:
            self.transfer(rs, db << 4 | 0x0F, busy, now_us)  # DB3..DB0 float high (pull-ups)
        elif self.high is not None:
            high, busy = self.high
            self.high = None
            self.transfer(rs, high << 4 | db, busy, now_us)
        else:
            self.high = (db, busy)

    def transfer(self, rs, v, busy, now_us):
        if self.skip_transfers:
            self.skip_transfers -= 1
            return
        if busy is not None:
            self.busy_drops += 1
            self.last_drop = (rs, v, busy)
            return
        if rs:
            self.write(v)
            ex = EXEC_DATA_US
        else:
            ex = self.instruction(v)
        self.busy_until = now_us + ex

    def instruction(self, v):
        if v >= 0x80:
            self.cgram_mode, self.ac = False, v & 0x7F
        elif v >= 0x40:
            self.cgram_mode, self.ac = True, v & 0x3F
        elif v >= 0x20:
            self.eight_bit, self.two_lines, self.high = bool(v & 0x10), bool(v & 0x08), None
        elif v >= 0x10:
            right = bool(v & 0x04)
            if v & 0x08:
                self.shift = (self.shift + (LINE - 1 if right else 1)) % LINE
            else:
                self.step(right)
        elif v >= 0x08:
            self.display_on, self.cursor, self.blink = bool(v & 4), bool(v & 2), bool(v & 1)
        elif v >= 0x04:
            self.increment, self.shift_on_write = bool(v & 2), bool(v & 1)
        elif v >= 0x02:
            self.home()
            return EXEC_CLEAR_US
        elif v == 0x01:
            self.ddram = [bytearray(b" " * LINE) for _ in range(2)]
            self.increment = True
            self.home()
            return EXEC_CLEAR_US
        return EXEC_US

    def home(self):
        self.ac, self.cgram_mode, self.shift = 0, False, 0

    def cell(self, ac):
        line, col = (int(ac >= 0x40), ac & 0x3F) if self.two_lines else (0, ac)
        return (line, col) if col < LINE else None

    def step(self, forward):
        if self.cgram_mode:
            self.ac = (self.ac + (1 if forward else -1)) & 0x3F
            return
        wrap = {(True, True, 0x27): 0x40, (True, True, 0x67): 0x00, (True, False, 0x40): 0x27,
                (True, False, 0x00): 0x67, (False, True, 0x4F): 0x00, (False, False, 0x00): 0x4F}
        nxt = wrap.get((self.two_lines, forward, self.ac))
        self.ac = nxt if nxt is not None else (self.ac + (1 if forward else -1)) & 0x7F

    def write(self, v):
        if self.cgram_mode:
            self.cgram[self.ac & 0x3F] = v & 0x1F
            self.ac = (self.ac + 1) & 0x3F
            return
        c = self.cell(self.ac)
        if c:
            self.ddram[c[0]][c[1]] = v
        self.step(self.increment)
        if self.shift_on_write:
            self.shift = (self.shift + (1 if self.increment else LINE - 1)) % LINE

    def visible(self) -> list:
        """The 16×2 character codes shown (blank while the display is off)."""
        out = [bytearray(b" " * 16) for _ in range(2)]
        if self.display_on:
            for row in range(2 if self.two_lines else 1):
                for col in range(16):
                    out[row][col] = self.ddram[row][(col + self.shift) % LINE]
        return out

    def cursor_pos(self):
        if not (self.display_on and (self.cursor or self.blink)) or self.cgram_mode:
            return None
        c = self.cell(self.ac)
        if not c:
            return None
        col = (c[1] + LINE - self.shift) % LINE
        return (c[0], col) if col < 16 else None


class Chain595:
    """74HC595 chain on data/clock/latch: the first bit clocked in ends up in the last
    register; `latched` holds the outputs (bit 0..7 = first register's Q0..Q7, …)."""

    def __init__(self, n=2):
        self.n, self.sr, self.latched, self.data = n, 0, 0, False

    def clock(self):
        self.sr = (self.sr >> 1) | (int(self.data) << (8 * self.n - 1))

    def latch(self):
        self.latched = self.sr

    def reg(self, i):
        """Register i in the order the firmware's AdvancedShiftRegister numbers them."""
        return self.latched >> (8 * (self.n - 1 - i)) & 0xFF


# ── SSD1309 OLED (v4, v5) ───────────────────────────────────────────────────────────────────

SSD1309_ARGS = {0x81: 1, 0xD5: 1, 0xA8: 1, 0xD3: 1, 0xAD: 1, 0xD9: 1, 0xDB: 1, 0xDA: 1, 0x20: 1,
                0x8D: 1, 0xFD: 1, 0x21: 2, 0x22: 2}  # commands with argument bytes


class SSD1309:
    """Page addressing (what the firmware's driver uses) into a 1 KB GRAM, display on/off and
    contrast. `reset()` is the RST pin: registers to their defaults (display off), GRAM kept."""

    def __init__(self):
        self.gram, self.page, self.col = bytearray(1024), 0, 0
        self.reset()

    def reset(self):
        self.on, self.contrast = False, 0x7F

    def write(self, b: bytes):
        if b[:1] == b"\x40":
            for x in b[1:]:
                if self.col < 128:
                    self.gram[self.page * 128 + self.col] = x
                    self.col += 1
        elif b[:1] == b"\x00":  # a command stream
            i = 1
            while i < len(b):
                c, args = b[i], b[i + 1:i + 1 + SSD1309_ARGS.get(b[i], 0)]
                if 0xB0 <= c <= 0xB7:
                    self.page = c & 7
                elif c <= 0x0F:
                    self.col = self.col & 0xF0 | c
                elif c <= 0x17:
                    self.col = self.col & 0x0F | (c & 0x0F) << 4
                elif c in (0xAE, 0xAF):
                    self.on = c == 0xAF
                elif c == 0x81 and args:
                    self.contrast = args[0]
                i += 1 + len(args)

    def pixel(self, x, y):
        return self.gram[y // 8 * 128 + x] >> (y % 8) & 1


# ── BQ27441 fuel gauge (v4) ─────────────────────────────────────────────────────────────────

class BQ27441:
    """What the firmware reads: SOC, voltage and the average current (>= 0 shows "charging")."""

    def __init__(self):
        self.percent, self.usb, self.ptr, self.control = 100, False, 0, 0

    def mv(self):
        return 3350 + self.percent * 7.5

    def current_ma(self):
        """Charging on USB until full (then nothing flows), else the station's draw."""
        return (300 if self.percent < 100 else 0) if self.usb else -60

    def write(self, b: bytes):
        self.ptr = b[0]
        if b[0] == 0x00 and len(b) >= 3:  # Control() subcommand
            sub = b[1] | b[2] << 8
            self.control = {0x0001: 0x0421}.get(sub, 0)  # DEVICE_TYPE

    def read(self, n: int) -> bytes:
        words = {0x00: self.control, 0x02: 2982, 0x04: int(self.mv()), 0x06: 0,
                 0x10: self.current_ma() & 0xFFFF, 0x1C: self.percent, 0x1E: self.percent}
        out = bytearray()
        for i in range(n):
            a = self.ptr + i
            out.append(words.get(a & ~1, 0) >> (8 * (a & 1)) & 0xFF)
        return bytes(out)


# ── AXP2101 PMIC (v5) ───────────────────────────────────────────────────────────────────────

class AXP2101:
    """The PMIC as src/pmic_v5.rs sees it: chip id, power-on/off source (REG 20H/21H), status
    (cell present, VBUS, charge state), the gauge's percent, the 14-bit ADCs (VBAT, TS, VBUS,
    VSYS), IRQ enable (40H..42H) and status (48H..4AH, write 1 to clear), and the power-off bit
    (REG 10H bit 0, sets `off`). The host moves `percent`, `usb` and the power key SW1
    (`key`); each raises the IRQs the chip would. The IRQ line (open drain) is low while an
    enabled IRQ is pending (`irq_low`). Not modelled: the cell itself (always present), sleep
    mode (REG 26H), the 6 s key hold that powers it off without the firmware."""

    KEY_RELEASE, KEY_PRESS, VBUS_REMOVE, VBUS_INSERT = 1 << 8, 1 << 9, 1 << 14, 1 << 15
    CHARGE_START, CHARGE_DONE = 1 << 19, 1 << 20
    PWRON_KEY, PWROFF_SOFTWARE = 0x01, 0x02  # REG 20H / 21H bits

    def __init__(self):
        self.percent, self.usb, self.ptr = 100, False, 0
        self.regs = bytearray(256)
        self.power_on(self.PWRON_KEY)

    def power_on(self, source: int):
        """Registers as after a power-on by `source` (REG 20H); REG 21H keeps the last off."""
        last_off = self.regs[0x21]
        self.regs = bytearray(256)
        self.regs[0x03], self.regs[0x20], self.regs[0x21] = 0x4A, source, last_off
        self.off = False

    def mv(self):
        return 3350 + self.percent * 7.5

    def charging(self):
        return self.usb and self.percent < 100

    def irq(self, bits: int):
        """Status bits are set whether or not the IRQ is enabled; only enabled ones pull IRQ low."""
        for i in range(3):
            self.regs[0x48 + i] |= bits >> 8 * i & 0xFF

    def irq_low(self) -> bool:
        return any(self.regs[0x48 + i] & self.regs[0x40 + i] for i in range(3))

    def set_usb(self, on: bool):
        if on != self.usb:
            was_charging, self.usb = self.charging(), on
            self.irq(self.VBUS_INSERT if on else self.VBUS_REMOVE)
            if self.charging() and not was_charging:
                self.irq(self.CHARGE_START)

    def set_percent(self, percent: int):
        was_charging, self.percent = self.charging(), percent
        if self.usb and was_charging != self.charging():
            self.irq(self.CHARGE_START if self.charging() else self.CHARGE_DONE)

    def key(self, down: bool):
        self.irq(self.KEY_PRESS if down else self.KEY_RELEASE)

    def adc(self, reg, value):
        self.regs[reg], self.regs[reg + 1] = int(value) >> 8 & 0x3F, int(value) & 0xFF

    def write(self, b: bytes):
        self.ptr = b[0]
        for i, v in enumerate(b[1:]):
            r = (self.ptr + i) & 0xFF
            if 0x48 <= r <= 0x4A:
                self.regs[r] &= ~v & 0xFF
            elif r == 0x10:
                self.regs[r] = v & ~1  # bit 0 powers off, it does not stay set
                if v & 1:
                    self.off, self.regs[0x21] = True, self.PWROFF_SOFTWARE
            elif r not in (0x00, 0x01, 0x03, 0x20, 0x21):  # read-only
                self.regs[r] = v

    def read(self, n: int) -> bytes:
        # STATUS1: battery present, VBUS good; STATUS2: current direction and charge state
        # (charge 01 + CC, standby + done, discharge 10 + not charging)
        self.regs[0x00] = 0x08 | (0x20 if self.usb else 0)
        self.regs[0x01] = 0x22 if self.charging() else 0x04 if self.usb else 0x45
        self.regs[0xA4] = self.percent
        self.adc(0x34, self.mv())
        self.adc(0x36, 1000)  # TS 500 mV: 25 °C
        self.adc(0x38, 5000 if self.usb else 0)
        self.adc(0x3A, 5000 if self.usb else self.mv())
        return bytes(self.regs[(self.ptr + i) & 0xFF] for i in range(n))


# ── MFRC522 reader + MIFARE Classic 1K cards ────────────────────────────────────────────────

def crc_a(data) -> bytes:
    crc = 0x6363
    for b in data:
        b ^= crc & 0xFF
        b = (b ^ (b << 4)) & 0xFF
        crc = (crc >> 8) ^ (b << 8) ^ (b << 3) ^ (b >> 4)
    return bytes([crc & 0xFF, crc >> 8 & 0xFF])


class Card:
    def __init__(self, uid: int):
        # esp-hal-mfrc522's to_u128: little endian. A 4-byte UID can't start with the cascade
        # tag 0x88, so such (and longer) numbers are 7-byte (double size) UIDs.
        n = 4 if uid < 1 << 32 and uid & 0xFF != 0x88 else 7
        self.uid = uid.to_bytes(16, "little")[:n]
        self.blocks = [bytearray(16) for _ in range(64)]
        self.blocks[0][:4] = self.uid
        for t in range(3, 64, 4):
            self.blocks[t][:] = b"\xff" * 6 + b"\xff\x07\x80\x69" + b"\xff" * 6
        self.state = "idle"  # idle, ready, active, halt
        self.pending_write = None

    def level(self, sel: int):
        """UID bytes answered at cascade level SEL (0x93, 0x95) and the SAK after selecting."""
        if len(self.uid) == 4:
            return (self.uid, 0x08) if sel == 0x93 else (None, 0)
        return {0x93: (b"\x88" + self.uid[:3], 0x04), 0x95: (self.uid[3:7], 0x08)}.get(sel, (None, 0))


COMMAND, COMIRQ, DIVIRQ, ERROR, STATUS2, FIFODATA, FIFOLEVEL, CONTROL, BITFRAMING, COLL = \
    0x01, 0x04, 0x05, 0x06, 0x08, 0x09, 0x0A, 0x0C, 0x0D, 0x0E
CRC_H, CRC_L, VERSION, TXCONTROL = 0x21, 0x22, 0x37, 0x14
IDLE, CALCCRC, TRANSCEIVE, MFAUTHENT, SOFTRESET = 0x0, 0x3, 0xC, 0xE, 0xF


class MFRC522:
    """Register-level model answering the real esp-hal-mfrc522 driver (SPI on v3, I2C 0x28 on
    v4). The chip does Crypto1 itself, so MFAuthent only checks the key against the card's
    sector trailer. `card` is the card in the field (or None); `rf_errors` corrupts the next
    transceives."""

    def __init__(self):
        self.card, self.rf_errors = None, 0
        self.soft_reset()
        self.spi_first, self.spi_addr, self.ptr = True, 0, 0

    def soft_reset(self):
        self.regs = bytearray(64)
        self.regs[TXCONTROL], self.regs[VERSION], self.regs[0x2A] = 0x80, 0x92, 0
        self.fifo = bytearray()

    def read(self, reg: int) -> int:
        if reg == FIFODATA:
            return self.fifo.pop(0) if self.fifo else 0
        if reg == FIFOLEVEL:
            return len(self.fifo)
        return self.regs[reg]

    def write(self, reg: int, v: int):
        if reg == FIFODATA:
            if len(self.fifo) < 64:
                self.fifo.append(v)
        elif reg == FIFOLEVEL:
            if v & 0x80:
                self.fifo.clear()
        elif reg in (COMIRQ, DIVIRQ):
            mask = v & 0x7F
            self.regs[reg] = self.regs[reg] | mask if v & 0x80 else self.regs[reg] & ~mask
        elif reg == COMMAND:
            self.regs[COMMAND] = v & 0x3F
            self.command(v & 0x0F)
        elif reg == BITFRAMING:
            self.regs[reg] = v & 0x7F
            if v & 0x80 and self.regs[COMMAND] & 0x0F == TRANSCEIVE:
                self.transceive(v & 0x07)
        else:
            self.regs[reg] = v

    def command(self, cmd):
        if cmd == SOFTRESET:
            self.soft_reset()
        elif cmd == CALCCRC:
            c = crc_a(self.fifo)
            self.fifo.clear()
            self.regs[CRC_L], self.regs[CRC_H] = c[0], c[1]
            self.regs[DIVIRQ] |= 0x04
        elif cmd == MFAUTHENT:
            f, card = bytes(self.fifo), self.card
            self.fifo.clear()
            ok = (card is not None and card.state == "active" and len(f) == 12
                  and f[8:12] == card.uid[-4:] and f[1] < 64)
            if ok:
                trailer = card.blocks[f[1] // 4 * 4 + 3]
                key = trailer[:6] if f[0] == 0x60 else trailer[10:16]
                ok = f[2:8] == key
            if ok:
                self.regs[STATUS2] |= 0x08
                self.regs[COMIRQ] |= 0x10
            else:
                self.regs[COMIRQ] |= 0x01  # timer: the card never answers

    def transceive(self, last_bits):
        frame = bytes(self.fifo)
        self.fifo.clear()
        self.regs[ERROR] = 0
        resp = self.picc(frame, last_bits)
        if resp is None:
            self.regs[COMIRQ] |= 0x01
            return
        data, valid_bits = resp
        if self.rf_errors:
            self.rf_errors -= 1
            self.regs[ERROR] = 0x02  # parity error
        self.fifo.extend(data)
        self.regs[CONTROL] = self.regs[CONTROL] & ~0x07 | valid_bits
        self.regs[COMIRQ] |= 0x30

    def picc(self, f: bytes, last_bits):
        """The card's answer (bytes, valid bits of the last byte) or None (no answer)."""
        c = self.card
        if c is None or not f:
            return None
        crypto = bool(self.regs[STATUS2] & 0x08)
        if c.pending_write is not None and crypto:
            block, c.pending_write = c.pending_write, None
            if len(f) == 18 and crc_a(f[:16]) == f[16:]:
                c.blocks[block][:] = f[:16]
                return b"\x0a", 4
            return None
        if last_bits == 7 and f[0] in (0x26, 0x52):  # REQA / WUPA
            if c.state == "idle" or (f[0] == 0x52 and c.state == "halt"):
                c.state = "ready"
                return b"\x04\x00", 0
            return None
        part, sak = c.level(f[0])
        if part is not None and len(f) == 2 and f[1] == 0x20 and c.state == "ready":
            return part + bytes([part[0] ^ part[1] ^ part[2] ^ part[3]]), 0  # + BCC
        if part is not None and len(f) == 9 and f[1] == 0x70 and c.state == "ready":
            if f[2:6] == part and crc_a(f[:7]) == f[7:9]:
                if not sak & 0x04:  # UID complete
                    c.state = "active"
                return bytes([sak]) + crc_a(bytes([sak])), 0
            return None
        if f[0] == 0x50 and c.state == "active":  # HLTA
            c.state = "halt"
            self.regs[STATUS2] &= ~0x08
            return None
        if c.state != "active" or not crypto or len(f) != 4 or crc_a(f[:2]) != f[2:]:
            return None
        if f[0] == 0x30 and f[1] < 64:  # MF_READ
            data = bytes(c.blocks[f[1]])
            return data + crc_a(data), 0
        if f[0] == 0xA0 and f[1] < 64:  # MF_WRITE, data follows
            c.pending_write = f[1]
            return b"\x0a", 4
        return None

    # bus framing
    def i2c_write(self, b: bytes):
        for v in b[1:]:
            self.write(b[0] & 0x3F, v)
        self.ptr = b[0] & 0x3F

    def i2c_read(self, n):
        return bytes(self.read(self.ptr) for _ in range(n))

    def spi_select(self):
        self.spi_first = True

    def spi(self, mosi: bytes) -> bytes:
        """Bytes while CS is low: address byte (bit 7 = read), then data / next addresses."""
        miso = bytearray()
        for b in mosi:
            if self.spi_first:
                self.spi_first, self.spi_addr = False, b
                miso.append(0)
            elif self.spi_addr & 0x80:
                miso.append(self.read(self.spi_addr >> 1 & 0x3F))
                self.spi_addr = b
            else:
                self.write(self.spi_addr >> 1 & 0x3F, b)
                miso.append(0)
        return bytes(miso)


if __name__ == "__main__":
    # self-check: 4-bit init and text, a command while busy is lost, re-init resyncs
    lcd, t = HD44780(), [0]

    def nib(rs, n, gap):
        t[0] += gap
        lcd.pins(rs, True, n, t[0])
        lcd.pins(rs, False, n, t[0])

    def byte(rs, v, gap):
        nib(rs, v >> 4, gap)
        nib(rs, v & 15, 1)

    def init():
        for n in (3, 3, 3, 2):
            nib(False, n, 5000)
        for v in (0x28, 0x0C, 0x06, 0x01):
            byte(False, v, 5000)

    def text(addr, s, gap=500):
        byte(False, 0x80 | addr, 5000)
        for ch in s.encode():
            byte(True, ch, gap)

    init()
    text(0, "Hello")
    text(0x45, "World")
    assert lcd.visible() == [bytearray(b"Hello           "), bytearray(b"     World      ")]
    text(0, "0123456789abcdef")
    byte(False, 0xC0, 20)  # right after the last character: lost, the text goes off screen
    for ch in b"NEW TEXT":
        byte(True, ch, 500)
    assert lcd.busy_drops == 1 and lcd.visible()[1] == bytearray(b"     World      ")
    lcd.skip_edges = 1
    text(0, "abcd")
    assert lcd.visible()[0][:4] != bytearray(b"abcd")
    init()
    text(0, "abcd")
    assert lcd.visible()[0][:4] == bytearray(b"abcd")

    ch = Chain595(2)
    for bit in [1, 0, 0, 0, 0, 0, 0, 0] + [0, 0, 0, 0, 0, 0, 0, 1]:  # reg 1 then reg 0, LSB first
        ch.data = bool(bit)
        ch.clock()
    ch.latch()
    assert ch.reg(1) == 0x01 and ch.reg(0) == 0x80, (hex(ch.reg(0)), hex(ch.reg(1)))

    assert crc_a(b"\x50\x00") == bytes([0x57, 0xCD])
    rc = MFRC522()
    rc.card = Card(69420)
    rc.write(FIFODATA, 0x26)
    rc.write(COMMAND, TRANSCEIVE)
    rc.write(BITFRAMING, 0x87)
    assert rc.regs[COMIRQ] & 0x30 and bytes(rc.fifo) == b"\x04\x00"
    # a 7-byte UID through both cascade levels (CL1 starts with the cascade tag)
    c = Card(3319564424)
    assert len(c.uid) == 7 and c.level(0x93)[0][0] == 0x88 and int.from_bytes(c.uid, "little") == 3319564424
    pmic = AXP2101()
    pmic.write(b"\x03")
    assert pmic.read(1) == b"\x4a"
    pmic.percent = 50
    pmic.write(b"\x34")
    h, l = pmic.read(2)
    assert (h & 0x3F) << 8 | l == int(pmic.mv())
    pmic.regs[0x49] = 0x0C
    pmic.write(b"\x48\x00\x08\x00")
    assert pmic.regs[0x49] == 0x04
    # USB in while not full: VBUS insert + charge start, the line low once they are enabled
    pmic.write(b"\x48\xff\xff\xff")
    pmic.set_usb(True)
    assert not pmic.irq_low() and pmic.regs[0x49] == 0x80 and pmic.regs[0x4A] == 0x08
    pmic.write(b"\x40\x00\x80\x08")
    assert pmic.irq_low()
    pmic.write(b"\x00")
    assert pmic.read(2) == b"\x28\x22"
    pmic.write(b"\x48\x00\x80\x08")
    assert not pmic.irq_low()
    pmic.set_percent(100)
    assert pmic.regs[0x4A] == 0x10
    pmic.write(b"\x10\x01")
    assert pmic.off and pmic.regs[0x10] == 0 and pmic.regs[0x21] == 0x02
    pmic.power_on(AXP2101.PWRON_KEY)
    assert not pmic.off and pmic.regs[0x20] == 0x01 and pmic.regs[0x21] == 0x02
    gauge = BQ27441()
    gauge.write(b"\x10")
    assert int.from_bytes(gauge.read(2), "little", signed=True) < 0
    gauge.usb = True
    gauge.percent = 50
    assert int.from_bytes(gauge.read(2), "little", signed=True) > 0
    oled = SSD1309()
    oled.write(b"\x00\xae\xd5\x80\x81\x80\xb3\x05\x12")
    assert not oled.on and oled.contrast == 0x80 and (oled.page, oled.col) == (3, 0x25)
    oled.write(b"\x40\x01")
    oled.write(b"\x00\xaf\x81\x10")
    assert oled.on and oled.contrast == 0x10 and oled.gram[3 * 128 + 0x25] == 1
    print("devices self-check ok")
