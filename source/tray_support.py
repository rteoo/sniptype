"""The tray icon for each expansion state, derived from the shipped icon.

The tray is where a person sees SnipType all day, so it tells the same story
as the manager's sidebar: the shipped icon while expansion is on, and the
same icon with a badge in its corner while it is paused or the capture has
failed. The badge is drawn at runtime with Pillow, so no packaged asset
changes, and it differs by shape (pause bars, an alert mark) as well as by
color. Colors come from ``ui_theme.tray_badge_colors``.

On a light Windows taskbar the tile swaps ink and paper (``light_tile``), so
it blends into the taskbar the way the ink tile blends into a dark one and
only the caret and the amber dot stand out. Also drawn at runtime.
"""

from PIL import Image, ImageDraw

import ui_theme
from health_support import (
    EXPANSION_DOWN,
    EXPANSION_OK,
    EXPANSION_PAUSED,
    expansion_label,
)

# Supersampling factor for the badge's anti-aliased edges.
_SS = 4
# Badge geometry, as fractions of the icon's side: the circle's center and
# radius, and the ring that separates it from the tile.
_CENTER = 0.69
_RADIUS = 0.265
_RING = 0.04
# The small mark's ink and amber red channel (sniptype-icon-small.svg). Ink
# #0A0A0A and paper #F5F5F5 sum to white, so inverting a neutral pixel maps
# one onto the other with its antialiased blend intact.
_INK = 10
_AMBER_RED = 254
# Channel spread up to which a pixel counts as neutral (ink, paper, rim).
_NEUTRAL_SPREAD = 16


def tooltip(base, state):
    """The tray tooltip: the plain name while expansion is on, else the state."""
    if state == EXPANSION_OK:
        return base
    return f"{base} · {expansion_label(state)}"


def _ellipse(draw, center_x, center_y, radius, fill):
    draw.ellipse(
        (center_x - radius, center_y - radius, center_x + radius, center_y + radius),
        fill=fill,
    )


def _pause_bars(draw, size, fill):
    """Two rounded bars: the pause glyph."""
    height = 0.30 * size
    width = 0.085 * size
    gap = 0.075 * size
    top = _CENTER * size - height / 2
    for left in (_CENTER * size - gap / 2 - width, _CENTER * size + gap / 2):
        draw.rounded_rectangle(
            (left, top, left + width, top + height), radius=width / 2, fill=fill)


def _alert_mark(draw, size, fill):
    """A stem and a dot: the exclamation mark."""
    width = 0.095 * size
    center_x = _CENTER * size
    stem_top = _CENTER * size - 0.19 * size
    stem_bottom = _CENTER * size + 0.045 * size
    draw.rounded_rectangle(
        (center_x - width / 2, stem_top, center_x + width / 2, stem_bottom),
        radius=width / 2, fill=fill)
    _ellipse(draw, center_x, _CENTER * size + 0.145 * size, 0.06 * size, fill)


def _light_pixel(pixel):
    red, green, blue, alpha = pixel
    if max(red, green, blue) - min(red, green, blue) <= _NEUTRAL_SPREAD:
        return 255 - red, 255 - green, 255 - blue, alpha
    # An amber edge pixel is amber blended over ink: re-blend its ink share
    # onto paper, or the dot keeps a dark fringe on the light tile.
    ink_share = min(1.0, max(0.0, (_AMBER_RED - red) / (_AMBER_RED - _INK)))
    lift = round(ink_share * (255 - 2 * _INK))
    return min(255, red + lift), min(255, green + lift), min(255, blue + lift), alpha


def light_tile(base):
    """``base`` for a light taskbar: ink and paper swapped, amber kept."""
    image = base.convert("RGBA")
    light = Image.new("RGBA", image.size)
    light.putdata([_light_pixel(pixel) for pixel in image.get_flattened_data()])
    return light


def state_icon(base, state, *, light=False):
    """``base`` for the state: untouched while expansion is on, else badged.

    ``base`` is the shipped icon image; it is never modified. ``light``
    draws it for a light taskbar (``light_tile``) under the same badge.
    """
    image = light_tile(base) if light else base.convert("RGBA")
    if state == EXPANSION_OK:
        return image
    fill, glyph, ring = ui_theme.tray_badge_colors(state)
    size = image.width * _SS
    layer = Image.new("RGBA", (size, size), (0, 0, 0, 0))
    draw = ImageDraw.Draw(layer)
    _ellipse(draw, _CENTER * size, _CENTER * size, (_RADIUS + _RING) * size, ring)
    _ellipse(draw, _CENTER * size, _CENTER * size, _RADIUS * size, fill)
    if state == EXPANSION_PAUSED:
        _pause_bars(draw, size, glyph)
    elif state == EXPANSION_DOWN:
        _alert_mark(draw, size, glyph)
    else:
        raise ValueError(f"no tray icon for state {state!r}")
    layer = layer.resize(image.size, Image.LANCZOS)
    return Image.alpha_composite(image, layer)


__all__ = ["light_tile", "state_icon", "tooltip"]
