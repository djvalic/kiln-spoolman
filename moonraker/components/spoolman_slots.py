# spoolman plugin, Moonraker part: a linked IFS slot follows its spool
#
# A slot linked with SPOOLMAN_SET_SLOT (printer.spoolman_slots) takes the
# material of its Spoolman spool's filament:
#
#   TYPE   filament.material, made into a name IFS_SET_MATERIAL accepts
#          (spaces and '/' become '-', upper case: "PLA Silk" -> PLA-SILK)
#   COLOR  filament.color_hex; for a multicolour filament the first of
#          multi_color_hexes (sent as bare hex: Klipper reads '#' as a
#          comment)
#   TEMP   filament.settings_extruder_temp, when it is 150-350; not set
#          and the type changes: cleared (the new type's default applies)
#
# A value that is not set or can't be used leaves that part of the slot
# as it is (logged once). IFS_SET_MATERIAL is sent only when the slot
# differs from the spool.
#
# When: Klipper ready (start, RESTART), a slot linked to a spool,
# Spoolman (re)connected, and an edit of a linked spool or its filament in
# Spoolman. Edits come from Spoolman's websocket (/api/v1/, every change
# as it happens); a spool update that changes only the weight (Spoolman
# gets one every few seconds while printing) changes nothing here.
# Unlinking leaves the slot as it is. A linked slot edited by hand (screen,
# IFS_SET_MATERIAL) is set back to the spool at the next of these; edit
# the spool in Spoolman instead, or unlink the slot.
#
# Spoolman's address is Moonraker's own [spoolman] server: option; without
# it this does nothing. Nothing here raises into Moonraker: a missing
# Spoolman, Klipper object or IFS is logged once in moonraker.log.
#
# Loaded by Moonraker from the plugin's moonraker/components (Kiln OS
# plugin API 1.3) because the plugin's moonraker.conf has [spoolman_slots].
#
# This file may be distributed under the terms of the GNU GPLv3 license.

from __future__ import annotations
import asyncio
import json
import logging
import re
from typing import TYPE_CHECKING, Any, Dict, List, Optional, Tuple

import tornado.websocket as tornado_ws
from tornado import version_info as tornado_version

if TYPE_CHECKING:
    from ..confighelper import ConfigHelper

SLOTS = (1, 2, 3, 4)
# Kiln OS klipper/extras/ifs.py parse_material
MATERIAL_RE = re.compile(r"^[A-Za-z0-9+_.-]{1,16}$")
# Spoolman stores RRGGBB or RRGGBBAA (older releases with a '#')
HEX_RE = re.compile(r"^#?([0-9A-Fa-f]{6})(?:[0-9A-Fa-f]{2})?$")
TEMP_MIN, TEMP_MAX = 150., 350.
HTTP_TIMEOUTS = {"connect_timeout": 2., "request_timeout": 4.}
RECONNECT_MIN, RECONNECT_MAX = 2., 60.


def material_type(raw: Any) -> Optional[str]:
    """Spoolman material -> IFS slot type (upper case), None when not set.
    Raises ValueError when it can't be made into a valid type."""
    if raw is None:
        return None
    if not isinstance(raw, str):
        raise ValueError(repr(raw))
    text = raw.strip()
    if not text:
        return None
    text = re.sub(r"[\s/]+", "-", text)
    text = re.sub(r"-{2,}", "-", text).strip("-")
    if not MATERIAL_RE.match(text):
        raise ValueError(raw)
    return text.upper()


def filament_color(fil: Dict[str, Any]) -> Optional[str]:
    """Bare upper-case RRGGBB of a Spoolman filament, None when unknown.
    A multicolour filament (multi_color_hexes) gives its first colour."""
    found: List[Any] = []
    multi = fil.get("multi_color_hexes")
    if isinstance(multi, str) and multi.strip():
        found.append(multi.split(",")[0])
    found.append(fil.get("color_hex"))
    for c in found:
        if isinstance(c, str):
            m = HEX_RE.match(c.strip())
            if m:
                return m.group(1).upper()
    return None


def filament_temp(fil: Dict[str, Any]) -> Optional[float]:
    """settings_extruder_temp, None when not set. Raises ValueError when
    it is outside what IFS_SET_MATERIAL takes (150-350)."""
    t = fil.get("settings_extruder_temp")
    if t is None or isinstance(t, bool) or not isinstance(t, (int, float)):
        return None
    if not TEMP_MIN <= t <= TEMP_MAX:
        raise ValueError(t)
    return float(t)


