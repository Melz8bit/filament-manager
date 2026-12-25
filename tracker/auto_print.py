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
from .bambu_status import tray_index_label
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
    filename, data, ams_mapping = fetched

    slots = parse_gcode(BytesIO(data))
    if not slots:
        logger.warning("Printer %s: fetched %s but found no filament data in it", printer.name, filename)
        return None

    # Trust the AMS slot -> spool mapping from the Printers tab as ground truth for
    # what's physically loaded, rather than the gcode's own embedded filament color
    # (which reflects what was selected at slice time and can be stale if the loaded
    # spool was swapped afterward without re-slicing).
    with transaction.atomic():
        print_log = PrintLog.objects.create(
            name=(subtask_name or filename)[:PRINT_NAME_MAX_LENGTH],
            printed_at=timezone.now(),
            source="gcode",
            source_file=ContentFile(data, name=filename),
            status="pending_assignment",
            printer=printer,
            auto_logged=True,
        )
        planned = []
        for slot, label in zip(slots, _slot_labels(printer, slots, ams_mapping)):
            ps = PrintSpool.objects.create(
                print_log=print_log,
                grams_used=slot["grams"],
                slicer_hex=slot["hex"],
                slicer_material=slot["material"],
            )
            planned.append((ps, label))
        _settle(print_log, printer, planned)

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
    # A single-filament print may already be split across a primary spool and AMS
    # backup(s) (see _settle) — rows sharing one slicer color/material, in pk order.
    spools_used = list(print_log.spools_used.select_related("spool").order_by("pk"))
    if not spools_used or len({(ps.slicer_hex, ps.slicer_material) for ps in spools_used}) != 1:
        return False
    primary = spools_used[0]
    target = _slot_assignments(print_log.printer).get(tray_label)
    if (target.pk if target else None) == primary.spool_id:
        return False

    with transaction.atomic():
        if print_log.status == "confirmed":
            for ps in spools_used:
                if ps.spool:
                    ps.spool.remaining_g = min(ps.spool.full_weight_g, ps.spool.remaining_g + float(ps.grams_used))
                    ps.spool.save()
        # Collapse any backup split back into one row, then re-plan from the real tray.
        primary.grams_used = sum(float(ps.grams_used) for ps in spools_used)
        primary.save()
        for ps in spools_used[1:]:
            ps.delete()
        _settle(print_log, print_log.printer, [(primary, tray_label)])

    logger.info(
        "Print log #%s (%r): active tray is %s -> spool %s, %s",
        print_log.pk, print_log.name, tray_label, target, print_log.status,
    )
    return True


def _slot_labels(printer, slots, ams_mapping):
    """The physical slot label each parsed filament is fed from, per the printer's own
    job mapping. The slicer's filament number alone doesn't say: a file's filaments
    2,3,4 can be fed from Slots 1,4,2. Without a mapping, a single-filament print
    falls back to its filament number (reconcile_active_tray corrects it at layer 1);
    a multi-filament one gets None throughout, so it waits on the dashboard rather
    than deducting from the wrong spools."""
    if not ams_mapping:
        return [tray_index_label(slots[0]["filament_index"])] if len(slots) == 1 else [None] * len(slots)
    multi_unit = any(t.get("slot", "").startswith("AMS ") for t in printer.ams_trays or [])
    labels = []
    for slot in slots:
        index = slot["filament_index"]
        if len(slots) == 1 and len(ams_mapping) == 1:
            index = 0
        tray = ams_mapping[index] if index < len(ams_mapping) else -1
        labels.append(tray_index_label(tray, multi_unit))
    return labels


def _slot_assignments(printer):
    return {a.slot: a.spool for a in printer.slot_assignments.select_related("spool") if a.spool}


def _same_filament(a, b):
    """What the AMS itself matches on for auto-refill: same material and color. Exact
    hex is right here — the color the printer sees for each slot is the spool's own
    color_hex, written back to it by bambu_commands."""
    return (a.material or "").strip().lower() == (b.material or "").strip().lower() and (
        (a.color_hex or "").strip().lower() == (b.color_hex or "").strip().lower()
    )


