from datetime import timedelta
from decimal import Decimal

from django.db import models
from django.utils import timezone

from .constants import LOW_STOCK_THRESHOLD_G


class FilamentProduct(models.Model):
    """Reusable product template built from scanned/entered SKUs."""
    sku = models.CharField(max_length=100, unique=True, db_index=True)
    brand = models.CharField(max_length=100)
    material = models.CharField(max_length=50)
    color_name = models.CharField(max_length=100, blank=True)
    color_hex = models.CharField(max_length=7, default='#808080')
    full_weight_g = models.PositiveIntegerField(default=1000)
    diameter_mm = models.DecimalField(max_digits=4, decimal_places=2, default=Decimal('1.75'))

    class Meta:
        ordering = ['brand', 'material', 'color_name']

    def __str__(self):
        return f"{self.brand} {self.material} {self.color_name} ({self.sku})"


class Spool(models.Model):
    sku = models.CharField(max_length=100, blank=True)
    brand = models.CharField(max_length=100)
    material = models.CharField(max_length=50)
    color_name = models.CharField(max_length=100)
    color_hex = models.CharField(max_length=7)
    full_weight_g = models.PositiveIntegerField()
    diameter_mm = models.DecimalField(max_digits=4, decimal_places=2, default=Decimal('1.75'))
    remaining_g = models.FloatField()
    price_paid = models.DecimalField(max_digits=8, decimal_places=2)
    purchase_date = models.DateField()
    notes = models.TextField(blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ["brand", "color_name"]

    def __str__(self):
        return f"{self.brand} {self.color_name} ({self.material})"

    @property
    def remaining_percent(self):
        if self.full_weight_g == 0:
            return 0
        return min(round((self.remaining_g / self.full_weight_g) * 100, 1), 100)

    @property
    def is_low_stock(self):
        return self.remaining_g < LOW_STOCK_THRESHOLD_G

    @property
    def price_per_kg(self):
        if self.full_weight_g == 0:
            return Decimal("0")
        return self.price_paid / self.full_weight_g * 1000


class PrintLog(models.Model):
    name = models.CharField(max_length=200)
    printed_at = models.DateTimeField()
    source = models.CharField(
        max_length=20,
        choices=[
            ("threemf", "3MF"),
            ("gcode", "G-code"),
            ("manual", "Manual"),
            ("script", "Script"),
        ],
    )
    source_file = models.FileField(blank=True, upload_to="prints/")
    source_url = models.CharField(max_length=500, blank=True)
    status = models.CharField(
        max_length=50,
        choices=[
            ("queued", "Queued"),
            ("pending_assignment", "Pending Assignment"),
            ("confirmed", "Confirmed"),
            ("failed", "Failed"),
            ("cancelled", "Cancelled"),
        ],
        default="pending_assignment",
    )
    queue_notes = models.TextField(blank=True)
    notes = models.TextField(blank=True)
    printer = models.ForeignKey(
        "Printer", null=True, blank=True, on_delete=models.SET_NULL,
        help_text="Which printer ran this print — set automatically for prints logged from a printer's live feed, or picked by hand.",
    )
    auto_logged = models.BooleanField(
        default=False,
        help_text="Created from a printer's live feed. Only these are auto-failed when that printer reports a failure.",
    )
    failed_at_layer = models.PositiveIntegerField(null=True, blank=True)
    failed_total_layers = models.PositiveIntegerField(null=True, blank=True)
    failed_at_percent = models.FloatField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)


    @property
    def total_grams_used(self):
        return sum(ps.grams_used for ps in self.spools_used.all())

    @property
    def grams_printed(self):
        """Grams actually extruded before failure (equals total_grams_used for non-failed prints)."""
        return sum(ps.grams_used - ps.grams_returned for ps in self.spools_used.all())

    @property
    def cost_estimate(self):
        total = Decimal("0")
        for ps in self.spools_used.all():
            if ps.spool and ps.spool.full_weight_g > 0:
                total += ps.spool.price_paid / ps.spool.full_weight_g * Decimal(str(ps.grams_used))
        return total

    @property
    def priciest_spool_rate(self):
        """$/kg of the most expensive assigned spool used in this print, for a conservative single-material cost estimate."""
        rates = [ps.spool.price_per_kg for ps in self.spools_used.all() if ps.spool]
        return max(rates) if rates else Decimal("0")


