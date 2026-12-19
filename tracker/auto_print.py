"""Printer-driven print logging, called from printer_listener.py when the status feed
shows a state transition: auto_create_print_log() on a fresh print start,
reconcile_active_tray() once the printer reports which tray is actually feeding, and
auto_fail_print_log() when that print later fails. Best-effort throughout: any
failure here is logged and skipped, never raised into the caller, since this runs
inside the persistent MQTT connection's own message-handling path and must never
take the whole listener down.
"""
import logging
from io import BytesIO

from django.core.files.base import ContentFile
from django.db import transaction
from django.utils import timezone

from .bambu_ftp import fetch_print_file
from .constants import PRINT_NAME_MAX_LENGTH
from .models import PrintLog, PrintSpool
from .parsers import estimate_remaining_by_layer, parse_gcode

logger = logging.getLogger(__name__)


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

    # Trust the AMS slot -> spool mapping from the Printers tab as ground truth for
    # what's physically loaded, rather than the gcode's own embedded filament color
    # (which reflects what was selected at slice time and can be stale if the loaded
    # spool was swapped afterward without re-slicing).
    assignments = _slot_assignments(printer)

    with transaction.atomic():
        print_log = PrintLog.objects.create(
            name=(subtask_name or filename)[:PRINT_NAME_MAX_LENGTH],
            printed_at=timezone.now(),
            source="gcode",
            source_file=ContentFile(data, name=filename),
            status="pending_assignment",
            printer=printer,
        )
        planned = []
        for slot in slots:
            ps = PrintSpool.objects.create(
                print_log=print_log,
                grams_used=slot["grams"],
                slicer_hex=slot["hex"],
                slicer_material=slot["material"],
            )
            planned.append((ps, assignments.get(slot.get("ams_slot"))))
        _settle(print_log, planned)

    logger.info(
        "Printer %s: auto-created print log #%s (%r), %d slot(s), %s",
        printer.name, print_log.pk, print_log.name, len(slots), print_log.status,
    )
    return print_log


def reconcile_active_tray(print_log_id, tray_label):
    """Called once per print, as soon as the printer reports which physical tray is
    actually feeding (see printer_listener.py). For a single-filament print, re-points
    the print at the spool the Printers tab maps to *that* tray — which is how prints
    from the external spool holder get tracked (the sliced file only ever names an AMS
    filament slot, never External), and also corrects the AMS remapping a tray at
    print time. Multi-filament prints are left as-is: one active tray can't say which
    of several filaments it is. Returns True if the print's spool changed."""
    print_log = (
        PrintLog.objects.select_related("printer")
        .filter(pk=print_log_id, status__in=["pending_assignment", "confirmed"])
        .first()
    )
    if print_log is None or print_log.printer is None:
        return False
    spools_used = list(print_log.spools_used.select_related("spool"))
    if len(spools_used) != 1:
        return False
    ps = spools_used[0]
    target = _slot_assignments(print_log.printer).get(tray_label)
    if target is not None and target.pk == ps.spool_id:
        return False

    with transaction.atomic():
        if print_log.status == "confirmed" and ps.spool:
            ps.spool.remaining_g = min(ps.spool.full_weight_g, ps.spool.remaining_g + float(ps.grams_used))
            ps.spool.save()
            print_log.status = "pending_assignment"
        _settle(print_log, [(ps, target)])

    logger.info(
        "Print log #%s (%r): active tray is %s -> spool %s, %s",
        print_log.pk, print_log.name, tray_label, target, print_log.status,
    )
    return True


def _slot_assignments(printer):
    return {a.slot: a.spool for a in printer.slot_assignments.select_related("spool")}


def _settle(print_log, planned):
    """planned: [(PrintSpool, Spool-or-None)] for a print with nothing currently
    deducted. Assigns each spool, then confirms (deducting inventory) when every slot
    has a spool with enough filament left; corrections happen afterward via Edit Spools
    in Print History. Otherwise — an unmapped slot, or a spool that's too low (e.g.
    the AMS will roll over to a backup) — the print stays pending_assignment so it
    surfaces in the dashboard's Needs Spool Assignment banner instead."""
    needed_by_spool = {}
    spools_by_pk = {}
    for ps, spool in planned:
        ps.spool = spool
        ps.save()
        if spool:
            spools_by_pk[spool.pk] = spool
            needed_by_spool[spool.pk] = needed_by_spool.get(spool.pk, 0.0) + float(ps.grams_used)

    ready = all(spool for _, spool in planned) and all(
        needed <= float(spools_by_pk[pk].remaining_g) for pk, needed in needed_by_spool.items()
    )
    if ready:
        for pk, needed in needed_by_spool.items():
            spool = spools_by_pk[pk]
            spool.remaining_g = spool.remaining_g - needed
            spool.save()
        print_log.status = "confirmed"
    else:
        print_log.status = "pending_assignment"
    print_log.save()


def auto_fail_print_log(print_log, failed_layer):
    """Marks a print failed at the layer the printer itself last reported, crediting
    inventory the same way the manual Fail form does. Works whether or not the user
    already confirmed the spool assignment:

    - confirmed: the full grams_used was already deducted, so credit back the unused
      portion (identical to PrintFailedView).
    - pending_assignment: nothing was ever deducted, so deduct only the used portion
      now, using whichever spool is already assigned (unassigned slots are skipped,
      same as confirming with a blank slot).

    Either way grams_returned ends up as "the part not consumed", so the existing
    Undo Failed flow reverses both cases correctly. Returns True if applied."""
    if print_log.status not in ("pending_assignment", "confirmed"):
        return False
    if not print_log.source_file or print_log.source not in ("threemf", "gcode"):
        return False

    print_log.source_file.open("rb")
    try:
        remaining_by_key, total_layers = estimate_remaining_by_layer(
            print_log.source_file, print_log.source, failed_layer
        )
    finally:
        print_log.source_file.close()
    if not total_layers or remaining_by_key is None:
        logger.warning(
            "Print log #%s: can't auto-fail at layer %s (file has %s layers of per-layer data)",
            print_log.pk, failed_layer, total_layers,
        )
        return False

    was_confirmed = print_log.status == "confirmed"
    with transaction.atomic():
        for ps in print_log.spools_used.select_related("spool"):
            fraction = remaining_by_key.get((ps.slicer_hex, ps.slicer_material))
            if fraction is None:
                fraction = 1 - (failed_layer / total_layers)
            grams_used = float(ps.grams_used)
            remaining_grams = max(0.0, min(grams_used, grams_used * fraction))

            if ps.spool:
                if was_confirmed:
                    ps.spool.remaining_g = min(ps.spool.full_weight_g, ps.spool.remaining_g + remaining_grams)
                else:
                    ps.spool.remaining_g = max(0.0, ps.spool.remaining_g - (grams_used - remaining_grams))
                ps.spool.save()
            ps.grams_returned = remaining_grams
            ps.save()

        print_log.status = "failed"
        print_log.failed_at_layer = failed_layer
        print_log.failed_total_layers = total_layers
        print_log.failed_at_percent = round((failed_layer / total_layers) * 100, 1)
        print_log.save()

    logger.info("Print log #%s (%r): auto-marked failed at layer %s/%s", print_log.pk, print_log.name, failed_layer, total_layers)
    return True
