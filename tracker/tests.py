import ftplib
import json
import os
import zipfile
from datetime import datetime, timedelta
from decimal import Decimal
from io import BytesIO
from unittest import mock

from django.contrib.auth.models import User
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import TestCase
from django.urls import reverse
from django.utils import timezone

from .auto_print import auto_create_print_log, auto_fail_print_log, reconcile_active_tray
from .bambu_commands import _slot_label_to_ids, _to_bambu_color, _tray_info_idx_for_material
from .bambu_ftp import _fetch_job_mapping, parse_job_mapping, stem_for_match
from .bambu_status import (
    active_tray_label, extract_ams_trays, extract_status_fields, is_fresh_failure, is_fresh_print_start,
)
from .printer_listener import PrinterConnection
from .models import PrintLog, PrintSpool, Printer, PrinterSlotAssignment, Spool
from .parsers import estimate_remaining_by_layer, parse_gcode
from .utils import rank_spools_by_material_and_color, generate_spool_label_png

FIXTURE_3MF = "uploads/prints/000ratonelectrico.gcode.3mf"


def _make_spool(brand="Test", material="PLA", color_name="Tan", color_hex="#E4BD68", remaining_g=1000, sku=""):
    return Spool.objects.create(
        brand=brand,
        material=material,
        color_name=color_name,
        color_hex=color_hex,
        full_weight_g=1000,
        remaining_g=remaining_g,
        price_paid=Decimal("20.00"),
        purchase_date=timezone.localdate(),
        sku=sku,
    )


class RankSpoolsByMaterialAndColorTests(TestCase):
    def setUp(self):
        self.ht_pla_black = _make_spool(material="HT-PLA", color_name="Black", color_hex="#000000")
        self.pla_black = _make_spool(material="PLA", color_name="Black", color_hex="#050505")
        self.petg_red = _make_spool(material="PETG", color_name="Red", color_hex="#FF0000")

    def test_prefers_exact_material_match(self):
        spools = [self.ht_pla_black, self.pla_black, self.petg_red]
        ranked = rank_spools_by_material_and_color("#000000", "PLA", spools)
        self.assertEqual(ranked[0], self.pla_black)

    def test_material_match_is_case_insensitive(self):
        spools = [self.ht_pla_black, self.pla_black]
        ranked = rank_spools_by_material_and_color("#000000", "pla", spools)
        self.assertEqual(ranked[0], self.pla_black)

    def test_falls_back_to_pla_when_no_material_match(self):
        # Asking for a material nothing has (e.g. "ABS") should prefer PLA spools
        # over a closer-colored non-PLA spool.
        spools = [self.ht_pla_black, self.pla_black, self.petg_red]
        ranked = rank_spools_by_material_and_color("#020202", "ABS", spools)
        self.assertEqual(ranked[0], self.pla_black)

    def test_falls_back_to_all_spools_when_nothing_matches_material_or_pla(self):
        spools = [self.petg_red]
        ranked = rank_spools_by_material_and_color("#FF0000", "ABS", spools)
        self.assertEqual(ranked[0], self.petg_red)


class EstimateRemainingByLayerTests(TestCase):
    def test_remaining_fraction_decreases_monotonically_with_layer(self):
        fractions_over_time = []
        for layer in (1, 50, 200, 400):
            with open(FIXTURE_3MF, "rb") as f:
                remaining, total_layers = estimate_remaining_by_layer(f, "threemf", layer)
            self.assertIsNotNone(remaining)
            self.assertEqual(total_layers, 405)
            fractions_over_time.append(remaining[("#E4BD68", "PLA")])

        for earlier, later in zip(fractions_over_time, fractions_over_time[1:]):
            self.assertGreaterEqual(earlier, later)

    def test_colors_used_only_later_stay_fully_remaining_early_on(self):
        with open(FIXTURE_3MF, "rb") as f:
            remaining, _ = estimate_remaining_by_layer(f, "threemf", 50)
        # The white filament (5.56g total) is a small late-print detail — it should
        # not be credited as "used" this early just because layer 50 has passed.
        self.assertEqual(remaining[("#FFFFFF", "PLA")], 1.0)

    def test_final_layer_leaves_nothing_remaining(self):
        with open(FIXTURE_3MF, "rb") as f:
            remaining, total_layers = estimate_remaining_by_layer(f, "threemf", total_layers := 405)
        for fraction in remaining.values():
            self.assertEqual(fraction, 0.0)

    def test_out_of_range_layer_returns_none_with_total_layers(self):
        with open(FIXTURE_3MF, "rb") as f:
            remaining, total_layers = estimate_remaining_by_layer(f, "threemf", 9999)
        self.assertIsNone(remaining)
        self.assertEqual(total_layers, 405)


class PrintFailedViewTests(TestCase):
    def setUp(self):
        self.user = User.objects.create_user(username="tester", password="pw")
        self.client.force_login(self.user)

        self.tan_spool = _make_spool(color_name="Tan", color_hex="#E4BD68", remaining_g=200)
        self.red_spool = _make_spool(color_name="Red", color_hex="#FF0000", remaining_g=200)
        self.black_spool = _make_spool(color_name="Black", color_hex="#000000", remaining_g=200)
        self.white_spool = _make_spool(color_name="White", color_hex="#FFFFFF", remaining_g=200)

        with open(FIXTURE_3MF, "rb") as f:
            file_bytes = f.read()

        self.print_log = PrintLog.objects.create(
            name="Test print",
            printed_at=timezone.now(),
            source="threemf",
            source_file=SimpleUploadedFile("test.gcode.3mf", file_bytes),
            status="confirmed",
        )
        PrintSpool.objects.create(print_log=self.print_log, spool=self.tan_spool, grams_used=312.26, slicer_hex="#E4BD68", slicer_material="PLA")
        PrintSpool.objects.create(print_log=self.print_log, spool=self.red_spool, grams_used=121.36, slicer_hex="#FF0000", slicer_material="PLA")
        PrintSpool.objects.create(print_log=self.print_log, spool=self.black_spool, grams_used=42.67, slicer_hex="#000000", slicer_material="PLA")
        PrintSpool.objects.create(print_log=self.print_log, spool=self.white_spool, grams_used=5.56, slicer_hex="#FFFFFF", slicer_material="PLA")

    def test_marking_failed_by_layer_returns_unused_filament_per_color(self):
        white_remaining_before = self.white_spool.remaining_g

        response = self.client.post(
            reverse("print-failed", args=[self.print_log.pk]),
            {"failed_layer": "50"},
        )
        self.assertRedirects(response, reverse("print-history"))

        self.print_log.refresh_from_db()
        self.assertEqual(self.print_log.status, "failed")
        self.assertEqual(self.print_log.failed_at_layer, 50)
        self.assertEqual(self.print_log.failed_total_layers, 405)

        self.white_spool.refresh_from_db()
        # White wasn't touched yet at layer 50 — essentially all of it should return.
        self.assertAlmostEqual(self.white_spool.remaining_g, white_remaining_before + 5.56, delta=0.01)

        self.tan_spool.refresh_from_db()
        tan_returned_fraction = (self.tan_spool.remaining_g - 200) / 312.26
        white_returned_fraction = (self.white_spool.remaining_g - white_remaining_before) / 5.56
        # Tan (the print's base/bulk color) is already well underway by layer 50, so a
        # much smaller share of it should come back than the still-untouched white.
        self.assertLess(tan_returned_fraction, white_returned_fraction)

    def test_marking_failed_by_percent_applies_uniformly(self):
        self.client.post(
            reverse("print-failed", args=[self.print_log.pk]),
            {"failed_percent": "50"},
        )
        self.print_log.refresh_from_db()
        self.assertEqual(self.print_log.status, "failed")

        for ps in self.print_log.spools_used.all():
            self.assertAlmostEqual(ps.grams_returned, ps.grams_used * 0.5, delta=0.01)

    def test_invalid_layer_number_does_not_mark_failed(self):
        self.client.post(
            reverse("print-failed", args=[self.print_log.pk]),
            {"failed_layer": "99999"},
        )
        self.print_log.refresh_from_db()
        self.assertEqual(self.print_log.status, "confirmed")

    def test_spool_credit_is_capped_at_full_weight(self):
        self.tan_spool.remaining_g = 999
        self.tan_spool.save()

        self.client.post(
            reverse("print-failed", args=[self.print_log.pk]),
            {"failed_percent": "100"},
        )
        self.tan_spool.refresh_from_db()
        self.assertLessEqual(self.tan_spool.remaining_g, self.tan_spool.full_weight_g)

    def test_print_history_page_renders_failed_print_controls(self):
        response = self.client.get(reverse("print-history"))
        self.assertEqual(response.status_code, 200)
        html = response.content.decode()
        self.assertIn("Cancel / Fail", html)
        self.assertIn(f'action="{reverse("print-failed", args=[self.print_log.pk])}"', html)
        self.assertIn('name="failed_layer"', html)
        self.assertIn('name="failed_percent"', html)

    def test_print_history_page_shows_failure_summary_after_marking_failed(self):
        self.client.post(reverse("print-failed", args=[self.print_log.pk]), {"failed_layer": "50"})
        response = self.client.get(reverse("print-history"))
        html = response.content.decode()
        self.assertIn("Failed", html)
        self.assertIn("Layer 50 of 405", html)
        # A failed print shouldn't still offer the Cancel/Fail button.
        self.assertNotIn(f'action="{reverse("print-failed", args=[self.print_log.pk])}"', html)


class PrintUnfailViewTests(TestCase):
    """Undo Failed must be the exact inverse of marking a print failed — restores
    status, zeroes grams_returned, and pulls the credited grams back out of inventory."""

    def setUp(self):
        self.user = User.objects.create_user(username="tester4", password="pw")
        self.client.force_login(self.user)

        self.red_spool = _make_spool(color_name="Red", color_hex="#FF0000", remaining_g=200)
        self.white_spool = _make_spool(color_name="White", color_hex="#FFFFFF", remaining_g=200)

        self.print_log = PrintLog.objects.create(
            name="Wrongly failed print",
            printed_at=timezone.now(),
            source="gcode",
            status="confirmed",
        )
        self.red_ps = PrintSpool.objects.create(print_log=self.print_log, spool=self.red_spool, grams_used=50, slicer_hex="#FF0000", slicer_material="PLA")
        self.white_ps = PrintSpool.objects.create(print_log=self.print_log, spool=self.white_spool, grams_used=30, slicer_hex="#FFFFFF", slicer_material="PLA")

    def test_undo_restores_status_and_reverses_credit(self):
        self.client.post(reverse("print-failed", args=[self.print_log.pk]), {"failed_percent": "50"})
        self.red_spool.refresh_from_db()
        self.white_spool.refresh_from_db()
        red_after_fail = self.red_spool.remaining_g
        white_after_fail = self.white_spool.remaining_g
        # Sanity check the fail actually credited something before testing the undo.
        self.assertGreater(red_after_fail, 200)
        self.assertGreater(white_after_fail, 200)

        response = self.client.post(reverse("print-unfail", args=[self.print_log.pk]))
        self.assertRedirects(response, reverse("print-history"))

        self.print_log.refresh_from_db()
        self.assertEqual(self.print_log.status, "confirmed")
        self.assertIsNone(self.print_log.failed_at_layer)
        self.assertIsNone(self.print_log.failed_total_layers)
        self.assertIsNone(self.print_log.failed_at_percent)

        self.red_ps.refresh_from_db()
        self.white_ps.refresh_from_db()
        self.assertEqual(self.red_ps.grams_returned, 0)
        self.assertEqual(self.white_ps.grams_returned, 0)

        self.red_spool.refresh_from_db()
        self.white_spool.refresh_from_db()
        self.assertAlmostEqual(self.red_spool.remaining_g, 200, delta=0.01)
        self.assertAlmostEqual(self.white_spool.remaining_g, 200, delta=0.01)

    def test_undo_only_works_on_a_failed_print(self):
        response = self.client.post(reverse("print-unfail", args=[self.print_log.pk]))
        self.assertEqual(response.status_code, 404)
        self.print_log.refresh_from_db()
        self.assertEqual(self.print_log.status, "confirmed")

    def test_undo_button_appears_only_on_failed_prints(self):
        response = self.client.get(reverse("print-history"))
        html = response.content.decode()
        self.assertNotIn(f'action="{reverse("print-unfail", args=[self.print_log.pk])}"', html)

        self.client.post(reverse("print-failed", args=[self.print_log.pk]), {"failed_percent": "50"})
        response = self.client.get(reverse("print-history"))
        html = response.content.decode()
        self.assertIn(f'action="{reverse("print-unfail", args=[self.print_log.pk])}"', html)
        self.assertIn("Undo Failed", html)


