import html as html_lib
import json
import re
import urllib.request
from collections import Counter
from datetime import timedelta
from decimal import Decimal, InvalidOperation
from itertools import groupby

from django.contrib.auth.decorators import login_required
from django.views.decorators.http import require_POST
from django.contrib.auth.mixins import LoginRequiredMixin
from django.contrib import messages
from django.core.files.base import ContentFile
from django.http import HttpResponse, Http404, JsonResponse
from django.shortcuts import render, get_object_or_404, redirect
from django.urls import reverse, reverse_lazy
from urllib.parse import urlencode
from django.utils import timezone
from django.utils.html import format_html
from django.templatetags.static import static
from django.views import View
from django.views.decorators.cache import cache_control
from django.contrib.auth.views import PasswordChangeView
from django.views.generic import ListView, CreateView, UpdateView

from django.contrib.auth.models import User
from django.db import transaction
from django.db.models import Exists, OuterRef, Sum
from django.db.models.functions import TruncDate, TruncWeek

from .forms import SpoolForm, FilamentProductForm, AccountForm, PrintSaleForm, PrinterForm
from .bambu_commands import push_filament_setting
from .models import Spool, PrintLog, PrintSpool, FilamentProduct, PrintSale, Printer, PrinterSlotAssignment


class AccountView(LoginRequiredMixin, UpdateView):
    model = User
    form_class = AccountForm
    template_name = 'tracker/account.html'
    success_url = reverse_lazy('account')

    def get_object(self):
        return self.request.user

    def form_valid(self, form):
        messages.success(self.request, 'Account updated.')
        return super().form_valid(form)


class AccountPasswordChangeView(LoginRequiredMixin, PasswordChangeView):
    template_name = 'tracker/password_change.html'
    success_url = reverse_lazy('account')

    def form_valid(self, form):
        messages.success(self.request, 'Password changed successfully.')
        return super().form_valid(form)


def _title_from_url_slug(url):
    """Extract a model name from the URL path for known 3D printing sites."""
    from urllib.parse import urlparse, unquote
    parsed = urlparse(url)
    host = parsed.netloc.lower().replace("www.", "")
    segment = parsed.path.rstrip("/").split("/")[-1]

    if host in ("makerworld.com", "printables.com"):
        # paths like /en/models/2599617-parametric-organizer or /model/123456-my-model
        name = re.sub(r"^\d+-", "", segment)
        # If only digits remain (no slug text was stripped), fall through to network fetch
        if not name or name.isdigit():
            return ""
        return name.replace("-", " ").title()

    if host == "thingiverse.com":
        # paths like /thing:123456 — no name in slug
        return ""

    if host == "thangs.com":
        # paths like /designer/user/3d-model/Title%20Here-1234567
        decoded = unquote(segment)
        name = re.sub(r"-\d+$", "", decoded).strip()
        return name if name and not name.isdigit() else ""

    return ""


def _fetch_printables_title(model_id):
    """Fetch a Printables model title via their public GraphQL API."""
    gql = json.dumps({"query": "{ print(id: " + model_id + ") { name } }"}).encode("utf-8")
    req = urllib.request.Request(
        "https://api.printables.com/graphql/",
        data=gql,
        headers={
            "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36",
            "Content-Type": "application/json",
            "Referer": "https://www.printables.com/",
        },
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=6) as resp:
        data = json.loads(resp.read().decode("utf-8"))
    return data.get("data", {}).get("print", {}).get("name", "")


def _fetch_page_title(url):
    from urllib.parse import urlparse
    parsed = urlparse(url)
    host = parsed.netloc.lower().replace("www.", "")

    # Try slug extraction first (instant, no network needed)
    title = _title_from_url_slug(url)
    if title:
        # Printables: upgrade slug title to real title via GraphQL (preserves special chars)
        if host == "printables.com":
            segment = parsed.path.rstrip("/").split("/")[-1]
            m = re.match(r"^(\d+)", segment)
            if m:
                try:
                    api_title = _fetch_printables_title(m.group(1))
                    if api_title:
                        return api_title
                except Exception:
                    pass
        return title

    # Fallback: fetch the page and read <title> or og:title
    try:
        headers = {
            "User-Agent": (
                "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                "AppleWebKit/537.36 (KHTML, like Gecko) "
                "Chrome/120.0.0.0 Safari/537.36"
            ),
            "Accept": "text/html,application/xhtml+xml",
            "Accept-Language": "en-US,en;q=0.9",
        }
        req = urllib.request.Request(url, headers=headers)
        with urllib.request.urlopen(req, timeout=5) as resp:
            raw = resp.read(32768).decode("utf-8", errors="ignore")
        # og:title first (more accurate on SPAs with SSR)
        m = re.search(
            r'<meta[^>]+property=["\']og:title["\'][^>]+content=["\'](.*?)["\']',
            raw, re.IGNORECASE,
        ) or re.search(
            r'<meta[^>]+content=["\'](.*?)["\'][^>]+property=["\']og:title["\']',
            raw, re.IGNORECASE,
        )
        if m:
            return html_lib.unescape(m.group(1).strip())
        m = re.search(r"<title[^>]*>(.*?)</title>", raw, re.IGNORECASE | re.DOTALL)
        if m:
            return html_lib.unescape(m.group(1).strip())
    except Exception:
        pass
    return ""


def _fetch_makerworld_filaments(url):
    """
    Query the MakerWorld API for per-plate filament usage.
    Returns list[dict] with grams/hex/material (same format as parsers),
    or [] if the URL is not MakerWorld or on any error.
    """
    from urllib.parse import urlparse
    parsed = urlparse(url)
    host = parsed.netloc.lower().replace("www.", "")
    if host != "makerworld.com":
        return []

    # Extract numeric model ID from path: /en/models/2978237-slug or /2978237
    segments = [s for s in parsed.path.split("/") if s]
    if not segments:
        return []
    m = re.match(r"^(\d+)", segments[-1])
    if not m:
        return []
    model_id = m.group(1)

    # Extract instance ID from fragment: #profileId-3341125
    instance_id = None
    if parsed.fragment:
        fm = re.search(r"profileId[:\-](\d+)", parsed.fragment)
        if fm:
            instance_id = int(fm.group(1))

    try:
        api_url = "https://makerworld.com/api/v1/design-service/design/" + model_id
        headers = {
            "User-Agent": (
                "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                "AppleWebKit/537.36 (KHTML, like Gecko) "
                "Chrome/125.0.0.0 Safari/537.36"
            ),
            "Accept": "application/json, */*",
            "Referer": "https://makerworld.com/",
        }
        req = urllib.request.Request(api_url, headers=headers)
        with urllib.request.urlopen(req, timeout=8) as resp:
            data = json.loads(resp.read().decode("utf-8"))
    except Exception:
        return []

    instances = data.get("instances", [])
    if not instances:
        return []

    # Pick the instance matching the URL fragment, then defaultInstanceId, then first
    instance = None
    if instance_id:
        instance = next((i for i in instances if i.get("id") == instance_id), None)
    if instance is None:
        default_id = data.get("defaultInstanceId")
        if default_id:
            instance = next((i for i in instances if i.get("id") == default_id), None)
    if instance is None:
        instance = instances[0]

    plates = instance.get("extention", {}).get("modelInfo", {}).get("plates", [])

    # Aggregate grams per (hex, material) across all plates
    totals = {}
    for plate in plates:
        for f in plate.get("filaments", []):
            hex_val = f.get("color", "")
            if not hex_val.startswith("#"):
                hex_val = "#" + hex_val
            material = f.get("type", "")
            try:
                grams = float(f.get("usedG", 0))
            except (ValueError, TypeError):
                continue
            key = (hex_val, material)
            totals[key] = totals.get(key, 0.0) + grams

    return [
        {"grams": grams, "hex": hex_val, "material": material}
        for (hex_val, material), grams in totals.items()
        if grams > 0
    ]


