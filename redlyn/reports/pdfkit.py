"""Shared pieces for Redlyn's PDFs: the brand fonts and colors, the wordmark, and page numbers.

The mileage log is built from these; the garage's maintenance report can use them too.

- Fonts are embedded from ./fonts (SIL Open Font License, the license texts sit beside them):
  Instrument Sans for text, Saira Condensed for headings and numbers. If they can't be loaded
  the PDF falls back to Helvetica rather than failing.
- The wordmark is drawn as vectors from the same geometry as branding/assets/redlyn-wordmark.svg
  (strokes, lines and circular arcs), so it stays sharp and needs no image file.
"""

from __future__ import annotations

import logging
import math
import re
import threading
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from reportlab.lib.colors import Color, HexColor
from reportlab.pdfbase import pdfmetrics
from reportlab.pdfbase.ttfonts import TTFont
from reportlab.pdfgen.canvas import Canvas

log = logging.getLogger("redlyn.reports")

FONT_DIR = Path(__file__).with_name("fonts")

# Redlyn's colors (light theme: paper is light).
INK = HexColor("#121418")
MUTED = HexColor("#5C636B")
LINE = HexColor("#D5D9DC")
DIAL = HexColor("#EFF1F2")
LOGO_RED = HexColor("#E5281E")
RED = HexColor("#C41E16")
BLUE = HexColor("#2E6BD6")


@dataclass(frozen=True)
class Fonts:
    text: str
    heading: str
    numbers: str


_FALLBACK = Fonts(text="Helvetica", heading="Helvetica-Bold", numbers="Helvetica")
_fonts: Fonts | None = None
_fonts_lock = threading.Lock()


def fonts() -> Fonts:
    """Register the brand fonts once per process and return their names."""
    global _fonts
    with _fonts_lock:
        if _fonts is None:
            try:
                for name, file in (
                    ("Redlyn-Text", "InstrumentSans-Variable.ttf"),
                    ("Redlyn-Heading", "SairaCondensed-Bold.ttf"),
                    ("Redlyn-Numbers", "SairaCondensed-SemiBold.ttf"),
                ):
                    pdfmetrics.registerFont(TTFont(name, str(FONT_DIR / file)))
                _fonts = Fonts("Redlyn-Text", "Redlyn-Heading", "Redlyn-Numbers")
            except Exception:  # a missing or broken font file must not break the export
                log.warning("Brand fonts couldn't be loaded; PDFs use Helvetica.", exc_info=True)
                _fonts = _FALLBACK
        return _fonts


# The wordmark: branding/assets/redlyn-wordmark.svg, viewBox 0 0 658 211, 22-unit strokes.

WORDMARK_SIZE = (658.0, 211.0)
_WORDMARK_STROKE = 22.0
_WORDMARK_PATHS: tuple[tuple[str, Color], ...] = (
    ("M11 50V150", INK),
    ("M11.0 100.0A39 39 0 0 1 84.1 81.1", INK),
    ("M86.2 85.4A39 39 0 0 1 86.6 113.3", LOGO_RED),  # the red tip on the r
    ("M133 100H211A39 39 0 1 0 201.0 126.1", INK),
    ("M298 61A39 39 0 1 0 298 139A39 39 0 1 0 298 61Z", INK),
    ("M337 0V150", INK),
    ("M389 0V150", INK),
    ("M441 50V100A39 39 0 0 0 519 100", INK),
    ("M519 50V161A39 39 0 0 1 480 200", INK),
    ("M569 150V50M569 100A39 39 0 0 1 647 100V150", INK),
)
_TOKEN = re.compile(r"[MVHAZ]|-?\d*\.?\d+")