class SpoolAssignmentDefaultSelectionTests(TestCase):
    """Confirms the material-aware ranking actually reaches the rendered dropdown
    selection on the real spool-assignment page, not just the utility function."""

    def setUp(self):
        self.user = User.objects.create_user(username="tester2", password="pw")
        self.client.force_login(self.user)

        # A closer-alphabetically HT-PLA black spool that should NOT win over plain
        # PLA black just because it's a nearer color match / earlier in the list.
        self.ht_pla_black = _make_spool(brand="AAA", material="HT-PLA", color_name="Black", color_hex="#0a0a0a")
        self.pla_black = _make_spool(brand="ZZZ", material="PLA", color_name="Black", color_hex="#000000")

        self.print_log = PrintLog.objects.create(
            name="Black PLA test",
            printed_at=timezone.now(),
            source="gcode",
            status="pending_assignment",
        )
        PrintSpool.objects.create(
            print_log=self.print_log,
            grams_used=50,
            slicer_hex="#000000",
            slicer_material="PLA",
        )

    def test_default_selection_prefers_matching_material_over_closer_color(self):
        response = self.client.get(reverse("spool-assignment", args=[self.print_log.pk]))
        self.assertEqual(response.status_code, 200)
        html = response.content.decode()

        pla_option = f'<option value="{self.pla_black.pk}"'
        ht_pla_option_idx = html.find(f'<option value="{self.ht_pla_black.pk}"')
        pla_option_idx = html.find(pla_option)
        selected_idx = html.find("selected", pla_option_idx)
        # The PLA (not HT-PLA) black spool's <option> should carry `selected`.
        self.assertNotEqual(pla_option_idx, -1)
        self.assertNotEqual(ht_pla_option_idx, -1)
        self.assertTrue(0 < selected_idx - pla_option_idx < 200)


class SpoolAssignmentInsufficientFilamentTests(TestCase):
    """A spool assignment must never drive a spool's remaining_g negative — confirming
    that requires either rejecting the submission or routing the shortfall through a
    continuation spool. Covers both the server-side guard and the up-front warning."""

    def setUp(self):
        self.user = User.objects.create_user(username="tester3", password="pw")
        self.client.force_login(self.user)

        self.low_black = _make_spool(brand="SUNLU", material="PLA", color_name="Black", color_hex="#000000", remaining_g=26)
        self.backup_black = _make_spool(brand="Generic", material="PLA", color_name="Black", color_hex="#010101", remaining_g=500)

        self.print_log = PrintLog.objects.create(
            name="Insufficient filament test",
            printed_at=timezone.now(),
            source="gcode",
            status="pending_assignment",
        )
        self.ps = PrintSpool.objects.create(
            print_log=self.print_log,
            grams_used=71.2,
            slicer_hex="#000000",
            slicer_material="PLA",
        )

    def test_assignment_page_flags_insufficient_default_selection(self):
        response = self.client.get(reverse("spool-assignment", args=[self.print_log.pk]))
        html = response.content.decode()
        # Both the badge and the JS helper's boilerplate text are always present in the
        # DOM/script regardless of state (visibility is CSS-class-driven) — assert on
        # the pk-scoped, data-driven markup instead so this can't pass by accident.
        self.assertIn(f'id="cont-{self.ps.pk}" class="mt-3 rounded-md', html)
        self.assertIn(f'id="insufficient-badge-{self.ps.pk}"\n                      class="inline-flex', html)
        self.assertIn("26.0g left on this spool", html)

    def test_sufficient_spool_is_not_flagged(self):
        self.low_black.remaining_g = 200
        self.low_black.save()
        response = self.client.get(reverse("spool-assignment", args=[self.print_log.pk]))
        html = response.content.decode()
        self.assertIn(f'id="cont-{self.ps.pk}" class="hidden mt-3 rounded-md', html)
        self.assertIn(f'id="insufficient-badge-{self.ps.pk}"\n                      class="hidden inline-flex', html)
        self.assertIn(f'<span id="cont-warn-{self.ps.pk}"></span>', html)

    def test_submitting_an_insufficient_spool_alone_is_rejected(self):
        response = self.client.post(
            reverse("spool-assignment", args=[self.print_log.pk]),
            {f"spool_{self.ps.pk}": self.low_black.pk},
        )
        self.assertEqual(response.status_code, 400)

        self.print_log.refresh_from_db()
        self.low_black.refresh_from_db()
        self.assertEqual(self.print_log.status, "pending_assignment")
        self.assertEqual(self.low_black.remaining_g, 26)  # untouched, not floored to 0

    def test_submitting_with_an_insufficient_continuation_spool_is_rejected(self):
        tiny_backup = _make_spool(brand="Tiny", material="PLA", color_name="Black", color_hex="#020202", remaining_g=5)
        response = self.client.post(
            reverse("spool-assignment", args=[self.print_log.pk]),
            {
                f"spool_{self.ps.pk}": self.low_black.pk,
                f"continuation_spool_{self.ps.pk}": tiny_backup.pk,
            },
        )
        self.assertEqual(response.status_code, 400)

        self.print_log.refresh_from_db()
        self.low_black.refresh_from_db()
        tiny_backup.refresh_from_db()
        self.assertEqual(self.print_log.status, "pending_assignment")
        self.assertEqual(self.low_black.remaining_g, 26)
        self.assertEqual(tiny_backup.remaining_g, 5)

    def test_submitting_with_a_sufficient_continuation_spool_succeeds(self):
        response = self.client.post(
            reverse("spool-assignment", args=[self.print_log.pk]),
            {
                f"spool_{self.ps.pk}": self.low_black.pk,
                f"continuation_spool_{self.ps.pk}": self.backup_black.pk,
            },
        )
        self.assertRedirects(response, reverse("print-history"))

        self.print_log.refresh_from_db()
        self.low_black.refresh_from_db()
        self.backup_black.refresh_from_db()
        self.assertEqual(self.print_log.status, "confirmed")
        self.assertEqual(self.low_black.remaining_g, 0)
        self.assertAlmostEqual(self.backup_black.remaining_g, 500 - (71.2 - 26), delta=0.01)

    def test_submitting_a_spool_with_exactly_enough_succeeds(self):
        self.low_black.remaining_g = 71.2
        self.low_black.save()
        response = self.client.post(
            reverse("spool-assignment", args=[self.print_log.pk]),
            {f"spool_{self.ps.pk}": self.low_black.pk},
        )
        self.assertRedirects(response, reverse("print-history"))
        self.low_black.refresh_from_db()
        self.assertEqual(self.low_black.remaining_g, 0)


class SpoolLabelTests(TestCase):
    """Every spool should be able to get a unique, downloadable QR+SKU label — and the
    spool-selection dropdowns should show the SKU so identical-looking spools can be
    told apart."""

    def setUp(self):
        self.user = User.objects.create_user(username="tester5", password="pw")
        self.client.force_login(self.user)
        self.labelled = _make_spool(brand="SUNLU", color_name="Black", sku="FT-ABC123")
        self.unlabelled = _make_spool(brand="SUNLU", color_name="Red", sku="")

    def test_generate_spool_label_png_returns_valid_image(self):
        png_bytes = generate_spool_label_png(self.labelled)
        self.assertTrue(png_bytes.startswith(b"\x89PNG"))

    def test_label_view_returns_png_for_labelled_spool(self):
        response = self.client.get(reverse("spool-label", args=[self.labelled.pk]))
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response["Content-Type"], "image/png")

    def test_label_view_download_sets_content_disposition(self):
        response = self.client.get(reverse("spool-label", args=[self.labelled.pk]) + "?download=1")
        self.assertIn("attachment", response["Content-Disposition"])
        self.assertIn(self.labelled.sku, response["Content-Disposition"])

    def test_label_view_404s_for_spool_without_sku(self):
        response = self.client.get(reverse("spool-label", args=[self.unlabelled.pk]))
        self.assertEqual(response.status_code, 404)

    def test_labels_list_page_flags_spools_missing_an_sku(self):
        response = self.client.get(reverse("spool-labels"))
        self.assertEqual(response.status_code, 200)
        html = response.content.decode()
        self.assertIn("still need", html)
        self.assertIn(f'href="{reverse("spool-edit", args=[self.unlabelled.pk])}"', html)

    def test_edit_form_shows_sku_section_and_saved_label(self):
        """The SKU/Generate/Scan section used to be Add-only — confirm it now also
        renders on Edit, including a download link for an already-saved SKU."""
        response = self.client.get(reverse("spool-edit", args=[self.labelled.pk]))
        html = response.content.decode()
        self.assertIn("id_sku", html)
        self.assertIn('id="gen-sku-btn"', html)
        self.assertIn(reverse("spool-label", args=[self.labelled.pk]), html)

    def test_spool_assignment_dropdown_shows_sku(self):
        print_log = PrintLog.objects.create(
            name="SKU dropdown test",
            printed_at=timezone.now(),
            source="gcode",
            status="pending_assignment",
        )
        PrintSpool.objects.create(print_log=print_log, grams_used=10, slicer_hex="#000000", slicer_material="PLA")
        response = self.client.get(reverse("spool-assignment", args=[print_log.pk]))
        html = response.content.decode()
        self.assertIn(f"[{self.labelled.sku}]", html)


class PrintCancelViewTests(TestCase):
    """Cancel is the 'nothing was ever printed' case — unlike a partial Fail, every
    assigned spool gets its full amount credited back. It should be reversible by the
    same Undo Failed/Cancel flow."""

    def setUp(self):
        self.user = User.objects.create_user(username="tester6", password="pw")
        self.client.force_login(self.user)
        self.spool = _make_spool(color_name="Black", remaining_g=150)  # 50g already deducted at confirm
        self.print_log = PrintLog.objects.create(
            name="Cancel test",
            printed_at=timezone.now(),
            source="gcode",
            status="confirmed",
        )
        self.ps = PrintSpool.objects.create(
            print_log=self.print_log, spool=self.spool, grams_used=50,
            slicer_hex="#000000", slicer_material="PLA",
        )

    def test_cancel_credits_full_amount_back_and_sets_cancelled(self):
        response = self.client.post(reverse("print-cancel", args=[self.print_log.pk]))
        self.assertRedirects(response, reverse("print-history"))

        self.print_log.refresh_from_db()
        self.assertEqual(self.print_log.status, "cancelled")

        self.ps.refresh_from_db()
        self.assertEqual(self.ps.grams_returned, 50)

        self.spool.refresh_from_db()
        self.assertEqual(self.spool.remaining_g, 200)

    def test_cancel_only_works_on_confirmed_print(self):
        self.print_log.status = "failed"
        self.print_log.save()
        response = self.client.post(reverse("print-cancel", args=[self.print_log.pk]))
        self.assertEqual(response.status_code, 404)

    def test_undo_restores_a_cancelled_print_too(self):
        self.client.post(reverse("print-cancel", args=[self.print_log.pk]))
        response = self.client.post(reverse("print-unfail", args=[self.print_log.pk]))
        self.assertRedirects(response, reverse("print-history"))

        self.print_log.refresh_from_db()
        self.assertEqual(self.print_log.status, "confirmed")
        self.ps.refresh_from_db()
        self.assertEqual(self.ps.grams_returned, 0)
        self.spool.refresh_from_db()
        self.assertEqual(self.spool.remaining_g, 150)

    def test_print_history_shows_cancelled_badge_and_undo_cancel(self):
        self.client.post(reverse("print-cancel", args=[self.print_log.pk]))
        response = self.client.get(reverse("print-history"))
        html = response.content.decode()
        self.assertIn("Cancelled", html)
        self.assertIn("Undo Cancel", html)
        self.assertIn(f'action="{reverse("print-unfail", args=[self.print_log.pk])}"', html)

    def test_cancel_fail_button_present_on_confirmed_print(self):
        response = self.client.get(reverse("print-history"))
        html = response.content.decode()
        self.assertIn(f'action="{reverse("print-cancel", args=[self.print_log.pk])}"', html)
        self.assertIn("Cancel / Fail", html)


