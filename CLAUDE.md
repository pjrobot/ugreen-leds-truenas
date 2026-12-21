# CLAUDE.md

A userspace daemon that drives the front-panel LEDs of UGREEN DX/DXP NAS units over i2c-dev,
installed on TrueNAS SCALE as a Custom App. Read README.md first; it holds the install steps,
settings and wire protocol. Branches and commits follow
[git-and-secrets.md](https://git.home.peterramsay.dev/pjramsay/standards/src/branch/main/git-and-secrets.md).

## Commands

```sh
mise run test    # unit tests against a simulated LED controller (stdlib only)
mise run check   # the tests, then confirm ugreen-leds.yml embeds ugreen_leds.py (needs PyYAML)
mise run sync    # re-embed ugreen_leds.py into ugreen-leds.yml
UGREEN_DRY_RUN=1 python3 ugreen_leds.py   # log I2C frames instead of sending them
```

Installing or redeploying the app on the NAS changes a live machine. Run it only when asked.

## Rules

- **Edit `ugreen_leds.py`, then `mise run sync`.** The YAML's `configs:` block carries a second
  copy of the daemon, which is what TrueNAS users paste. `mise run check` fails if they differ.
- **The tasks are plain scripts in `mise-tasks/`**, and CI runs them directly. Without mise,
  `mise-tasks/check` works the same.
- **Forgejo push-mirrors this repo to the public GitHub repo `pjrobot/ugreen-leds-truenas`**,
  where users report hardware in issues. Keep `ugreen-leds.yml` free of placeholders and
  secrets, so pasting it over a running app stays safe.
- **Bump `VERSION` in `ugreen_leds.py` with each release tag** (`vX.Y.Z`), so a pasted log
  says which code ran.
- **Nothing may touch the TrueNAS root filesystem.** It is read-only and replaced on every
  update, which is the whole reason this exists instead of the upstream kernel module.
  `i2c-dev` is loaded by a Pre Init script in the TrueNAS config, not from the container.
- **Stdlib only, Python 3.8+.** The image is the floating `python:3-alpine` for that reason.

## Gotchas

- **The controller is a slow MCU that drops commands.** `Controller._command` paces and
  retries like upstream's kmod (1 ms before the write, 2 ms before reading 0x80, 5 tries
  30 ms apart). `Led.apply` caches only accepted state so a dropped command is resent next
  tick. Without them, commands were reported as rejected (GitHub issue #1).
- **One-off rejections under load are normal.** Only a LED rejected 10 ticks running is
  logged (`STUCK_TICKS`); per-command logging was noise.
- **Bay order is per model.** Bays map by SATA port (`ataN`), and other models wire them
  differently (the DXP6800 Pro is `ata3,ata4,ata5,ata6,ata1,ata2`). That is `UGREEN_BAYS`,
  not a code change.
