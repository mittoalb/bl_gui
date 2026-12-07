"""Beamline Optics Control GUI (PyQt5 + pvaccess).

Generalised from the APS 32-ID-B TXM GUI. Layouts for different beamlines
are stored under src/bl_gui/layouts/*.json.
Run with:   bl_gui           or   python -m bl_gui
"""

__all__ = ["main"]


def main(*args, **kwargs):
    # Imported lazily so `bl_gui.headless` / `bl-cli` work without
    # PyQt5 or pvaccess installed (no display, no Qt needed).
    from .main_window import main as _main
    return _main(*args, **kwargs)