class PrintSpoolEditViewTests(TestCase):
    """Lets a print's recorded spool be corrected after confirmation — e.g. the
    printer-driven auto-create trusted the wrong AMS slot mapping. Must reconcile
    inventory on both the old and new spool, not just overwrite the FK."""

    def setUp(self):
        self.user = User.objects.create_user(username="tester13", password="pw")
        self.client.force_login(self.user)
        self.old_spool = _make_spool(brand="SUNLU", color_name="Black", remaining_g=100)
        self.new_spool = _make_spool(brand="SUNLU", color_name="White", remaining_g=200)
        self.print_log = PrintLog.objects.create(
            name="Edit test", printed_at=timezone.now(), source="gcode", status="confirmed",
        )
        self.ps = PrintSpool.objects.create(
            print_log=self.print_log, spool=self.old_spool, grams_used=50,
            slicer_hex="#FFFFFF", slicer_material="PLA",
        )

    def test_switching_spool_reconciles_both_sides_of_inventory(self):
        response = self.client.post(reverse("print-spool-edit", args=[self.ps.pk]), {"spool": self.new_spool.pk})
        self.assertRedirects(response, reverse("print-history"))

        self.ps.refresh_from_db()
        self.assertEqual(self.ps.spool_id, self.new_spool.pk)

        self.old_spool.refresh_from_db()
        self.assertEqual(self.old_spool.remaining_g, 150)  # 50g credited back

        self.new_spool.refresh_from_db()
        self.assertEqual(self.new_spool.remaining_g, 150)  # 50g deducted

    def test_clearing_the_spool_credits_the_old_one_and_leaves_it_unassigned(self):
        response = self.client.post(reverse("print-spool-edit", args=[self.ps.pk]), {"spool": ""})
        self.assertRedirects(response, reverse("print-history"))

        self.ps.refresh_from_db()
        self.assertIsNone(self.ps.spool_id)
        self.old_spool.refresh_from_db()
        self.assertEqual(self.old_spool.remaining_g, 150)

    def test_rejects_a_new_spool_with_insufficient_remaining_filament(self):
        self.new_spool.remaining_g = 10
        self.new_spool.save()
        response = self.client.post(reverse("print-spool-edit", args=[self.ps.pk]), {"spool": self.new_spool.pk})
        self.assertRedirects(response, reverse("print-history"))

        self.ps.refresh_from_db()
        self.assertEqual(self.ps.spool_id, self.old_spool.pk)  # unchanged
        self.old_spool.refresh_from_db()
        self.assertEqual(self.old_spool.remaining_g, 100)  # untouched

    def test_only_the_unreturned_portion_is_moved_when_a_print_already_failed_partially(self):
        """After a partial Fail, only grams_used - grams_returned was actually ever
        deducted — that's the amount that should move, not the full grams_used."""
        self.ps.grams_returned = 20
        self.ps.save()
        self.client.post(reverse("print-spool-edit", args=[self.ps.pk]), {"spool": self.new_spool.pk})

        self.old_spool.refresh_from_db()
        self.assertEqual(self.old_spool.remaining_g, 130)  # only 30g credited back
        self.new_spool.refresh_from_db()
        self.assertEqual(self.new_spool.remaining_g, 170)  # only 30g deducted

    def test_edit_spools_button_and_form_present_in_history(self):
        response = self.client.get(reverse("print-history"))
        html = response.content.decode()
        self.assertIn("Edit Spools", html)
        self.assertIn(f'action="{reverse("print-spool-edit", args=[self.ps.pk])}"', html)

    def test_pending_assignment_prints_cannot_be_edited_this_way(self):
        pending = PrintLog.objects.create(name="Pending", printed_at=timezone.now(), source="gcode", status="pending_assignment")
        ps = PrintSpool.objects.create(print_log=pending, grams_used=10, slicer_hex="#000000", slicer_material="PLA")
        response = self.client.post(reverse("print-spool-edit", args=[ps.pk]), {"spool": ""})
        self.assertEqual(response.status_code, 404)


class PrintDuplicateViewTests(TestCase):
    """Duplicate should copy the source file and each slot's color/material/grams into
    a fresh pending_assignment print, pre-selecting the previously-used spool as the
    assignment screen's default, without touching the original print or any inventory."""

    def setUp(self):
        self.user = User.objects.create_user(username="tester7", password="pw")
        self.client.force_login(self.user)
        self.spool = _make_spool(color_name="Black", remaining_g=200)
        self.print_log = PrintLog.objects.create(
            name="Original print",
            printed_at=timezone.now(),
            source="gcode",
            source_file=SimpleUploadedFile("test.gcode", b"; fake gcode content"),
            status="confirmed",
        )
        self.ps = PrintSpool.objects.create(
            print_log=self.print_log, spool=self.spool, grams_used=42.5,
            slicer_hex="#000000", slicer_material="PLA",
        )

    def _get_duplicate(self):
        return PrintLog.objects.exclude(pk=self.print_log.pk).latest("pk")

    def test_duplicate_creates_new_pending_print_with_copied_slots(self):
        response = self.client.post(reverse("print-duplicate", args=[self.print_log.pk]))

        new_print = self._get_duplicate()
        self.assertRedirects(response, reverse("spool-assignment", args=[new_print.pk]))

        self.assertEqual(new_print.name, "Original print")
        self.assertEqual(new_print.status, "pending_assignment")
        self.assertEqual(new_print.source, "gcode")
        self.assertTrue(new_print.source_file)
        self.assertNotEqual(new_print.source_file.name, self.print_log.source_file.name)

        new_slots = list(new_print.spools_used.all())
        self.assertEqual(len(new_slots), 1)
        new_ps = new_slots[0]
        self.assertEqual(new_ps.grams_used, 42.5)
        self.assertEqual(new_ps.slicer_hex, "#000000")
        self.assertEqual(new_ps.slicer_material, "PLA")
        self.assertEqual(new_ps.spool_id, self.spool.pk)

        self.print_log.refresh_from_db()
        self.assertEqual(self.print_log.status, "confirmed")

    def test_duplicate_does_not_affect_original_spool_or_grams(self):
        self.client.post(reverse("print-duplicate", args=[self.print_log.pk]))
        self.spool.refresh_from_db()
        self.assertEqual(self.spool.remaining_g, 200)

    def test_duplicate_preselects_previously_used_spool_on_assignment_screen(self):
        self.client.post(reverse("print-duplicate", args=[self.print_log.pk]))
        new_print = self._get_duplicate()
        html = self.client.get(reverse("spool-assignment", args=[new_print.pk])).content.decode()

        option_idx = html.find(f'value="{self.spool.pk}"')
        self.assertNotEqual(option_idx, -1)
        selected_idx = html.find("selected", option_idx)
        self.assertTrue(0 < selected_idx - option_idx < 200)

    def test_duplicate_button_present_in_history(self):
        response = self.client.get(reverse("print-history"))
        html = response.content.decode()
        self.assertIn(f'action="{reverse("print-duplicate", args=[self.print_log.pk])}"', html)

    def test_duplicate_succeeds_even_if_source_file_is_missing_from_disk(self):
        """Regression: a print whose source_file is reachable in the DB but missing on
        this machine (e.g. local dev pointed at a print only ever uploaded through the
        deployed site, which has its own separate uploads volume) used to crash
        Duplicate with an unhandled FileNotFoundError. It should degrade gracefully —
        duplicate everything else, just skip the file."""
        os.remove(self.print_log.source_file.path)
        try:
            response = self.client.post(reverse("print-duplicate", args=[self.print_log.pk]))
            new_print = self._get_duplicate()
            self.assertRedirects(response, reverse("spool-assignment", args=[new_print.pk]))
            self.assertFalse(new_print.source_file)
            self.assertEqual(new_print.spools_used.count(), 1)
        finally:
            try:
                new_print.source_file.delete(save=False)
            except Exception:
                pass


class SpoolMarkEmptyViewTests(TestCase):
    """Mark Empty zeroes out remaining_g without deleting the spool — the roll's
    purchase history, SKU and cost data should all still be there afterward."""

    def setUp(self):
        self.user = User.objects.create_user(username="tester9", password="pw")
        self.client.force_login(self.user)
        self.spool = _make_spool(brand="SUNLU", color_name="Black", remaining_g=250, sku="FT-TEST01")

    def test_mark_empty_zeroes_remaining_g_but_keeps_the_spool(self):
        response = self.client.post(reverse("spool-mark-empty", args=[self.spool.pk]), HTTP_HX_REQUEST="true")
        self.assertEqual(response.status_code, 200)

        self.spool.refresh_from_db()
        self.assertEqual(self.spool.remaining_g, 0)
        self.assertEqual(self.spool.sku, "FT-TEST01")
        self.assertEqual(self.spool.brand, "SUNLU")
        self.assertTrue(Spool.objects.filter(pk=self.spool.pk).exists())

    def test_mark_empty_response_is_the_updated_card(self):
        response = self.client.post(reverse("spool-mark-empty", args=[self.spool.pk]), HTTP_HX_REQUEST="true")
        html = response.content.decode()
        self.assertIn("0g left", html)

    def test_mark_empty_without_htmx_redirects_to_inventory(self):
        response = self.client.post(reverse("spool-mark-empty", args=[self.spool.pk]))
        self.assertRedirects(response, reverse("spool-list"))
        self.spool.refresh_from_db()
        self.assertEqual(self.spool.remaining_g, 0)

    def test_mark_empty_button_hidden_once_already_empty(self):
        self.spool.remaining_g = 0
        self.spool.save()
        response = self.client.get(reverse("spool-list"))
        html = response.content.decode()
        self.assertNotIn(f'action="{reverse("spool-mark-empty", args=[self.spool.pk])}"', html)
        self.assertNotIn(f'hx-post="{reverse("spool-mark-empty", args=[self.spool.pk])}"', html)

    def test_mark_empty_button_present_while_spool_has_filament(self):
        response = self.client.get(reverse("spool-list"))
        html = response.content.decode()
        self.assertIn(f'hx-post="{reverse("spool-mark-empty", args=[self.spool.pk])}"', html)


# A trimmed-but-real shape of a Bambu Lab printer's merged local-MQTT status —
# captured live from a P1S via a 'pushall' request (see 2026-12-18 session log).
# Field names/nesting here are verified, not guessed.
REAL_PUSHALL_PAYLOAD = {
    "print": {
        "nozzle_temper": 28.4375,
        "bed_temper": 25.40625,
        "mc_percent": 57,
        "gcode_state": "RUNNING",
        "print_type": "local",
        "subtask_name": "MagicalAthlete-Insert-Split_Trophies",
        "layer_num": 65,
        "total_layer_num": 115,
        "ams": {
            "ams": [
                {
                    "id": "0",
                    "tray": [
                        {"id": "0", "tray_type": "PLA", "tray_color": "000000FF"},
                        {"id": "1", "tray_type": "PLA", "tray_color": "F4EE2AFF"},
                        {"id": "2", "tray_type": ""},  # empty slot
                        {"id": "3", "tray_type": "PLA", "tray_color": "F4A925FF"},
                    ],
                }
            ],
        },
        "vt_tray": {"tray_type": "PLA", "tray_color": "FFFFFFFF"},
    }
}


