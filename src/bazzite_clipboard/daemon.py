from __future__ import annotations

import logging
import os
import signal
import sys
import threading

from PySide6.QtCore import (
    ClassInfo,
    QObject,
    QSocketNotifier,
    QTimer,
    QtMsgType,
    Signal,
    Slot,
    qInstallMessageHandler,
)
from PySide6.QtDBus import QDBusAbstractAdaptor, QDBusConnection
from PySide6.QtGui import QAction, QGuiApplication
from PySide6.QtWidgets import QApplication, QMenu, QSystemTrayIcon

_SUPPRESS_FRAGMENTS = (
    "does not support setting window opacity",
)


def _qt_message_handler(mode: QtMsgType, _context: object, message: str) -> None:
    for fragment in _SUPPRESS_FRAGMENTS:
        if fragment in message:
            return
    if mode in (QtMsgType.QtWarningMsg, QtMsgType.QtCriticalMsg, QtMsgType.QtFatalMsg):
        print(f"Qt: {message}", file=sys.stderr)


qInstallMessageHandler(_qt_message_handler)

from . import APP_DISPLAY_NAME, APP_NAME, DBUS_INTERFACE, DBUS_PATH, DBUS_SERVICE
from .icon import clipboard_icon
from .popup import ClipboardPopup
from .position import install_position_hook
from .restore import restore_item
from .settings import Settings
from .store import ClipPayload, ClipboardStore, write_preview_from_blob
from .watcher import ClipboardWatcher

log = logging.getLogger(__name__)


class ClipboardService(QObject):
    def __init__(self, app: "ClipboardApp") -> None:
        super().__init__()
        self._app = app
        self.adaptor = ClipboardAdaptor(self)

    def toggle(self) -> None:
        self._app.toggle_popup()

    @Slot()
    def Toggle(self) -> None:  # noqa: N802 — fallback if adaptors are not exported
        self.toggle()


@ClassInfo({"D-Bus Interface": DBUS_INTERFACE})
class ClipboardAdaptor(QDBusAbstractAdaptor):
    def __init__(self, parent: ClipboardService) -> None:
        super().__init__(parent)

    @Slot()
    def Toggle(self) -> None:  # noqa: N802 — D-Bus method name
        parent = self.parent()
        if isinstance(parent, ClipboardService):
            parent.toggle()


class PreviewBackfill(QObject):
    """Builds missing row previews for images stored before previews existed."""

    finished = Signal()

    def start(self, missing: list) -> None:
        if not missing:
            self.finished.emit()
            return
        log.info("Building %s image previews in the background", len(missing))
        threading.Thread(target=self._run, args=(missing,), name="preview-backfill", daemon=True).start()

    def _run(self, missing: list) -> None:
        for content_hash, blob in missing:
            write_preview_from_blob(content_hash, blob)
        self.finished.emit()