from .constants import LOW_STOCK_THRESHOLD_G, PRINT_NAME_MAX_LENGTH
from .parsers import parse_3mf, parse_gcode, estimate_remaining_by_layer
from .utils import parse_filament_product, is_filament_product, rank_spools_by_material_and_color, generate_spool_label_png


def _is_mobile_request(request):
    return bool(re.search(r"Mobi", request.META.get("HTTP_USER_AGENT", "")))


def _build_slot_dict(ps, all_spools, preferred_spool_id=None):
    """Build the template context for one spool-assignment row, including whether the
    selected spool has enough remaining_g to cover the slot — used to flag it in the UI
    up front rather than relying on client-side JS alone."""
    # The preferred spool (e.g. the Printers-tab slot's spool on an auto-created print)
    # may be missing from all_spools because it's already at 0g — fall back to ranking
    # rather than leaving the browser to default to the first spool alphabetically.
    if preferred_spool_id and any(s.pk == preferred_spool_id for s in all_spools):
        best_pk = preferred_spool_id
    else:
        ranked = rank_spools_by_material_and_color(ps.slicer_hex, ps.slicer_material, all_spools)
        best_pk = ranked[0].pk if ranked else None
    best_spool = next((s for s in all_spools if s.pk == best_pk), None)
    insufficient = bool(best_spool) and float(best_spool.remaining_g) < float(ps.grams_used)
    return {
        "print_spool": ps,
        "spools": all_spools,
        "best_pk": best_pk,
        "insufficient": insufficient,
        "best_remaining": best_spool.remaining_g if best_spool else None,
        "shortfall": (float(ps.grams_used) - float(best_spool.remaining_g)) if insufficient else 0,
    }


@login_required
@require_POST
def toggle_theme(request):
    current = request.session.get("theme", "light")
    request.session["theme"] = "light" if current == "dark" else "dark"
    return redirect(request.META.get("HTTP_REFERER") or "dashboard")


@login_required
def calculator(request):
    return render(request, "tracker/calculator.html", {
        "prefill_item": request.GET.get("item", ""),
        "prefill_grams": request.GET.get("grams", ""),
        "prefill_price": request.GET.get("price", ""),
    })


class PrintSaleCreateView(LoginRequiredMixin, View):
    def post(self, request):
        item = request.POST.get("item_description", "").strip()
        if not item:
            messages.error(request, "Item description is required to save.")
            return redirect("calculator")

        def _decimal(name):
            try:
                return Decimal(request.POST.get(name, "0") or "0")
            except InvalidOperation:
                return Decimal("0")

        def _float(name):
            try:
                return float(request.POST.get(name, "0") or 0)
            except (ValueError, TypeError):
                return 0.0

        sale_price = None
        sale_price_raw = request.POST.get("sale_price", "").strip()
        if sale_price_raw:
            try:
                sale_price = Decimal(sale_price_raw)
            except InvalidOperation:
                sale_price = None

        PrintSale.objects.create(
            item_description=item[:200],
            printer=request.POST.get("printer", "").strip()[:60],
            filament_g=_float("filament_g"),
            print_hours=_float("print_hours"),
            material_cost=_decimal("material_cost"),
            labor_cost=_decimal("labor_cost"),
            other_cost=_decimal("other_cost"),
            sale_price=sale_price,
            notes=request.POST.get("notes", "").strip()[:200],
        )
        messages.success(request, f'Saved "{item}" to the Sales Log.')
        return redirect("sales-log")


class SalesLogListView(LoginRequiredMixin, ListView):
    model = PrintSale
    template_name = "tracker/sales_log.html"
    context_object_name = "sales"

    def get_context_data(self, **kwargs):
        ctx = super().get_context_data(**kwargs)
        sales = list(self.object_list)
        sold = [s for s in sales if s.sale_price is not None]

        ctx["total_prints"] = len(sales)
        ctx["total_revenue"] = sum((s.sale_price for s in sold), Decimal("0"))
        ctx["total_cost"] = sum((s.total_cost for s in sales), Decimal("0"))
        ctx["total_profit"] = sum((s.profit for s in sold), Decimal("0"))
        ctx["avg_sale_price"] = ctx["total_revenue"] / len(sold) if sold else None
        ctx["avg_profit"] = ctx["total_profit"] / len(sold) if sold else None

        margins = [s.margin_pct for s in sold if s.margin_pct is not None]
        ctx["avg_margin"] = sum(margins) / len(margins) if margins else None

        printers = [s.printer for s in sales if s.printer]
        ctx["most_used_printer"] = Counter(printers).most_common(1)[0][0] if printers else None
        return ctx


class PrintSaleUpdateView(LoginRequiredMixin, UpdateView):
    model = PrintSale
    form_class = PrintSaleForm
    template_name = "tracker/sale_form.html"
    success_url = reverse_lazy("sales-log")

    def form_valid(self, form):
        messages.success(self.request, "Sale updated.")
        return super().form_valid(form)


class PrintSaleDeleteView(LoginRequiredMixin, View):
    def post(self, request, pk):
        get_object_or_404(PrintSale, pk=pk).delete()
        return redirect("sales-log")


_CHART_W, _CHART_H = 600, 160
_CHART_PAD = 8
_CHART_PAD_TOP = 20  # extra headroom so the end-point value label never clips against the top edge
_CHART_ACCENT = "#4f46e5"  # indigo-600, matches the app's accent throughout


def _usage_chart(period="week", periods=12):
    """Grams printed per day or week (confirmed prints), for a line chart."""
    today = timezone.localdate()

    if period == "week":
        range_start = today - timedelta(weeks=periods - 1)
        anchor = range_start - timedelta(days=range_start.weekday())  # Monday of that week
        step = timedelta(weeks=1)
        rows = (
            PrintSpool.objects.filter(
                print_log__status="confirmed",
                print_log__printed_at__date__gte=anchor,
            )
            .annotate(bucket=TruncWeek("print_log__printed_at"))
            .values("bucket")
            .annotate(total=Sum("grams_used"))
        )
        totals_by_bucket = {row["bucket"].date(): float(row["total"]) for row in rows}
    else:
        anchor = today - timedelta(days=periods - 1)
        step = timedelta(days=1)
        rows = (
            PrintSpool.objects.filter(
                print_log__status="confirmed",
                print_log__printed_at__date__gte=anchor,
            )
            .annotate(bucket=TruncDate("print_log__printed_at"))
            .values("bucket")
            .annotate(total=Sum("grams_used"))
        )
        totals_by_bucket = {row["bucket"]: float(row["total"]) for row in rows}

    series = []
    for i in range(periods):
        bucket_date = anchor + step * i
        series.append({"date": bucket_date, "value": totals_by_bucket.get(bucket_date, 0.0)})

    max_val = max((w["value"] for w in series), default=0) or 1
    usable_w = _CHART_W - 2 * _CHART_PAD
    usable_h = _CHART_H - _CHART_PAD_TOP - _CHART_PAD
    n = len(series)

    points = []
    for i, w in enumerate(series):
        x = _CHART_PAD + (usable_w * i / (n - 1) if n > 1 else 0)
        y = _CHART_PAD_TOP + usable_h - (w["value"] / max_val * usable_h)
        if period == "week":
            week_start = w["date"]
            week_end = week_start + timedelta(days=6)
            if week_start.month == week_end.month:
                label = f"Week of {week_start.strftime('%b')} {week_start.day}–{week_end.day}"
            else:
                label = f"Week of {week_start.strftime('%b')} {week_start.day} – {week_end.strftime('%b')} {week_end.day}"
        else:
            label = w["date"].strftime("%b") + " " + str(w["date"].day)
        points.append({
            "x": round(x, 1),
            "y": round(y, 1),
            "label": label,
            "value": round(w["value"]),
        })

    baseline_y = _CHART_PAD_TOP + usable_h
    polyline = " ".join(f"{p['x']},{p['y']}" for p in points)
    area = (
        f"M{points[0]['x']},{baseline_y} "
        + " ".join(f"L{p['x']},{p['y']}" for p in points)
        + f" L{points[-1]['x']},{baseline_y} Z"
    )

    grid_mid_y = round(_CHART_PAD_TOP + usable_h / 2, 1)

    return {
        "width": _CHART_W,
        "height": _CHART_H,
        "left_x": _CHART_PAD,
        "right_x": _CHART_W - _CHART_PAD,
        "points": points,
        "end_point": points[-1],
        "polyline": polyline,
        "area_path": area,
        "grid_0_y": round(baseline_y, 1),
        "grid_mid_y": grid_mid_y,
        "grid_max_y": _CHART_PAD_TOP,
        "label_0_y": round(baseline_y + 3, 1),
        "label_mid_y": round(grid_mid_y + 3, 1),
        "label_max_y": _CHART_PAD_TOP + 9,
        "mid_label": round(max_val / 2),
        "max_label": round(max_val),
        "accent": _CHART_ACCENT,
    }


