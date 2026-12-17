"""Entry point:  python3 -m st2110studio [--headless | --server] [--config PATH] [-v]"""
import argparse
import signal
import sys

from .util import setup_logging


def main():
    ap = argparse.ArgumentParser(prog="st2110-studio", description="ST 2110 video/audio/ancillary streamer with NMOS and PTP control")
    ap.add_argument("--headless", action="store_true", help="run without the GUI (NMOS APIs still available)")
    ap.add_argument("--server", action="store_true",
                    help="headless media server (Docker): players + web UI on /ui, no PipeWire")
    ap.add_argument("--no-mdns", action="store_true", help="don't advertise or browse NMOS services via mDNS")
    ap.add_argument("--config", help="config file (default ~/.config/st2110-studio/config.json)")
    ap.add_argument("-v", "--verbose", action="store_true")
    args = ap.parse_args()
    setup_logging(args.verbose)

    from .core import AlreadyRunning, Studio
    try:
        studio = Studio(args.config, server=args.server)
    except AlreadyRunning as e:
        print(e, file=sys.stderr)
        if not (args.headless or args.server):
            from PySide6.QtWidgets import QApplication, QMessageBox
            app = QApplication(sys.argv)
            QMessageBox.information(None, "ST2110 Studio", f"{e}\nSwitch to its window instead.")
        return 1

    if args.headless or args.server:
        import threading
        stop = threading.Event()
        signal.signal(signal.SIGINT, lambda *_: stop.set())
        signal.signal(signal.SIGTERM, lambda *_: stop.set())
        studio.start(mdns=not args.no_mdns)
        stop.wait()
        studio.shutdown()
        return 0

    from PySide6.QtCore import QTimer
    from PySide6.QtWidgets import QApplication
    from .gui.main import MainWindow

    app = QApplication(sys.argv)
    app.setApplicationName("ST2110 Studio")
    app.setDesktopFileName("st2110-studio")
    studio.start()
    win = MainWindow(studio)
    win.show()
    signal.signal(signal.SIGINT, lambda *_: app.quit())
    keepalive = QTimer(interval=300, timeout=lambda: None)  # lets Python handle Ctrl+C
    keepalive.start()
    try:
        rc = app.exec()
    finally:
        studio.shutdown()
    return rc


if __name__ == "__main__":
    sys.exit(main())
