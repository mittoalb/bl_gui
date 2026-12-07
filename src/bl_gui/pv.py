"""PV layer: real-time monitors over pvaccess CA plus a background caput pool."""
import subprocess
import threading
import time
from typing import Dict
from concurrent.futures import ThreadPoolExecutor
from PyQt5 import QtCore
from pvaccess import Channel, CA


class PVEngine(QtCore.QObject):
    updated = QtCore.pyqtSignal(str, str)

    def __init__(self, parent=None):
        super().__init__(parent)
        self._channels: Dict[str, Channel] = {}
        self._lock = threading.Lock()
        self._shutting_down = False
        # Last value seen per monitored PV (written from pvaccess threads;
        # single dict assignments are atomic under the GIL).
        self._last: Dict[str, str] = {}

    def monitor(self, pv_name: str):
        with self._lock:
            if pv_name in self._channels:
                return
            if self._shutting_down or not pv_name:
                return
            try:
                ch = Channel(pv_name, CA)
                ch.subscribe(pv_name, lambda pv, n=pv_name: self._on_change(n, pv))
                ch.startMonitor()
                # Register only once the monitor is live — caching a
                # half-set-up channel made every later monitor() call
                # return early, so the PV never got a second chance.
                self._channels[pv_name] = ch
            except Exception as e:
                print(f"[PV] failed to monitor {pv_name}: {e}")

    def monitor_many(self, pvs):
        for pv in pvs:
            self.monitor(pv)

    def monitor_async(self, pvs):
        """monitor_many on a daemon thread. Channel setup can block for
        seconds on CA discovery, so GUI-thread callers must use this."""
        pvs = [p for p in (pvs or []) if p]
        if not pvs:
            return
        threading.Thread(target=self.monitor_many, args=(pvs,),
                         daemon=True).start()

    @staticmethod
    def _extract(pv_obj):
        v = pv_obj['value']
        if isinstance(v, dict):
            if 'index' in v and 'choices' in v:
                idx = v['index']
                choices = v['choices']
                if isinstance(choices, (list, tuple)) and 0 <= idx < len(choices):
                    return choices[idx]
                return str(idx)
            return str(v)
        if hasattr(v, "tolist") and not isinstance(v, (str, bytes)):
            v = v.tolist()
        if isinstance(v, (list, tuple)):
            if not v:
                return ""
            if isinstance(v[0], int):
                # Char waveform: text ends at the first NUL (the buffer past
                # it is stale), and CHAR (int8) records deliver UTF-8 bytes
                # above 127 as negative numbers.
                out = bytearray()
                for b in v:
                    if b == 0:
                        break
                    out.append(b & 0xFF)
                return out.decode('utf-8', errors='replace')
            return str(v)
        return str(v)

    def cached(self, pv_name: str):
        """Last monitored value, without any network round trip. None if
        the PV isn't monitored or has never delivered an update."""
        return self._last.get(pv_name)

    def monitored(self):
        with self._lock:
            return list(self._channels.keys())

    def get(self, pv_name: str):
        ch = self._channels.get(pv_name)
        if ch is None:
            try:
                ch = Channel(pv_name, CA)
            except Exception:
                return None
        try:
            return self._extract(ch.get())
        except Exception:
            return None

    def _on_change(self, pv_name, pv_obj):
        if self._shutting_down:
            # A late pvaccess callback after stop_all would emit into a
            # Qt object that's on its way out → segfault. Drop it.
            return
        try:
            val = self._extract(pv_obj)
            self._last[pv_name] = val
            self.updated.emit(pv_name, val)
        except Exception:
            pass

    def stop_all(self):
        # Block further callbacks from re-entering the Qt event loop before
        # we start tearing channels down, so a monitor callback arriving on
        # a pvaccess thread mid-shutdown can't segfault the app.
        self._shutting_down = True
        try:
            self.updated.disconnect()
        except Exception:
            pass
        with self._lock:
            for name, ch in self._channels.items():
                try:
                    ch.stopMonitor()
                    ch.unsubscribe(name)
                except Exception:
                    pass
            self._channels.clear()


_pool = ThreadPoolExecutor(max_workers=16, thread_name_prefix="ca")


def _caput_sync(pv, val, t=5.0, as_string=False):
    """Bounded subprocess caput. Returns True on success; logs failures."""
    cmd = ["caput", "-S", pv, str(val)] if as_string else ["caput", pv, str(val)]
    try:
        r = subprocess.run(cmd, capture_output=True, timeout=t, text=True)
        if r.returncode != 0:
            print(f"[CAPUT] {pv}={val} rc={r.returncode} "
                  f"stderr={r.stderr.strip()!r}")
            return False
        return True
    except subprocess.TimeoutExpired:
        print(f"[CAPUT] {pv}={val} TIMEOUT after {t}s")
    except Exception as e:
        print(f"[CAPUT] {pv}={val} EXC {type(e).__name__}: {e}")
    return False


def caput_bg(pv, val, t=5.0, as_string=False):
    # Bounded subprocess caput as the primary path. pvaccess.Channel.put()
    # has no timeout and was observed to wedge on flaky PLC/valve IOCs,
    # which fed through the worker pool and stalled the GUI. A subprocess
    # costs ~200 ms but is hard-bounded by the timeout and can never hang.
    # as_string=True adds `-S` so a char waveform receives the whole text
    # instead of caput trying to parse it as a number.
    if not pv:
        return
    _pool.submit(_caput_sync, pv, val, t, as_string)


def caput_pulse_bg(pv, val, reset=0, hold_s=0.3, t=5.0):
    """Write ``val`` then ``reset`` to ``pv``, in order, on one worker.
    Two independent caput_bg calls could run out of order on the pool
    (the 0 landing before the 1), leaving an edge-triggered PLC bit
    latched high so the next click is refused."""
    if not pv:
        return

    def _do():
        _caput_sync(pv, val, t)
        time.sleep(hold_s)
        _caput_sync(pv, reset, t)
    _pool.submit(_do)


def caput_set_position_bg(motor_pv, new_val, t=5.0):
    """Redefine a motor position: .SET=1, .VAL=new, .SET=0 — strictly in
    order. If .SET=1 doesn't succeed the .VAL write is skipped, since
    writing .VAL in Use mode would MOVE the motor. .SET=0 is always
    attempted so the record is never left in Set mode."""
    if not motor_pv:
        return

    def _do():
        try:
            if not _caput_sync(f"{motor_pv}.SET", 1, t):
                print(f"[SET] {motor_pv}: .SET=1 failed — NOT writing .VAL")
                return
            time.sleep(0.1)
            _caput_sync(f"{motor_pv}.VAL", new_val, t)
            time.sleep(0.1)
        finally:
            _caput_sync(f"{motor_pv}.SET", 0, t)
    _pool.submit(_do)
