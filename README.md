# kiln-spoolman

A [Kiln OS](https://github.com/djvalic/kiln-os) plugin for Flashforge AD5X
printers: each IFS slot gets its own [Spoolman](https://github.com/Donkie/Spoolman)
spool, and whichever slot is loaded into the nozzle becomes Spoolman's
active spool. A multicolour print then books each colour's filament to its
own spool. A slot linked to a spool also takes that spool's material,
colour and temperature, so the touch screen, cold loads and auto-refill
see what is really in the slot.

Needs Kiln OS with plugin API 1.3 or newer (v0.0.6+): the `ifs:loaded`
event (1.2) and Moonraker components from plugins (1.3).

## 1. Connect Moonraker to Spoolman

The Spoolman server runs on another machine (a NAS, a Raspberry Pi,
Docker). Add to the printer's `moonraker.conf` (Fluidd: Configuration):

    [spoolman]
    server: http://192.168.1.10:7912
    sync_rate: 5

After a Moonraker restart Fluidd shows a Spoolman panel, and the filament a
print uses is booked to the *active* spool. That much works without this
plugin, with one active spool chosen by hand.

Fluidd's live Spoolman updates are a websocket from the browser straight to the Spoolman server. If Spoolman refuses it (its log says "untrusted origin"), add the Fluidd address to the Spoolman server's environment: `SPOOLMAN_CORS_ORIGIN=http://<fluidd-address>`.

## 2. Install the plugin

On the printer's touch screen: **Settings > Plugins**, then **Install**
next to **Spoolman**. Or in the console (Fluidd or HelixScreen):

    INSTALL_PLUGIN NAME=spoolman ENABLE=1

That clones it into `/data/ad5x/plugins/spoolman` and switches it on;
Klipper and Moonraker restart by themselves (Kiln OS v0.0.7 or newer).
Updates: Fluidd > Settings > Software Updates, the screen's **Update**
button, or `UPDATE_PLUGIN NAME=spoolman`. Removing it: the screen's
**Remove**, or `REMOVE_PLUGIN NAME=spoolman`.

On Kiln OS v0.0.6, by hand over SSH:

    cd /data/ad5x/plugins
    su klipper -s /bin/sh -c 'git clone https://github.com/djvalic/kiln-spoolman.git spoolman'

then `ENABLE_PLUGIN NAME=spoolman` and reboot once.

## 3. Tell it which spool is in which slot

    SPOOLMAN_SET_SLOT SLOT=1 SPOOL=12
    SPOOLMAN_SET_SLOT SLOT=2 SPOOL=7
    SPOOLMAN_SET_SLOT SLOT=2 SPOOL=        (clears it)
    SPOOLMAN_SLOTS                          (lists them)

From then on every load or swap (T0-T3, `IFS_LOAD`, auto-refill) makes the
loaded slot's spool the active one; emptying the nozzle clears the active
spool. While no slot has a spool the active spool is left alone, so the
plugin does nothing until you set one. The IDs are kept in `variables.cfg`
(`spoolman_slots`); `printer.spoolman_slots.slots` shows them.

If Moonraker has no `[spoolman]` section, setting the active spool fails
quietly (logged in `klippy.log`); prints are never stopped by it.

## 4. A linked slot follows its spool

A slot with a spool takes the material of that spool's filament in
Spoolman, the same as `IFS_SET_MATERIAL` would set it:

| Slot | From Spoolman's filament | When it isn't used |
|---|---|---|
| Type | Material, upper case; spaces and `/` become `-` (`PLA Silk` is `PLA-SILK`) | Empty, longer than 16 characters, or other characters than letters, digits and `+ _ . -` |
| Colour | Colour; the first colour of a multicolour filament | No colour set |
| Temperature | Extruder temperature | Not set, or outside 150-350 °C |

A value that isn't used leaves that part of the slot as it was (the
reason is in `moonraker.log`). One exception: when the type changes and
the filament has no extruder temperature, the slot's own temperature is
cleared, so the new type's default applies (PETG 250 °C, not the 220 °C a
PLA slot had). The slot is only written when it differs from the spool.

This happens when Klipper starts or restarts, when you link a slot
(`SPOOLMAN_SET_SLOT`), when Moonraker (re)connects to Spoolman, and right
after you edit a linked spool or its filament in Spoolman. The weight
Spoolman books while printing changes nothing. Clearing a slot's spool
leaves the slot's material as it is.

If you change a linked slot's material by hand (touch screen,
`IFS_SET_MATERIAL`), it is set back to the spool's at the next of these.
To change it for good, edit the spool's filament in Spoolman, or clear the
slot's spool first.

This part runs in Moonraker and uses its `[spoolman]` server; without one
it does nothing. A Spoolman that is down is retried, and nothing is
written meanwhile.

## Files

| File | What |
|---|---|
| `plugin.json` | Name, version, required plugin API (Kiln OS `docs/plugin-api.md`) |
| `plugin.cfg` | Klipper config: `[spoolman_slots]` |
| `extras/spoolman_slots.py` | The Klipper module |
| `moonraker.conf` | `[spoolman_slots]` (loads the Moonraker component) and the update entry for this repository |
| `moonraker/components/spoolman_slots.py` | The Moonraker component: a linked slot follows its spool |
| `test_spoolman_slots.py` | Offline test of the Klipper module: `python3 test_spoolman_slots.py` |
| `test_spoolman_sync.py` | Offline test of the Moonraker component: `python3 test_spoolman_sync.py` |

## Licence

GPL-3.0, like Klipper.