class BambuStatusParsingTests(TestCase):
    """extract_status_fields/extract_ams_trays are pure functions (no network I/O),
    tested against a verified-real payload shape rather than a guessed one."""

    def test_extract_status_fields(self):
        fields = extract_status_fields(REAL_PUSHALL_PAYLOAD)
        self.assertEqual(fields["gcode_state"], "RUNNING")
        self.assertEqual(fields["subtask_name"], "MagicalAthlete-Insert-Split_Trophies")
        self.assertEqual(fields["current_layer"], 65)
        self.assertEqual(fields["total_layers"], 115)
        self.assertEqual(fields["progress_percent"], 57)
        self.assertEqual(fields["nozzle_temp"], 28.4375)
        self.assertEqual(fields["bed_temp"], 25.40625)

    def test_extract_ams_trays_shows_empty_slots_explicitly_and_strips_alpha(self):
        trays = extract_ams_trays(REAL_PUSHALL_PAYLOAD)
        # 4 AMS slots (one empty) + 1 external (vt_tray) = 5 — empty slots are shown,
        # not silently dropped, so the UI can say exactly which slot has nothing in it.
        self.assertEqual(len(trays), 5)

        by_slot = {t["slot"]: t for t in trays}
        self.assertFalse(by_slot["Slot 1"]["is_empty"])
        self.assertEqual(by_slot["Slot 1"]["color_hex"], "#000000")  # alpha channel (FF) stripped
        self.assertTrue(by_slot["Slot 3"]["is_empty"])
        self.assertEqual(by_slot["Slot 3"]["material"], "")
        self.assertEqual(by_slot["Slot 3"]["color_hex"], "")
        self.assertFalse(by_slot["External"]["is_empty"])
        self.assertEqual(by_slot["External"]["color_hex"], "#FFFFFF")

    def test_extract_ams_trays_slot_numbers_are_1_indexed(self):
        # Bambu's API is 0-indexed internally (tray id "0".."3"); the UI should match
        # what the printer's own screen / Bambu Handy shows, which is 1-indexed.
        trays = extract_ams_trays(REAL_PUSHALL_PAYLOAD)
        slot_labels = {t["slot"] for t in trays}
        self.assertIn("Slot 1", slot_labels)
        self.assertIn("Slot 4", slot_labels)
        self.assertNotIn("Slot 0", slot_labels)

    def test_extract_status_fields_handles_missing_ams_gracefully(self):
        fields = extract_status_fields({"print": {"gcode_state": "IDLE"}})
        self.assertEqual(fields["gcode_state"], "IDLE")
        self.assertEqual(fields["ams_trays"], [])
        self.assertIsNone(fields["current_layer"])
        self.assertIsNone(fields["remaining_minutes"])

    def test_extract_status_fields_reads_remaining_minutes(self):
        fields = extract_status_fields({"print": {"gcode_state": "RUNNING", "mc_remaining_time": 83}})
        self.assertEqual(fields["remaining_minutes"], 83)


class PrinterViewsTests(TestCase):
    """CRUD + status display for the Printer model — not the live MQTT connection
    itself, which isn't something an automated test suite can exercise."""

    def setUp(self):
        self.user = User.objects.create_user(username="tester10", password="pw")
        self.client.force_login(self.user)
        self.printer = Printer.objects.create(
            name="P1S",
            ip_address="192.168.1.200",
            access_code="test-access-code",
            serial_number="TEST-SERIAL-P1S",
            is_connected=True,
            gcode_state="RUNNING",
            subtask_name="Test Print",
            current_layer=65,
            total_layers=115,
            progress_percent=57,
        )

    def test_printer_list_shows_live_status(self):
        response = self.client.get(reverse("printer-list"))
        self.assertEqual(response.status_code, 200)
        html = response.content.decode()
        self.assertIn("P1S", html)
        self.assertIn("Test Print", html)
        self.assertIn("Layer 65 of 115", html)

    def test_printer_status_partial_reflects_db_without_full_page_reload(self):
        response = self.client.get(reverse("printer-status-partial"))
        html = response.content.decode()
        self.assertIn("P1S", html)
        # Partial should not re-render the page chrome
        self.assertNotIn("<nav", html)

    def test_add_printer(self):
        response = self.client.post(reverse("printer-add"), {
            "name": "A1 Mini",
            "ip_address": "192.168.1.201",
            "access_code": "test-access-code-2",
            "serial_number": "TEST-SERIAL-A1MINI",
            "is_active": "on",
        })
        self.assertRedirects(response, reverse("printer-list"))
        self.assertTrue(Printer.objects.filter(serial_number="TEST-SERIAL-A1MINI").exists())

    def test_delete_printer(self):
        response = self.client.post(reverse("printer-delete", args=[self.printer.pk]))
        self.assertRedirects(response, reverse("printer-list"))
        self.assertFalse(Printer.objects.filter(pk=self.printer.pk).exists())

    def test_active_print_shows_time_left_and_finish_time(self):
        self.printer.remaining_minutes = 83
        self.printer.last_seen_at = timezone.make_aware(datetime(2026, 12, 25, 13, 0))
        self.printer.save()
        html = self.client.get(reverse("printer-status-partial")).content.decode()
        self.assertIn("1h 23m left", html)
        self.assertIn("done around 2:23 PM", html)

    def test_time_left_under_an_hour_shows_minutes_only(self):
        self.printer.remaining_minutes = 45
        self.assertEqual(self.printer.remaining_display, "45m")

    def test_idle_printer_hides_time_left(self):
        self.printer.gcode_state = "FINISH"
        self.printer.remaining_minutes = 0
        self.printer.save()
        html = self.client.get(reverse("printer-status-partial")).content.decode()
        self.assertNotIn(" left</span>", html)

    def test_offline_printer_shows_offline_badge(self):
        self.printer.is_connected = False
        self.printer.save()
        response = self.client.get(reverse("printer-list"))
        html = response.content.decode()
        self.assertIn("Offline", html)


class PrinterSlotAssignmentTests(TestCase):
    """The printer's own feed only reports color/material per slot — telling the app
    which actual Spool is loaded is a separate, user-set mapping."""

    def setUp(self):
        self.user = User.objects.create_user(username="tester11", password="pw")
        self.client.force_login(self.user)
        self.spool = _make_spool(brand="SUNLU", color_name="Black", sku="FT-SLOT01")
        self.printer = Printer.objects.create(
            name="P1S",
            ip_address="192.168.1.202",
            access_code="test-access-code-3",
            serial_number="TEST-SERIAL-SLOTS",
            is_connected=True,
            ams_trays=[
                {"slot": "Slot 1", "material": "PLA", "color_hex": "#000000", "is_empty": False},
                {"slot": "Slot 2", "material": "", "color_hex": "", "is_empty": True},
                {"slot": "External", "material": "PLA", "color_hex": "#FFFFFF", "is_empty": False},
            ],
        )

    def test_slots_page_lists_slots_from_current_tray_data(self):
        response = self.client.get(reverse("printer-slots", args=[self.printer.pk]))
        self.assertEqual(response.status_code, 200)
        html = response.content.decode()
        self.assertIn("Slot 1", html)
        self.assertIn("Slot 2", html)
        self.assertIn("External", html)
        self.assertIn("FT-SLOT01", html)  # the spool is offered as an option

    def test_saving_assignments_creates_them(self):
        response = self.client.post(reverse("printer-slots", args=[self.printer.pk]), {
            "spool_0": str(self.spool.pk),
            "spool_1": "",
            "spool_2": "",
        })
        self.assertRedirects(response, reverse("printer-list"))
        assignment = PrinterSlotAssignment.objects.get(printer=self.printer, slot="Slot 1")
        self.assertEqual(assignment.spool_id, self.spool.pk)

    def test_clearing_an_assignment_sets_it_to_none(self):
        PrinterSlotAssignment.objects.create(printer=self.printer, slot="Slot 1", spool=self.spool)
        self.client.post(reverse("printer-slots", args=[self.printer.pk]), {
            "spool_0": "", "spool_1": "", "spool_2": "",
        })
        assignment = PrinterSlotAssignment.objects.get(printer=self.printer, slot="Slot 1")
        self.assertIsNone(assignment.spool_id)

    def test_status_page_shows_assigned_spool_identity_not_generic_material(self):
        PrinterSlotAssignment.objects.create(printer=self.printer, slot="Slot 1", spool=self.spool)
        response = self.client.get(reverse("printer-list"))
        html = response.content.decode()
        self.assertIn("SUNLU Black", html)
        self.assertIn("FT-SLOT01", html)

    def test_status_page_swatch_uses_assigned_spools_color_not_printers_reported_color(self):
        """Regression: the identity text was swapped to the assigned spool's brand/
        color/SKU, but the color dot next to it was left using the printer's raw
        reported color (tray.color_hex) instead of the spool's own color_hex, so an
        assigned slot could show the right name next to the wrong-colored dot."""
        self.assertNotEqual(self.spool.color_hex, "#000000")  # Slot 1 reports black — must differ to catch this
        PrinterSlotAssignment.objects.create(printer=self.printer, slot="Slot 1", spool=self.spool)
        response = self.client.get(reverse("printer-list"))
        html = response.content.decode()
        self.assertIn(f"background-color: {self.spool.color_hex}", html)
        self.assertNotIn("background-color: #000000", html)

    def test_unassigned_slot_still_shows_generic_material(self):
        response = self.client.get(reverse("printer-list"))
        html = response.content.decode()
        self.assertIn("Slot 1: PLA", html)

    def test_saving_assignments_attempts_to_push_to_the_printer(self):
        """The actual MQTT write is mocked here — it's network I/O against real
        hardware, verified empirically against both printers instead (see session
        log); this just confirms the view calls it for each assigned slot and saves
        regardless of the push's own result."""
        with mock.patch("tracker.views.push_filament_setting", return_value=(True, "ok")) as mocked_push:
            response = self.client.post(reverse("printer-slots", args=[self.printer.pk]), {
                "spool_0": str(self.spool.pk), "spool_1": "", "spool_2": "",
            })
        self.assertRedirects(response, reverse("printer-list"))
        mocked_push.assert_called_once_with(self.printer, "Slot 1", self.spool)

    def test_a_failed_push_does_not_block_saving_the_assignment(self):
        with mock.patch("tracker.views.push_filament_setting", return_value=(False, "printer rejected it")):
            response = self.client.post(reverse("printer-slots", args=[self.printer.pk]), {
                "spool_0": str(self.spool.pk), "spool_1": "", "spool_2": "",
            })
        self.assertRedirects(response, reverse("printer-list"))
        assignment = PrinterSlotAssignment.objects.get(printer=self.printer, slot="Slot 1")
        self.assertEqual(assignment.spool_id, self.spool.pk)

    def test_unassigned_slots_are_not_pushed(self):
        with mock.patch("tracker.views.push_filament_setting") as mocked_push:
            self.client.post(reverse("printer-slots", args=[self.printer.pk]), {
                "spool_0": "", "spool_1": "", "spool_2": "",
            })
        mocked_push.assert_not_called()


