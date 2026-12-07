"""QGMax trigger + status helpers.

pystream's QGMax optimization (image-mean motor auto-alignment) uses a
file-based request/response protocol under ~/.pystream/:
  ~/.pystream/qgmax_request.json   — written here to request a cycle.
  ~/.pystream/qgmax_response.json  — pystream updates with started_ts /
                                     last_completed_ts so callers can
                                     tell whether a cycle is in flight.

Paths moved from the legacy ~/.pystream_qgmax_*.json dotfiles into the
~/.pystream/ directory (matching pystream's PYSTREAM_HOME layout).
"""
import json
import os
import time

_PYSTREAM_HOME = os.path.expanduser("~/.pystream")
REQUEST_FILE = os.path.join(_PYSTREAM_HOME, "qgmax_request.json")
RESPONSE_FILE = os.path.join(_PYSTREAM_HOME, "qgmax_response.json")


def trigger():
    """Write a new timestamp to the QGMax request file. Returns the
    timestamp so callers can later correlate with response state."""
    ts = time.time()
    try:
        os.makedirs(os.path.dirname(REQUEST_FILE) or ".", exist_ok=True)
    except Exception:
        pass
    # temp + rename so pystream's 500 ms poll never reads a half-written
    # file (it would skip that poll and pick it up on the next one).
    tmp = f"{REQUEST_FILE}.{os.getpid()}.tmp"
    with open(tmp, "w") as fh:
        json.dump({"ts": ts}, fh)
    os.replace(tmp, REQUEST_FILE)
    return ts


# Last successfully parsed status. pystream rewrites the response file in
# place (open "w" + dump), so a poll can land on an empty / half-written
# file; returning None there made the GUI show "QGMax: done" mid-run.
_last_status = None


def read_status():
    """Return a dict describing current QGMax state, or None if no
    response file exists yet. Keys of interest:
      running       bool — a cycle is in flight (started_ts > completed).
      started_ts    float — timestamp of the in-flight (or last) cycle.
      completed_ts  float — timestamp of last completed cycle.
      started_at    float — wall-clock of current cycle start (if any).
    """
    global _last_status
    try:
        with open(RESPONSE_FILE) as fh:
            s = json.load(fh)
    except FileNotFoundError:
        return None
    except Exception:
        # Mid-rewrite by pystream: keep reporting the last known state.
        return _last_status
    try:
        started = float(s.get("started_ts") or 0.0)
        completed = float(s.get("last_completed_ts") or 0.0)
        started_at = float(s.get("started_at") or 0.0)
    except (AttributeError, TypeError, ValueError):
        return _last_status
    _last_status = {
        "running": started > completed,
        "started_ts": started,
        "completed_ts": completed,
        "started_at": started_at,
    }
    return _last_status