def _settle(print_log, printer, planned):
    """planned: [(PrintSpool, slot label)] for a print with nothing currently deducted.

    Each slot draws from the spool the Printers tab maps to that slot; if that spool
    doesn't have enough filament left, the remainder comes from backup spools the way
    the AMS auto-refill does it — other AMS slots on this printer holding the same
    material + color and not already used as another filament's primary in this
    print, in slot order. The primary is run down to empty first; each extra spool
    gets its own PrintSpool row (same slicer color/material) after the primary's.

    If every slot is covered, the print is confirmed and inventory deducted
    (corrections happen afterward via Edit Spools in Print History). Otherwise — an
    unmapped slot, or not enough matching filament loaded — nothing is split or
    deducted: the primary is pre-filled and the print stays pending_assignment so it
    surfaces in the dashboard's Needs Spool Assignment banner instead."""
    assignments = _slot_assignments(printer)
    primary_pks = {assignments[label].pk for _, label in planned if label in assignments}
    backup_pool = [
        spool for label, spool in sorted(assignments.items())
        if label != "External" and spool.pk not in primary_pks
    ]
    available = {}  # spool pk -> grams still unclaimed by earlier slots in this print

    def take(spool, wanted):
        available.setdefault(spool.pk, float(spool.remaining_g))
        got = max(0.0, min(wanted, available[spool.pk]))
        available[spool.pk] -= got
        return got

    allocations = []  # [(ps, [(spool, grams), ...])]
    ready = True
    for ps, label in planned:
        primary = assignments.get(label)
        if primary is None:
            ready = False
            allocations.append((ps, None, []))
            continue
        chain = [primary]
        if label != "External":  # the AMS doesn't fail over from/to the external holder
            chain += [s for s in backup_pool if _same_filament(s, primary)]
        parts, needed = [], float(ps.grams_used)
        for spool in chain:
            got = take(spool, needed)
            if got > 0:
                parts.append((spool, got))
                needed -= got
            if needed <= 1e-6:
                break
        if needed > 1e-6:
            ready = False
        allocations.append((ps, primary, parts or [(primary, 0.0)]))

    if not ready:
        for ps, primary, _ in allocations:
            ps.spool = primary
            ps.save()
        print_log.status = "pending_assignment"
        print_log.save()
        return

    for ps, _, parts in allocations:
        (first_spool, first_grams), *backups = parts
        ps.spool = first_spool
        ps.grams_used = first_grams
        ps.save()
        for spool, grams in backups:
            PrintSpool.objects.create(
                print_log=print_log, spool=spool, grams_used=grams,
                slicer_hex=ps.slicer_hex, slicer_material=ps.slicer_material,
            )
        for spool, grams in parts:
            spool.remaining_g = spool.remaining_g - grams
            spool.save()
    print_log.status = "confirmed"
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

    # Rows sharing one slicer color/material are a primary spool plus AMS backup(s)
    # (see _settle), consumed in pk order: the filament actually printed comes off
    # the primary first, so the unprinted remainder is credited to the backups first.
    groups = {}
    for ps in print_log.spools_used.select_related("spool").order_by("pk"):
        groups.setdefault((ps.slicer_hex, ps.slicer_material), []).append(ps)
    remaining_for = {}
    for key, rows in groups.items():
        fraction = remaining_by_key.get(key)
        if fraction is None:
            fraction = 1 - (failed_layer / total_layers)
        fraction = max(0.0, min(1.0, fraction))
        printed_left = sum(float(ps.grams_used) for ps in rows) * (1 - fraction)
        for ps in rows:
            printed = min(float(ps.grams_used), printed_left)
            printed_left -= printed
            remaining_for[ps.pk] = float(ps.grams_used) - printed

    was_confirmed = print_log.status == "confirmed"
    with transaction.atomic():
        for ps in [ps for rows in groups.values() for ps in rows]:
            grams_used = float(ps.grams_used)
            remaining_grams = remaining_for[ps.pk]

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