class BambuCommandsTests(TestCase):
    """Pure parsing/formatting helpers in bambu_commands.py — the actual MQTT write
    itself was verified empirically against real hardware (A1 Mini + P1S, both with
    Developer Mode enabled), not something an automated suite can exercise."""

    def test_slot_label_to_ids_simple(self):
        self.assertEqual(_slot_label_to_ids("Slot 1"), (0, 0))
        self.assertEqual(_slot_label_to_ids("Slot 4"), (0, 3))

    def test_slot_label_to_ids_multi_unit(self):
        self.assertEqual(_slot_label_to_ids("AMS 2 · Slot 3"), (1, 2))

    def test_slot_label_to_ids_external_is_not_writable(self):
        self.assertIsNone(_slot_label_to_ids("External"))
        self.assertIsNone(_slot_label_to_ids("garbage"))

    def test_to_bambu_color_adds_alpha(self):
        self.assertEqual(_to_bambu_color("#147bd1"), "147BD1FF")

    def test_to_bambu_color_passes_through_already_8_digit(self):
        self.assertEqual(_to_bambu_color("147BD1FF"), "147BD1FF")

    def test_tray_info_idx_known_materials(self):
        """Regression: the first write hardcoded 'GFA00' ('Bambu PLA Basic')
        regardless of actual material — confirmed on real hardware that Bambu
        Studio's displayed material comes from this field, not tray_type, so a
        PETG spool showed as PLA in Studio despite tray_type correctly saying PETG."""
        self.assertEqual(_tray_info_idx_for_material("PLA"), "GFL99")
        self.assertEqual(_tray_info_idx_for_material("PETG"), "GFG99")
        self.assertEqual(_tray_info_idx_for_material("petg"), "GFG99")  # case-insensitive
        self.assertEqual(_tray_info_idx_for_material("ABS"), "GFB99")
        self.assertEqual(_tray_info_idx_for_material("TPU"), "GFU99")

    def test_tray_info_idx_unknown_material_returns_empty_not_a_guess(self):
        self.assertEqual(_tray_info_idx_for_material("Wood Fill"), "")
        self.assertEqual(_tray_info_idx_for_material(""), "")
        self.assertEqual(_tray_info_idx_for_material(None), "")


class ParseGcodeTests(TestCase):
    """parse_gcode() had no direct unit tests before this — the gap that let the
    single-color fallback bug go unnoticed. Multi-color snippet is synthetic (kept
    small/fast); the single-color case is the exact header shape from a real A1
    Mini print (2026-12-18 session) that returned zero results before the fix."""

    def test_multi_color_header(self):
        gcode = (
            "; filament used [g] = 10.5,0,20.25\n"
            "; filament_colour = #FF0000,#00FF00,#0000FF\n"
            "; filament_type = PLA,PETG,ABS\n"
        ).encode()
        slots = parse_gcode(BytesIO(gcode))
        # Slot index 1 (0g) is correctly excluded, not returned as a zero-gram entry
        self.assertEqual(len(slots), 2)
        by_index = {s["filament_index"]: s for s in slots}
        self.assertEqual(by_index[0]["grams"], 10.5)
        self.assertEqual(by_index[0]["hex"], "#FF0000")
        self.assertEqual(by_index[0]["material"], "PLA")
        self.assertEqual(by_index[2]["grams"], 20.25)
        self.assertEqual(by_index[2]["material"], "ABS")
        self.assertNotIn(1, by_index)

    def test_single_color_header_falls_back_to_total_filament_weight(self):
        """Regression: single-color Bambu Studio output never emits the per-slot
        'filament used [g]' line at all — only this colon-separated total — which
        previously made parse_gcode() return zero results for every single-color
        print (would have affected both Stage 2's auto-fetch and manual uploads)."""
        gcode = (
            "; total filament length [mm] : 1123.80\n"
            "; total filament volume [cm^3] : 2703.05\n"
            "; total filament weight [g] : 3.57\n"
            "; filament_colour = #F7D959\n"
            "; filament_type = PLA\n"
        ).encode()
        slots = parse_gcode(BytesIO(gcode))
        self.assertEqual(len(slots), 1)
        self.assertEqual(slots[0]["grams"], 3.57)
        self.assertEqual(slots[0]["hex"], "#F7D959")
        self.assertEqual(slots[0]["material"], "PLA")
        self.assertEqual(slots[0]["filament_index"], 0)

    def test_multi_slot_line_takes_priority_over_total_weight_fallback(self):
        """If both lines somehow appear, the real per-slot breakdown should win —
        the fallback only fires when grams_by_slot is still empty."""
        gcode = (
            "; filament used [g] = 10.5,20.25\n"
            "; total filament weight [g] : 999\n"
            "; filament_colour = #FF0000,#00FF00\n"
            "; filament_type = PLA,PLA\n"
        ).encode()
        slots = parse_gcode(BytesIO(gcode))
        self.assertEqual(len(slots), 2)
        self.assertEqual({s["grams"] for s in slots}, {10.5, 20.25})


class IsFreshPrintStartTests(TestCase):
    """Pure transition-detection logic used by printer_listener.py to decide when to
    auto-create a PrintLog — must fire once on a genuine new print, not on resume-
    from-pause, and not on a reconnect that happens to land mid-print."""

    def test_fires_on_transition_from_idle_to_running(self):
        self.assertTrue(is_fresh_print_start("IDLE", "RUNNING"))

    def test_fires_on_transition_from_finish_to_running(self):
        self.assertTrue(is_fresh_print_start("FINISH", "RUNNING"))

    def test_does_not_fire_on_resume_from_pause(self):
        self.assertFalse(is_fresh_print_start("PAUSE", "RUNNING"))

    def test_does_not_fire_when_still_running(self):
        self.assertFalse(is_fresh_print_start("RUNNING", "RUNNING"))

    def test_does_not_fire_on_reconnect_with_no_prior_state(self):
        # previous_state is None right after the listener (re)connects and hasn't
        # seen a real prior state yet — must not be treated as "was idle".
        self.assertFalse(is_fresh_print_start(None, "RUNNING"))

    def test_does_not_fire_when_new_state_is_not_running(self):
        self.assertFalse(is_fresh_print_start("IDLE", "FINISH"))


class StemForMatchTests(TestCase):
    """The live status's gcode_file name doesn't match the actual on-disk filename in
    the printer's cache/ directory (extra _plate_N infix, different extension) — this
    strips known suffixes so the real file can be found by prefix match instead."""

    def test_strips_gcode_3mf_suffix(self):
        self.assertEqual(stem_for_match("BagClip2_6mm(4).gcode.3mf"), "BagClip2_6mm(4)")

    def test_strips_3mf_suffix(self):
        self.assertEqual(stem_for_match("Widget.3mf"), "Widget")

    def test_strips_gcode_suffix(self):
        self.assertEqual(stem_for_match("Widget.gcode"), "Widget")

    def test_handles_empty_input(self):
        self.assertEqual(stem_for_match(""), "")
        self.assertEqual(stem_for_match(None), "")


class AutoCreatePrintLogTests(TestCase):
    """auto_create_print_log() ties fetch_print_file (mocked here — real network I/O
    against hardware is verified separately, see session log) + parse_gcode together,
    plus the Printers-tab slot mapping (trusted as what's physically loaded) and the
    auto-confirm decision: confirmed immediately only when every slot is mapped to a
    spool with enough filament, otherwise left pending for the dashboard banner."""

    def setUp(self):
        self.printer = Printer.objects.create(
            name="A1 Mini",
            ip_address="192.168.1.201",
            access_code="test-access-code-4",
            serial_number="TEST-SERIAL-AUTOPRINT",
        )
        self.single_color_gcode = (
            "; total filament weight [g] : 3.57\n"
            "; filament_colour = #F7D959\n"
            "; filament_type = PLA\n"
        ).encode()

    def test_returns_none_when_fetch_fails(self):
        with mock.patch("tracker.auto_print.fetch_print_file", return_value=None):
            result = auto_create_print_log(self.printer, "Widget.gcode.3mf", "Widget")
        self.assertIsNone(result)
        self.assertEqual(PrintLog.objects.count(), 0)

    def test_creates_pending_print_log_with_parsed_slots(self):
        with mock.patch("tracker.auto_print.fetch_print_file", return_value=("Widget_plate_1.gcode", self.single_color_gcode, None)):
            print_log = auto_create_print_log(self.printer, "Widget.gcode.3mf", "Widget")
        self.assertIsNotNone(print_log)
        self.assertEqual(print_log.status, "pending_assignment")
        self.assertEqual(print_log.name, "Widget")
        ps = print_log.spools_used.get()
        self.assertEqual(ps.grams_used, 3.57)
        self.assertEqual(ps.slicer_hex, "#F7D959")

    def test_slot_mapped_spool_is_assigned(self):
        yellow_spool = _make_spool(brand="Bambu Lab", color_name="Yellow", color_hex="#F7D34D")
        PrinterSlotAssignment.objects.create(printer=self.printer, slot="Slot 1", spool=yellow_spool)
        with mock.patch("tracker.auto_print.fetch_print_file", return_value=("Widget_plate_1.gcode", self.single_color_gcode, None)):
            print_log = auto_create_print_log(self.printer, "Widget.gcode.3mf", "Widget")
        ps = print_log.spools_used.get()
        self.assertEqual(ps.spool_id, yellow_spool.pk)

    def test_slot_mapped_spool_is_trusted_even_when_its_color_differs_from_the_gcode(self):
        """The Printers tab reflects what's physically loaded right now, which can
        differ from the gcode's embedded filament color (e.g. stale slicer metadata
        from before the spool was swapped) — the slot mapping wins regardless."""
        green_spool = _make_spool(brand="Bambu Lab", color_name="Green", color_hex="#00AE42")
        PrinterSlotAssignment.objects.create(printer=self.printer, slot="Slot 1", spool=green_spool)
        with mock.patch("tracker.auto_print.fetch_print_file", return_value=("Widget_plate_1.gcode", self.single_color_gcode, None)):
            print_log = auto_create_print_log(self.printer, "Widget.gcode.3mf", "Widget")
        ps = print_log.spools_used.get()
        self.assertEqual(ps.spool_id, green_spool.pk)

    def test_fully_mapped_print_is_auto_confirmed_and_deducts_inventory(self):
        spool = _make_spool(color_name="Yellow", color_hex="#F7D34D", remaining_g=500)
        PrinterSlotAssignment.objects.create(printer=self.printer, slot="Slot 1", spool=spool)
        with mock.patch("tracker.auto_print.fetch_print_file", return_value=("Widget_plate_1.gcode", self.single_color_gcode, None)):
            print_log = auto_create_print_log(self.printer, "Widget.gcode.3mf", "Widget")
        self.assertEqual(print_log.status, "confirmed")
        spool.refresh_from_db()
        self.assertAlmostEqual(spool.remaining_g, 500 - 3.57, places=2)

    def test_unmapped_slot_stays_pending_and_deducts_nothing(self):
        with mock.patch("tracker.auto_print.fetch_print_file", return_value=("Widget_plate_1.gcode", self.single_color_gcode, None)):
            print_log = auto_create_print_log(self.printer, "Widget.gcode.3mf", "Widget")
        self.assertEqual(print_log.status, "pending_assignment")

    def test_mapped_spool_without_enough_filament_stays_pending_and_deducts_nothing(self):
        spool = _make_spool(color_name="Yellow", color_hex="#F7D34D", remaining_g=2)
        PrinterSlotAssignment.objects.create(printer=self.printer, slot="Slot 1", spool=spool)
        with mock.patch("tracker.auto_print.fetch_print_file", return_value=("Widget_plate_1.gcode", self.single_color_gcode, None)):
            print_log = auto_create_print_log(self.printer, "Widget.gcode.3mf", "Widget")
        self.assertEqual(print_log.status, "pending_assignment")
        self.assertEqual(print_log.spools_used.get().spool_id, spool.pk)  # still pre-filled
        spool.refresh_from_db()
        self.assertEqual(spool.remaining_g, 2)


