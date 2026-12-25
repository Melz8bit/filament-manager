"""Persistent local MQTT connections to every active Printer, keeping each row's
status snapshot current in the DB. Entry point for `manage.py printer_listener`.

Local-network only (requires LAN Only Mode on the printer) — no Bambu cloud
involved. One PrinterConnection per printer; reconnects automatically via paho-mqtt's
built-in retry, and periodically re-requests a full status dump ('pushall') in case a
delta update was ever missed.
"""
import json
import logging
import ssl
import time

import paho.mqtt.client as mqtt
from django.utils import timezone

from .auto_print import auto_create_print_log, auto_fail_print_log, reconcile_active_tray
from .bambu_status import active_tray_label, extract_status_fields, is_fresh_failure, is_fresh_print_start
from .models import Printer, PrintLog

logger = logging.getLogger(__name__)

PUSHALL_INTERVAL = 60
RECHECK_PRINTERS_INTERVAL = 30


class PrinterConnection:
    def __init__(self, printer_id, name, ip_address, access_code, serial_number):
        self.printer_id = printer_id
        self.name = name
        self.ip_address = ip_address
        self.serial_number = serial_number
        self.merged = {}
        self._last_pushall = 0.0
        # The print log auto-created for the job currently running, until its active
        # tray has been settled (see _maybe_settle_active_tray). Not persisted: a
        # listener restart mid-print just skips the tray check for that one job.
        self._unsettled_log_id = None

        self.client = mqtt.Client(mqtt.CallbackAPIVersion.VERSION2, client_id=f"filament-tracker-{serial_number}")
        self.client.username_pw_set("bblp", access_code)
        self.client.tls_set(cert_reqs=ssl.CERT_NONE, tls_version=ssl.PROTOCOL_TLS_CLIENT)
        self.client.tls_insecure_set(True)
        self.client.reconnect_delay_set(min_delay=1, max_delay=30)
        self.client.on_connect = self._on_connect
        self.client.on_message = self._on_message
        self.client.on_disconnect = self._on_disconnect

    def start(self):
        try:
            self.client.connect(self.ip_address, 8883, keepalive=15)
        except OSError:
            logger.exception("Printer %s: initial connect failed", self.name)
            Printer.objects.filter(pk=self.printer_id).update(is_connected=False)
            return
        self.client.loop_start()

    def stop(self):
        self.client.loop_stop()
        self.client.disconnect()

    def maybe_request_pushall(self):
        if time.time() - self._last_pushall > PUSHALL_INTERVAL:
            self._request_pushall()

    def _request_pushall(self):
        self._last_pushall = time.time()
        topic = f"device/{self.serial_number}/request"
        self.client.publish(topic, json.dumps({"pushing": {"sequence_id": "0", "command": "pushall"}}))

    def _on_connect(self, client, userdata, flags, reason_code, properties=None):
        ok = reason_code == 0 or (hasattr(reason_code, "is_failure") and not reason_code.is_failure)
        logger.info("Printer %s: connect %s (%s)", self.name, "ok" if ok else "FAILED", reason_code)
        if ok:
            client.subscribe(f"device/{self.serial_number}/report", qos=0)
            self._request_pushall()
            Printer.objects.filter(pk=self.printer_id).update(is_connected=True)
        else:
            Printer.objects.filter(pk=self.printer_id).update(is_connected=False)

    def _on_disconnect(self, client, userdata, flags, reason_code, properties=None):
        logger.info("Printer %s: disconnected (%s)", self.name, reason_code)
        Printer.objects.filter(pk=self.printer_id).update(is_connected=False)

    def _on_message(self, client, userdata, msg):
        try:
            payload = json.loads(msg.payload.decode("utf-8", errors="replace"))
        except (ValueError, UnicodeDecodeError):
            logger.warning("Printer %s: unparseable MQTT payload", self.name)
            return

        previous_state = self.merged.get("print", {}).get("gcode_state")

        for section, data in payload.items():
            if isinstance(data, dict):
                self.merged.setdefault(section, {}).update(data)
            else:
                self.merged[section] = data

        fields = extract_status_fields(self.merged)
        fields["is_connected"] = True
        fields["last_seen_at"] = timezone.now()
        Printer.objects.filter(pk=self.printer_id).update(**fields)

        new_state = self.merged.get("print", {}).get("gcode_state")
        if is_fresh_print_start(previous_state, new_state):
            self._handle_fresh_print_start()
        elif is_fresh_failure(previous_state, new_state):
            self._unsettled_log_id = None
            self._handle_fresh_failure(fields.get("current_layer"))

        if new_state == "RUNNING":
            # This message's own layer_num, not the merged one — merged state still
            # holds the previous job's last layer until the printer reports a new one.
            print_part = payload.get("print")
            self._maybe_settle_active_tray(print_part.get("layer_num") if isinstance(print_part, dict) else None)
        elif new_state not in ("PAUSE", None):
            self._unsettled_log_id = None

    def _maybe_settle_active_tray(self, current_layer):
        """Once the print reaches layer 1 — filament is definitely loaded from the tray
        it'll actually use, not whatever was left in the hotend from a previous job —
        point the print at the Printers-tab spool for that tray. Only the first
        observation counts, so an AMS auto-refill rolling over to a backup spool later
        doesn't move the whole print."""
        if self._unsettled_log_id is None or not current_layer:
            return
        tray_label = active_tray_label(self.merged)
        if tray_label is None:
            return
        log_id, self._unsettled_log_id = self._unsettled_log_id, None
        try:
            reconcile_active_tray(log_id, tray_label)
        except Exception:
            logger.exception("Printer %s: failed to reconcile active tray for print log #%s", self.name, log_id)

    def _handle_fresh_print_start(self):
        print_section = self.merged.get("print", {})
        gcode_file = print_section.get("gcode_file")
        subtask_name = print_section.get("subtask_name")
        if not gcode_file:
            logger.warning("Printer %s: print started but no gcode_file in state yet, skipping auto-log", self.name)
            return
        try:
            printer = Printer.objects.get(pk=self.printer_id)
            print_log = auto_create_print_log(printer, gcode_file, subtask_name)
            self._unsettled_log_id = print_log.pk if print_log else None
        except Exception:
            logger.exception("Printer %s: failed to auto-create print log", self.name)

    def _handle_fresh_failure(self, failed_layer):
        if not failed_layer:
            logger.warning("Printer %s: print failed but no layer number reported, skipping auto-fail", self.name)
            return
        try:
            print_log = (
                PrintLog.objects.filter(
                    printer_id=self.printer_id, auto_logged=True,
                    status__in=["pending_assignment", "confirmed"],
                )
                .order_by("-printed_at")
                .first()
            )
            if print_log is None:
                logger.warning("Printer %s: print failed but no open auto-created print log to mark", self.name)
                return
            auto_fail_print_log(print_log, failed_layer)
        except Exception:
            logger.exception("Printer %s: failed to auto-mark print as failed", self.name)


def run_listener():
    connections = {}

    def sync_connections():
        active = {p.pk: p for p in Printer.objects.filter(is_active=True)}

        for printer_id in list(connections):
            if printer_id not in active:
                logger.info("Printer %s: no longer active, disconnecting", connections[printer_id].name)
                connections.pop(printer_id).stop()

        for printer_id, printer in active.items():
            if printer_id not in connections:
                logger.info("Printer %s: starting connection", printer.name)
                conn = PrinterConnection(
                    printer.pk, printer.name, printer.ip_address,
                    printer.access_code, printer.serial_number,
                )
                connections[printer_id] = conn
                conn.start()

    sync_connections()
    last_sync = time.time()

    try:
        while True:
            time.sleep(5)
            now = time.time()
            if now - last_sync > RECHECK_PRINTERS_INTERVAL:
                sync_connections()
                last_sync = now
            for conn in connections.values():
                conn.maybe_request_pushall()
    except KeyboardInterrupt:
        pass
    finally:
        for conn in connections.values():
            conn.stop()