def spool_identity(spool: Any) -> Tuple[Dict[str, Any], List[str]]:
    """What a slot holding this spool should say ({type, color, temp},
    only the known ones) and the values that were left out, and why."""
    fil = spool.get("filament") if isinstance(spool, dict) else None
    if not isinstance(fil, dict):
        return {}, ["no filament"]
    ident: Dict[str, Any] = {}
    problems: List[str] = []
    try:
        t = material_type(fil.get("material"))
        if t:
            ident["type"] = t
    except ValueError:
        problems.append("material %r is not a usable IFS type"
                        % (fil.get("material"),))
    color = filament_color(fil)
    if color:
        ident["color"] = color
    try:
        temp = filament_temp(fil)
        if temp is not None:
            ident["temp"] = temp
    except ValueError:
        problems.append("extruder temperature %r is outside 150-350"
                        % (fil.get("settings_extruder_temp"),))
    return ident, problems


def identity_key(ident: Dict[str, Any]) -> Tuple[Any, ...]:
    return tuple(sorted(ident.items()))


def fmt_temp(t: float) -> str:
    return "%d" % t if t == int(t) else "%.1f" % t


def slot_command(slot: int, ident: Dict[str, Any],
                 current: Any) -> Optional[str]:
    """IFS_SET_MATERIAL for slot when printer.ifs_materials.slots[slot]
    (current) differs from ident, else None. Sends every known value."""
    if not ident:
        return None
    cur = current if isinstance(current, dict) else {}
    differs = False
    if "type" in ident:
        differs |= str(cur.get("type") or "").upper() != ident["type"]
    if "color" in ident:
        differs |= str(cur.get("color") or "").lstrip("#").upper() \
            != ident["color"]
    if "temp" in ident:
        try:
            differs |= abs(float(cur.get("temp")) - ident["temp"]) >= .5
        except (TypeError, ValueError):
            differs = True
    if not differs:
        return None
    parts = ["IFS_SET_MATERIAL SLOT=%d" % (slot,)]
    if "type" in ident:
        parts.append("TYPE=%s" % (ident["type"],))
    if "color" in ident:
        parts.append("COLOR=%s" % (ident["color"],))
    if "temp" in ident:
        parts.append("TEMP=%s" % (fmt_temp(ident["temp"]),))
    elif "type" in ident and \
            str(cur.get("type") or "").upper() != ident["type"]:
        # A new type and no spool temperature: an empty TEMP clears the
        # slot's own one, so the new type's default applies (PLA's 220
        # would stay on a PETG slot otherwise)
        parts.append("TEMP=")
    return " ".join(parts)


def parse_links(raw: Any) -> Dict[int, Optional[int]]:
    """printer.spoolman_slots.slots ("1"-"4": id or null) -> {slot: id}."""
    links: Dict[int, Optional[int]] = {s: None for s in SLOTS}
    if isinstance(raw, dict):
        for s in SLOTS:
            v = raw.get(str(s))
            if isinstance(v, int) and not isinstance(v, bool) and v > 0:
                links[s] = v
    return links


def spoolman_urls(server: str) -> Tuple[str, str]:
    """[spoolman] server -> (REST base .../api, websocket .../api/v1/), as
    Moonraker's spoolman component reads it."""
    m = re.match(r"(?i:(?P<scheme>https?)://)?(?P<host>.+)", server.strip())
    if m is None:
        raise ValueError(server)
    scheme = (m["scheme"] or "http").lower()
    host = m["host"].rstrip("/")
    ws_scheme = "wss" if scheme == "https" else "ws"
    return "%s://%s/api" % (scheme, host), "%s://%s/api/v1/" % (ws_scheme,
                                                               host)


