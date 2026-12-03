"""Small, procedural clay surfaces for the Tk interface."""

from base64 import b64encode
from functools import lru_cache
from math import hypot
from struct import pack
import tkinter as tk
import zlib


def clay_photo(master, width, height, color, *, outline, radius=22):
    """Return a flat rounded surface with uniform matte grain."""
    width, height = int(width), int(height)
    if width < 1 or height < 1:
        raise ValueError("Surface dimensions must be positive.")

    def rgb(value):
        return tuple((channel + 128) // 257 for channel in master.winfo_rgb(value))

    png = _clay_png(width, height, rgb(color), rgb(outline), float(radius))
    return tk.PhotoImage(master=master, data=b64encode(png), format="png")


def _distance(x, y, radius):
    if x > 0 and y > 0:
        return hypot(x, y) - radius
    return max(x, y) - radius


def _byte(value):
    return min(255, max(0, round(value)))


def _png_chunk(kind, data):
    return pack(">I", len(data)) + kind + data + pack(">I", zlib.crc32(kind + data))


@lru_cache(maxsize=20)
def _clay_png(width, height, color, outline, radius):
    scale = min(1, width / 40, height / 44)
    center_x = width / 2
    center_y = height / 2
    half_width = center_x - 7 * scale
    half_height = center_y - 5 * scale
    radius = max(0, min(radius, half_width, half_height))
    horizontal = [abs(x + 0.5 - center_x) - half_width + radius for x in range(width)]
    grain_x = [x * 374761393 for x in range(width)]
    tones = [bytes(_byte(channel + shade) for channel in color) for shade in range(-4, 5)]
    stroke = bytes(outline)
    stroke_width = 2 * scale
    stride = width * 4 + 1
    scanlines = bytearray(stride * height)
    for y in range(height):
        py = y + 0.5
        qy = abs(py - center_y) - half_height + radius
        grain_y = y * 668265263
        for x, qx in enumerate(horizontal):
            coverage = 0.5 - _distance(qx, qy, radius)
            cover = min(1, coverage)
            if cover <= 0:
                continue
            offset = y * stride + 1 + x * 4
            face_cover = max(0, min(1, coverage - stroke_width))
            pixel = stroke
            if face_cover:
                key = grain_x[x] + grain_y
                mixed = (key ^ (key >> 13)) * 1274126177
                grain = (mixed ^ (mixed >> 16)) & 255
                face = tones[grain * len(tones) // 256]
                if face_cover == 1:
                    pixel = face
                else:
                    pixel = bytes(round(edge + (fill - edge) * face_cover)
                                  for edge, fill in zip(stroke, face))
            scanlines[offset:offset + 3] = pixel
            scanlines[offset + 3] = round(cover * 255)

    return (b"\x89PNG\r\n\x1a\n"
            + _png_chunk(b"IHDR", pack(">2I5B", width, height, 8, 6, 0, 0, 0))
            + _png_chunk(b"IDAT", zlib.compress(scanlines, 4))
            + _png_chunk(b"IEND", b""))


def card_photo(master, width, height, fill, *, border=None, radius=14, shadow=0, border_width=1.0):
    """Return a crisp rounded card: anti-aliased edge, optional hairline border and soft shadow.

    The card face is inset by `shadow` pixels on the sides (more below) so the shadow fits.
    """
    width, height = int(width), int(height)
    if width < 1 or height < 1:
        raise ValueError("Surface dimensions must be positive.")

    def rgb(value):
        return tuple((channel + 128) // 257 for channel in master.winfo_rgb(value))

    png = _card_png(width, height, rgb(fill), rgb(border) if border else None, float(radius),
                    int(shadow), float(border_width))
    return tk.PhotoImage(master=master, data=b64encode(png), format="png")


def card_face(width, height, shadow):
    """(left, top, right, bottom) of the card face inside a card_photo of this size."""
    return shadow, max(0, shadow // 2), width - shadow, height - shadow - shadow // 2


SHADOW_RGB = (24, 32, 56)


@lru_cache(maxsize=96)
def _card_png(width, height, fill, border, radius, shadow, border_width):
    left, top, right, bottom = card_face(width, height, shadow)
    center_x, center_y = (left + right) / 2, (top + bottom) / 2
    half_width, half_height = (right - left) / 2, (bottom - top) / 2
    radius = max(0.0, min(radius, half_width, half_height))
    drop = shadow * 0.35
    stride = width * 4 + 1
    scanlines = bytearray(stride * height)

    def pixel(qx, qy, sy):
        distance = _distance(qx, qy, radius)
        cover = max(0.0, min(1.0, 0.5 - distance))
        color = fill
        if border is not None and cover > 0:
            band = max(0.0, min(1.0, distance + border_width + 0.5))
            if band > 0:
                color = tuple(f + (b - f) * band for f, b in zip(fill, border))
        alpha = cover
        if shadow and cover < 1:
            reach = max(0.0, _distance(qx, sy, radius))
            strength = 0.13 * max(0.0, 1 - reach / shadow) ** 2
            if strength > 0:
                out = cover + strength * (1 - cover)
                color = tuple((c * cover + s * strength * (1 - cover)) / out for c, s in zip(color, SHADOW_RGB))
                alpha = out
        return bytes(_byte(channel) for channel in color) + bytes((_byte(alpha * 255),))

    edge = int(radius + shadow + 3)
    columns = [abs(x + 0.5 - center_x) - half_width + radius for x in range(width)]
    near = [x for x in range(width) if x < left + edge or x >= right - edge]
    middle = [x for x in range(width) if left + edge <= x < right - edge]
    for y in range(height):
        py = y + 0.5
        qy = abs(py - center_y) - half_height + radius
        sy = abs(py - center_y - drop) - half_height + radius
        row = y * stride + 1
        for x in near:
            scanlines[row + x * 4:row + x * 4 + 4] = pixel(columns[x], qy, sy)
        if middle:
            value = pixel(min(0.0, columns[middle[0]]), qy, sy)
            start, end = middle[0], middle[-1] + 1
            scanlines[row + start * 4:row + end * 4] = value * (end - start)
    return (b"\x89PNG\r\n\x1a\n"
            + _png_chunk(b"IHDR", pack(">2I5B", width, height, 8, 6, 0, 0, 0))
            + _png_chunk(b"IDAT", zlib.compress(scanlines, 4))
            + _png_chunk(b"IEND", b""))