class DashboardRecentPrintsLinkTests(TestCase):
    def setUp(self):
        self.user = User.objects.create_user(username="tester13", password="pw")
        self.client.force_login(self.user)
        self.print_log = PrintLog.objects.create(name="Recent Widget", printed_at=timezone.now(), status="confirmed")
        PrintSpool.objects.create(print_log=self.print_log, spool=_make_spool(), grams_used=10, slicer_hex="#E4BD68")

    def test_recent_print_links_to_its_edit_panel_in_history(self):
        html = self.client.get(reverse("dashboard")).content.decode()
        self.assertIn(f'{reverse("print-history")}?edit={self.print_log.pk}', html)

    def test_history_opens_the_requested_edit_panel_only(self):
        other = PrintLog.objects.create(name="Other", printed_at=timezone.now(), status="confirmed")
        html = self.client.get(reverse("print-history"), {"edit": self.print_log.pk}).content.decode()
        self.assertIn(f'<tr id="edit-spools-row-{self.print_log.pk}" class="">', html)
        self.assertIn(f'<tr id="edit-spools-row-{other.pk}" class="hidden">', html)

    def test_non_numeric_edit_param_is_ignored(self):
        response = self.client.get(reverse("print-history"), {"edit": "abc"})
        self.assertEqual(response.status_code, 200)
        self.assertIn(f'<tr id="edit-spools-row-{self.print_log.pk}" class="hidden">', response.content.decode())


class DashboardPendingAssignmentTests(TestCase):
    """Auto-created prints (Stage 2) land in pending_assignment with no redirect to
    notify the user, unlike a manual upload which redirects straight to the Spool
    Assignment screen — the dashboard must surface them or they're invisible."""

    def setUp(self):
        self.user = User.objects.create_user(username="tester12", password="pw")
        self.client.force_login(self.user)

    def test_pending_assignment_print_is_listed_with_a_direct_link(self):
        print_log = PrintLog.objects.create(
            name="Table_Hanger_-_Set_of_2", printed_at=timezone.now(), status="pending_assignment",
        )
        response = self.client.get(reverse("dashboard"))
        html = response.content.decode()
        self.assertIn("Table_Hanger_-_Set_of_2", html)
        self.assertIn(reverse("spool-assignment", args=[print_log.pk]), html)

    def test_no_banner_when_nothing_is_pending(self):
        response = self.client.get(reverse("dashboard"))
        self.assertNotIn("Needs Spool Assignment", response.content.decode())


# 4 layers, 10mm extruded per layer — failing at layer 2 means only layer 1 (25%)
# was printed, so 75% of the 40g should be treated as unused.
_FOUR_LAYER_GCODE = (
    "; total filament weight [g] : 40\n"
    "; filament_colour = #FFFFFF\n"
    "; filament_type = PLA\n"
    "M83\n"
    "; CHANGE_LAYER\nG1 X1 E10\n"
    "; CHANGE_LAYER\nG1 X1 E10\n"
    "; CHANGE_LAYER\nG1 X1 E10\n"
    "; CHANGE_LAYER\nG1 X1 E10\n"
).encode()


class IsFreshFailureTests(TestCase):
    def test_fires_on_running_to_failed(self):
        self.assertTrue(is_fresh_failure("RUNNING", "FAILED"))

    def test_fires_on_paused_to_failed(self):
        self.assertTrue(is_fresh_failure("PAUSE", "FAILED"))

    def test_does_not_fire_when_already_failed(self):
        self.assertFalse(is_fresh_failure("FAILED", "FAILED"))

    def test_does_not_fire_on_reconnect_into_failed_state(self):
        self.assertFalse(is_fresh_failure(None, "FAILED"))

    def test_does_not_fire_on_normal_finish(self):
        self.assertFalse(is_fresh_failure("RUNNING", "FINISH"))


class AutoFailPrintLogTests(TestCase):
    """auto_fail_print_log() applies the printer's own last-reported layer without
    manual entry. Must be correct whether the user confirmed the spool first (full
    amount already deducted -> credit back unused) or not (nothing deducted yet ->
    deduct only the used part), and stay reversible via the existing Undo Failed."""

    def setUp(self):
        self.user = User.objects.create_user(username="tester14", password="pw")
        self.client.force_login(self.user)
        self.spool = _make_spool(color_name="White", color_hex="#FFFFFF", remaining_g=500)

    def _make_print(self, status):
        print_log = PrintLog.objects.create(
            name="Auto-fail test", printed_at=timezone.now(), source="gcode", status=status,
            source_file=SimpleUploadedFile("test_plate_1.gcode", _FOUR_LAYER_GCODE),
        )
        ps = PrintSpool.objects.create(
            print_log=print_log, spool=self.spool, grams_used=40,
            slicer_hex="#FFFFFF", slicer_material="PLA",
        )
        return print_log, ps

    def test_pending_print_deducts_only_the_used_portion(self):
        print_log, ps = self._make_print("pending_assignment")
        self.assertTrue(auto_fail_print_log(print_log, failed_layer=2))

        print_log.refresh_from_db()
        self.assertEqual(print_log.status, "failed")
        self.assertEqual(print_log.failed_at_layer, 2)
        self.assertEqual(print_log.failed_total_layers, 4)
        self.assertEqual(print_log.failed_at_percent, 50.0)
        ps.refresh_from_db()
        self.assertAlmostEqual(ps.grams_returned, 30)
        self.spool.refresh_from_db()
        self.assertAlmostEqual(self.spool.remaining_g, 490)  # only the 10g actually printed

    def test_confirmed_print_credits_back_the_unused_portion(self):
        self.spool.remaining_g = 460  # full 40g already deducted at confirm
        self.spool.save()
        print_log, ps = self._make_print("confirmed")
        self.assertTrue(auto_fail_print_log(print_log, failed_layer=2))

        self.spool.refresh_from_db()
        self.assertAlmostEqual(self.spool.remaining_g, 490)  # same end state as the pending case

    def test_undo_after_auto_failing_a_pending_print_leaves_full_amount_deducted(self):
        print_log, _ = self._make_print("pending_assignment")
        auto_fail_print_log(print_log, failed_layer=2)
        self.client.post(reverse("print-unfail", args=[print_log.pk]))

        print_log.refresh_from_db()
        self.assertEqual(print_log.status, "confirmed")
        self.spool.refresh_from_db()
        self.assertAlmostEqual(self.spool.remaining_g, 460)  # consistent with a normal confirm

    def test_unassigned_slot_touches_no_inventory(self):
        print_log, ps = self._make_print("pending_assignment")
        ps.spool = None
        ps.save()
        self.assertTrue(auto_fail_print_log(print_log, failed_layer=2))
        self.spool.refresh_from_db()
        self.assertEqual(self.spool.remaining_g, 500)

    def test_already_failed_print_is_left_alone(self):
        print_log, _ = self._make_print("failed")
        self.assertFalse(auto_fail_print_log(print_log, failed_layer=2))
        self.spool.refresh_from_db()
        self.assertEqual(self.spool.remaining_g, 500)

    def test_out_of_range_layer_is_not_applied(self):
        print_log, _ = self._make_print("pending_assignment")
        self.assertFalse(auto_fail_print_log(print_log, failed_layer=99))
        print_log.refresh_from_db()
        self.assertEqual(print_log.status, "pending_assignment")


class ListenerAutoFailWiringTests(TestCase):
    """The listener must pick the right print log for a failure: the newest still-open
    one auto-created for *this* printer — not another printer's, not a closed one."""

    def setUp(self):
        self.printer = Printer.objects.create(
            name="P1S", ip_address="192.168.1.203", access_code="test-access-code-5",
            serial_number="TEST-SERIAL-AUTOFAIL",
        )
        self.other_printer = Printer.objects.create(
            name="A1 Mini", ip_address="192.168.1.204", access_code="test-access-code-6",
            serial_number="TEST-SERIAL-AUTOFAIL-2",
        )
        self.conn = PrinterConnection(
            self.printer.pk, self.printer.name, self.printer.ip_address,
            self.printer.access_code, self.printer.serial_number,
        )

    def _log(self, printer, status, minutes_ago, auto_logged=True):
        return PrintLog.objects.create(
            name="x", source="gcode", status=status, printer=printer, auto_logged=auto_logged,
            printed_at=timezone.now() - timedelta(minutes=minutes_ago),
        )

    def test_ignores_newer_print_given_this_printer_by_hand(self):
        auto = self._log(self.printer, "confirmed", minutes_ago=30)
        self._log(self.printer, "confirmed", minutes_ago=1, auto_logged=False)
        with mock.patch("tracker.printer_listener.auto_fail_print_log") as mocked:
            self.conn._handle_fresh_failure(17)
        mocked.assert_called_once_with(auto, 17)

    def test_marks_newest_open_log_for_this_printer(self):
        self._log(self.printer, "pending_assignment", minutes_ago=120)
        newest = self._log(self.printer, "pending_assignment", minutes_ago=5)
        self._log(self.other_printer, "pending_assignment", minutes_ago=1)
        with mock.patch("tracker.printer_listener.auto_fail_print_log") as mocked:
            self.conn._handle_fresh_failure(17)
        mocked.assert_called_once_with(newest, 17)

    def test_skips_when_no_layer_reported(self):
        self._log(self.printer, "pending_assignment", minutes_ago=5)
        with mock.patch("tracker.printer_listener.auto_fail_print_log") as mocked:
            self.conn._handle_fresh_failure(None)
        mocked.assert_not_called()

    def test_skips_when_no_open_log_exists(self):
        self._log(self.printer, "failed", minutes_ago=5)
        with mock.patch("tracker.printer_listener.auto_fail_print_log") as mocked:
            self.conn._handle_fresh_failure(17)
        mocked.assert_not_called()


def _ams_state(tray_now, units=1):
    return {"print": {"ams": {"tray_now": tray_now, "ams": [{"id": str(i), "tray": []} for i in range(units)]}}}


class ActiveTrayLabelTests(TestCase):
    """tray_now is a global index (unit * 4 + tray); 254 = external holder, 255 = none
    — field names/values confirmed against a real P1S payload, 2026-12-19."""

    def test_external_holder(self):
        self.assertEqual(active_tray_label(_ams_state("254")), "External")

    def test_single_ams_unit_is_one_indexed(self):
        self.assertEqual(active_tray_label(_ams_state("2")), "Slot 3")

    def test_second_ams_unit_label_matches_printers_tab(self):
        self.assertEqual(active_tray_label(_ams_state("5", units=2)), "AMS 2 · Slot 2")

    def test_nothing_loaded_or_missing(self):
        self.assertIsNone(active_tray_label(_ams_state("255")))
        self.assertIsNone(active_tray_label({}))
        self.assertIsNone(active_tray_label(_ams_state("garbage")))


