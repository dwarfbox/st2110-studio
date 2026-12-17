"""Parent side of a media worker process (see worker.py)."""
import json
import logging
import os
import subprocess
import sys
import threading
import time

log = logging.getLogger("media")
PKG_PARENT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))


def tai_offset_ns():
    """TAI - UTC. The kernel knows it when PTP/NTP set it; containers and plain desktops often
    report 0, in which case use the current 37 s."""
    off = time.clock_gettime_ns(time.CLOCK_TAI) - time.clock_gettime_ns(time.CLOCK_REALTIME)
    return off if abs(off) > 1_000_000_000 else 37_000_000_000


class WorkerProc:
    def __init__(self, cfg, on_event=None, name="worker"):
        self.cfg = cfg
        self.on_event = on_event
        self.name = name
        self.log = []
        self.state = {}
        self.error = ""
        self.started = time.time()
        env = dict(os.environ)
        env["PYTHONPATH"] = PKG_PARENT + os.pathsep + env.get("PYTHONPATH", "")
        self.p = subprocess.Popen([sys.executable, "-s", "-m", "st2110studio.media.worker"],
                                  stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                  text=True, bufsize=1, env=env, cwd=PKG_PARENT)
        self._wlock = threading.Lock()
        self.send(cfg)
        threading.Thread(target=self._read_out, daemon=True, name=f"{name}-out").start()
        threading.Thread(target=self._read_err, daemon=True, name=f"{name}-err").start()

    def _read_out(self):
        for line in self.p.stdout:
            try:
                ev = json.loads(line)
            except ValueError:
                continue
            kind = ev.get("ev")
            if kind == "state":
                self.state = ev
            elif kind == "error":
                self.error = ev.get("msg", "")
                self.log.append("ERROR " + self.error)
            elif kind == "ready":
                self.error = ""
            if self.on_event:
                try:
                    self.on_event(ev)
                except Exception:  # noqa: BLE001
                    log.exception("event handler failed")

    def _read_err(self):
        for line in self.p.stderr:
            line = line.rstrip()
            self.log.append(line)
            del self.log[:-300]
            if " ERROR" in line or "CRITICAL" in line:
                log.warning("%s: %s", self.name, line)

    def send(self, obj):
        with self._wlock:
            try:
                self.p.stdin.write(json.dumps(obj) + "\n")
                self.p.stdin.flush()
                return True
            except (BrokenPipeError, OSError, ValueError):
                return False

    def alive(self):
        return self.p.poll() is None

    def stop(self, timeout=3):
        if self.p.poll() is None:
            self.send({"cmd": "quit"})
            try:
                self.p.wait(timeout)
            except subprocess.TimeoutExpired:
                self.p.terminate()
                try:
                    self.p.wait(2)
                except subprocess.TimeoutExpired:
                    self.p.kill()
        for f in (self.p.stdin,):
            try:
                f.close()
            except OSError:
                pass

    def last_error(self):
        if self.error:
            return self.error
        errs = [line for line in self.log if "ERROR" in line]
        return errs[-1] if errs else ""
