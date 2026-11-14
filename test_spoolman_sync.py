#!/usr/bin/env python3
"""Test moonraker/components/spoolman_slots.py (a linked IFS slot follows
its Spoolman spool) with stand-ins for Moonraker (server, event loop,
klippy_apis, http_client), Klipper's printer.spoolman_slots and
printer.ifs_materials, and Spoolman (REST and websocket).

usage: test_spoolman_sync.py
"""
import asyncio
import copy
import importlib.util
import json
import logging
import os
import re
import sys
import types

REPO = os.path.dirname(os.path.abspath(__file__))

# tornado as far as the component uses it (the real one is Moonraker's)
tornado = types.ModuleType("tornado")
tornado.version_info = (6, 4, 0, 0)
tornado_ws = types.ModuleType("tornado.websocket")
tornado.websocket = tornado_ws
sys.modules.update({"tornado": tornado, "tornado.websocket": tornado_ws})

spec = importlib.util.spec_from_file_location("spoolman_slots_mr", os.path.join(
    REPO, "moonraker", "components", "spoolman_slots.py"))
M = importlib.util.module_from_spec(spec)
spec.loader.exec_module(M)
M.RECONNECT_MIN, M.RECONNECT_MAX = .01, .02


class LogCatch(logging.Handler):
    def __init__(self):
        super().__init__()
        self.lines = []

    def emit(self, record):
        self.lines.append((record.levelno, record.getMessage()))


LOG = LogCatch()
logging.getLogger().addHandler(LOG)
logging.getLogger().setLevel(logging.DEBUG)
ok = True


def check(name, cond, detail=""):
    global ok
    print("%-62s %s" % (name, "PASS" if cond else "FAIL"))
    if not cond and detail:
        print("    %s" % (detail,))
    ok &= bool(cond)


# --- Spoolman --------------------------------------------------------------
def filament(fid, material, color, temp, **kw):
    f = {"id": fid, "name": "F%d" % fid, "material": material,
         "color_hex": color, "settings_extruder_temp": temp}
    f.update(kw)
    return f


class Spoolman:
    def __init__(self):
        self.up = True
        self.spools = {}
        self.gets = []
        self.ws = None
        self.ws_urls = []

    def spool(self, sid, fil, weight=1000.):
        self.spools[sid] = {"id": sid, "remaining_weight": weight,
                            "filament": fil}


class Resp:
    def __init__(self, code, data=None, error=None):
        self.status_code, self._data, self.error = code, data, error

    def has_error(self):
        return self.error is not None

    def json(self):
        return copy.deepcopy(self._data)


class HttpClient:
    def __init__(self, sm):
        self.sm = sm

    async def get(self, url, **kw):
        self.sm.gets.append((url, kw))
        if not self.sm.up:
            return Resp(599, None, ConnectionRefusedError("refused"))
        m = re.match(r"^http://spoolman:7912/api/v1/spool/(\d+)$", url)
        if not m:
            return Resp(404, {"message": "no"}, Exception("HTTP 404"))
        s = self.sm.spools.get(int(m.group(1)))
        if s is None:
            return Resp(404, {"message": "not found"}, Exception("HTTP 404"))
        return Resp(200, s)


class FakeWS:
    def __init__(self):
        self.q = asyncio.Queue()

    async def read_message(self):
        return await self.q.get()

    def close(self, code=None, reason=None):
        self.q.put_nowait(None)


def make_connect(sm):
    async def websocket_connect(url, **kw):
        sm.ws_urls.append(url)
        if not sm.up:
            raise ConnectionRefusedError("refused")
        sm.ws = FakeWS()
        return sm.ws
    return websocket_connect


# --- Klipper behind Moonraker ----------------------------------------------
class ServerError(Exception):
    pass


