# Changelog

## kiln-spoolman 1.1.2 (Kiln OS plugin)

- `plugin.json` now says which Klipper hosts the plugin runs on: `"hosts": ["klippy", "kiln-host"]`
  (Kiln OS plugin API 1.13). On kiln-host, `extras/spoolman_slots.py` runs through kiln-host's own
  port of this exact file (it is unchanged); if a later version changes the file, Kiln uses Python
  klippy until kiln-host follows. Kiln OS 1.12 and older ignore the line, so installs there work as
  before.
