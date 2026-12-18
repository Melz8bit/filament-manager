"""Fetch a printer's actively-printing sliced file over its local FTPS access (port
990) — same LAN Only Mode credentials as MQTT, no Developer Mode needed (confirmed
empirically; FTPS worked before Developer Mode was ever enabled this session).

Used by auto_print.py once a fresh print start is detected. Best-effort: every
failure mode here returns None rather than raising, so a flaky fetch never takes
down the persistent listener connection it's called from.
"""
import ftplib
import logging
import ssl
from io import BytesIO

logger = logging.getLogger(__name__)


class _ImplicitFTPTLS(ftplib.FTP_TLS):
    """Bambu's FTPS is implicit TLS (the socket is TLS-wrapped from connect), not
    ftplib's default explicit AUTH-TLS upgrade — needs this small override."""
    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self._sock = None

    @property
    def sock(self):
        return self._sock

    @sock.setter
    def sock(self, value):
        if value is not None and not isinstance(value, ssl.SSLSocket):
            value = self.context.wrap_socket(value)
        self._sock = value


def stem_for_match(gcode_file):
    """The filename the status feed reports doesn't necessarily match what's
    actually on disk (confirmed: feed said 'Foo.gcode.3mf', the real file in cache/
    was 'Foo_plate_1.gcode' — no .3mf wrapper, a '_plate_N' infix inserted). Strip
    the extensions we know about and match on the remaining stem instead of the
    exact name."""
    name = (gcode_file or "").strip()
    for suffix in (".gcode.3mf", ".3mf", ".gcode"):
        if name.endswith(suffix):
            return name[: -len(suffix)]
    return name


def fetch_print_file(printer, gcode_file, timeout=10):
    """Returns (filename, bytes) for the real cache/ file matching gcode_file's
    stem, or None if nothing matched or the fetch failed for any reason."""
    stem = stem_for_match(gcode_file)
    if not stem:
        return None

    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    ctx.check_hostname = False
    ctx.verify_mode = ssl.CERT_NONE

    ftp = None
    try:
        ftp = _ImplicitFTPTLS(context=ctx, timeout=timeout)
        ftp.connect(printer.ip_address, 990, timeout=timeout)
        ftp.login("bblp", printer.access_code)
        ftp.prot_p()
        ftp.cwd("cache")

        names = ftp.nlst()
        candidates = sorted(
            (n for n in names if n.startswith(stem) and n.endswith(".gcode")),
            key=len,  # shortest match is the closest fit to the stem
        )
        if not candidates:
            logger.warning("Printer %s: no cache/ file matches stem %r (reported: %r)", printer.name, stem, gcode_file)
            return None

        chosen = candidates[0]
        buf = BytesIO()
        ftp.retrbinary(f"RETR {chosen}", buf.write)
        return chosen, buf.getvalue()
    except Exception:
        logger.exception("Printer %s: FTPS fetch failed for %r", printer.name, gcode_file)
        return None
    finally:
        if ftp is not None:
            try:
                ftp.quit()
            except Exception:
                pass