class KlippyAPIs:
    def __init__(self):
        self.links = {"1": None, "2": None, "3": None, "4": None}
        self.mats = {str(s): {"type": "PLA", "color": "#FFFFFF",
                              "temp": 220.} for s in (1, 2, 3, 4)}
        self.has_ifs = True
        self.has_slots = True
        self.gcode, self.queries, self.callbacks = [], 0, []
        self.fail_gcode = False

    async def subscribe_objects(self, objs, callback=None, default=None):
        self.callbacks.append(callback)
        st = {}
        if "spoolman_slots" in objs and self.has_slots:
            st["spoolman_slots"] = {"slots": dict(self.links)}
        return st

    async def query_objects(self, objs, default=None):
        self.queries += 1
        st = {}
        if "ifs_materials" in objs and self.has_ifs:
            st["ifs_materials"] = {"slots": copy.deepcopy(self.mats)}
        return st

    async def run_gcode(self, script, default=None):
        self.gcode.append(script)
        if self.fail_gcode:
            raise ServerError("Unknown command: IFS_SET_MATERIAL")
        # What ifs.py cmd_IFS_SET_MATERIAL keeps
        p = dict(kv.split("=", 1) for kv in script.split()[1:])
        m = self.mats[p["SLOT"]]
        if "TYPE" in p:
            m["type"] = p["TYPE"].upper()
        if "COLOR" in p:
            m["color"] = "#" + p["COLOR"].upper()
        if "TEMP" in p:
            # Empty clears it: ifs_materials then shows the type's default
            m["temp"] = float(p["TEMP"]) if p["TEMP"] else \
                {"PLA": 220., "PETG": 250.}.get(m["type"])
        return "ok"

    def set_link(self, slot, sid):
        """SPOOLMAN_SET_SLOT: Klipper's status update to the subscribers."""
        self.links[str(slot)] = sid
        for cb in self.callbacks:
            cb({"spoolman_slots": {"slots": dict(self.links)}}, 0.)


class EventLoop:
    def create_task(self, coro):
        return asyncio.get_running_loop().create_task(coro)


class Server:
    def __init__(self, sm, klippy):
        self.loop, self.handlers = EventLoop(), {}
        self.comps = {"klippy_apis": klippy, "http_client": HttpClient(sm)}

    def get_event_loop(self):
        return self.loop

    def lookup_component(self, name, default=None):
        return self.comps.get(name, default)

    def register_event_handler(self, name, cb):
        self.handlers.setdefault(name, []).append(cb)

    async def event(self, name):
        for cb in self.handlers.get(name, []):
            r = cb()
            if r is not None:
                await r


class Section:
    def __init__(self, opts):
        self.opts = opts

    def get(self, name, default=None):
        return self.opts.get(name, default)


class Config:
    def __init__(self, server, sections):
        self.server, self.sections = server, sections

    def get_server(self):
        return self.server

    def __contains__(self, name):
        return name in self.sections

    def __getitem__(self, name):
        return Section(self.sections[name])


async def settle():
    for _ in range(40):
        await asyncio.sleep(.005)


def ws_event(sm, resource, payload, typ="updated"):
    sm.ws.q.put_nowait(json.dumps({"type": typ, "resource": resource,
                                   "date": "2026-11-14T00:00:00Z",
                                   "payload": payload}))


async def rig(spoolman_conf=True):
    sm, k = Spoolman(), KlippyAPIs()
    tornado_ws.websocket_connect = make_connect(sm)
    s = Server(sm, k)
    secs = {"spoolman_slots": {}}
    if spoolman_conf:
        secs["spoolman"] = {"server": "http://spoolman:7912/"}
    c = M.load_component(Config(s, secs))
    return sm, k, s, c


def errors():
    return [m for lv, m in LOG.lines if lv >= logging.WARNING]