class SpoolmanSlots:
    def __init__(self, config: ConfigHelper) -> None:
        self.server = config.get_server()
        self.eventloop = self.server.get_event_loop()
        self.klippy_apis = self.server.lookup_component("klippy_apis")
        self.http_client = self.server.lookup_component("http_client")
        self.api_url: Optional[str] = None
        self.ws_url: Optional[str] = None
        self.links: Dict[int, Optional[int]] = parse_links(None)
        self.filament_of: Dict[int, int] = {}
        # slot -> (spool id, identity) last found in step with the slot
        self.seen: Dict[int, Tuple[int, Tuple[Any, ...]]] = {}
        self.klippy_ready = False
        self.closing = False
        self.ws: Any = None
        self.ws_task: Optional[asyncio.Task] = None
        self.lock = asyncio.Lock()
        self.logged: set = set()
        server_url = None
        if "spoolman" in config:
            server_url = config["spoolman"].get("server", None)
        if not server_url:
            logging.info("spoolman_slots: no [spoolman] server in "
                         "moonraker.conf, IFS slots don't follow spools")
            return
        try:
            self.api_url, self.ws_url = spoolman_urls(server_url)
        except ValueError:
            logging.info("spoolman_slots: bad [spoolman] server %r, IFS "
                         "slots don't follow spools", server_url)
            return
        self.server.register_event_handler(
            "server:klippy_ready", self._on_klippy_ready)
        self.server.register_event_handler(
            "server:klippy_disconnect", self._on_klippy_gone)
        self.server.register_event_handler(
            "server:klippy_shutdown", self._on_klippy_gone)

    async def component_init(self) -> None:
        if self.ws_url is not None:
            self.ws_task = self.eventloop.create_task(self._ws_loop())

    # Logging: each problem once until it goes away
    def _note(self, key: Any, msg: str) -> None:
        if key not in self.logged:
            self.logged.add(key)
            logging.info(msg)

    def _clear(self, key: Any) -> None:
        self.logged.discard(key)

    def _start(self, coro: Any) -> None:
        self.eventloop.create_task(self._guard(coro))

    async def _guard(self, coro: Any) -> None:
        try:
            await coro
        except asyncio.CancelledError:
            raise
        except Exception:
            logging.exception("spoolman_slots: slot sync failed")

    # Klipper
    def _on_klippy_gone(self) -> None:
        self.klippy_ready = False

    async def _on_klippy_ready(self) -> None:
        self.klippy_ready = True
        try:
            st = await self.klippy_apis.subscribe_objects(
                {"spoolman_slots": ["slots"]}, self._on_status, None)
        except Exception as e:
            self._note("subscribe", "spoolman_slots: can't subscribe to "
                       "printer.spoolman_slots: %s" % (e,))
            return
        if not isinstance(st, dict) or "spoolman_slots" not in st:
            self._note("no-object", "spoolman_slots: Klipper has no "
                       "spoolman_slots object, IFS slots not synced")
            self.links = parse_links(None)
            return
        self._clear("no-object")
        self.links = parse_links(
            (st.get("spoolman_slots") or {}).get("slots"))
        self.seen.clear()
        self._start(self._sync())

    def _on_status(self, status: Dict[str, Any], eventtime: float) -> None:
        ss = status.get("spoolman_slots")
        if not isinstance(ss, dict) or "slots" not in ss:
            return
        new = parse_links(ss["slots"])
        changed = [s for s in SLOTS if new[s] != self.links[s]]
        if not changed:
            return
        self.links = new
        for s in changed:
            self.seen.pop(s, None)
            self.filament_of.pop(s, None)
        linked = [s for s in changed if new[s]]
        if linked:
            self._start(self._sync(linked))

    async def _materials(self) -> Optional[Dict[str, Any]]:
        try:
            res = await self.klippy_apis.query_objects(
                {"ifs_materials": ["slots"]}, None)
        except Exception as e:
            res = None
            logging.debug("spoolman_slots: ifs_materials: %s", e)
        mats = res.get("ifs_materials") if isinstance(res, dict) else None
        slots = mats.get("slots") if isinstance(mats, dict) else None
        if not isinstance(slots, dict):
            self._note("no-ifs", "spoolman_slots: Klipper has no "
                       "ifs_materials (IFS off or driven by a plugin), IFS "
                       "slots not synced")
            return None
        self._clear("no-ifs")
        return slots

    # Spoolman
    async def _fetch_spool(self, sid: int) -> Optional[Dict[str, Any]]:
        url = "%s/v1/spool/%d" % (self.api_url, sid)
        try:
            resp = await self.http_client.get(url, enable_cache=False,
                                              **HTTP_TIMEOUTS)
        except Exception as e:
            self._note("http", "spoolman_slots: Spoolman not reachable "
                       "(%s), IFS slots not synced" % (e,))
            return None
        if resp.status_code == 404:
            self._note(("missing", sid), "spoolman_slots: spool %d is not in "
                       "Spoolman" % (sid,))
            return None
        if resp.has_error():
            self._note("http", "spoolman_slots: Spoolman not reachable "
                       "(%s), IFS slots not synced" % (resp.error,))
            return None
        try:
            data = resp.json()
        except Exception:
            data = None
        if not isinstance(data, dict):
            self._note(("reply", sid), "spoolman_slots: Spoolman's reply for "
                       "spool %d is not a spool" % (sid,))
            return None
        self._clear("http")
        self._clear(("missing", sid))
        return data

    async def _sync(self, slots: Optional[List[int]] = None,
                    given: Optional[Dict[int, Dict[str, Any]]] = None
                    ) -> None:
        """Bring the linked slots (all, or slots) in line with their spools
        (fetched, or given: the spool from a websocket event)."""
        async with self.lock:
            if not self.klippy_ready or self.api_url is None:
                return
            wanted: Dict[int, Tuple[int, Dict[str, Any]]] = {}
            for s in (slots or SLOTS):
                sid = self.links.get(s)
                if not sid:
                    continue
                spool = (given or {}).get(s)
                if spool is None:
                    spool = await self._fetch_spool(sid)
                    if spool is None or self.links.get(s) != sid:
                        continue
                fil = spool.get("filament")
                if isinstance(fil, dict) and isinstance(fil.get("id"), int):
                    self.filament_of[s] = fil["id"]
                ident, problems = spool_identity(spool)
                for p in problems:
                    self._note(("bad", sid, p), "spoolman_slots: slot %d, "
                               "spool %d: %s, left as it is" % (s, sid, p))
                if ident:
                    wanted[s] = (sid, ident)
            if not wanted:
                return
            mats = await self._materials()
            if mats is None:
                return
            for s, (sid, ident) in wanted.items():
                if self.links.get(s) != sid:
                    continue
                cmd = slot_command(s, ident, mats.get(str(s)))
                if cmd is not None:
                    try:
                        await self.klippy_apis.run_gcode(cmd)
                    except Exception as e:
                        self._note(("gcode", s), "spoolman_slots: %s "
                                   "failed: %s" % (cmd, e))
                        continue
                    self._clear(("gcode", s))
                    logging.info("spoolman_slots: slot %d follows spool %d: "
                                 "%s", s, sid, cmd)
                self.seen[s] = (sid, identity_key(ident))

    def _on_ws_message(self, text: str) -> None:
        try:
            evt = json.loads(text)
        except ValueError:
            return
        if not isinstance(evt, dict) or \
                evt.get("type") not in ("added", "updated"):
            return
        payload = evt.get("payload")
        if not isinstance(payload, dict) or payload.get("id") is None:
            return
        given: Dict[int, Dict[str, Any]] = {}
        resource = evt.get("resource")
        for s in SLOTS:
            sid = self.links[s]
            if not sid:
                continue
            if resource == "spool" and payload["id"] == sid:
                given[s] = payload
            elif resource == "filament" and \
                    self.filament_of.get(s) == payload["id"]:
                given[s] = {"id": sid, "filament": payload}
        # Only what changes the slot: not the weight booked while printing
        todo = {s: spool for s, spool in given.items()
                if self.seen.get(s) != (self.links[s], identity_key(
                    spool_identity(spool)[0]))}
        if todo:
            self._start(self._sync(list(todo), todo))

    async def _ws_loop(self) -> None:
        delay = RECONNECT_MIN
        while not self.closing:
            try:
                self.ws = await tornado_ws.websocket_connect(
                    self.ws_url, connect_timeout=5.,
                    ping_interval=None if tornado_version < (6, 5) else 20.)
            except asyncio.CancelledError:
                raise
            except Exception as e:
                self._note("ws", "spoolman_slots: Spoolman websocket %s not "
                           "reachable (%s), retrying" % (self.ws_url, e))
                await asyncio.sleep(delay)
                delay = min(delay * 2., RECONNECT_MAX)
                continue
            delay = RECONNECT_MIN
            self._clear("ws")
            logging.info("spoolman_slots: following Spoolman changes at %s",
                         self.ws_url)
            # (Re)connected: whatever changed while away
            self.seen.clear()
            self._start(self._sync())
            try:
                while self.ws is not None:
                    msg = await self.ws.read_message()
                    if msg is None:
                        break
                    if isinstance(msg, str):
                        try:
                            self._on_ws_message(msg)
                        except Exception:
                            logging.exception("spoolman_slots: Spoolman "
                                              "event not handled")
            except asyncio.CancelledError:
                raise
            except Exception as e:
                logging.info("spoolman_slots: Spoolman websocket: %s", e)
            self.ws = None
            if not self.closing:
                logging.info("spoolman_slots: Spoolman websocket closed, "
                             "reconnecting")
                await asyncio.sleep(delay)

    async def close(self) -> None:
        self.closing = True
        if self.ws is not None:
            try:
                self.ws.close(1001, "Moonraker Shutdown")
            except Exception:
                pass
        if self.ws_task is not None and not self.ws_task.done():
            self.ws_task.cancel()
            try:
                await asyncio.wait_for(self.ws_task, 2.)
            except (asyncio.CancelledError, asyncio.TimeoutError):
                pass
            except Exception:
                pass


def load_component(config: ConfigHelper) -> SpoolmanSlots:
    return SpoolmanSlots(config)
