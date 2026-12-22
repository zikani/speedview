"""Persistent screen-clamped window position helpers for SpeedView windows."""

from typing import Optional, Sequence, Tuple

from PyQt5.QtCore import QRect
from PyQt5.QtWidgets import QApplication, QWidget


def _available_screen_rects(app: Optional[QApplication]) -> Sequence[QRect]:
    if app is None:
        return ()
    rects = []
    try:
        for screen in app.screens() or ():
            geom = screen.availableGeometry()
            if geom.isValid() and geom.width() > 0 and geom.height() > 0:
                rects.append(geom)
    except Exception:
        rects = []
    if not rects:
        try:
            primary = app.primaryScreen()
            if primary is not None:
                geom = primary.availableGeometry()
                if geom.isValid() and geom.width() > 0 and geom.height() > 0:
                    rects.append(geom)
        except Exception:
            pass
    return rects


def clamp_position_to_screens(
    x: int,
    y: int,
    width: int,
    height: int,
    screen_rects: Optional[Sequence[QRect]] = None,
) -> Tuple[int, int]:
    """Clamp a window's top-left corner so at least its title area stays visible on screen."""
    rects = list(screen_rects) if screen_rects is not None else list(_available_screen_rects(QApplication.instance()))
    if not rects:
        return int(x), int(y)

    w = max(1, int(width))
    h = max(1, int(height))
    target = QRect(int(x), int(y), w, h)

    # Keep the position on the screen with the largest overlap (or nearest primary screen).
    best_rect = rects[0]
    best_area = -1
    for rect in rects:
        inter = target.intersected(rect)
        area = inter.width() * inter.height() if inter.isValid() else 0
        if area > best_area:
            best_area = area
            best_rect = rect

    min_x = best_rect.left()
    max_x = max(best_rect.left(), best_rect.right() - w + 1)
    min_y = best_rect.top()
    max_y = max(best_rect.top(), best_rect.bottom() - h + 1)

    clamped_x = max(min_x, min(max_x, int(x)))
    clamped_y = max(min_y, min(max_y, int(y)))
    return clamped_x, clamped_y


def get_saved_window_position(settings, window_key: str) -> Optional[Tuple[int, int]]:
    if settings is None:
        return None
    positions = getattr(settings, "window_positions", None)
    if isinstance(positions, dict):
        pos = positions.get(window_key)
        if isinstance(pos, (list, tuple)) and len(pos) == 2:
            try:
                return int(pos[0]), int(pos[1])
            except (TypeError, ValueError):
                return None
    if window_key == "main":
        legacy = getattr(settings, "window_position", None)
        if isinstance(legacy, (list, tuple)) and len(legacy) == 2:
            try:
                return int(legacy[0]), int(legacy[1])
            except (TypeError, ValueError):
                return None
    return None


def restore_window_position(widget: QWidget, settings, window_key: str) -> bool:
    """Restore a saved window position clamped to current monitor bounds. Returns True if restored."""
    saved = get_saved_window_position(settings, window_key)
    if saved is None:
        return False
    x, y = clamp_position_to_screens(saved[0], saved[1], widget.width(), widget.height())
    widget.move(x, y)
    return True


def save_window_position(widget: QWidget, settings, window_key: str, persist: bool = True) -> None:
    """Store a widget's current position under settings.window_positions[window_key]."""
    if settings is None:
        return
    positions = getattr(settings, "window_positions", None)
    if not isinstance(positions, dict):
        positions = {}
    x, y = int(widget.x()), int(widget.y())
    positions[window_key] = [x, y]
    settings.window_positions = positions
    if window_key == "main":
        settings.window_position = [x, y]
    if persist and hasattr(settings, "save"):
        try:
            settings.save()
        except Exception:
            pass