def _ranked_bars(rows, label_fn, value_key="total", color_fn=None):
    """Turn annotated queryset rows into ranked-bar rows with a color and a %-of-max width."""
    rows = list(rows)
    max_val = max((row[value_key] or 0 for row in rows), default=0) or 1
    bars = []
    for row in rows:
        value = float(row[value_key] or 0)
        bars.append({
            "label": label_fn(row),
            "value": value,
            "pct": round(value / max_val * 100, 1),
            "color": color_fn(row) if color_fn else _CHART_ACCENT,
        })
    return bars


def _siblings(**filters):
    """Other-spools-of-the-same-filament subquery (same brand, color and material)."""
    return Exists(Spool.objects.filter(
        brand=OuterRef("brand"), color_name=OuterRef("color_name"), material=OuterRef("material"), **filters,
    ))


def _visible_spools():
    """Spools worth listing: an empty one is hidden while another spool of the same
    filament still has some left. Shared by the inventory and the dashboard's Low
    Stock card so the two always agree."""
    return Spool.objects.annotate(has_live_sibling=_siblings(remaining_g__gt=0)).exclude(
        remaining_g=0, has_live_sibling=True
    )


def _low_stock(spools):
    """Narrows to low spools that no well-stocked spool of the same filament covers."""
    return (
        spools.annotate(has_well_stocked_sibling=_siblings(remaining_g__gte=LOW_STOCK_THRESHOLD_G))
        .filter(remaining_g__lt=LOW_STOCK_THRESHOLD_G)
        .exclude(has_well_stocked_sibling=True)
    )


@login_required
def dashboard(request):
    low_stock_spools = _low_stock(_visible_spools()).order_by("remaining_g")
    total_grams = (
        PrintSpool.objects.filter(print_log__status="confirmed")
        .aggregate(total=Sum("grams_used"))["total"] or 0
    )
    recent_prints = (
        PrintLog.objects.filter(status="confirmed")
        .select_related("printer")
        .prefetch_related("spools_used__spool")
        .order_by("-printed_at")[:5]
    )
    pending_assignment_prints = (
        PrintLog.objects.filter(status="pending_assignment").order_by("-printed_at")
    )

    color_rows = (
        PrintSpool.objects.filter(print_log__status="confirmed", spool__isnull=False)
        .values("spool__material", "spool__color_name", "spool__color_hex")
        .annotate(total=Sum("grams_used"))
        .order_by("-total")[:8]
    )
    color_breakdown = _ranked_bars(
        color_rows,
        label_fn=lambda r: f"{r['spool__material']} — {r['spool__color_name']}",
        color_fn=lambda r: r["spool__color_hex"],
    )

    return render(request, "tracker/dashboard.html", {
        "total_spools": Spool.objects.count(),
        "low_stock_spools": low_stock_spools,
        "confirmed_prints": PrintLog.objects.filter(status="confirmed").count(),
        "total_grams": total_grams,
        "queued_count": PrintLog.objects.filter(status="queued").count(),
        "recent_prints": recent_prints,
        "pending_assignment_prints": pending_assignment_prints,
        "usage_chart_weekly": _usage_chart(period="week", periods=12),
        "usage_chart_daily": _usage_chart(period="day", periods=30),
        "color_breakdown": color_breakdown,
    })


class SpoolListView(LoginRequiredMixin, ListView):
    model = Spool
    template_name = "tracker/spool_list.html"
    context_object_name = "spools"

    _SORT_MAP = {
        "brand_asc":      ("brand", "color_name"),
        "brand_desc":     ("-brand", "-color_name"),
        "color_asc":      ("color_name",),
        "color_desc":     ("-color_name",),
        "material_asc":   ("material", "brand"),
        "material_desc":  ("-material", "-brand"),
        "remaining_asc":  ("remaining_g",),
        "remaining_desc": ("-remaining_g",),
    }

    def get_queryset(self):
        qs = _visible_spools()
        if brand := self.request.GET.get("brand"):
            qs = qs.filter(brand=brand)
        if material := self.request.GET.get("material"):
            qs = qs.filter(material=material)
        if color := self.request.GET.get("color"):
            qs = qs.filter(color_name__icontains=color)
        if self.request.GET.get("low_stock"):
            qs = _low_stock(qs)
        order = self._SORT_MAP.get(self.request.GET.get("sort", "brand_asc"), ("brand", "color_name"))
        return qs.order_by(*order)

    def get(self, request, *args, **kwargs):
        if "view" in request.GET:
            request.session["spool_view"] = request.GET["view"]
        return super().get(request, *args, **kwargs)

    def get_context_data(self, **kwargs):
        ctx = super().get_context_data(**kwargs)
        ctx["brands"] = Spool.objects.values_list("brand", flat=True).distinct().order_by("brand")
        ctx["materials"] = Spool.objects.values_list("material", flat=True).distinct().order_by("material")
        ctx["total_count"] = Spool.objects.count()
        ctx["f"] = self.request.GET
        default_view = "grouped" if _is_mobile_request(self.request) else "cards"
        view_mode = self.request.session.get("spool_view", default_view)
        ctx["view_mode"] = view_mode
        if view_mode == "grouped":
            spools_sorted = sorted(
                ctx["spools"],
                key=lambda s: (s.brand, s.color_name, s.material, -s.remaining_g),
            )
            groups = []
            for key, group_iter in groupby(
                spools_sorted, key=lambda s: (s.brand, s.color_name, s.material)
            ):
                spool_list = list(group_iter)
                groups.append({
                    "brand": key[0],
                    "color_name": key[1],
                    "material": key[2],
                    "color_hex": spool_list[0].color_hex,
                    "spools": spool_list,
                    "total_remaining": sum(s.remaining_g for s in spool_list),
                })
            ctx["groups"] = groups
        return ctx


class SpoolCreateView(LoginRequiredMixin, CreateView):
    model = Spool
    form_class = SpoolForm
    template_name = "tracker/spool_form.html"
    success_url = reverse_lazy("spool-list")

    def get_context_data(self, **kwargs):
        ctx = super().get_context_data(title="Add Spool", **kwargs)
        ctx["products"] = FilamentProduct.objects.all()
        return ctx

    def form_valid(self, form):
        response = super().form_valid(form)
        sku = form.cleaned_data.get("sku", "").strip()
        if sku:
            FilamentProduct.objects.get_or_create(
                sku=sku,
                defaults={
                    "brand": form.cleaned_data["brand"],
                    "material": form.cleaned_data["material"],
                    "color_name": form.cleaned_data["color_name"],
                    "color_hex": form.cleaned_data["color_hex"],
                    "full_weight_g": form.cleaned_data["full_weight_g"],
                    "diameter_mm": form.cleaned_data["diameter_mm"],
                },
            )
        return response