class ClipboardApp:
    def __init__(self, qt_app: QApplication, show_on_start: bool = False) -> None:
        self.qt_app = qt_app
        self.settings = Settings.load()
        self.store = ClipboardStore(self.settings)
        self.popup = ClipboardPopup(self.store, self.settings)
        self.popup.restoreRequested.connect(self._restore)
        self.popup.deleteRequested.connect(self._delete)
        self.watcher = ClipboardWatcher()
        self.watcher.captured.connect(self._on_capture)
        self.service = ClipboardService(self)

        self._prune_timer = QTimer()
        self._prune_timer.setInterval(60 * 60 * 1000)
        self._prune_timer.timeout.connect(self._prune)
        self._prune_timer.start()

        self._setup_tray()
        self._register_dbus()
        hook_changed = install_position_hook()
        self.watcher.start()
        log.info("%s daemon ready", APP_DISPLAY_NAME)

        if show_on_start:
            # Give KWin a moment to load a freshly installed placement script.
            QTimer.singleShot(250 if hook_changed else 0, self.popup.show_popup)

        # Pre-build the popup rows once previews exist so the first open is instant.
        self._backfill = PreviewBackfill()
        self._backfill.finished.connect(self.popup.mark_dirty)
        self._backfill.start(self.store.images_missing_preview())

    def toggle_popup(self) -> None:
        self.popup.toggle_popup()

    def shutdown(self) -> None:
        self.popup.hide_popup()
        self.watcher.stop()
        self.store.close()
        self.qt_app.quit()

    def _setup_tray(self) -> None:
        icon = clipboard_icon()
        self.qt_app.setWindowIcon(icon)
        if not QSystemTrayIcon.isSystemTrayAvailable():
            log.info("System tray is unavailable; the daemon will keep running without an icon")
            self.tray = None
            return
        self.tray = QSystemTrayIcon(icon)
        self.tray.setToolTip(APP_DISPLAY_NAME)
        menu = QMenu()
        open_action = QAction("Open history", menu)
        open_action.triggered.connect(self.popup.show_popup)
        quit_action = QAction("Quit", menu)
        quit_action.triggered.connect(self.shutdown)
        menu.addAction(open_action)
        menu.addSeparator()
        menu.addAction(quit_action)
        self.tray.setContextMenu(menu)
        self.tray.activated.connect(self._on_tray_activated)
        self.tray.show()

    def _on_tray_activated(self, reason: QSystemTrayIcon.ActivationReason) -> None:
        if reason in (
            QSystemTrayIcon.ActivationReason.Trigger,
            QSystemTrayIcon.ActivationReason.DoubleClick,
        ):
            self.toggle_popup()

    def _register_dbus(self) -> None:
        bus = QDBusConnection.sessionBus()
        if not bus.isConnected():
            log.warning("Session bus is not connected; Ctrl+` toggle via D-Bus will not work")
            return
        if not bus.registerService(DBUS_SERVICE):
            log.warning("Could not own %s", DBUS_SERVICE)
            return
        exported = bus.registerObject(
            DBUS_PATH,
            self.service,
            QDBusConnection.RegisterOption.ExportAdaptors
            | QDBusConnection.RegisterOption.ExportAllSlots,
        )
        if not exported:
            log.warning("Could not export %s", DBUS_PATH)

    def _prune(self) -> None:
        if self.store.prune():
            self.popup.mark_dirty()

    def _on_capture(self, payload: ClipPayload) -> None:
        item = self.store.record(payload)
        if item is None:
            return
        log.info("Stored %s clipboard item (%s)", payload.kind, payload.mime)
        self.popup.item_updated(item)

    def _restore(self, item_id: int) -> None:
        item = self.store.get(item_id)
        if item is None:
            return
        if restore_item(item):
            self.store.touch(item_id)
            self.popup.hide_popup()
            self.popup.item_updated(item)
        else:
            log.error("Failed to restore clipboard item %s", item_id)

    def _delete(self, item_id: int) -> None:
        self.store.delete(item_id)
        self.popup.item_removed(item_id)


def run_daemon(show_on_start: bool) -> int:
    QGuiApplication.setDesktopFileName(APP_NAME)
    qt_app = QApplication.instance() or QApplication(sys.argv)
    qt_app.setApplicationName(APP_NAME)
    qt_app.setApplicationDisplayName(APP_DISPLAY_NAME)
    qt_app.setQuitOnLastWindowClosed(False)
    app = ClipboardApp(qt_app, show_on_start=show_on_start)

    # Make SIGTERM/SIGINT interrupt the Qt event loop instead of waiting
    # until the next Python bytecode runs.
    read_fd, write_fd = os.pipe()
    os.set_blocking(read_fd, False)
    os.set_blocking(write_fd, False)
    signal.set_wakeup_fd(write_fd)

    notifier = QSocketNotifier(read_fd, QSocketNotifier.Type.Read, qt_app)

    def _on_unix_signal() -> None:
        try:
            data = os.read(read_fd, 1024)
        except OSError:
            return
        if not data:
            return
        app.shutdown()

    notifier.activated.connect(lambda *_: _on_unix_signal())
    signal.signal(signal.SIGINT, lambda *_signum: None)
    signal.signal(signal.SIGTERM, lambda *_signum: None)
    return qt_app.exec()