class ReconcileActiveTrayTests(TestCase):
    """The sliced file only ever names an AMS filament slot — a print from the
    external holder still says "Slot 1" — so the tray the printer reports as actually
    feeding decides which Printers-tab spool a single-filament print used."""

    def setUp(self):
        self.printer = Printer.objects.create(
            name="P1S", ip_address="192.168.1.206", access_code="test-access-code-8",
            serial_number="TEST-SERIAL-TRAY",
        )
        self.slot1_spool = _make_spool(color_name="Black", color_hex="#000000", remaining_g=500)
        self.external_spool = _make_spool(color_name="White", color_hex="#FFFFFF", remaining_g=800)
        PrinterSlotAssignment.objects.create(printer=self.printer, slot="Slot 1", spool=self.slot1_spool)
        self.gcode = b"; total filament weight [g] : 10.00\n; filament_colour = #000000\n; filament_type = PLA\n"

    def _create(self):
        with mock.patch("tracker.auto_print.fetch_print_file", return_value=("W_plate_1.gcode", self.gcode, None)):
            return auto_create_print_log(self.printer, "W.gcode.3mf", "W")

    def _remaining(self, spool):
        spool.refresh_from_db()
        return spool.remaining_g

    def test_external_print_moves_deduction_to_the_external_spool(self):
        PrinterSlotAssignment.objects.create(printer=self.printer, slot="External", spool=self.external_spool)
        print_log = self._create()
        self.assertEqual(self._remaining(self.slot1_spool), 490)

        self.assertTrue(reconcile_active_tray(print_log.pk, "External"))
        print_log.refresh_from_db()
        self.assertEqual(print_log.status, "confirmed")
        self.assertEqual(print_log.spools_used.get().spool_id, self.external_spool.pk)
        self.assertEqual(self._remaining(self.slot1_spool), 500)
        self.assertEqual(self._remaining(self.external_spool), 790)

    def test_unmapped_external_credits_back_and_goes_pending(self):
        print_log = self._create()
        reconcile_active_tray(print_log.pk, "External")
        print_log.refresh_from_db()
        self.assertEqual(print_log.status, "pending_assignment")
        self.assertIsNone(print_log.spools_used.get().spool_id)
        self.assertEqual(self._remaining(self.slot1_spool), 500)

    def test_pending_print_becomes_confirmed_once_the_tray_is_mapped(self):
        PrinterSlotAssignment.objects.filter(slot="Slot 1").delete()
        print_log = self._create()
        self.assertEqual(print_log.status, "pending_assignment")
        PrinterSlotAssignment.objects.create(printer=self.printer, slot="External", spool=self.external_spool)

        reconcile_active_tray(print_log.pk, "External")
        print_log.refresh_from_db()
        self.assertEqual(print_log.status, "confirmed")
        self.assertEqual(self._remaining(self.external_spool), 790)

    def test_same_tray_as_the_file_is_a_no_op(self):
        print_log = self._create()
        self.assertFalse(reconcile_active_tray(print_log.pk, "Slot 1"))
        self.assertEqual(self._remaining(self.slot1_spool), 490)

    def test_multi_filament_print_is_left_alone(self):
        PrinterSlotAssignment.objects.create(printer=self.printer, slot="External", spool=self.external_spool)
        print_log = self._create()
        PrintSpool.objects.create(print_log=print_log, grams_used=5, slicer_hex="#FF0000", slicer_material="PLA")
        self.assertFalse(reconcile_active_tray(print_log.pk, "External"))
        self.assertEqual(print_log.spools_used.filter(spool=self.slot1_spool).count(), 1)

    def test_failed_or_cancelled_print_is_left_alone(self):
        print_log = self._create()
        PrintLog.objects.filter(pk=print_log.pk).update(status="failed")
        self.assertFalse(reconcile_active_tray(print_log.pk, "External"))


class AmsBackupSpoolTests(TestCase):
    """When the mapped spool can't cover a slot, the remainder comes from another AMS
    slot holding the same material + color — what the AMS auto-refill itself does."""

    def setUp(self):
        self.printer = Printer.objects.create(
            name="P1S", ip_address="192.168.1.208", access_code="test-access-code-10",
            serial_number="TEST-SERIAL-BACKUP",
        )
        self.primary = self._map("Slot 1", remaining_g=100)
        self.gcode = b"; total filament weight [g] : 200\n; filament_colour = #000000\n; filament_type = PLA\n"

    def _map(self, slot, remaining_g, color_hex="#000000", material="PLA"):
        spool = _make_spool(color_name="Black", color_hex=color_hex, material=material, remaining_g=remaining_g)
        PrinterSlotAssignment.objects.create(printer=self.printer, slot=slot, spool=spool)
        return spool

    def _create(self):
        with mock.patch("tracker.auto_print.fetch_print_file", return_value=("W_plate_1.gcode", self.gcode, None)):
            return auto_create_print_log(self.printer, "W.gcode.3mf", "W")

    def _rows(self, print_log):
        return [(ps.spool_id, round(ps.grams_used, 2)) for ps in print_log.spools_used.order_by("pk")]

    def _remaining(self, spool):
        spool.refresh_from_db()
        return spool.remaining_g

    def test_runs_primary_to_empty_then_uses_the_matching_backup(self):
        backup = self._map("Slot 3", remaining_g=500)
        print_log = self._create()
        self.assertEqual(print_log.status, "confirmed")
        self.assertEqual(self._rows(print_log), [(self.primary.pk, 100), (backup.pk, 100)])
        self.assertEqual(self._remaining(self.primary), 0)
        self.assertEqual(self._remaining(backup), 400)

    def test_chains_through_several_backups_in_slot_order(self):
        first = self._map("Slot 3", remaining_g=60)
        second = self._map("Slot 4", remaining_g=500)
        print_log = self._create()
        self.assertEqual(self._rows(print_log), [(self.primary.pk, 100), (first.pk, 60), (second.pk, 40)])

    def test_different_color_or_material_is_not_a_backup(self):
        self._map("Slot 2", remaining_g=500, color_hex="#111111")
        self._map("Slot 3", remaining_g=500, material="PETG")
        print_log = self._create()
        self.assertEqual(print_log.status, "pending_assignment")
        self.assertEqual(self._rows(print_log), [(self.primary.pk, 200)])
        self.assertEqual(self._remaining(self.primary), 100)

    def test_not_enough_matching_filament_overall_stays_pending_untouched(self):
        backup = self._map("Slot 3", remaining_g=50)
        print_log = self._create()
        self.assertEqual(print_log.status, "pending_assignment")
        self.assertEqual(self._rows(print_log), [(self.primary.pk, 200)])
        self.assertEqual(self._remaining(backup), 50)

    def test_external_holder_is_never_a_backup(self):
        self._map("External", remaining_g=500)
        self.assertEqual(self._create().status, "pending_assignment")

    def test_external_print_does_not_fail_over_to_the_ams(self):
        PrinterSlotAssignment.objects.filter(slot="Slot 1").update(spool=self._map("Slot 2", remaining_g=500))
        external = self._map("External", remaining_g=100)
        print_log = self._create()
        reconcile_active_tray(print_log.pk, "External")
        print_log.refresh_from_db()
        self.assertEqual(print_log.status, "pending_assignment")
        self.assertEqual(self._rows(print_log), [(external.pk, 200)])

    def test_tray_reconcile_collapses_a_split_before_re_planning(self):
        backup = self._map("Slot 3", remaining_g=500)
        external = self._map("External", remaining_g=800)
        print_log = self._create()
        self.assertTrue(reconcile_active_tray(print_log.pk, "External"))
        print_log.refresh_from_db()
        self.assertEqual(print_log.status, "confirmed")
        self.assertEqual(self._rows(print_log), [(external.pk, 200)])
        self.assertEqual(self._remaining(self.primary), 100)
        self.assertEqual(self._remaining(backup), 500)
        self.assertEqual(self._remaining(external), 600)


class NoBackupGoesToDashboardTests(TestCase):
    """No backup in the AMS -> the print waits on the dashboard's pending card, and its
    assignment screen pre-selects the slot's spool flagged short so the user can pick
    the overflow spool."""

    def setUp(self):
        self.user = User.objects.create_user(username="tester15", password="pw")
        self.client.force_login(self.user)
        self.printer = Printer.objects.create(
            name="P1S", ip_address="192.168.1.209", access_code="test-access-code-11",
            serial_number="TEST-SERIAL-OVERFLOW",
        )
        self.gcode = b"; total filament weight [g] : 200\n; filament_colour = #000000\n; filament_type = PLA\n"

    def _create(self, slot_spool):
        PrinterSlotAssignment.objects.create(printer=self.printer, slot="Slot 1", spool=slot_spool)
        with mock.patch("tracker.auto_print.fetch_print_file", return_value=("W_plate_1.gcode", self.gcode, None)):
            return auto_create_print_log(self.printer, "W.gcode.3mf", "Overflow Widget")

    def test_short_spool_is_preselected_and_flagged_on_the_assignment_screen(self):
        spool = _make_spool(color_name="Black", color_hex="#000000", remaining_g=100)
        print_log = self._create(spool)
        self.assertIn(reverse("spool-assignment", args=[print_log.pk]), self.client.get(reverse("dashboard")).content.decode())

        response = self.client.get(reverse("spool-assignment", args=[print_log.pk]))
        slot = response.context["slots"][0]
        self.assertEqual(slot["best_pk"], spool.pk)
        self.assertTrue(slot["insufficient"])
        self.assertAlmostEqual(slot["shortfall"], 100)

    def test_empty_slot_spool_falls_back_to_the_best_match(self):
        empty = _make_spool(brand="Aaa", color_name="Black", color_hex="#000000", remaining_g=0)
        match = _make_spool(brand="Zzz", color_name="Black", color_hex="#000000", remaining_g=800)
        _make_spool(brand="Aaa", color_name="Red", color_hex="#FF0000", remaining_g=800)
        print_log = self._create(empty)
        response = self.client.get(reverse("spool-assignment", args=[print_log.pk]))
        self.assertEqual(response.context["slots"][0]["best_pk"], match.pk)


class AutoFailSplitPrintTests(TestCase):
    """A failed print split across primary + backup: what printed came off the primary
    first, so the unprinted remainder is credited to the backup first."""

    def test_unprinted_remainder_credits_backup_before_primary(self):
        primary = _make_spool(color_name="White", color_hex="#FFFFFF", remaining_g=0)
        backup = _make_spool(color_name="White", color_hex="#FFFFFF", remaining_g=490)
        print_log = PrintLog.objects.create(
            name="Split", printed_at=timezone.now(), source="gcode", status="confirmed",
            source_file=SimpleUploadedFile("split_plate_1.gcode", _FOUR_LAYER_GCODE),
        )
        first = PrintSpool.objects.create(print_log=print_log, spool=primary, grams_used=30, slicer_hex="#FFFFFF", slicer_material="PLA")
        second = PrintSpool.objects.create(print_log=print_log, spool=backup, grams_used=10, slicer_hex="#FFFFFF", slicer_material="PLA")

        # Layer 2 of 4 -> 10g of 40g printed, all of it from the primary.
        self.assertTrue(auto_fail_print_log(print_log, failed_layer=2))
        first.refresh_from_db(); second.refresh_from_db()
        self.assertAlmostEqual(first.grams_returned, 20)
        self.assertAlmostEqual(second.grams_returned, 10)
        primary.refresh_from_db(); backup.refresh_from_db()
        self.assertAlmostEqual(primary.remaining_g, 20)
        self.assertAlmostEqual(backup.remaining_g, 500)


class ListenerActiveTrayWiringTests(TestCase):
    """The tray is read once, at the first message actually reporting layer >= 1."""

    def setUp(self):
        self.conn = PrinterConnection(1, "P1S", "192.168.1.207", "test-access-code-9", "TEST-SERIAL-WIRING")
        self.conn.merged = _ams_state("254")
        self.conn.merged["print"].update({"gcode_state": "RUNNING", "layer_num": 68})  # stale, from the last job
        self.conn._unsettled_log_id = 42

    def _send(self, print_fields):
        msg = mock.Mock(payload=json.dumps({"print": print_fields}).encode())
        with mock.patch("tracker.printer_listener.reconcile_active_tray") as mocked:
            self.conn._on_message(None, None, msg)
        return mocked

    def test_waits_for_a_reported_layer_then_settles_once(self):
        self.assertFalse(self._send({"mc_percent": 0}).called)  # stale merged layer ignored
        self.assertFalse(self._send({"layer_num": 0}).called)
        self._send({"layer_num": 1}).assert_called_once_with(42, "External")
        self.assertFalse(self._send({"layer_num": 2}).called)

    def test_finishing_before_layer_one_clears_it(self):
        self._send({"gcode_state": "FINISH"})
        self.assertIsNone(self.conn._unsettled_log_id)


class AutoCreateSetsPrinterTests(TestCase):
    def test_auto_created_log_is_linked_to_its_printer(self):
        printer = Printer.objects.create(
            name="A1 Mini", ip_address="192.168.1.205", access_code="test-access-code-7",
            serial_number="TEST-SERIAL-LINK",
        )
        with mock.patch("tracker.auto_print.fetch_print_file", return_value=("W_plate_1.gcode", _FOUR_LAYER_GCODE, None)):
            print_log = auto_create_print_log(printer, "W.gcode.3mf", "W")
        self.assertEqual(print_log.printer_id, printer.pk)
        self.assertTrue(print_log.auto_logged)