class SpoolUpdateView(LoginRequiredMixin, UpdateView):
    model = Spool
    form_class = SpoolForm
    template_name = "tracker/spool_form.html"
    success_url = reverse_lazy("spool-list")

    def get_context_data(self, **kwargs):
        return super().get_context_data(title=f"Edit {self.object}", **kwargs)


class SpoolCardView(LoginRequiredMixin, View):
    def get(self, request, pk):
        spool = get_object_or_404(Spool, pk=pk)
        return render(request, "tracker/partials/spool_card.html", {"spool": spool})


class SpoolMarkEmptyView(LoginRequiredMixin, View):
    """Zero out a spool's remaining_g without deleting it — keeps the roll's purchase
    history, SKU/label and cost data around for reference, just flags it as used up."""

    def post(self, request, pk):
        spool = get_object_or_404(Spool, pk=pk)
        spool.remaining_g = 0
        spool.save()
        if request.htmx:
            return render(request, "tracker/partials/spool_card.html", {"spool": spool})
        messages.success(request, f"{spool} marked as empty.")
        return redirect("spool-list")


class SpoolDeleteView(LoginRequiredMixin, View):
    def get(self, request, pk):
        spool = get_object_or_404(Spool, pk=pk)
        return render(request, "tracker/spool_confirm_delete.html", {"spool": spool})

    def post(self, request, pk):
        spool = get_object_or_404(Spool, pk=pk)
        spool.delete()
        if request.htmx:
            return HttpResponse("")
        messages.success(request, "Spool deleted.")
        return redirect("spool-list")


class SkuLookupView(LoginRequiredMixin, View):
    def get(self, request):
        sku = re.sub(r"[^A-Za-z0-9]", "", request.GET.get("sku", ""))
        if len(sku) < 4:
            return HttpResponse("")
        try:
            product = FilamentProduct.objects.get(sku__iexact=sku)
        except FilamentProduct.DoesNotExist:
            return render(request, "tracker/partials/sku_result.html", {"not_found": True, "sku": sku})
        return render(request, "tracker/partials/sku_result.html", {"product": product})


class SpoolLabelView(LoginRequiredMixin, View):
    """A single spool's printable label — QR code + SKU + identifying text, as a PNG."""
    def get(self, request, pk):
        spool = get_object_or_404(Spool, pk=pk)
        if not spool.sku:
            raise Http404("This spool has no SKU yet.")
        png = generate_spool_label_png(spool)
        response = HttpResponse(png, content_type="image/png")
        if request.GET.get("download"):
            response["Content-Disposition"] = f'attachment; filename="spool-{spool.pk}-{spool.sku}.png"'
        return response


class SpoolLabelsListView(LoginRequiredMixin, ListView):
    """Every spool's label in one place, for printing/downloading in bulk."""
    model = Spool
    template_name = "tracker/spool_labels.html"
    context_object_name = "spools"

    def get_queryset(self):
        return Spool.objects.order_by("brand", "color_name", "material")

    def get_context_data(self, **kwargs):
        ctx = super().get_context_data(**kwargs)
        ctx["missing_sku"] = [s for s in ctx["spools"] if not s.sku]
        return ctx


class FilamentProductListView(LoginRequiredMixin, ListView):
    model = FilamentProduct
    template_name = "tracker/filament_product_list.html"
    context_object_name = "products"


class FilamentProductUpdateView(LoginRequiredMixin, UpdateView):
    model = FilamentProduct
    form_class = FilamentProductForm
    template_name = "tracker/filament_product_form.html"
    success_url = reverse_lazy("filament-product-list")

    def get_context_data(self, **kwargs):
        return super().get_context_data(title=f"Edit {self.object}", **kwargs)


class FilamentProductDeleteView(LoginRequiredMixin, View):
    def post(self, request, pk):
        get_object_or_404(FilamentProduct, pk=pk).delete()
        return redirect("filament-product-list")


def _enrich_printer_trays(printers):
    """Attach each printer's current AMS trays, enriched with whichever Spool the
    user has told the app is actually loaded there (PrinterSlotAssignment) — the
    printer's own feed only knows color/material, not a link to the library."""
    printers = list(printers)
    for printer in printers:
        assigned = {a.slot: a.spool for a in printer.slot_assignments.select_related("spool")}
        printer.enriched_trays = [
            {**tray, "assigned_spool": assigned.get(tray["slot"])}
            for tray in printer.ams_trays
        ]
    return printers


class PrinterListView(LoginRequiredMixin, ListView):
    model = Printer
    template_name = "tracker/printer_list.html"
    context_object_name = "printers"

    def get_queryset(self):
        return _enrich_printer_trays(super().get_queryset())


class PrinterStatusPartialView(LoginRequiredMixin, View):
    """Just the status cards, for HTMX polling refresh — the printer_listener
    management command updates these rows independently in the background."""
    def get(self, request):
        return render(request, "tracker/partials/printer_status_cards.html", {
            "printers": _enrich_printer_trays(Printer.objects.all()),
        })


class PrinterCreateView(LoginRequiredMixin, CreateView):
    model = Printer
    form_class = PrinterForm
    template_name = "tracker/printer_form.html"
    success_url = reverse_lazy("printer-list")

    def get_context_data(self, **kwargs):
        return super().get_context_data(title="Add Printer", **kwargs)


class PrinterUpdateView(LoginRequiredMixin, UpdateView):
    model = Printer
    form_class = PrinterForm
    template_name = "tracker/printer_form.html"
    success_url = reverse_lazy("printer-list")

    def get_context_data(self, **kwargs):
        return super().get_context_data(title=f"Edit {self.object}", **kwargs)


class PrinterDeleteView(LoginRequiredMixin, View):
    def post(self, request, pk):
        get_object_or_404(Printer, pk=pk).delete()
        messages.success(request, "Printer removed.")
        return redirect("printer-list")


class PrinterSlotsView(LoginRequiredMixin, View):
    """Lets the user tell the app which physical spool is loaded into each of a
    printer's AMS slots (plus its external holder) — not detectable from the printer
    itself, which only reports color/material per slot, not a link to the library."""

    def _slot_labels(self, printer):
        # Slot list comes from the printer's own last-reported trays, so it adapts to
        # whatever AMS configuration it actually has instead of assuming 4+external.
        labels = [t["slot"] for t in printer.ams_trays]
        return labels or ["Slot 1", "Slot 2", "Slot 3", "Slot 4", "External"]

    def get(self, request, pk):
        printer = get_object_or_404(Printer, pk=pk)
        assignments = {a.slot: a.spool_id for a in printer.slot_assignments.all()}
        trays_by_slot = {t["slot"]: t for t in printer.ams_trays}
        all_spools = Spool.objects.filter(remaining_g__gt=0).order_by("brand", "color_name", "material")

        slots = []
        for i, label in enumerate(self._slot_labels(printer)):
            tray = trays_by_slot.get(label, {})
            slots.append({
                "label": label,
                "field_name": f"spool_{i}",
                "reported_material": tray.get("material", ""),
                "reported_color": tray.get("color_hex", ""),
                "is_empty": tray.get("is_empty", True),
                "assigned_spool_id": assignments.get(label),
            })

        return render(request, "tracker/printer_slots.html", {
            "printer": printer,
            "slots": slots,
            "spools": all_spools,
        })

    def post(self, request, pk):
        printer = get_object_or_404(Printer, pk=pk)
        labels = self._slot_labels(printer)
        assigned_spools = {}  # label -> Spool, only where one was actually selected

        with transaction.atomic():
            for i, label in enumerate(labels):
                spool_id = request.POST.get(f"spool_{i}", "").strip()
                assignment, _ = PrinterSlotAssignment.objects.update_or_create(
                    printer=printer, slot=label,
                    defaults={"spool_id": spool_id or None},
                )
                if assignment.spool_id:
                    assigned_spools[label] = assignment.spool

        messages.success(request, f"Spool assignments saved for {printer.name}.")

        # Best-effort: push each assigned spool's real color/material back to the
        # printer so Bambu Studio/Handy's own display matches our mapping. Needs
        # Developer Mode in addition to LAN Only Mode — failing here never blocks the
        # save above, which is the part that actually matters for inventory tracking.
        push_failures = []
        for label, spool in assigned_spools.items():
            ok, detail = push_filament_setting(printer, label, spool)
            if not ok:
                push_failures.append(f"{label}: {detail}")
        if push_failures:
            messages.warning(
                request,
                f"Saved, but couldn't update the printer's own display for: {'; '.join(push_failures)}",
            )

        return redirect("printer-list")


