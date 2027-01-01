# FKMTime firmware

Rust firmware for the FKMTime timer stations (ESP32-C3), boards v3, v4 and v5.

## Checks

What CI runs; all must pass before committing:

```sh
cargo fmt --all -- --check
cargo clippy --no-default-features --features v3 --target=riscv32imc-unknown-none-elf --workspace -- -D warnings
cargo clippy --no-default-features --features v4 --target=riscv32imc-unknown-none-elf --workspace -- -D warnings
cargo clippy --no-default-features --features v5 --target=riscv32imc-unknown-none-elf --workspace -- -D warnings
cargo build --no-default-features --features v3 --target=riscv32imc-unknown-none-elf --release
cargo build --no-default-features --features v4 --target=riscv32imc-unknown-none-elf --release
cargo build --no-default-features --features v5 --target=riscv32imc-unknown-none-elf --release
(cd host-tests && cargo +stable test --target "$(rustc +stable -vV | sed -n 's/host: //p')")
(cd sim && python3 -m unittest test_monkey)
```

CI also replays `sim/scenarios/` in the esp-emu simulator (see `sim/README.md`).

## Tests

A change in behaviour comes with a test in the same PR; a bug fix with one that fails without it.

- Logic that doesn't need esp-hal (parsing, packets, timing, text): a unit test in `host-tests/`.
  Keep such logic in its own module under `src/`, so it can be tested there.
- What the station does (buttons, cards, screens, stackmat, server answers): a scenario in
  `sim/scenarios/`. Set `"hw"` when it only applies to one board.
- A changed rule or limit (times, penalties, delegate flow): also update what `sim/monkey.py` and
  `sim/competition.py` expect, or the nightly runs fail.

The simulator covers BLE only as far as Wi-Fi provisioning (`sim/ble_phone.py --test`), and not sleep
or real RFID range. Check those on a real station and say so in
the PR, as for anything else left without a test. Refactors, docs and dependency updates need no new
test.

## Naming

The brand is "FKMTime": one word, exactly that capitalisation, in comments, docs, UI text and
commits. Never "FKM", "FKM Time" or "Fkmtime" in prose.

Keep these as they are; other parts of the system depend on them:

- the device name `FKM-<efuse id>` (Wi-Fi AP, BLE advertisement, screen): `micro-connector` and the
  simulator find stations by the `FKM-` prefix;
- the crate and binary name `fkm-firmware`, and `/tmp/fkm-build`, which `micro-connector` watches
  for new builds.

## Commits

One line, conventional: `<type>: <what is different now>`, type in `feat fix chore wip explore docs`,
lowercase, no full stop, short. Scope only for board-specific changes: `fix(v3): button debounce`,
`feat(v4): add buzzer and rotate lcd`. No body, no trailers, no `Co-Authored-By`, even if your tool
asks for one.

Small finished work goes straight to master as one commit; big work goes through a PR, squash-merged
only after the owner approves. The squash subject is the PR's title with its number,
`feat: firmware refresh (#34)`; the body is only `Closes #N` lines for issues it settles, otherwise
empty. Remove the branch once merged.
