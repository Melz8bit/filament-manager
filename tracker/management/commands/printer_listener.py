import logging

from django.core.management.base import BaseCommand

from tracker.printer_listener import run_listener


class Command(BaseCommand):
    help = "Runs persistent local MQTT connections to every active Printer, keeping their status snapshot current. Runs forever; intended as a long-lived service (see compose.yml)."

    def handle(self, *args, **options):
        # This runs as its own long-lived service (compose.yml), not inside a web
        # request, so Django's default logging config (which only wires up a console
        # handler for request/response loggers) never surfaces printer_listener's
        # logger.info() calls — without this, `docker logs` would show nothing.
        logging.basicConfig(
            level=logging.INFO,
            format="%(asctime)s %(levelname)s %(name)s: %(message)s",
        )
        self.stdout.write("printer_listener starting...")
        run_listener()