MAX_UPLOAD_BYTES = 50 * 1024 * 1024  # 50 MB

_ZIP_MAGIC = b"PK\x03\x04"


def _validate_upload(uploaded_file):
    """Return (source, error_str). source is 'threemf' | 'gcode'; error_str is None on success."""
    if uploaded_file.size > MAX_UPLOAD_BYTES:
        return None, "File too large (max 50 MB)."

    name = uploaded_file.name.lower()
    header = uploaded_file.read(512)
    uploaded_file.seek(0)

    if name.endswith(".3mf"):
        if not header.startswith(_ZIP_MAGIC):
            return None, "Invalid .3mf file (not a valid ZIP archive)."
        return "threemf", None
    elif name.endswith(".gcode"):
        try:
            header.decode("utf-8")
        except UnicodeDecodeError:
            return None, "Invalid .gcode file (not valid UTF-8 text)."
        return "gcode", None
    else:
        return None, "Unsupported file type. Upload a .3mf or .gcode file."


def _printer_picker_context(selected=None):
    """Context for the optional "Printer" picker on Log a Print / Manual Entry."""
    return {"printers": Printer.objects.order_by("name"), "selected_printer_id": selected}


def _printer_from_post(request):
    raw = request.POST.get("printer", "").strip()
    return Printer.objects.filter(pk=raw).first() if raw.isdigit() else None


class LogPrintView(LoginRequiredMixin, View):
    def get(self, request):
        return render(request, "tracker/log_print.html", _printer_picker_context())

    def post(self, request):
        uploaded_file = request.FILES.get("source_file")
        source_url = request.POST.get("source_url", "").strip()
        name = request.POST.get("name", "").strip()
        printer = _printer_from_post(request)

        if uploaded_file:
            source, error = _validate_upload(uploaded_file)
            if error:
                messages.error(request, error)
                return render(request, "tracker/log_print.html", _printer_picker_context(request.POST.get("printer")))

            slots = parse_3mf(uploaded_file) if source == "threemf" else parse_gcode(uploaded_file)
            if not slots:
                messages.error(request, "No filament data found in that file.")
                return render(request, "tracker/log_print.html", _printer_picker_context(request.POST.get("printer")))

            print_log = PrintLog.objects.create(
                name=(name or uploaded_file.name)[:PRINT_NAME_MAX_LENGTH],
                printed_at=timezone.now(),
                source=source,
                source_file=uploaded_file,
                status="pending_assignment",
                printer=printer,
            )

        elif source_url:
            slots = _fetch_makerworld_filaments(source_url)
            if slots:
                # MakerWorld with filament data — go straight to spool assignment
                print_log = PrintLog.objects.create(
                    name=(name or _fetch_page_title(source_url) or source_url)[:PRINT_NAME_MAX_LENGTH],
                    printed_at=timezone.now(),
                    source="threemf",
                    source_url=source_url,
                    status="pending_assignment",
                    printer=printer,
                )
            else:
                # Other sites — fetch title and hand off to manual entry
                title = (name or _fetch_page_title(source_url) or "")[:PRINT_NAME_MAX_LENGTH]
                messages.info(request, "Filament data isn't available for this URL — enter it manually below.")
                params = {"name": title, "source_url": source_url}
                if printer:
                    params["printer"] = printer.pk
                qs = urlencode(params)
                return redirect(reverse("manual-entry") + "?" + qs)

        else:
            messages.error(request, "Please upload a file or enter a URL.")
            return render(request, "tracker/log_print.html", _printer_picker_context(request.POST.get("printer")))

        for slot in slots:
            PrintSpool.objects.create(
                print_log=print_log,
                grams_used=slot["grams"],
                slicer_hex=slot["hex"],
                slicer_material=slot.get("material", ""),
            )

        return redirect("spool-assignment", pk=print_log.pk)


class SpoolAssignmentView(LoginRequiredMixin, View):
    def get(self, request, pk):
        print_log = get_object_or_404(PrintLog, pk=pk)
        all_spools = list(Spool.objects.filter(remaining_g__gt=0).order_by("brand", "color_name", "material", "remaining_g"))
        slots = [_build_slot_dict(ps, all_spools, preferred_spool_id=ps.spool_id) for ps in print_log.spools_used.all()]
        return render(request, "tracker/spool_assignment.html", {
            "print_log": print_log,
            "slots": slots,
        })

    def post(self, request, pk):
        print_log = get_object_or_404(PrintLog, pk=pk)
        all_spools_used = list(print_log.spools_used.all())

        # Validate every requested deduction up front — nothing gets saved unless every
        # slot's chosen spool(s) can actually cover it, so a spool's remaining_g can
        # never be driven negative (or silently floored to 0, hiding the shortfall).
        errors = []
        plan = []  # (ps, spool, primary_grams, cont_spool_or_None, cont_grams)
        for ps in all_spools_used:
            spool_id = request.POST.get(f"spool_{ps.pk}")
            cont_spool_id = request.POST.get(f"continuation_spool_{ps.pk}")
            if not spool_id:
                continue
            spool = get_object_or_404(Spool, pk=spool_id)
            needed = float(ps.grams_used)
            if cont_spool_id:
                cont_spool = get_object_or_404(Spool, pk=cont_spool_id)
                primary_grams = min(float(spool.remaining_g), needed)
                cont_grams = needed - primary_grams
                if cont_grams > float(cont_spool.remaining_g) + 1e-6:
                    errors.append(
                        f'"{ps.slicer_hex}" needs {needed:.1f}g but the selected spools only '
                        f'have {spool.remaining_g:.1f}g + {cont_spool.remaining_g:.1f}g = '
                        f'{spool.remaining_g + cont_spool.remaining_g:.1f}g available.'
                    )
                    continue
                plan.append((ps, spool, primary_grams, cont_spool, cont_grams))
            else:
                if needed > float(spool.remaining_g) + 1e-6:
                    errors.append(
                        f'"{ps.slicer_hex}" needs {needed:.1f}g but {spool.brand} — {spool.color_name} '
                        f'only has {spool.remaining_g:.1f}g left. Use Split to add a replacement spool.'
                    )
                    continue
                plan.append((ps, spool, needed, None, 0))

        if errors:
            for error in errors:
                messages.error(request, error)
            all_spools = list(Spool.objects.filter(remaining_g__gt=0).order_by("brand", "color_name", "material", "remaining_g"))
            slots = []
            for ps in all_spools_used:
                posted_id = request.POST.get(f"spool_{ps.pk}")
                preferred = int(posted_id) if posted_id else None
                slots.append(_build_slot_dict(ps, all_spools, preferred_spool_id=preferred))
            return render(request, "tracker/spool_assignment.html", {
                "print_log": print_log,
                "slots": slots,
            }, status=400)

        with transaction.atomic():
            for ps, spool, primary_grams, cont_spool, cont_grams in plan:
                if cont_spool:
                    ps.spool = spool
                    ps.grams_used = primary_grams
                    ps.save()
                    PrintSpool.objects.create(
                        print_log=print_log,
                        spool=cont_spool,
                        grams_used=cont_grams,
                        slicer_hex=ps.slicer_hex,
                        slicer_material=ps.slicer_material,
                    )
                    spool.remaining_g = spool.remaining_g - primary_grams
                    spool.save()
                    cont_spool.remaining_g = cont_spool.remaining_g - cont_grams
                    cont_spool.save()
                else:
                    spool.remaining_g = spool.remaining_g - primary_grams
                    spool.save()
                    ps.spool = spool
                    ps.save()
            print_log.status = "confirmed"
            print_log.save()
        messages.success(request, f'"{print_log.name}" confirmed. Inventory updated.')
        return redirect("print-history")