class PrintSale(models.Model):
    """A saved cost-calculator breakdown, optionally marked sold with a sale price."""
    date = models.DateField(default=timezone.localdate)
    item_description = models.CharField(max_length=200)
    printer = models.CharField(max_length=60, blank=True)
    filament_g = models.FloatField(default=0)
    print_hours = models.FloatField(default=0)
    material_cost = models.DecimalField(max_digits=8, decimal_places=2, default=0)
    labor_cost = models.DecimalField(max_digits=8, decimal_places=2, default=0)
    other_cost = models.DecimalField(max_digits=8, decimal_places=2, default=0)
    sale_price = models.DecimalField(max_digits=8, decimal_places=2, null=True, blank=True)
    notes = models.CharField(max_length=200, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["-date", "-created_at"]

    def __str__(self):
        return self.item_description

    @property
    def total_cost(self):
        return self.material_cost + self.labor_cost + self.other_cost

    @property
    def profit(self):
        if self.sale_price is None:
            return None
        return self.sale_price - self.total_cost

    @property
    def margin_pct(self):
        if not self.sale_price:
            return None
        return (self.profit / self.sale_price) * 100


class PrintSpool(models.Model):
    spool = models.ForeignKey(Spool, null=True, blank=True, on_delete=models.SET_NULL)
    print_log = models.ForeignKey(
        PrintLog, on_delete=models.CASCADE, related_name="spools_used"
    )
    grams_used = models.FloatField()
    slicer_hex = models.CharField(max_length=7, blank=True)
    slicer_material = models.CharField(max_length=50, blank=True)
    grams_returned = models.FloatField(default=0)


class Printer(models.Model):
    """A Bambu Lab printer reachable on the local network (LAN Only Mode required).
    Connection details authenticate the local MQTT status feed; status_* fields are
    the latest snapshot written by the printer_listener management command, not
    user-editable data."""

    name = models.CharField(max_length=100)
    ip_address = models.GenericIPAddressField()
    access_code = models.CharField(max_length=50)
    serial_number = models.CharField(max_length=50, unique=True)
    is_active = models.BooleanField(default=True, help_text="Uncheck to stop the listener from connecting to this printer.")

    # Latest status snapshot — written by printer_listener, not the user.
    is_connected = models.BooleanField(default=False)
    gcode_state = models.CharField(max_length=20, blank=True)
    print_type = models.CharField(max_length=20, blank=True)
    subtask_name = models.CharField(max_length=200, blank=True)
    current_layer = models.PositiveIntegerField(null=True, blank=True)
    total_layers = models.PositiveIntegerField(null=True, blank=True)
    progress_percent = models.FloatField(null=True, blank=True)
    remaining_minutes = models.PositiveIntegerField(null=True, blank=True)
    nozzle_temp = models.FloatField(null=True, blank=True)
    bed_temp = models.FloatField(null=True, blank=True)
    ams_trays = models.JSONField(default=list, blank=True)
    last_seen_at = models.DateTimeField(null=True, blank=True)

    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ["name"]

    def __str__(self):
        return self.name

    @property
    def is_printing(self):
        return self.gcode_state in ("RUNNING", "PAUSE")

    @property
    def remaining_display(self):
        """Printer-reported time left as "1h 23m" / "45m", or "" when unknown."""
        if self.remaining_minutes is None:
            return ""
        hours, minutes = divmod(self.remaining_minutes, 60)
        return f"{hours}h {minutes}m" if hours else f"{minutes}m"

    @property
    def finish_eta(self):
        """When the print should finish, counted from the snapshot the time-left came
        from (not from now), so a stale snapshot doesn't push the estimate later."""
        if self.remaining_minutes is None or self.last_seen_at is None:
            return None
        return self.last_seen_at + timedelta(minutes=self.remaining_minutes)


class PrinterSlotAssignment(models.Model):
    """Which physical Spool is currently loaded into a printer's AMS slot (or its
    external spool holder). The printer's local API can only report a slot's color
    and material — not a link back to a specific spool in the library — so this is
    set by the user whenever they physically load a spool, not detected automatically.
    Used to show the real spool identity on the status page, and will be what Stage 2
    auto-assignment reads from."""

    printer = models.ForeignKey(Printer, on_delete=models.CASCADE, related_name="slot_assignments")
    slot = models.CharField(max_length=20)  # matches bambu_status.extract_ams_trays()'s labels: "Slot 1".."Slot 4", "External"
    spool = models.ForeignKey(Spool, null=True, blank=True, on_delete=models.SET_NULL)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        unique_together = [("printer", "slot")]
        ordering = ["printer", "slot"]

    def __str__(self):
        return f"{self.printer.name} {self.slot} = {self.spool or 'unassigned'}"
