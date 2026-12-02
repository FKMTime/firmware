# esp-emu patches

Emulator-only patches that let esp-hal firmware run in [esp-emu](https://github.com/espressif/esp-emulator)
(Espressif, 1.1.0). Never use the patched crates for real hardware.

| Patch | Why |
|---|---|
| `esp-hal-1.2.3.patch` | I2C: esp-emu leaves `RESP_REC` clear after a transaction the device acknowledged, which the master's `check_errors` reads as a NACK on the data (every write failed with `AcknowledgeCheckFailed(Data)`). The patch drops that check; a NACK still raises the NACK interrupt the check before it reads |
| `esp-radio-1.0.0-beta.1.patch` | BLE: the controller bring-up and the VHCI host API go through the ESP-IDF names esp-emu intercepts (`esp_bt_controller_init/enable/deinit`, `esp_vhci_host_*`), `coex_init` runs outside the stubbed init, the callback struct lives in RAM, and a sent packet frees its buffer at once (esp-emu never calls `notify_host_send_available`). Without it the C3's BLE controller blob spins in ROM and provisioning stalls |

esp-emu 1.1.0 sets the interrupt matrix status registers, so esp-hal's interrupt handling (software
interrupts, the I2C, SPI DMA, UART and ADC drivers) runs unpatched. The board's devices need no
patch either: they are on esp-emu's co-simulation bus (`sim/bus.py`).

Both patches are still needed on the co-simulation bus (checked by building without each, esp-emu
1.1.0): without the esp-hal one every I2C write fails with `AcknowledgeCheckFailed(Data)` (no
MFRC522, gauge or OLED); without the esp-radio one a provisioning boot (`SIM_PROVISION=1`) hangs
after "Starting wifimanager" until the watchdog resets the chip.

`sim/run.sh` applies them itself: `apply.sh esp-hal-1.2.3` copies that crate from the cargo registry
into `target/sim-patches/`, applies its patch (only again when the patch changed) and prints the
path, which goes into `cargo build --config 'patch.crates-io.esp-hal.path="…"'`. A new esp-hal
version needs its own `<crate>-<version>.patch` (`diff -ruN` of the registry copy and the patched one).

The BLE scripts need Bumble (`python3.14 -m venv venv && venv/bin/pip install 'bumble>=0.0.220,<0.1'`).

Known esp-emu gap: with the esp-radio patch the controller is intercepted and HCI commands reach
esp-emu, but it never calls the registered VHCI callbacks back, so no HCI events are delivered.