class QueueListView(LoginRequiredMixin, ListView):
    template_name = "tracker/queue_list.html"
    context_object_name = "queued_prints"

    def get_queryset(self):
        return PrintLog.objects.filter(status="queued").order_by("-created_at")


class QueueAddView(LoginRequiredMixin, View):
    def get(self, request):
        return render(request, "tracker/queue_add.html")

    def post(self, request):
        url = request.POST.get("source_url", "").strip()
        name = request.POST.get("name", "").strip()
        notes = request.POST.get("queue_notes", "").strip()

        if not url:
            messages.error(request, "Please paste a URL.")
            return render(request, "tracker/queue_add.html")

        # Fetch title from URL if name not provided
        if not name:
            name = _fetch_page_title(url) or url
        name = name[:PRINT_NAME_MAX_LENGTH]

        print_log = PrintLog.objects.create(
            name=name,
            printed_at=timezone.now(),
            source="threemf",
            source_url=url,
            queue_notes=notes,
            status="queued",
        )

        # Auto-fetch filament data from MakerWorld API if available
        slots = _fetch_makerworld_filaments(url)
        for slot in slots:
            PrintSpool.objects.create(
                print_log=print_log,
                grams_used=slot["grams"],
                slicer_hex=slot["hex"],
                slicer_material=slot.get("material", ""),
            )

        if slots:
            messages.success(request, "Added to queue with filament data from MakerWorld.")
        else:
            messages.success(request, "Added to queue.")
        return redirect("queue-list")


class QueueUploadView(LoginRequiredMixin, View):
    def post(self, request, pk):
        print_log = get_object_or_404(PrintLog, pk=pk, status="queued")
        uploaded_file = request.FILES.get("source_file")

        if not uploaded_file:
            messages.error(request, "Please select a file.")
            return redirect("queue-list")

        source, error = _validate_upload(uploaded_file)
        if error:
            messages.error(request, error)
            return redirect("queue-list")

        slots = parse_3mf(uploaded_file) if source == "threemf" else parse_gcode(uploaded_file)

        if not slots:
            messages.error(request, "No filament data found in that file.")
            return redirect("queue-list")

        # Clear any PrintSpools from a previous upload attempt on this queue item
        print_log.spools_used.all().delete()

        print_log.source = source
        print_log.source_file = uploaded_file
        # Keep status "queued" — item stays in queue until assignment is confirmed
        print_log.save()

        for slot in slots:
            PrintSpool.objects.create(
                print_log=print_log,
                grams_used=slot["grams"],
                slicer_hex=slot["hex"],
                slicer_material=slot.get("material", ""),
            )

        return redirect("spool-assignment", pk=print_log.pk)


class QueueEditView(LoginRequiredMixin, View):
    def get(self, request, pk):
        entry = get_object_or_404(PrintLog, pk=pk, status="queued")
        return render(request, "tracker/queue_edit.html", {"entry": entry})

    def post(self, request, pk):
        entry = get_object_or_404(PrintLog, pk=pk, status="queued")
        url = request.POST.get("source_url", "").strip()
        name = request.POST.get("name", "").strip()
        notes = request.POST.get("queue_notes", "").strip()
        if not url:
            messages.error(request, "Please paste a URL.")
            return render(request, "tracker/queue_edit.html", {"entry": entry})
        entry.name = (name or url)[:PRINT_NAME_MAX_LENGTH]
        entry.source_url = url
        entry.queue_notes = notes
        entry.save()
        messages.success(request, "Queue entry updated.")
        return redirect("queue-list")


class QueueDeleteView(LoginRequiredMixin, View):
    def get(self, request, pk):
        entry = get_object_or_404(PrintLog, pk=pk, status="queued")
        return render(request, "tracker/partials/queue_confirm_delete.html", {"entry": entry})

    def post(self, request, pk):
        entry = get_object_or_404(PrintLog, pk=pk, status="queued")
        entry.delete()
        if request.htmx:
            return HttpResponse("")
        return redirect("queue-list")


class QueueFetchTitleView(LoginRequiredMixin, View):
    def get(self, request):
        url = request.GET.get("source_url", "").strip()
        title = (_fetch_page_title(url) if url else "") or ""
        title = title[:PRINT_NAME_MAX_LENGTH]
        return HttpResponse(format_html(
            '<input type="text" id="name" name="name" value="{}" '
            'placeholder="e.g. Articulated Dragon" maxlength="{}" '
            'class="block w-full rounded-md border-gray-300 shadow-sm '
            'focus:border-indigo-500 focus:ring-indigo-500 sm:text-sm">',
            title, PRINT_NAME_MAX_LENGTH,
        ))


class PrintHistoryView(LoginRequiredMixin, ListView):
    model = PrintLog
    template_name = "tracker/print_history.html"
    context_object_name = "prints"
    paginate_by = 25

    def get_queryset(self):
        qs = (
            PrintLog.objects.filter(status__in=["confirmed", "failed", "cancelled"])
            .select_related("printer")
            .prefetch_related("spools_used__spool")
            .order_by("-printed_at")
        )
        if material := self.request.GET.get("material"):
            qs = qs.filter(spools_used__spool__material=material)
        if spool_id := self.request.GET.get("spool"):
            qs = qs.filter(spools_used__spool__id=spool_id)
        if date_from := self.request.GET.get("date_from"):
            qs = qs.filter(printed_at__date__gte=date_from)
        if date_to := self.request.GET.get("date_to"):
            qs = qs.filter(printed_at__date__lte=date_to)
        return qs.distinct()

    def get_context_data(self, **kwargs):
        ctx = super().get_context_data(**kwargs)
        ctx["materials"] = (
            Spool.objects.values_list("material", flat=True).distinct().order_by("material")
        )
        ctx["spools"] = Spool.objects.order_by("brand", "color_name")
        ctx["printers"] = Printer.objects.order_by("name")
        ctx["f"] = self.request.GET
        # ?edit=<pk> (linked from the dashboard's Recent Prints) opens that print's
        # Edit Spools panel on load.
        edit_raw = self.request.GET.get("edit", "")
        ctx["edit_pk"] = int(edit_raw) if edit_raw.isdigit() else None
        return ctx


