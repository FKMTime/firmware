# Running the firmware in esp-emu

[esp-emu](https://github.com/espressif/esp-emulator) (Espressif, 1.1.0) runs the real ESP32-C3
image with Wi-Fi. The firmware runs its real drivers against the board's devices: `sim/bus.py` is
the board on esp-emu's co-simulation bus (`--cosim-tcp`, framing in `sim/cosim.py`). It claims
the pads the PCB wires (`SIM_HW=v3|v4|v5`, `--hw v3|v4|v5`; v4 is the default, v5 is v4 with the
AXP2101 PMIC instead of the BQ27441 gauge), answers the I2C and SPI transactions, follows the pins
it watches and drives the inputs on the emulated clock, around the device models of
`sim/devices.py`:

| Real device | Model on the host |
|---|---|
| v4/v5 OLED (I2C 0x3C) | SSD1309 page-addressing GRAM, display on/off, contrast (the firmware dims the idle screen) and the reset pin (GPIO7); printed to the console (half blocks) when it changes |
| v3 LCD | 74HC595 chain decoded from the GPIO10/21/1 (data/clock/latch) edges, each at its emulated time → HD44780 on the second register (RS, E, DB4–7, backlight): 8-bit power-on state, 4-bit nibble pairing, DDRAM/CGRAM, entry mode/shift; a transfer starting within the busy time (37/41 µs, 1.52 ms for clear/home) is lost. Printed as a 16×2 box |
| RFID | MFRC522 register model (v4/v5: I2C 0x28, v3: SPI while the shift register's CS output is low) answering the real esp-hal-mfrc522 driver: REQA/anticollision/select/HLTA, MFAuthent against the card's sector trailer, MIFARE read/write. `card <uid>` holds a 1K card in the field for 3 s of emulated time; what is written to a card stays on it |
| Buttons | `btn <1-4> [ms]` (1 inspect, 2 delegate, 3 submit, 4 penalty). v4/v5: GPIO0–3 high for `ms` of emulated time, from 5 ms after the command; v3: the matrix (shift register row × GPIO3), see below. A press of a button that is still down on the emulated clock (sent faster than the emulator runs) starts 50 ms after it is let go |
| Battery | `bat <0-100>` (starts at 100), `usb on\|off` (v4/v5, starts unplugged). v4: BQ27441 on I2C 0x55 (charge, voltage, average current: +300 mA charging on USB until full, 0 when full, −60 mA on the cell; the firmware shows "charging" from 0 up); v5: AXP2101, see below; v3: the divider's voltage on GPIO2 (ADC1 channel 2), read by esp-emu's ADC model (`bus.py` evens out its calibration curve) |
| v5 PMIC | AXP2101 on I2C 0x34 with its IRQ line on GPIO5 and the power key SW1 (`sw1 [ms]`), see below |
| Buzzer (v4/v5) | the LEDC waveform on GPIO4 (co-sim `PwmState`): `@buzzer on freq=<Hz> duty=<%>` / `@buzzer off` on the console |
| Stackmat | the real UART1 driver; `sim/stackmat.py` plays the timer |
| Wi-Fi setup | the host writes Wi-Fi + server url into the image's NVS partition (`bus.py nvs`, esp-nvs-partition-tool); the firmware also adds itself to the server (`auto_add`) |
| BLE | starts (patched esp-radio), but esp-emu never answers its HCI commands: no BLE flows yet (see below) |
| Sleep | off |

The firmware's `sim` feature (`SIM_CLIPPY=1 sim/run.sh` lints it) only adds what the host can't
see: `state` (the `@state` line the scripts read, v3 also with lcd_v3's change cache as
`lcdtext`), `heap` (current/peak/capacity, also available during provisioning), and `wifi off|on`
(radio torn down / restarted), read from the console (the USB-Serial/JTAG, esp-emu's stdin), and
the v3 matrix handshake below. Faults the host injects: `lcd glitch|drop|reset` (below),
`rfid error [n]` (parity errors on the next transceives), `i2c nack <addr hex> [n]`.

The v3 button matrix: on every latch the host drives GPIO3 for the row the first shift register
selects. It hears the latch only after esp-emu has passed it on, long after the firmware's next
instruction reads GPIO3, so it also drives the row's parity on GPIO7 (unconnected on the PCB),
and the sim build waits for that (at most 5 ms) before reading the row. Those waits slow v3 down
to about 2/3 of real time.

On v3 the SPI controller puts no chip select on a pad (the MFRC522's is a shift register
output), so esp-emu routes its transfers by a GPIO chip select's level: the board names the latch
pad (low outside the latch pulse) as one, and listens while the chain's CS output is low.

`sim/run.sh` builds against patched copies of esp-hal (an I2C check esp-emu's model trips) and
esp-radio (BLE bring-up behind the ESP-IDF names esp-emu intercepts), without touching
`Cargo.lock`. The patches are in `sim/patches/` (see its README); the patched crates go to
`target/sim-patches/`. Control port `127.0.0.1:5557` takes `reset` (flash kept). esp-emu's own
log goes to `target/sim-<hw>.emu.log` (`firmware.emu.log` beside a monkey run's `firmware.log`).

Tools: esp-emu and esp-nvs-partition-tool are taken from `PATH`, else `~/.local/bin` (the tool
also from `~/projects/esp-nvs/target/debug`, or `SIM_NVS_TOOL`). micro-connector (`--mc` of
`monkey.py` and `web.py`) defaults to `SIM_MC`, else a `micro-connector` checkout next to this
one, else `~/projects/micro-connector`.

## v5: AXP2101

What `src/pmic_v5.rs` reads and drives, as a register model:

| Firmware | Model |
|---|---|
| chip id, power-on/off source (REG 20H/21H, logged) | `0x4A`; on by the key (0x01), last off by software (0x02) after a power-off |
| status (REG 00H/01H): cell present, VBUS good (the charging icon), charge state (logged) | cell always present; `usb on`: VBUS good and charging (CC) below 100 %, charge done at 100 %; `usb off`: discharging |
| gauge (REG A4H), ADCs (VBAT, TS, VBUS, VSYS) | `bat`'s percent; VBAT on the same 3.35–4.1 V line as the BQ27441 model, TS 25 °C, VBUS/VSYS 5 V on USB |
| IRQ enable/status (REG 40H–42H / 48H–4AH, write 1 to clear) and the IRQ line on GPIO5 | `usb` raises VBUS insert/remove and charge start, `bat` charge start/done, `sw1` key press/release; the line is low while an enabled one is pending, so the firmware reacts at once instead of at its 1 s poll |
| power off (REG 10H bit 0): power key held 750 ms | every rail goes: the board holds the C3's EN low (co-sim `EnClaim`, the chip in reset), the OLED and MFRC522 lose their state; `@power off` |
| power key SW1 | `sw1 [ms]` (default 150): presses while on are IRQs; while off, a press of at least 128 ms turns the PMIC on, EN is let go and the chip cold boots (`@power on`) |

Not modelled: taking the cell out or putting it in (the firmware powers straight off after a
cell insert without USB), the low-charge IRQs (the firmware leaves them off), the PMIC's sleep
mode (`SOFT_OFF` is off), the 6 s hold that turns it off without the firmware. Power cycle
(`web.py`'s button, the monkey's `power`) acts as SW1 off and on.

esp-emu 1.1.0 runs the emulated clock unpaced while EN is low: it floods `ClockSync`, logs
"tcp:1 is not reading; N frame(s) dropped" and keeps a core busy while the station is off, and the
board needs up to a second to catch up after a power-on. While off, SW1 is timed on the host's
clock.

## Run

```sh
~/.local/bin/esp-emu --version                    # install: see esp-emulator's README
sim/server.sh ~/projects/micro-connector          # terminal 1: server on :8080 (dev mode, no auto-update)
SIM_WS_URL=ws://192.168.4.1:8080 sim/run.sh       # terminal 2: firmware; type commands here
python3 sim/stackmat.py                           # terminal 3: start | stop | reset | off | on
```

`sim/run.sh` takes the device commands above; `state` and `wifi off|on` go to the firmware.
`SIM_HW=v3|v5` picks the board; arguments after `sim/run.sh` go to esp-emu (e.g. `--timeout 60s`).
`192.168.4.1` is this machine inside the emulator. Without `SIM_WS_URL` the firmware uses mDNS,
which doesn't get answers through esp-emu's relay on macOS. Cards in micro-connector's `tests.json`:
`69420` (competitor), `3004425529` (judge).

## v3 LCD

`SIM_HW=v3 sim/run.sh` (or `--hw v3` for `web.py`/`monkey.py`). The host adds `lcd=<ms>` to
`@state`: how long (emulated) the LCD has shown something else than lcd_v3's cache (0 = in sync);
`monkey.py` fails a run when that exceeds 4 s. Faults at the LCD model:

| Command | Real-world fault |
|---|---|
| `lcd glitch` | one E edge lost (noise): every later byte pairs the wrong nibbles |
| `lcd drop` | one write lost |
| `lcd reset` | module brownout: back to 8-bit, display off, while the MCU keeps running |
| `lcd stats` | writes lost to the busy time and the least slack seen since the last `stats` |

The LCD sees the C3's own bit-banging speed: esp-emu stamps each edge of a watched pin with its
emulated time. The fuzzer injects the first three on v3; `sim/scenarios/lcd-heal.json` checks each
heals.

## In a browser

```sh
python3 sim/web.py [--hw v3|v4|v5]   # builds, starts esp-emu + stackmat + micro-connector, serves :8000
```

http://127.0.0.1:8000 shows the OLED (dimmed and dark as the firmware sets it) or with `--hw v3`
the 16×2 LCD, and has the four buttons (hold as long as on the device, keys 1–4), cards, the
stackmat (space = start/stop, r = reset), battery, USB plugged in/out (v4/v5), the buzzer as a light
(v4/v5), the power key SW1 (v5, key P: hold ¾ s = off, press = on), Wi-Fi off/on, server off/on,
power cycle, the live state and the log. `--no-server` runs without micro-connector. `--host 0.0.0.0`
serves the page to other devices on the network.

## Wi-Fi provisioning

```sh
SIM_PROVISION=1 sim/run.sh                                    # nothing seeded: the firmware starts its AP
curl --compressed http://127.0.0.1:18080/                     # panel (also /list, /update)
curl -X POST http://127.0.0.1:18080/setup \
  --data '{"ssid":"myssid","psk":"mypassword","data":{"mdns":false,"ws_url":"ws://192.168.4.1:8080"}}'
printf 'reset\n' | nc 127.0.0.1 5557                          # reboots straight onto the saved Wi-Fi
```

esp-emu joins the firmware's AP and gets a lease from its DHCP server (`RUST_LOG=debug` logs it);
the panel is forwarded to `127.0.0.1:18080`. Bad setups (invalid JSON, wrong password, unknown
network) are logged and the AP keeps running.

## BLE (not working yet)

esp-emu 1.1.0 does not run BLE for esp-radio firmware yet (esp-emulator issue #44). It intercepts
the patched esp-radio and receives the first HCI command (`BLE HCI: Reset`), but never calls
esp-radio's `notify_host_recv`/`notify_host_send_available`, so no response arrives and the host
stack waits forever; AP provisioning keeps working next to it. `SIM_BLE=tcp:localhost:9544
sim/run.sh` would connect the firmware to a Bumble controller, e.g. `venv/bin/python
sim/ble_phone.py` (Bumble, see `sim/patches/README.md`, a "phone" for BLE provisioning), but with
`--ble-hci` esp-emu 1.1.0 hangs before it runs the firmware.

A solve: `card 69420`, `btn 1`, stackmat `start` … `stop`, `btn 3`, `card 3004425529`, `card 69420`.

Cargo prints "patch `esp-hal` … was not used" for the separately built std library; the firmware
does use the patched copy.

## In CI

`.github/workflows/simulator.yml` replays `sim/scenarios/` on every pull request here and in
micro-connector, and fuzzes and plays competition days on v3, v4 and v5 every night with new seeds.
Each side runs against the other's `master`, so a change that needs both goes in one repository
first. Actions → Simulator starts a nightly run by hand. A failed run uploads its `sim/out/` as an
artifact.

## Monkey (robustness fuzzing)

`sim/monkey.py` runs the firmware in esp-emu with its own micro-connector per instance and abuses
it with a seeded, weighted random action list: button mashing, odd hold lengths around the real
thresholds, several buttons at once, card spam in every phase (competitor, judge, multi-group,
unknown), stackmat chaos (start/stop at wrong times, unplug, garbage bytes), battery changes,
USB in/out (v4/v5), power key taps and holds that must turn the station off, then on again (v5),
menu walks, server restarts and power cycles. Same seed ⇒ same actions. The gaps between actions,
long presses and Wi-Fi outages are in the firmware's time, so a busy machine that runs the emulator
slower than real time does not squeeze them (a step waits at most 3× as long in real time). Replay files always run every step, including assertions after a long
delegate timeout; `--minutes` limits generated fuzz runs only.

Every few actions it checks liveness (answers `state` within seconds of the firmware's time, no
unexpected reboot/panic, heap bound) and state invariants; every `--chunk` actions it runs a
recovery probe: get back to idle the way a user would, then a full solve that the server must
receive exactly once with the stackmat's time. Solves the server got during the abuse must be
consistent (known competitor, a time the stackmat showed, one payload per session id).

Joining Wi-Fi stops all firmware tasks for about 1.5 s of the firmware's time, on every board:
the Wi-Fi driver derives the WPA2 key from the passphrase (PBKDF2-SHA1) in a thread of higher
priority than the one that runs the tasks, and the console answers once it is done. On a busy
machine that pause lasts several seconds of real time, which is why the `state` timeout counts
emulated time.

```sh
python3 sim/monkey.py --seeds 1-40 --jobs 4 --minutes 5      # campaign (builds one image per job)
python3 sim/monkey.py --replay 7                              # same actions again
python3 sim/monkey.py --replay-file sim/out/7/actions.json --shrink   # minimize a failure
for f in sim/scenarios/*.json; do python3 sim/monkey.py --replay-file $f; done   # regressions
```

`sim/scenarios/` holds scripted regressions for bugs the monkey found (same format as
`actions.json`, plus `expect` steps that wait for a `state` field to reach a value).

### Competition day (`--mode competition`)

A seeded, realistic competition instead of abuse: 20–40 competitors (some in several events, so
they pick their group), staff and competitor judges, the first group of 3–4 events (one
blindfolded: no inspection, 25 s time limit), each cut to a share of `--max-attempts`. Every attempt
is acted out like a person would (scan, group select, inspection 5–12 s, sometimes 15–17 s (+2) or
over 17 s (DNF), solve, judge's penalty, confirm, judge and competitor cards), with clumsy slips at
a few % each (wrong card first, double taps, forgotten/restarted inspection, fumbled timer, +2
applied and corrected, DNF hold, long/double submit, wrong button, scrolling past the group,
delegate call, Wi-Fi blip, abandoned attempt, solve over the limit, lost answer to a solve) plus
server restarts mid-group and a draining battery. Each step's effect is checked on the device.

micro-connector's `e2e` binary plays FKMTime here (the fake FKMTime with its control socket:
`--mc <checkout>`; an older `e2e`, the HIL runner, gets a warning): it keeps attempts by session id like FKMTime, refuses resends
("already entered"), ends a round at its cutoff ("No attempts left" + reset), DNFs at the time
limit, and turns delegate calls into incidents. A seeded delegate answers each call after a few
seconds (`--delegate-rate` multiplies the call rate): accept (cards confirm it), change time/penalty
(cards confirm it), resolve without cards (reset), extra attempt (reset, the competitor solves
again, the server replaces the original), delete (reset, redo), or only after the device's 5 min
window (the device must ignore it; its resend is refused). The device must show "waiting for
delegate" until the answer and then the decision. The oracle keeps the attempts FKMTime should
hold and after each attempt and at the end compares them with e2e's (station, competitor, judge,
group, number, extra, status, value, penalty, replacement, inspection); a session's sends must
carry the same data. `--devices N` runs N stations (own esp-emu, eFuse MAC from
`sim/make-efuse.py`, stackmat) on one server, round by round, a competitor never at two stations
at once.

```sh
python3 sim/monkey.py --mode competition --seeds 1-6 --jobs 3 --job-base 20 --max-attempts 36 \
    --mc ~/projects/micro-connector
python3 sim/monkey.py --mode competition --seeds 1-4 --delegate-rate 8   # every decision a few times
python3 sim/monkey.py --mode competition --hw v3 --seeds 1-6 --jobs 3 --job-base 20 \
    --mc ~/projects/micro-connector
python3 sim/monkey.py --mode competition --seed 4 --devices 3 --job-base 20 --slip-rate 2
python3 sim/monkey.py --replay-file sim/out/comp-d1/4/day.json            # same day again
```

`--job-base N` moves ports (emulators 20000+10·N.., servers 18100+N..) away from other runs;
`--time-scale` shortens solves (never inspection or holds). Logs: `sim/out/comp-d<N>/<seed>/`
(`day.json` = plan, intended results, mismatches, executed steps; `srv/e2e.jsonl` = every request
with its answer, pushes and delegate decisions). Not covered: sleep (off in sim builds), attendance
stations (the firmware never asks for attendance), BLE.

e2e's control socket (`Server.ctl`, JSON lines): `attempts`, `resolve` (`sessionId`, `status`
resolved / standard / extra_given, optional `value` cs, `penalty`, `noCards`), `delete`,
`drop_reply` (`espId`: the next attempt is entered, its answer lost), `hold_reply` / `release_reply`
(`espId`: enter the next attempt but hold its answer until released). Scenarios use it with
optional `"server"` (e.g. `rounds` with attempts/cutoff/limit in cs) and the
steps `resolve [args]` / `delete` (the open incident), `drop_reply`, `expect_db <competitor>
[rows]`; `expect <field> <value> [s]` takes an optional timeout.

`assert <field> <value>` checks immediately, so a transient wrong message cannot pass by timing
out and disappearing. `late-solve-reply.json` holds a success through a reset and starts another
timer before releasing it; the old success must not cover the new attempt with a message.

Failures land in `sim/out/<seed>/` (actions, firmware log with timestamps, server log). Needs a
built micro-connector (`cargo build --bins` in it; `--mc` path). The `state` sim command prints the
machine-readable line the monkey reads. Not covered: pads (`timer-func`), BLE, Wi-Fi drops (esp-emu
can't drop the link), real OLED/RFID timing.
