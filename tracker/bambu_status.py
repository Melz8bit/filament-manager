"""Pure parsing of Bambu Lab's local MQTT status payloads — no network I/O here, so
this is unit-testable against a captured real payload. The printer sends partial
delta updates most of the time (only changed fields), so callers are expected to
maintain an accumulated dict across messages (see printer_listener.py) and pass the
merged result in here once a field snapshot is wanted."""


def extract_status_fields(merged):
    """merged: the accumulated {"print": {...}} dict for one printer, built by
    merging every message's keys into a running dict (printer_listener.py does this).
    Returns a flat dict of the fields that map directly onto Printer's status columns."""
    p = merged.get("print", {})
    return {
        "gcode_state": p.get("gcode_state", ""),
        "print_type": p.get("print_type", ""),
        "subtask_name": p.get("subtask_name", ""),
        "current_layer": p.get("layer_num"),
        "total_layers": p.get("total_layer_num"),
        "progress_percent": p.get("mc_percent"),
        "remaining_minutes": p.get("mc_remaining_time"),
        "nozzle_temp": p.get("nozzle_temper"),
        "bed_temp": p.get("bed_temper"),
        "ams_trays": extract_ams_trays(merged),
    }


def extract_ams_trays(merged):
    """Flattens every AMS unit's tray list (plus the external/vt_tray spool holder,
    if present) into a list of {slot, color_hex, material, is_empty} for display —
    includes empty slots (rather than skipping them) so the UI can show exactly
    which physical slot has nothing loaded, not just how many are filled.

    Slot labels are 1-indexed ("Slot 1"..."Slot 4") to match what the printer's own
    screen and Bambu Handy/Studio show — Bambu's API itself is 0-indexed internally."""
    p = merged.get("print", {})
    ams_units = p.get("ams", {}).get("ams", [])
    multi_unit = len(ams_units) > 1
    trays = []

    for unit in ams_units:
        unit_id = unit.get("id", "?")
        for tray in unit.get("tray", []):
            tray_type = tray.get("tray_type", "")
            try:
                slot_num = int(tray.get("id", -1)) + 1
            except (TypeError, ValueError):
                slot_num = tray.get("id", "?")
            label = f"AMS {int(unit_id) + 1} · Slot {slot_num}" if multi_unit else f"Slot {slot_num}"
            trays.append({
                "slot": label,
                "color_hex": _strip_alpha(tray.get("tray_color", "")) if tray_type else "",
                "material": tray_type,
                "is_empty": not bool(tray_type),
            })

    vt_tray = p.get("vt_tray")
    if vt_tray:
        tray_type = vt_tray.get("tray_type", "")
        trays.append({
            "slot": "External",
            "color_hex": _strip_alpha(vt_tray.get("tray_color", "")) if tray_type else "",
            "material": tray_type,
            "is_empty": not bool(tray_type),
        })

    return trays


def _strip_alpha(hex_color):
    """Bambu reports tray color as 8-digit RRGGBBAA; the app's color fields are
    6-digit RRGGBB everywhere else (same truncation parse_3mf/parse_gcode already do)."""
    hex_color = (hex_color or "").strip()
    if len(hex_color) == 8:
        hex_color = hex_color[:6]
    return f"#{hex_color}" if hex_color and not hex_color.startswith("#") else hex_color


EXTERNAL_TRAY_ID = 254
NO_TRAY_ID = 255


def active_tray_label(merged):
    """The Printers-tab slot label ("Slot N", "AMS N · Slot N" or "External") for the
    tray the printer reports as currently feeding the hotend (ams.tray_now), or None
    when nothing is loaded / it isn't reported. tray_now is a global index —
    ams_unit * 4 + tray — with 254 meaning the external spool holder and 255 none
    (confirmed against a real P1S payload). Labels match extract_ams_trays()."""
    p = merged.get("print", {})
    ams = p.get("ams", {})
    try:
        tray_now = int(ams.get("tray_now"))
    except (TypeError, ValueError):
        return None
    return tray_index_label(tray_now, multi_unit=len(ams.get("ams", [])) > 1)


def tray_index_label(index, multi_unit=False):
    """Slot label for a global tray index (see active_tray_label), or None."""
    if index == EXTERNAL_TRAY_ID:
        return "External"
    if index < 0 or index >= NO_TRAY_ID:
        return None
    unit, tray = divmod(index, 4)
    if multi_unit:
        return f"AMS {unit + 1} · Slot {tray + 1}"
    return f"Slot {tray + 1}"


# States that mean "a job is actively underway" — resuming into RUNNING from PAUSE is
# the same job continuing, not a new one starting.
_ACTIVE_STATES = ("RUNNING", "PAUSE")


def is_fresh_print_start(previous_state, new_state):
    """True only when new_state is RUNNING and previous_state was a *confirmed* non
    -active state observed during this connection (not PAUSE, and not None/unknown —
    None means we haven't seen a real prior state yet, e.g. right after the listener
    (re)connects while a print happens to already be running, which must NOT be
    treated as a fresh start or it'd create a duplicate PrintLog for an already
    -in-progress job)."""
    return new_state == "RUNNING" and previous_state not in (None, *_ACTIVE_STATES)


def is_fresh_failure(previous_state, new_state):
    """True only on the RUNNING/PAUSE -> FAILED edge actually observed during this
    connection. A reconnect that finds the printer already sitting in FAILED
    (previous_state None) is skipped — that failure may already have been handled."""
    return new_state == "FAILED" and previous_state in _ACTIVE_STATES