class PrintFailedView(LoginRequiredMixin, View):
    """Mark a confirmed print as failed and return the unused portion of each
    assigned spool to inventory."""

    def post(self, request, pk):
        print_log = get_object_or_404(PrintLog, pk=pk, status="confirmed")

        layer_raw = request.POST.get("failed_layer", "").strip()
        percent_raw = request.POST.get("failed_percent", "").strip()

        failed_layer = None
        if layer_raw:
            try:
                failed_layer = int(layer_raw)
            except ValueError:
                messages.error(request, "Layer number must be a whole number.")
                return redirect("print-history")
            if failed_layer < 1:
                messages.error(request, "Layer number must be at least 1.")
                return redirect("print-history")

        failed_percent = None
        if percent_raw:
            try:
                failed_percent = float(percent_raw)
            except ValueError:
                messages.error(request, "Percent complete must be a number.")
                return redirect("print-history")
            if not (0 <= failed_percent <= 100):
                messages.error(request, "Percent complete must be between 0 and 100.")
                return redirect("print-history")

        remaining_by_key = None
        total_layers = None
        display_percent = failed_percent
        uniform_remaining_fraction = None

        if failed_layer is not None:
            if not print_log.source_file or print_log.source not in ("threemf", "gcode"):
                messages.error(request, "No gcode/3mf file saved for this print — enter percent complete instead.")
                return redirect("print-history")
            print_log.source_file.open("rb")
            try:
                remaining_by_key, total_layers = estimate_remaining_by_layer(
                    print_log.source_file, print_log.source, failed_layer
                )
            finally:
                print_log.source_file.close()
            if not total_layers:
                messages.error(request, "This file has no per-layer data to calculate from — enter percent complete instead.")
                return redirect("print-history")
            if remaining_by_key is None:
                messages.error(request, f"Layer number must be between 1 and {total_layers}.")
                return redirect("print-history")
            display_percent = round((failed_layer / total_layers) * 100, 1)
        elif failed_percent is not None:
            uniform_remaining_fraction = 1 - (failed_percent / 100)
        else:
            messages.error(request, "Enter a layer number or percent complete.")
            return redirect("print-history")

        with transaction.atomic():
            for ps in print_log.spools_used.all():
                if remaining_by_key is not None:
                    fraction = remaining_by_key.get((ps.slicer_hex, ps.slicer_material))
                    if fraction is None:
                        # Unmatched slot (shouldn't normally happen) — fall back to the
                        # print's overall layer progress as a reasonable estimate.
                        fraction = 1 - (failed_layer / total_layers)
                else:
                    fraction = uniform_remaining_fraction

                remaining_grams = max(0.0, min(float(ps.grams_used), float(ps.grams_used) * fraction))
                ps.grams_returned = remaining_grams
                ps.save()

                if ps.spool:
                    ps.spool.remaining_g = min(
                        ps.spool.full_weight_g, ps.spool.remaining_g + remaining_grams
                    )
                    ps.spool.save()

            print_log.status = "failed"
            print_log.failed_at_layer = failed_layer
            print_log.failed_total_layers = total_layers
            print_log.failed_at_percent = display_percent
            print_log.save()

        messages.success(request, f'"{print_log.name}" marked as failed. Unused filament returned to inventory.')
        return redirect("print-history")


class PrintCancelView(LoginRequiredMixin, View):
    """One-click cancel for a print that was sent to the printer but never actually
    started — unlike a partial Fail, the entire assigned amount of every spool is
    credited back since nothing was extruded."""

    def post(self, request, pk):
        print_log = get_object_or_404(PrintLog, pk=pk, status="confirmed")

        with transaction.atomic():
            for ps in print_log.spools_used.all():
                remaining_grams = float(ps.grams_used)
                ps.grams_returned = remaining_grams
                ps.save()

                if ps.spool:
                    ps.spool.remaining_g = min(
                        ps.spool.full_weight_g, ps.spool.remaining_g + remaining_grams
                    )
                    ps.spool.save()

            print_log.status = "cancelled"
            print_log.save()

        messages.success(request, f'"{print_log.name}" cancelled. Filament returned to inventory.')
        return redirect("print-history")


class PrintUnfailView(LoginRequiredMixin, View):
    """Undo a mistaken 'Failed Print' or 'Cancel Print' — restores status to confirmed
    and reverses the grams credited back to each spool. Exact inverse of
    PrintFailedView.post / PrintCancelView.post."""

    def post(self, request, pk):
        print_log = get_object_or_404(PrintLog, pk=pk, status__in=["failed", "cancelled"])

        with transaction.atomic():
            for ps in print_log.spools_used.all():
                if ps.spool and ps.grams_returned:
                    ps.spool.remaining_g = max(0.0, ps.spool.remaining_g - ps.grams_returned)
                    ps.spool.save()
                ps.grams_returned = 0
                ps.save()

            print_log.status = "confirmed"
            print_log.failed_at_layer = None
            print_log.failed_total_layers = None
            print_log.failed_at_percent = None
            print_log.save()

        messages.success(request, f'"{print_log.name}" restored to confirmed. Credited filament removed from inventory again.')
        return redirect("print-history")


class PrintSpoolEditView(LoginRequiredMixin, View):
    """Corrects which physical spool was credited for one slot of an already-
    confirmed/failed/cancelled print — e.g. a printer-driven auto-created print
    trusted the AMS slot mapping, but a different spool was actually loaded at
    print time. Reconciles inventory: the amount already deducted (grams_used
    minus any grams_returned from a Fail/Cancel) is added back to the old spool
    and deducted from the new one."""

    def post(self, request, pk):
        ps = get_object_or_404(
            PrintSpool.objects.select_related("spool", "print_log"),
            pk=pk, print_log__status__in=["confirmed", "failed", "cancelled"],
        )
        new_spool_id = request.POST.get("spool", "").strip()
        new_spool = get_object_or_404(Spool, pk=new_spool_id) if new_spool_id else None
        deducted = float(ps.grams_used) - float(ps.grams_returned)

        if new_spool and new_spool_id != str(ps.spool_id) and deducted > float(new_spool.remaining_g):
            messages.error(
                request,
                f"{new_spool} only has {new_spool.remaining_g:.0f}g left — this slot needs {deducted:.0f}g.",
            )
            return redirect("print-history")

        with transaction.atomic():
            old_spool = ps.spool
            if old_spool and deducted:
                old_spool.remaining_g = min(old_spool.full_weight_g, old_spool.remaining_g + deducted)
                old_spool.save()
            if new_spool and deducted:
                new_spool.remaining_g = max(0.0, new_spool.remaining_g - deducted)
                new_spool.save()
            ps.spool = new_spool
            ps.save()

        messages.success(request, "Spool assignment updated.")
        return redirect("print-history")


class PrintPrinterEditView(LoginRequiredMixin, View):
    """Sets or corrects which printer ran a print from Print History. Doesn't touch
    auto_logged, so a hand-picked printer never makes a manual print eligible for
    auto-fail."""

    def post(self, request, pk):
        print_log = get_object_or_404(PrintLog, pk=pk)
        print_log.printer = _printer_from_post(request)
        print_log.save(update_fields=["printer", "updated_at"])
        messages.success(request, "Printer updated.")
        return redirect("print-history")


