from __future__ import annotations

import argparse
import logging
import os
import sys

# Keep this module free of Qt/PIL imports: `--toggle` runs on every keypress
# and should only cost a D-Bus round trip when the daemon is already up.
from . import APP_DISPLAY_NAME, APP_NAME, DBUS_INTERFACE, DBUS_PATH, DBUS_SERVICE, __version__
from .paths import log_path

log = logging.getLogger(__name__)


def configure_logging() -> None:
    handlers: list[logging.Handler] = [logging.StreamHandler(sys.stderr)]
    try:
        handlers.append(logging.FileHandler(log_path(), encoding="utf-8"))
    except OSError:
        pass
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
        handlers=handlers,
        force=True,
    )


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(prog=APP_NAME, description=APP_DISPLAY_NAME)
    parser.add_argument(
        "--toggle",
        action="store_true",
        help="Show or hide the history popup (starts the daemon if needed)",
    )
    parser.add_argument(
        "--version",
        action="store_true",
        help="Print the version and exit",
    )
    return parser.parse_args(argv)


def service_is_running() -> bool:
    try:
        import dbus

        return bool(dbus.SessionBus().name_has_owner(DBUS_SERVICE))
    except Exception:
        from PySide6.QtDBus import QDBusConnection

        bus = QDBusConnection.sessionBus()
        iface = bus.interface()
        if iface is None:
            return False
        reply = iface.isServiceRegistered(DBUS_SERVICE)
        return bool(reply.value()) if reply.isValid() else False


def call_toggle() -> bool:
    try:
        import dbus

        bus = dbus.SessionBus()
    except Exception as exc:
        log.debug("Session bus unavailable: %s", exc)
        return False
    # call_blocking skips the introspection round trip that get_object() does.
    for interface in (DBUS_INTERFACE, "local.bazzite_clipboard.ClipboardService"):
        try:
            bus.call_blocking(DBUS_SERVICE, DBUS_PATH, interface, "Toggle", "", ())
            return True
        except Exception as exc:
            log.debug("Toggle via %s failed: %s", interface, exc)
    return False


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    if args.version:
        print(__version__)
        return 0

    if args.toggle and call_toggle():
        return 0

    configure_logging()
    running = service_is_running()
    if args.toggle and running:
        log.warning("Daemon is running but Toggle failed; starting a visible popup anyway")
    elif running:
        log.info("%s is already running", APP_DISPLAY_NAME)
        return 0

    os.environ.setdefault("QT_QPA_PLATFORM", "wayland")
    from .daemon import run_daemon

    return run_daemon(show_on_start=args.toggle)
