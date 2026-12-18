"""One-off write commands to a Bambu Lab printer's local MQTT API — separate from
printer_listener.py's long-lived read connection, since these are triggered from a
web request/response cycle (a short-lived connect/publish/wait/disconnect), not a
persistent background process.

Requires Developer Mode on the printer in addition to LAN Only Mode — read-only
status doesn't need it, but command/write access does (confirmed empirically against
real hardware; see 2026-12-18 session log). Always best-effort: a push failing here
should never block saving the app's own slot->spool mapping, which is the thing that
actually matters for inventory tracking.
"""
import json
import re
import ssl
import time

import paho.mqtt.client as mqtt

_SLOT_RE_SIMPLE = re.compile(r"^Slot (\d+)$")
_SLOT_RE_MULTI_UNIT = re.compile(r"^AMS (\d+) · Slot (\d+)$")

# Bambu's tray_info_idx is its own internal filament-profile ID — Bambu Studio's AMS
# display reads *this*, not tray_type, to decide what material to show (confirmed:
# a write with tray_type="PETG" but tray_info_idx left at "GFA00" — "Bambu PLA
# Basic" — still showed as PLA in Studio). These are the "Generic X" codes, the
# right family for 3rd-party spools (not genuine Bambu-brand filament), sourced from
# Bambu's filament_id prefix scheme (GFA=PLA, GFB=ABS/ASA, GFG=PETG/PCTG,
# GFN=nylon/PA, GFU=TPU, GFC=PC, GFS=PVA/support) — one confirmed directly (GFA00),
# the rest from the user's own lookup (2026-12-18 session), not independently
# verified against Bambu's full documentation beyond that one data point.
_GENERIC_FILAMENT_IDS = {
    "pla": "GFL99",
    "pla-cf": "GFL98",
    "petg": "GFG99",
    "abs": "GFB99",
    "asa": "GFB98",
    "pc": "GFC99",
    "pa": "GFN99",
    "nylon": "GFN99",
    "pa-cf": "GFN98",
    "tpu": "GFU99",
    "pva": "GFS99",
}


def _tray_info_idx_for_material(material):
    """Returns '' (not a guess) for anything not in the confirmed table above —
    the caller should omit tray_info_idx rather than send a code that might be
    wrong, same reasoning as not hardcoding a single value for everything."""
    return _GENERIC_FILAMENT_IDS.get((material or "").strip().lower(), "")


def _slot_label_to_ids(slot_label):
    """'Slot N' -> (ams_id=0, tray_id=N-1); 'AMS U · Slot N' -> (U-1, N-1).
    Returns None for anything else (e.g. 'External' — the virtual/external spool
    holder isn't an AMS tray and isn't known to accept this same command)."""
    m = _SLOT_RE_SIMPLE.match(slot_label or "")
    if m:
        return 0, int(m.group(1)) - 1
    m = _SLOT_RE_MULTI_UNIT.match(slot_label or "")
    if m:
        return int(m.group(1)) - 1, int(m.group(2)) - 1
    return None


def _to_bambu_color(color_hex):
    """'#RRGGBB' -> 'RRGGBBFF' (Bambu's wire format includes an alpha byte)."""
    h = (color_hex or "").lstrip("#").upper()
    if len(h) == 6:
        return h + "FF"
    return h


def push_filament_setting(printer, slot_label, spool):
    """Push spool's color/material to the printer's AMS slot so Bambu Studio/Handy's
    own display matches what our mapping says is loaded. Returns (ok, detail)."""
    ids = _slot_label_to_ids(slot_label)
    if ids is None:
        return False, f"{slot_label} isn't a writable AMS slot"
    ams_id, tray_id = ids

    result = {}

    def on_connect(client, userdata, flags, reason_code, properties=None):
        ok = reason_code == 0 or (hasattr(reason_code, "is_failure") and not reason_code.is_failure)
        if not ok:
            result["error"] = f"connect failed ({reason_code})"
            return
        client.subscribe(f"device/{printer.serial_number}/report", qos=0)
        command = {
            "print": {
                "sequence_id": "1",
                "command": "ams_filament_setting",
                "ams_id": ams_id,
                "tray_id": tray_id,
                "tray_color": _to_bambu_color(spool.color_hex),
                "tray_type": spool.material,
                "nozzle_temp_min": 190,
                "nozzle_temp_max": 240,
            }
        }
        tray_info_idx = _tray_info_idx_for_material(spool.material)
        if tray_info_idx:
            command["print"]["tray_info_idx"] = tray_info_idx
        client.publish(f"device/{printer.serial_number}/request", json.dumps(command))

    def on_message(client, userdata, msg):
        try:
            payload = json.loads(msg.payload.decode("utf-8", errors="replace"))
        except (ValueError, UnicodeDecodeError):
            return
        if payload.get("print", {}).get("command") == "ams_filament_setting":
            result["response"] = payload["print"]

    client = mqtt.Client(
        mqtt.CallbackAPIVersion.VERSION2,
        client_id=f"filament-tracker-write-{printer.serial_number}",
    )
    client.username_pw_set("bblp", printer.access_code)
    client.tls_set(cert_reqs=ssl.CERT_NONE, tls_version=ssl.PROTOCOL_TLS_CLIENT)
    client.tls_insecure_set(True)
    client.on_connect = on_connect
    client.on_message = on_message

    try:
        client.connect(printer.ip_address, 8883, keepalive=10)
    except OSError as e:
        return False, f"could not connect to printer: {e}"

    client.loop_start()
    deadline = time.time() + 5
    while time.time() < deadline and "response" not in result and "error" not in result:
        time.sleep(0.2)
    client.loop_stop()
    client.disconnect()

    if "error" in result:
        return False, result["error"]
    response = result.get("response")
    if not response:
        return False, "no response from printer (timed out — is Developer Mode on?)"
    if response.get("result") == "success":
        return True, "ok"
    return False, f"printer rejected it (err_code {response.get('err_code')}) — is Developer Mode on?"