# Header of a real multi-color P1S job (print #298, 2026-12-20) that was never
# auto-logged: weights are comma-separated and list only the filaments used, colors
# and types are semicolon-separated and list every filament in the project.
_MULTI_COLOR_GCODE = (
    "; total filament weight [g] : 0.98,59.43,2.77\n"
    "; filament: 2,3,4\n"
    "; filament_colour = #FFFFFF;#000000;#C12E1F;#F4EE2A\n"
    "; filament_colour_type = 1;1;1;1\n"
    "; filament_type = PLA;PLA;PLA;PLA\n"
).encode()


class MultiColorPrinterFileTests(TestCase):
    def setUp(self):
        self.printer = Printer.objects.create(
            name="P1S", ip_address="192.168.1.210", access_code="test-access-code-12",
            serial_number="TEST-SERIAL-MULTI",
        )
        # Loaded in a different order than the slicer numbers them, as on the real P1S.
        self.spools = {}
        for slot, name, color in (
            ("Slot 1", "Black", "#000000"), ("Slot 2", "Yellow", "#FFFF14"),
            ("Slot 3", "White", "#FFFFFF"), ("Slot 4", "Red", "#FF0000"),
        ):
            self.spools[name] = _make_spool(color_name=name, color_hex=color, remaining_g=500)
            PrinterSlotAssignment.objects.create(printer=self.printer, slot=slot, spool=self.spools[name])

    def _create(self, mapping, gcode=_MULTI_COLOR_GCODE):
        with mock.patch("tracker.auto_print.fetch_print_file", return_value=("M_plate_2.gcode", gcode, mapping)):
            return auto_create_print_log(self.printer, "M.gcode.3mf", "M")

    def _charged(self, print_log):
        return {ps.spool.color_name if ps.spool else None: ps.grams_used for ps in print_log.spools_used.select_related("spool")}

    def test_parses_real_header(self):
        slots = parse_gcode(BytesIO(_MULTI_COLOR_GCODE))
        self.assertEqual(
            [(s["filament_index"], s["hex"], s["material"], s["grams"]) for s in slots],
            [(1, "#000000", "PLA", 0.98), (2, "#C12E1F", "PLA", 59.43), (3, "#F4EE2A", "PLA", 2.77)],
        )

    def test_job_mapping_decides_which_spools_are_charged(self):
        print_log = self._create([-1, 0, 3, 1])
        self.assertEqual(print_log.status, "confirmed")
        self.assertEqual(self._charged(print_log), {"Black": 0.98, "Red": 59.43, "Yellow": 2.77})
        self.spools["Red"].refresh_from_db()
        self.assertAlmostEqual(self.spools["Red"].remaining_g, 440.57)
        self.spools["White"].refresh_from_db()
        self.assertEqual(self.spools["White"].remaining_g, 500)

    def test_multi_color_without_a_mapping_waits_instead_of_guessing(self):
        print_log = self._create(None)
        self.assertEqual(print_log.status, "pending_assignment")
        self.assertEqual(set(self._charged(print_log)), {None})
        for spool in self.spools.values():
            spool.refresh_from_db()
            self.assertEqual(spool.remaining_g, 500)

    def test_used_filament_marked_unmapped_waits(self):
        self.assertEqual(self._create([-1, 0, -1, 1]).status, "pending_assignment")

    def test_single_filament_uses_the_mapping(self):
        gcode = b"; total filament weight [g] : 5\n; filament: 1\n; filament_colour = #FFFFFF\n; filament_type = PLA\n"
        self.assertEqual(self._charged(self._create([2], gcode)), {"White": 5})

    def test_parse_job_mapping(self):
        self.assertEqual(parse_job_mapping(b'{"use ams": true, "ams mapping": [-1, 0, 3, 1]}'), [-1, 0, 3, 1])
        for unusable in (b"not json", b"{}", b"[]", b'{"use ams": false, "ams mapping": [0]}', b'{"ams mapping": ["x"]}'):
            self.assertIsNone(parse_job_mapping(unusable))

    def test_job_file_name_and_missing_file(self):
        ftp = mock.Mock()
        ftp.retrbinary.side_effect = lambda cmd, write: write(b'{"ams mapping": [2]}')
        self.assertEqual(_fetch_job_mapping(ftp, self.printer, "Foo_plate_2", "Foo_plate_2_plate_2.gcode"), [2])
        self.assertEqual(ftp.retrbinary.call_args[0][0], "RETR 2_Foo_plate_2.gcode.bbl")
        ftp.retrbinary.side_effect = ftplib.error_perm("550 not found")
        self.assertIsNone(_fetch_job_mapping(ftp, self.printer, "Foo", "Foo_plate_1.gcode"))

    def test_remaining_estimate_with_an_unused_filament_of_the_same_color(self):
        gcode = (
            "; filament_colour = #000000;#000000\n; filament_type = PLA;PLA\nM83\nT0\n"
            + "; CHANGE_LAYER\nG1 X1 E10\n" * 4
        ).encode()
        remaining, total = estimate_remaining_by_layer(BytesIO(gcode), "gcode", 2)
        self.assertEqual(total, 4)
        self.assertAlmostEqual(remaining[("#000000", "PLA")], 0.75)


class LowStockMatchesInventoryTests(TestCase):
    """The dashboard's Low Stock card listed an empty spool the inventory hides."""

    def setUp(self):
        self.client.force_login(User.objects.create_user(username="tester16", password="pw"))

    def _low_stock(self):
        dashboard = set(self.client.get(reverse("dashboard")).context["low_stock_spools"])
        inventory = set(self.client.get(reverse("spool-list"), {"low_stock": 1}).context["spools"])
        self.assertEqual(dashboard, inventory)
        return dashboard

    def test_empty_spool_is_hidden_while_another_has_filament_left(self):
        _make_spool(remaining_g=0)
        partial = _make_spool(remaining_g=22)
        self.assertEqual(self._low_stock(), {partial})

    def test_empty_spool_is_listed_when_it_is_the_last_of_its_filament(self):
        empty = _make_spool(remaining_g=0)
        _make_spool(color_name="Other", remaining_g=500)
        self.assertEqual(self._low_stock(), {empty})

    def test_low_spool_is_hidden_when_a_well_stocked_one_exists(self):
        _make_spool(remaining_g=22)
        _make_spool(remaining_g=800)
        self.assertEqual(self._low_stock(), set())


class PrinterShownOnPrintsTests(TestCase):
    def setUp(self):
        self.client.force_login(User.objects.create_user(username="printer-shown", password="pw"))
        printer = Printer.objects.create(
            name="Test P1S", ip_address="192.168.1.204",
            access_code="test-access-code-9", serial_number="TEST-SERIAL-SHOWN",
        )
        PrintLog.objects.create(name="With printer", printed_at=timezone.now(), source="gcode",
                                status="confirmed", printer=printer)
        PrintLog.objects.create(name="No printer", printed_at=timezone.now(), source="manual",
                                status="confirmed")

    def test_history_shows_printer_name(self):
        html = self.client.get(reverse("print-history")).content.decode()
        self.assertIn("Test P1S", html)
        self.assertIn("No printer", html)

    def test_dashboard_recent_prints_show_printer_name(self):
        html = self.client.get(reverse("dashboard")).content.decode()
        self.assertIn("· Test P1S", html)


class PrinterPickerTests(TestCase):
    """Prints logged by hand can record which printer ran them, without becoming
    eligible for auto-fail (auto_logged stays False)."""

    def setUp(self):
        self.client.force_login(User.objects.create_user(username="picker", password="pw"))
        self.printer = Printer.objects.create(
            name="Picker A1", ip_address="192.168.1.205",
            access_code="test-access-code-10", serial_number="TEST-SERIAL-PICKER",
        )

    def test_log_print_and_manual_entry_offer_picker(self):
        for name in ("log-print", "manual-entry"):
            html = self.client.get(reverse(name)).content.decode()
            self.assertIn('name="printer"', html, name)
            self.assertIn("Picker A1", html, name)

    def test_manual_entry_saves_printer(self):
        self.client.post(reverse("manual-entry"), {
            "name": "Hand logged", "printed_at": "2026-12-25 10:00",
            "grams_used": ["12"], "slicer_hex": ["#FF0000"], "printer": str(self.printer.pk),
        })
        log = PrintLog.objects.get(name="Hand logged")
        self.assertEqual(log.printer, self.printer)
        self.assertFalse(log.auto_logged)

    def test_manual_entry_without_printer_leaves_it_blank(self):
        self.client.post(reverse("manual-entry"), {
            "name": "No printer", "printed_at": "2026-12-25 10:00",
            "grams_used": ["12"], "slicer_hex": ["#FF0000"], "printer": "",
        })
        self.assertIsNone(PrintLog.objects.get(name="No printer").printer)

    def test_gcode_upload_saves_printer(self):
        upload = SimpleUploadedFile("cube.gcode", _MULTI_COLOR_GCODE, content_type="text/plain")
        self.client.post(reverse("log-print"), {"source_file": upload, "printer": str(self.printer.pk)})
        log = PrintLog.objects.get(name="cube.gcode")
        self.assertEqual(log.printer, self.printer)
        self.assertFalse(log.auto_logged)

    def test_history_edit_sets_and_clears_printer(self):
        log = PrintLog.objects.create(name="Fix me", printed_at=timezone.now(), source="manual", status="confirmed")
        html = self.client.get(reverse("print-history")).content.decode()
        self.assertIn(reverse("print-printer-edit", args=[log.pk]), html)

        self.client.post(reverse("print-printer-edit", args=[log.pk]), {"printer": str(self.printer.pk)})
        log.refresh_from_db()
        self.assertEqual(log.printer, self.printer)
        self.assertFalse(log.auto_logged)

        self.client.post(reverse("print-printer-edit", args=[log.pk]), {"printer": ""})
        log.refresh_from_db()
        self.assertIsNone(log.printer)


class InstallableAppTests(TestCase):
    """Chrome needs a public manifest and a service worker with a fetch handler
    before it offers a real install (not a home-screen shortcut)."""

    def test_manifest_is_public_and_complete(self):
        response = self.client.get(reverse("web-manifest"))
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response["Content-Type"], "application/manifest+json")
        manifest = response.json()
        self.assertEqual(manifest["display"], "standalone")
        self.assertEqual(manifest["start_url"], "/")
        self.assertNotIn("prefer_related_applications", manifest)
        sizes = {icon["sizes"] for icon in manifest["icons"]}
        self.assertEqual(sizes, {"192x192", "512x512"})

    def test_service_worker_is_public_with_root_scope_and_fetch_handler(self):
        response = self.client.get(reverse("service-worker"))
        self.assertEqual(response.status_code, 200)
        self.assertTrue(response["Content-Type"].startswith("application/javascript"))
        self.assertEqual(response["Service-Worker-Allowed"], "/")
        body = response.content.decode()
        self.assertIn('addEventListener("fetch"', body)
        self.assertIn(reverse("offline"), body)

    def test_offline_page_is_public(self):
        self.assertEqual(self.client.get(reverse("offline")).status_code, 200)

    def test_manifest_linked_in_head_of_login_and_app_pages(self):
        login = self.client.get(reverse("login")).content.decode()
        self.client.force_login(User.objects.create_user(username="installer", password="pw"))
        dashboard = self.client.get(reverse("dashboard")).content.decode()
        for html in (login, dashboard):
            head = html.split("</head>")[0]
            self.assertIn('rel="manifest"', head)
            self.assertIn(reverse("service-worker"), head)
        self.assertIn("data-install-app", dashboard)