async def main():
    # Pure helpers
    check("material: spaces and '/' to '-', upper case",
          M.material_type(" PLA Silk ") == "PLA-SILK"
          and M.material_type("petg") == "PETG"
          and M.material_type("PLA / PHA") == "PLA-PHA"
          and M.material_type("PETG-CF") == "PETG-CF"
          and M.material_type("PLA+") == "PLA+")
    check("material: unset is None",
          M.material_type(None) is None and M.material_type("  ") is None)
    bad = 0
    for raw in ("Ünicode", "PLA (matte)", "A" * 17, "?", 7):
        try:
            M.material_type(raw)
        except ValueError:
            bad += 1
    check("material: unusable names refused", bad == 5)
    check("colour: bare hex, '#' and alpha dropped, multicolour first",
          M.filament_color({"color_hex": "1a1a1a"}) == "1A1A1A"
          and M.filament_color({"color_hex": "#7B1FA2"}) == "7B1FA2"
          and M.filament_color({"color_hex": "7B1FA2FF"}) == "7B1FA2"
          and M.filament_color({"color_hex": None,
                                "multi_color_hexes": "FF0000,00FF00"})
          == "FF0000"
          and M.filament_color({"color_hex": "zz"}) is None
          and M.filament_color({}) is None)
    check("slot_command: equal (any case, '#', 250 vs 250.0) is None",
          M.slot_command(1, {"type": "PETG", "color": "1A1A1A",
                             "temp": 250.},
                         {"type": "petg", "color": "#1a1a1a",
                          "temp": 250}) is None)
    check("slot_command: only the known values, all of them",
          M.slot_command(2, {"type": "PETG", "color": "7B1FA2"},
                         {"type": "PLA", "color": "#7B1FA2", "temp": 220.})
          == "IFS_SET_MATERIAL SLOT=2 TYPE=PETG COLOR=7B1FA2 TEMP=")
    check("slot_command: same type, no spool temperature: TEMP kept",
          M.slot_command(2, {"type": "PETG", "color": "7B1FA2"},
                         {"type": "PETG", "color": "#1A1A1A", "temp": 240.})
          == "IFS_SET_MATERIAL SLOT=2 TYPE=PETG COLOR=7B1FA2")
    check("Spoolman URLs as Moonraker reads [spoolman] server",
          M.spoolman_urls("192.168.1.10:7912/")
          == ("http://192.168.1.10:7912/api", "ws://192.168.1.10:7912/api/v1/")
          and M.spoolman_urls("HTTPS://s.example")[1]
          == "wss://s.example/api/v1/")

    # No [spoolman]: nothing at all
    sm, k, s, c = await rig(spoolman_conf=False)
    await c.component_init()
    check("no [spoolman] server: no handlers, no websocket",
          not s.handlers and c.ws_task is None and not sm.ws_urls)
    await c.close()

    # The case on the printer: slots 1 and 2 linked to PETG spools, the
    # IFS still says PLA 220
    sm, k, s, c = await rig()
    sm.spool(1, filament(11, "PETG", "1A1A1A", 250))
    sm.spool(2, filament(12, "PETG", "7B1FA2", 255))
    k.links.update({"1": 1, "2": 2})
    await c.component_init()
    await settle()
    check("websocket: Spoolman's /api/v1/ (all changes)",
          sm.ws_urls == ["ws://spoolman:7912/api/v1/"])
    check("before Klipper is ready: nothing written", k.gcode == [])
    await s.event("server:klippy_ready")
    await settle()
    check("klippy ready: linked slots take the spools' material",
          k.gcode == ["IFS_SET_MATERIAL SLOT=1 TYPE=PETG COLOR=1A1A1A "
                      "TEMP=250",
                      "IFS_SET_MATERIAL SLOT=2 TYPE=PETG COLOR=7B1FA2 "
                      "TEMP=255"], k.gcode)
    check("Spoolman asked with short timeouts, no cache",
          all(kw.get("connect_timeout", 9) <= 2
              and kw.get("request_timeout", 9) <= 5
              and kw.get("enable_cache") is False for _, kw in sm.gets))
    k.gcode.clear()
    await s.event("server:klippy_disconnect")
    await s.event("server:klippy_ready")
    await settle()
    check("RESTART, slots already match: no write", k.gcode == [], k.gcode)

    # Link slot 3 to a spool with an unusable name and temperature
    sm.spool(3, filament(13, "PLA Silk Ultra Shiny Gold", "FFD700", 400))
    k.set_link(3, 3)
    await settle()
    check("bad material and temp left alone, colour still set",
          k.gcode == ["IFS_SET_MATERIAL SLOT=3 COLOR=FFD700"], k.gcode)
    check("slot 3 keeps its type and temperature",
          k.mats["3"]["type"] == "PLA" and k.mats["3"]["temp"] == 220.)
    check("the problems are logged once each",
          sum("not a usable IFS type" in m for _, m in LOG.lines) == 1
          and sum("outside 150-350" in m for _, m in LOG.lines) == 1)
    k.gcode.clear()

    # Unlink: the slot stays
    k.set_link(1, None)
    await settle()
    check("unlink: no write, slot keeps the spool's material",
          k.gcode == [] and k.mats["1"]["type"] == "PETG", k.gcode)

    # Weight booked while printing: no write, not even a query
    q0, g0 = k.queries, len(sm.gets)
    for w in (990., 980., 970.):
        sm.spools[2]["remaining_weight"] = w
        ws_event(sm, "spool", sm.spools[2])
    await settle()
    check("weight-only spool updates: no write, no query",
          k.gcode == [] and k.queries == q0 and len(sm.gets) == g0)

    # Edits of an unlinked spool and of other things: ignored
    ws_event(sm, "spool", {"id": 1, "filament": filament(11, "ABS",
                                                         "000000", 260)})
    ws_event(sm, "vendor", {"id": 1, "name": "X"})
    sm.ws.q.put_nowait("not json")
    await settle()
    check("unlinked spool, vendor, garbage: no write", k.gcode == [])

    # Material edit of the linked spool
    sm.spools[2]["filament"]["material"] = "PLA"
    ws_event(sm, "spool", sm.spools[2])
    await settle()
    check("material edit (spool event): slot follows",
          k.gcode == ["IFS_SET_MATERIAL SLOT=2 TYPE=PLA COLOR=7B1FA2 "
                      "TEMP=255"], k.gcode)
    k.gcode.clear()

    # Filament edit (only on the filament endpoint)
    fil = dict(sm.spools[2]["filament"], color_hex="00FF00",
               settings_extruder_temp=230)
    sm.spools[2]["filament"] = fil
    ws_event(sm, "filament", fil)
    await settle()
    check("filament edit: slot follows",
          k.gcode == ["IFS_SET_MATERIAL SLOT=2 TYPE=PLA COLOR=00FF00 "
                      "TEMP=230"], k.gcode)
    k.gcode.clear()

    # A hand edit on a linked slot: kept until the next trigger
    k.mats["2"]["type"] = "TPU"
    sm.spools[2]["remaining_weight"] = 900.
    ws_event(sm, "spool", sm.spools[2])
    await settle()
    check("hand edit, then a weight update: hand edit stays",
          k.gcode == [] and k.mats["2"]["type"] == "TPU")

    # Spoolman goes away and comes back with changes
    sm.up = False
    sm.ws.close()
    await settle()
    sm.spool(4, filament(14, "ASA", "222222", 260))
    k.set_link(4, 4)
    await settle()
    check("Spoolman down, slot linked: no write, no exception",
          k.gcode == [] and not errors(), errors())
    check("Spoolman down: logged once",
          sum("Spoolman not reachable" in m for _, m in LOG.lines) == 1
          and sum("websocket" in m and "not reachable" in m
                  for _, m in LOG.lines) == 1)
    sm.up = True
    await settle()
    await settle()
    check("Spoolman back: full sync (slot 4, hand-edited slot 2)",
          sorted(k.gcode) == [
              "IFS_SET_MATERIAL SLOT=2 TYPE=PLA COLOR=00FF00 TEMP=230",
              "IFS_SET_MATERIAL SLOT=4 TYPE=ASA COLOR=222222 TEMP=260"],
          k.gcode)
    k.gcode.clear()

    # A spool deleted in Spoolman / missing
    k.set_link(1, 99)
    await settle()
    check("linked spool not in Spoolman: no write",
          k.gcode == [] and any("spool 99 is not in Spoolman" in m
                                for _, m in LOG.lines))

    # IFS_SET_MATERIAL refused by Klipper (no IFS commands)
    k.fail_gcode = True
    sm.spools[4]["filament"] = filament(14, "PC", "222222", 280)
    ws_event(sm, "spool", sm.spools[4])
    await settle()
    check("G-code refused: logged, no exception",
          k.gcode and any("failed: Unknown command" in m
                          for _, m in LOG.lines) and not errors(), errors())
    k.fail_gcode = False
    k.gcode.clear()
    await c.close()
    check("close: websocket task ends", c.ws_task.done())

    # No ifs_materials (IFS off) and no spoolman_slots object
    sm, k, s, c = await rig()
    sm.spool(1, filament(11, "PETG", "1A1A1A", 250))
    k.links["1"] = 1
    k.has_ifs = False
    await c.component_init()
    await s.event("server:klippy_ready")
    await settle()
    check("no ifs_materials: no write, logged",
          k.gcode == [] and any("has no ifs_materials" in m
                                for _, m in LOG.lines))
    k.has_ifs, k.has_slots = True, False
    await s.event("server:klippy_ready")
    await settle()
    check("no spoolman_slots object: no write, logged",
          k.gcode == [] and any("no spoolman_slots object" in m
                                for _, m in LOG.lines))
    await c.close()

    check("nothing logged above INFO, no traceback", not errors(), errors())


asyncio.run(main())
print("ALL PASS" if ok else "FAILURES")
sys.exit(0 if ok else 1)