def draw_wordmark(canvas: Canvas, x: float, top: float, width: float) -> float:
    """Draw the wordmark `width` points wide with its top-left corner at (x, top). Returns its
    height."""
    scale = width / WORDMARK_SIZE[0]
    canvas.saveState()
    canvas.translate(x, top)
    canvas.scale(scale, -scale)  # SVG's y axis points down
    canvas.setLineWidth(_WORDMARK_STROKE)
    canvas.setLineCap(0)
    canvas.setLineJoin(0)
    for data, color in _WORDMARK_PATHS:
        canvas.setStrokeColor(color)
        canvas.drawPath(_svg_path(canvas, data), stroke=1, fill=0)
    canvas.restoreState()
    return WORDMARK_SIZE[1] * scale


def _svg_path(canvas: Canvas, data: str) -> Any:
    """The subset of SVG path data the wordmark uses: M, V, H, A (circular arcs) and Z."""
    tokens = _TOKEN.findall(data)
    path = canvas.beginPath()
    x = y = start_x = start_y = 0.0
    i = 0

    def take(count: int) -> list[float]:
        nonlocal i
        values = [float(token) for token in tokens[i : i + count]]
        i += count
        return values

    while i < len(tokens):
        command = tokens[i]
        i += 1
        if command == "M":
            x, y = take(2)
            start_x, start_y = x, y
            path.moveTo(x, y)
        elif command == "V":
            (y,) = take(1)
            path.lineTo(x, y)
        elif command == "H":
            (x,) = take(1)
            path.lineTo(x, y)
        elif command == "A":
            radius, _ry, _rotation, large, sweep, end_x, end_y = take(7)
            cx, cy, r, start, extent = _arc_center(x, y, end_x, end_y, radius, large, sweep)
            path.arcTo(cx - r, cy - r, cx + r, cy + r, startAng=start, extent=extent)
            x, y = end_x, end_y
        elif command == "Z":
            path.close()
            x, y = start_x, start_y
        else:  # pragma: no cover - the constants above use only these commands
            raise ValueError(f"unsupported path command {command!r}")
    return path


def _arc_center(
    x1: float, y1: float, x2: float, y2: float, r: float, large: float, sweep: float
) -> tuple[float, float, float, float, float]:
    """SVG endpoint arc -> center, radius, start angle and extent in degrees (SVG spec F.6.5,
    for a circle with no rotation). In SVG's y-down space a positive extent is clockwise."""
    hx, hy = (x1 - x2) / 2, (y1 - y2) / 2
    if hx == 0 and hy == 0:
        return x1, y1, r, 0.0, 0.0
    squared = hx * hx + hy * hy
    r = max(r, math.sqrt(squared))
    coef = math.sqrt(max(0.0, (r * r - squared) / squared))
    if bool(large) == bool(sweep):
        coef = -coef
    ccx, ccy = coef * hy, -coef * hx
    cx, cy = ccx + (x1 + x2) / 2, ccy + (y1 + y2) / 2
    start = math.degrees(math.atan2((hy - ccy) / r, (hx - ccx) / r))
    end = math.degrees(math.atan2((-hy - ccy) / r, (-hx - ccx) / r))
    extent = end - start
    if sweep and extent < 0:
        extent += 360
    elif not sweep and extent > 0:
        extent -= 360
    return cx, cy, r, start, extent


# Page numbers ("Page 2 of 7") need the page count, known only at the end: keep each page's
# state, then draw the page furniture on every page once the count is known.

PageDecorator = Callable[[Canvas, int, int], None]
"""Draws the header and footer on one page: (canvas, page number, page count)."""


def numbered_canvas(decorate: PageDecorator) -> type[Canvas]:
    """A Canvas class for BaseDocTemplate.build(canvasmaker=...) that calls `decorate` on
    every page with its number and the total page count."""

    class NumberedCanvas(Canvas):
        def __init__(self, *args: Any, **kwargs: Any) -> None:
            super().__init__(*args, **kwargs)
            self._pages: list[dict[str, Any]] = []

        def showPage(self) -> None:  # noqa: N802 - reportlab's name
            self._pages.append(dict(self.__dict__))
            self._startPage()

        def save(self) -> None:
            count = len(self._pages)
            for number, state in enumerate(self._pages, start=1):
                self.__dict__.update(state)
                decorate(self, number, count)
                super().showPage()
            super().save()

    return NumberedCanvas
