"""Auto-creates a pending_assignment PrintLog the moment a printer's status feed
shows a fresh print has started — called from printer_listener.py once
bambu_status.is_fresh_print_start() detects the transition. Best-effort throughout:
any failure here is logged and skipped, never raised into the caller, since this
runs inside the persistent MQTT connection's own message-handling path and must
never take the whole listener down.
"""
import logging
from io import BytesIO

from django.core.files.base import ContentFile
from django.utils import timezone

from .bambu_ftp import fetch_print_file
from .constants import AMS_SLOT_COLOR_MATCH_THRESHOLD, PRINT_NAME_MAX_LENGTH
from .models import PrintLog, PrintSpool
from .parsers import parse_gcode
from .utils import hex_distance

logger = logging.getLogger(__name__)


def _slot_assigned_spool(slot, assignments):
    """The gcode's slot index reflects whatever filament was selected in the slicer at
    slice time, not necessarily the physical AMS tray the printer actually feeds from —
    Bambu's AMS auto-mapping can reassign trays at print time, especially for single-color
    jobs. So only trust the slot->spool mapping when that spool's own color is a reasonably
    close match to what the gcode reports; otherwise leave it unassigned and let the
    existing material/color ranking on the Spool Assignment screen suggest a default, same
    as it does for any manually-uploaded print."""
    spool = assignments.get(slot.get("ams_slot"))
    if spool is None or not spool.color_hex:
        return None
    if hex_distance(slot["hex"], spool.color_hex) > AMS_SLOT_COLOR_MATCH_THRESHOLD:
        logger.info(
            "Slot %s mapped to %s but its color doesn't match the gcode's reported %s closely enough — leaving unassigned",
            slot.get("ams_slot"), spool, slot["hex"],
        )
        return None
    return spool


def auto_create_print_log(printer, gcode_file, subtask_name):
    """printer: the Printer instance (already loaded, not re-fetched here — callers
    already have it). Returns the new PrintLog, or None if nothing was created."""
    fetched = fetch_print_file(printer, gcode_file)
    if fetched is None:
        return None
    filename, data = fetched

    slots = parse_gcode(BytesIO(data))
    if not slots:
        logger.warning("Printer %s: fetched %s but found no filament data in it", printer.name, filename)
        return None

    assignments = {a.slot: a.spool for a in printer.slot_assignments.select_related("spool")}

    print_log = PrintLog.objects.create(
        name=(subtask_name or filename)[:PRINT_NAME_MAX_LENGTH],
        printed_at=timezone.now(),
        source="gcode",
        source_file=ContentFile(data, name=filename),
        status="pending_assignment",
    )
    for slot in slots:
        PrintSpool.objects.create(
            print_log=print_log,
            grams_used=slot["grams"],
            slicer_hex=slot["hex"],
            slicer_material=slot["material"],
            spool=_slot_assigned_spool(slot, assignments),
        )

    logger.info("Printer %s: auto-created print log #%s (%r), %d slot(s)", printer.name, print_log.pk, print_log.name, len(slots))
    return print_log