class PrintDuplicateView(LoginRequiredMixin, View):
    """Re-print the same model: copies the source file and each slot's required
    color/material/grams into a new pending_assignment print, pre-selecting the
    same physical spool used last time (if it's still around) as the assignment
    screen's default — the user can still change it before confirming."""

    def post(self, request, pk):
        original = get_object_or_404(PrintLog, pk=pk)

        new_source_file = None
        file_copy_failed = False
        if original.source_file:
            try:
                original.source_file.open("rb")
                try:
                    data = original.source_file.read()
                finally:
                    original.source_file.close()
            except OSError:
                # The file isn't reachable from here (e.g. local dev pointed at a print
                # that was only ever uploaded through the deployed site, which has its
                # own separate uploads volume) — duplicate everything else anyway and
                # just skip the file instead of failing the whole action.
                file_copy_failed = True
            else:
                filename = original.source_file.name.rsplit("/", 1)[-1]
                new_source_file = ContentFile(data, name=filename)

        new_print_log = PrintLog.objects.create(
            name=original.name,
            printed_at=timezone.now(),
            source=original.source,
            source_file=new_source_file,
            source_url=original.source_url,
            status="pending_assignment",
        )
        for ps in original.spools_used.all():
            PrintSpool.objects.create(
                print_log=new_print_log,
                grams_used=ps.grams_used,
                slicer_hex=ps.slicer_hex,
                slicer_material=ps.slicer_material,
                spool=ps.spool,
            )

        if file_copy_failed:
            messages.warning(request, f'"{original.name}" duplicated, but its source file couldn\'t be read — the new print has no gcode/3mf attached. Spool amounts were still copied.')
        else:
            messages.success(request, f'"{original.name}" duplicated — pick spools to confirm the new print.')
        return redirect("spool-assignment", pk=new_print_log.pk)


class SlotRowView(LoginRequiredMixin, View):
    def get(self, request):
        return render(request, "tracker/partials/slot_row.html")


class SpoolSlotRowView(LoginRequiredMixin, View):
    """Returns a single assignment slot row (used to restore after a cancelled split)."""
    def get(self, request, pk):
        ps = get_object_or_404(PrintSpool, pk=pk)
        all_spools = list(Spool.objects.filter(remaining_g__gt=0).order_by("brand", "color_name", "material", "remaining_g"))
        return render(request, "tracker/partials/spool_slot_row.html", {
            "slot": _build_slot_dict(ps, all_spools),
        })


class SplitSpoolSlotView(LoginRequiredMixin, View):
    """GET: inline split form. POST: validate, delete original, create sub-slots."""
    def _build_slot(self, ps, all_spools):
        # If a spool was pre-assigned during split, keep it selected
        return _build_slot_dict(ps, all_spools, preferred_spool_id=ps.spool_id)

    def get(self, request, pk):
        ps = get_object_or_404(PrintSpool, pk=pk)
        all_spools = list(Spool.objects.filter(remaining_g__gt=0).order_by("brand", "color_name", "material", "remaining_g"))
        return render(request, "tracker/partials/split_slot_form.html", {
            "ps": ps,
            "all_spools": all_spools,
        })

    def post(self, request, pk):
        ps = get_object_or_404(PrintSpool, pk=pk)
        original_grams = float(ps.grams_used)
        original_material = ps.slicer_material

        spool_id_list = request.POST.getlist("split_spool")
        grams_list = request.POST.getlist("split_grams")

        splits, total = [], 0.0
        for spool_id, g in zip(spool_id_list, grams_list):
            try:
                grams = float(g)
            except (ValueError, TypeError):
                continue
            if grams <= 0:
                continue
            spool = None
            if spool_id:
                try:
                    spool = Spool.objects.get(pk=spool_id)
                except Spool.DoesNotExist:
                    pass
            splits.append({
                "spool": spool,
                "hex": spool.color_hex if spool else ps.slicer_hex,
                "grams": grams,
            })
            total += grams

        all_spools = list(Spool.objects.filter(remaining_g__gt=0).order_by("brand", "color_name", "material", "remaining_g"))

        if len(splits) < 2:
            return render(request, "tracker/partials/split_slot_form.html", {
                "ps": ps, "all_spools": all_spools,
                "error": "Enter grams for at least 2 sub-slots.",
            })
        if abs(total - original_grams) > 0.5:
            return render(request, "tracker/partials/split_slot_form.html", {
                "ps": ps, "all_spools": all_spools,
                "error": f"Sub-slot grams total {total:.1f}g but must equal {original_grams:.1f}g.",
            })

        print_log = ps.print_log
        ps.delete()

        new_slots = []
        for split in splits:
            new_ps = PrintSpool.objects.create(
                print_log=print_log,
                grams_used=split["grams"],
                slicer_hex=split["hex"],
                slicer_material=original_material,
                spool=split["spool"],
            )
            new_slots.append(self._build_slot(new_ps, all_spools))

        return render(request, "tracker/partials/spool_slot_rows.html", {"slots": new_slots})


class ManualEntryView(LoginRequiredMixin, View):
    def get(self, request):
        return render(request, "tracker/manual_entry.html", {
            "now": timezone.now().strftime("%Y-%m-%d %H:%M"),
            "prefilled_name": request.GET.get("name", ""),
            "prefilled_url": request.GET.get("source_url", ""),
            **_printer_picker_context(request.GET.get("printer")),
        })

    def post(self, request):
        name = request.POST.get("name", "").strip()
        source_url = request.POST.get("source_url", "").strip()
        printed_at_raw = request.POST.get("printed_at", "").strip()
        grams_list = request.POST.getlist("grams_used")
        hex_list = request.POST.getlist("slicer_hex")

        if not name:
            messages.error(request, "Print name is required.")
            return render(request, "tracker/manual_entry.html", {
                "now": timezone.now().strftime("%Y-%m-%d %H:%M"),
                "prefilled_name": name,
                "prefilled_url": source_url,
                **_printer_picker_context(request.POST.get("printer")),
            })

        slots = []
        for g, h in zip(grams_list, hex_list):
            try:
                grams = float(g)
                if grams > 0:
                    slots.append({"grams": grams, "hex": h or ""})
            except (ValueError, TypeError):
                pass

        if not slots:
            messages.error(request, "Add at least one color slot with grams > 0.")
            return render(request, "tracker/manual_entry.html", {
                "now": timezone.now().strftime("%Y-%m-%d %H:%M"),
                "prefilled_name": name,
                "prefilled_url": source_url,
                **_printer_picker_context(request.POST.get("printer")),
            })

        try:
            from django.utils.dateparse import parse_datetime
            printed_at = parse_datetime(printed_at_raw) or timezone.now()
        except Exception:
            printed_at = timezone.now()

        print_log = PrintLog.objects.create(
            name=name[:PRINT_NAME_MAX_LENGTH],
            printed_at=printed_at,
            source="manual",
            source_url=source_url,
            status="pending_assignment",
            printer=_printer_from_post(request),
        )
        for slot in slots:
            PrintSpool.objects.create(
                print_log=print_log,
                grams_used=slot["grams"],
                slicer_hex=slot["hex"],
                slicer_material=slot.get("material", ""),
            )

        return redirect("spool-assignment", pk=print_log.pk)


# --- Installable app (Android/Chrome) -------------------------------------------
# All three are public: browsers fetch the manifest and service worker without
# cookies, and none of them holds anything private.

@cache_control(max_age=3600)
def web_manifest(request):
    return JsonResponse({
        "id": "/",
        "name": "Filament Tracker",
        "short_name": "Filament",
        "start_url": "/",
        "scope": "/",
        "display": "standalone",
        "theme_color": "#4338ca",
        "background_color": "#f3f4f6",
        "icons": [
            {"src": static(f"app-icon-{size}.png"), "sizes": f"{size}x{size}", "type": "image/png", "purpose": purpose}
            for size in (192, 512) for purpose in ("any", "maskable")
        ],
    }, content_type="application/manifest+json")


@cache_control(no_cache=True)
def service_worker(request):
    """Chrome only offers its Install prompt when a service worker with a fetch
    handler controls the page. This one goes to the network for everything and only
    steps in when a page can't load at all, showing an offline notice. It never
    caches signed-in pages."""
    response = render(request, "tracker/service_worker.js", {"offline_url": reverse("offline")},
                      content_type="application/javascript")
    response["Service-Worker-Allowed"] = "/"
    return response


def offline(request):
    return render(request, "tracker/offline.html")
