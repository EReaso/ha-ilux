"""Calibrated colour and colour-temperature mapping for RGB-only iLUX lamps.

iLUX ``LIGHT_RGB`` floodlights drive their red, green and blue LEDs with heavily unequal
luminous gains (blue ~9x green, red ~2x green) and non-linear firmware gamma/deadzones
(so ``sat_byte = 0`` emits violet-blue, yellow shifts orange, and cyan shifts deep blue).

This table was measured with a locked-white-balance 4K Rec.709 camera across 366
``(hue_byte, sat_byte)`` points, sunlight-subtracted via spatial regression and
white-balanced against a calibrated CCT reference bulb (1801-6500 K). Each grid entry
stores ``(r_milli, g_milli)`` of the resulting D65 white-balanced linear LED chromaticity
(with ``b_milli = 1000 - r_milli - g_milli``).
"""

from __future__ import annotations

from bisect import bisect_right
import colorsys
import itertools

from .const import EMULATED_MAX_COLOR_TEMP_KELVIN, EMULATED_MIN_COLOR_TEMP_KELVIN

# Calibrated (kelvin, hue_byte, sat_byte) anchors for RGB-only iLUX lamps,
# matched to a calibrated CCT bulb from 1801-6500 K (with candle extrapolation to 1000 K).
_EMULATED_CT_ANCHORS: tuple[tuple[int, int, int], ...] = (
    (1000, 16, 255),
    (1800, 24, 255),
    (1900, 28, 255),
    (2000, 29, 255),
    (2200, 36, 255),
    (2500, 39, 239),
    (2700, 40, 227),
    (3000, 41, 214),
    (3500, 43, 201),
    (4000, 44, 192),
    (4500, 46, 182),
    (5000, 47, 177),
    (5500, 48, 170),
    (6500, 49, 162),
)

# fmt: off
_H_KNOTS: tuple[int, ...] = (0, 11, 16, 21, 24, 28, 32, 36, 39, 42, 45, 47, 49, 51, 53, 55, 57, 64, 85, 88, 96, 104, 107, 112, 117, 120, 128, 139, 149, 160, 168, 171, 176, 181, 184, 192, 213, 224, 232, 235, 240, 245, 248)
_S_KNOTS: tuple[int, ...] = (0, 64, 112, 138, 156, 178, 200, 216, 232, 245, 255)

# Shape: len(_H_KNOTS) x len(_S_KNOTS) of (r_milli, g_milli), b_milli = 1000 - r - g.
_CHROM_GRID: tuple[tuple[tuple[int, int], ...], ...] = (
    ((224, 92), (360, 42), (457, 15), (494, 26), (529, 30), (596, 30), (697, 21), (786, 13), (884, 7), (945, 4), (1000, 0)),  # h=0
    ((224, 92), (372, 67), (475, 58), (522, 61), (564, 58), (638, 49), (735, 39), (812, 32), (901, 26), (954, 24), (1000, 0)),  # h=11
    ((224, 92), (373, 74), (490, 82), (525, 90), (562, 90), (630, 89), (714, 89), (773, 90), (847, 88), (895, 81), (932, 68)),  # h=16
    ((224, 92), (374, 82), (502, 101), (526, 106), (560, 109), (624, 113), (701, 121), (750, 126), (809, 132), (845, 129), (877, 123)),  # h=21
    ((224, 92), (371, 88), (505, 109), (526, 114), (557, 118), (620, 125), (694, 135), (741, 142), (795, 150), (825, 149), (853, 147)),  # h=24
    ((224, 92), (365, 98), (503, 124), (522, 128), (549, 134), (612, 145), (681, 159), (723, 168), (770, 178), (794, 180), (819, 181)),  # h=28
    ((224, 92), (356, 106), (491, 143), (507, 149), (535, 156), (597, 170), (660, 189), (698, 202), (736, 216), (751, 225), (764, 236)),  # h=32
    ((224, 92), (344, 108), (500, 161), (501, 164), (530, 171), (592, 188), (652, 209), (687, 223), (720, 239), (731, 246), (745, 255)),  # h=36
    ((224, 92), (294, 128), (462, 184), (468, 184), (497, 195), (554, 220), (614, 246), (651, 263), (685, 280), (694, 288), (703, 297)),  # h=39
    ((224, 92), (294, 134), (409, 199), (428, 209), (458, 224), (506, 258), (559, 294), (592, 317), (624, 338), (642, 344), (654, 346)),  # h=42
    ((224, 92), (291, 134), (381, 222), (384, 235), (409, 259), (451, 301), (500, 344), (528, 376), (552, 409), (561, 422), (572, 428)),  # h=45
    ((224, 92), (275, 137), (352, 258), (349, 260), (364, 291), (403, 336), (445, 390), (470, 431), (490, 472), (495, 489), (500, 500)),  # h=47
    ((224, 92), (232, 158), (314, 285), (317, 283), (329, 315), (362, 366), (388, 440), (406, 492), (423, 540), (430, 556), (439, 561)),  # h=49
    ((224, 92), (217, 170), (268, 296), (280, 307), (286, 342), (305, 406), (326, 500), (340, 553), (351, 610), (350, 638), (355, 645)),  # h=51
    ((224, 92), (215, 172), (232, 307), (237, 333), (243, 369), (247, 448), (262, 560), (273, 616), (264, 697), (236, 755), (205, 795)),  # h=53
    ((224, 92), (214, 173), (198, 339), (191, 361), (195, 401), (186, 497), (180, 630), (180, 707), (151, 814), (116, 877), (84, 916)),  # h=55
    ((224, 92), (206, 181), (148, 387), (145, 389), (140, 439), (114, 554), (92, 704), (78, 804), (56, 911), (42, 952), (0, 1000)),  # h=57
    ((224, 92), (98, 216), (67, 415), (67, 441), (63, 497), (52, 602), (42, 743), (34, 848), (26, 943), (22, 972), (0, 1000)),  # h=64
    ((224, 92), (14, 266), (1, 413), (1, 510), (1, 565), (6, 657), (7, 769), (1, 853), (4, 933), (10, 961), (0, 1000)),  # h=85
    ((224, 92), (14, 260), (0, 397), (1, 486), (0, 536), (5, 619), (6, 720), (1, 795), (3, 877), (9, 927), (0, 954)),  # h=88
    ((224, 92), (12, 230), (0, 335), (0, 383), (0, 410), (2, 454), (3, 510), (0, 550), (0, 597), (2, 649), (0, 681)),  # h=96
    ((224, 92), (29, 196), (2, 270), (0, 296), (0, 311), (1, 338), (1, 367), (0, 386), (0, 408), (0, 419), (0, 423)),  # h=104
    ((224, 92), (34, 187), (2, 250), (0, 272), (0, 284), (0, 306), (0, 328), (0, 343), (0, 362), (0, 374), (0, 378)),  # h=107
    ((224, 92), (45, 172), (4, 222), (0, 237), (0, 246), (0, 260), (0, 273), (0, 281), (0, 294), (0, 303), (0, 306)),  # h=112
    ((224, 92), (56, 159), (8, 196), (4, 207), (3, 212), (3, 220), (2, 225), (2, 228), (2, 235), (1, 242), (0, 244)),  # h=117
    ((224, 92), (64, 152), (16, 185), (12, 194), (11, 198), (10, 203), (8, 205), (7, 206), (6, 211), (5, 217), (0, 220)),  # h=120
    ((224, 92), (87, 135), (46, 154), (45, 160), (43, 160), (38, 158), (32, 155), (28, 154), (28, 155), (29, 157), (0, 164)),  # h=128
    ((224, 92), (106, 113), (57, 120), (51, 122), (51, 124), (51, 128), (51, 129), (51, 129), (51, 129), (50, 129), (0, 136)),  # h=139
    ((224, 92), (120, 98), (66, 107), (53, 110), (51, 112), (51, 115), (52, 120), (52, 121), (52, 121), (52, 120), (0, 127)),  # h=149
    ((224, 92), (148, 87), (102, 88), (74, 87), (58, 80), (48, 70), (52, 72), (52, 78), (48, 73), (40, 58), (0, 48)),  # h=160
    ((224, 92), (181, 80), (157, 69), (129, 58), (110, 49), (90, 38), (85, 37), (67, 37), (44, 29), (33, 22), (0, 0)),  # h=168
    ((224, 92), (194, 77), (177, 62), (149, 47), (130, 37), (106, 26), (97, 24), (73, 21), (43, 13), (31, 8), (0, 0)),  # h=171
    ((224, 92), (212, 74), (210, 58), (185, 44), (169, 36), (149, 27), (143, 18), (130, 10), (92, 13), (81, 12), (80, 0)),  # h=176
    ((224, 92), (229, 72), (239, 55), (217, 44), (206, 38), (191, 32), (177, 19), (163, 11), (144, 16), (144, 18), (149, 0)),  # h=181
    ((224, 92), (236, 70), (247, 54), (225, 44), (218, 38), (210, 33), (195, 20), (182, 14), (169, 18), (172, 20), (179, 0)),  # h=184
    ((224, 92), (259, 66), (260, 50), (242, 36), (254, 34), (257, 33), (251, 28), (244, 25), (237, 26), (235, 26), (242, 0)),  # h=192
    ((224, 92), (280, 60), (263, 37), (256, 30), (258, 30), (260, 29), (260, 27), (261, 27), (261, 27), (261, 27), (268, 0)),  # h=213
    ((224, 92), (291, 52), (287, 35), (282, 33), (279, 31), (273, 29), (267, 29), (268, 29), (275, 30), (285, 32), (302, 0)),  # h=224
    ((224, 92), (299, 47), (329, 33), (338, 47), (339, 52), (338, 54), (339, 54), (346, 56), (354, 57), (357, 58), (380, 0)),  # h=232
    ((224, 92), (305, 43), (329, 33), (338, 47), (339, 52), (338, 54), (339, 54), (346, 56), (356, 57), (370, 59), (403, 0)),  # h=235
    ((224, 92), (295, 54), (357, 30), (373, 44), (380, 52), (392, 59), (412, 59), (436, 58), (480, 58), (495, 58), (527, 0)),  # h=240
    ((224, 92), (332, 38), (385, 26), (408, 42), (422, 52), (446, 63), (484, 64), (521, 60), (574, 56), (639, 44), (706, 0)),  # h=245
    ((224, 92), (324, 42), (385, 26), (408, 42), (422, 52), (446, 63), (484, 64), (524, 59), (627, 45), (732, 24), (778, 0)),  # h=248
)
# fmt: on

# Preferred plateau-center hue bytes when multiple outer-rim bytes emit the same pure primary.
_PREFERRED_PRIMARY_HUES: tuple[int, ...] = (0, 72, 170)


def _lin_to_srgb(val: float) -> float:
    if val <= 0.0:
        return 0.0
    if val >= 1.0:
        return 1.0
    if val <= 0.0031308:
        return 12.92 * val
    return 1.055 * (val ** (1.0 / 2.4)) - 0.055


def _eval_chrom(hue_byte: float, sat_byte: float) -> tuple[float, float, float]:
    """Bilinearly interpolate linear white-balanced LED chromaticity (r, g, b)."""
    h_val = hue_byte % 256.0
    s_val = min(max(sat_byte, 0.0), 255.0)

    ih0 = bisect_right(_H_KNOTS, h_val) - 1
    if ih0 < 0:
        ih0 = len(_H_KNOTS) - 1
    ih1 = (ih0 + 1) % len(_H_KNOTS)
    h0 = float(_H_KNOTS[ih0])
    h1 = float(_H_KNOTS[ih1]) if ih1 > ih0 else 256.0
    th = (h_val - h0) / (h1 - h0) if h1 != h0 else 0.0

    is0 = bisect_right(_S_KNOTS, s_val) - 1
    if is0 < 0:
        is0 = 0
    elif is0 >= len(_S_KNOTS) - 1:
        is0 = len(_S_KNOTS) - 2
    is1 = is0 + 1
    s0 = float(_S_KNOTS[is0])
    s1 = float(_S_KNOTS[is1])
    ts = (s_val - s0) / (s1 - s0) if s1 != s0 else 0.0

    r00, g00 = _CHROM_GRID[ih0][is0]
    r10, g10 = _CHROM_GRID[ih1][is0]
    r01, g01 = _CHROM_GRID[ih0][is1]
    r11, g11 = _CHROM_GRID[ih1][is1]

    w00 = (1.0 - th) * (1.0 - ts)
    w10 = th * (1.0 - ts)
    w01 = (1.0 - th) * ts
    w11 = th * ts
    r = (w00 * r00 + w10 * r10 + w01 * r01 + w11 * r11) * 0.001
    g = (w00 * g00 + w10 * g10 + w01 * g01 + w11 * g11) * 0.001
    b = max(0.0, 1.0 - r - g)
    total = r + g + b
    if total <= 1e-9:
        return (1.0 / 3.0, 1.0 / 3.0, 1.0 / 3.0)
    return r / total, g / total, b / total


def _chrom_to_srgb(r: float, g: float, b: float) -> tuple[float, float, float]:
    """Convert normalized linear chromaticity to max-normalized sRGB."""
    peak = max(r, g, b)
    if peak <= 1e-9:
        return (1.0, 1.0, 1.0)
    return _lin_to_srgb(r / peak), _lin_to_srgb(g / peak), _lin_to_srgb(b / peak)


def _bytes_to_srgb(hue_byte: int, sat_byte: int) -> tuple[float, float, float]:
    return _chrom_to_srgb(*_eval_chrom(hue_byte, sat_byte))


# Precompute coarse cell-center sRGB coordinates (42x10 cells) and 255-entry s=255 rim at import time.
_CELL_CENTERS: tuple[tuple[int, int, float, float, float], ...] = tuple(
    (
        ih,
        is_,
        *_chrom_to_srgb(
            *_eval_chrom(
                0.5
                * (
                    _H_KNOTS[ih]
                    + (
                        _H_KNOTS[(ih + 1) % len(_H_KNOTS)]
                        if ih + 1 < len(_H_KNOTS)
                        else 256.0
                    )
                ),
                0.5 * (_S_KNOTS[is_] + _S_KNOTS[is_ + 1]),
            )
        ),
    )
    for ih in range(len(_H_KNOTS))
    for is_ in range(len(_S_KNOTS) - 1)
)

_RIM_SRGB: tuple[tuple[int, float, float, float], ...] = tuple(
    (h, *_bytes_to_srgb(h, 255)) for h in range(255)
)


def bytes_to_calibrated_hs(hue: int, saturation: int) -> tuple[float, float]:
    """Convert calibrated RGB-only lamp (hue, sat) bytes to perceived HSV (0-360, 0-100)."""
    r, g, b = _bytes_to_srgb(hue & 0xFF, min(max(saturation, 0), 255))
    h_norm, s_norm, _ = colorsys.rgb_to_hsv(r, g, b)
    return h_norm * 360.0, s_norm * 100.0


def _primary_tiebreak(h_byte: int) -> float:
    """Tiny preference for the middle of pure-primary plateaus (0, 72, 170) on exact ties."""
    return (
        min(
            min((h_byte - p) % 256, (p - h_byte) % 256) for p in _PREFERRED_PRIMARY_HUES
        )
        * 1e-6
    )


def calibrated_hs_to_bytes(hue: float, saturation: float) -> tuple[int, int]:
    """Map Home Assistant HSV (0-360 deg, 0-100%) to calibrated lamp (hue, sat) bytes."""
    sat = min(max(saturation, 0.0), 100.0)
    if sat <= 0.5:
        return (49, 161)

    tr, tg, tb = colorsys.hsv_to_rgb((hue % 360.0) / 360.0, sat / 100.0, 1.0)

    if sat >= 99.5:
        best_h = 0
        best_score = float("inf")
        for h_byte, r, g, b in _RIM_SRGB:
            dr, dg, db = r - tr, g - tg, b - tb
            dist_sq = dr * dr + dg * dg + db * db
            score = dist_sq + _primary_tiebreak(h_byte)
            if score < best_score:
                best_score = score
                best_h = h_byte
        return (best_h, 255)

    # Stage 1: rank all 42x10 cell centers and inspect the top 10 cells (+ neighbors).
    scored: list[tuple[float, int, int]] = []
    for ih, is_, r, g, b in _CELL_CENTERS:
        dr, dg, db = r - tr, g - tg, b - tb
        scored.append((dr * dr + dg * dg + db * db, ih, is_))
    scored.sort(key=lambda item: item[0])

    n_h = len(_H_KNOTS)
    n_s = len(_S_KNOTS)
    seen_cells: set[tuple[int, int]] = set()
    best_hb, best_sb = 49, 161
    best_score = float("inf")
    for _, ih, is_ in scored[:10]:
        for dh in (-1, 0, 1):
            cih = (ih + dh) % n_h
            for ds in (-1, 0, 1):
                cis = is_ + ds
                if cis < 0 or cis >= n_s - 1 or (cih, cis) in seen_cells:
                    continue
                seen_cells.add((cih, cis))
                h_lo = _H_KNOTS[cih]
                h_hi = _H_KNOTS[(cih + 1) % n_h]
                if h_hi <= h_lo:
                    h_hi += 256
                s_lo = _S_KNOTS[cis]
                s_hi = _S_KNOTS[cis + 1]
                h_step = 4 if (h_hi - h_lo) > 12 else (2 if (h_hi - h_lo) > 6 else 1)
                s_step = 4 if (s_hi - s_lo) > 20 else (2 if (s_hi - s_lo) > 8 else 1)
                for h_raw in range(h_lo, h_hi + 1, h_step):
                    hb = h_raw % 256
                    if hb == 255:
                        hb = 0
                    for sb in range(s_lo, s_hi + 1, s_step):
                        r, g, b = _bytes_to_srgb(hb, sb)
                        dr, dg, db = r - tr, g - tg, b - tb
                        score = dr * dr + dg * dg + db * db - 1e-6 * (sb / 255.0)
                        if score < best_score:
                            best_score = score
                            best_hb, best_sb = hb, sb

    # Stage 2: exact 1-byte neighborhood polish around the best candidate.
    center_h, center_s = best_hb, best_sb
    for dh in range(-3, 4):
        hb = (center_h + dh) % 256
        if hb == 255:
            hb = 0
        for ds in range(-3, 4):
            sb = center_s + ds
            if 0 <= sb <= 255:
                r, g, b = _bytes_to_srgb(hb, sb)
                dr, dg, db = r - tr, g - tg, b - tb
                score = dr * dr + dg * dg + db * db - 1e-6 * (sb / 255.0)
                if score < best_score:
                    best_score = score
                    best_hb, best_sb = hb, sb

    return (best_hb, best_sb)


def kelvin_to_emulated_hs_bytes(kelvin: float) -> tuple[int, int]:
    """Map a kelvin colour temperature to calibrated RGB-only lamp (hue, sat) bytes."""
    kelvin = min(
        max(kelvin, EMULATED_MIN_COLOR_TEMP_KELVIN), EMULATED_MAX_COLOR_TEMP_KELVIN
    )
    mired = 1_000_000.0 / kelvin
    for (k_lo, h_lo, s_lo), (k_hi, h_hi, s_hi) in itertools.pairwise(
        _EMULATED_CT_ANCHORS
    ):
        if kelvin <= k_hi:
            m_lo = 1_000_000.0 / k_lo
            m_hi = 1_000_000.0 / k_hi
            t = (m_lo - mired) / (m_lo - m_hi) if m_lo != m_hi else 0.0
            return round(h_lo + t * (h_hi - h_lo)), round(s_lo + t * (s_hi - s_lo))
    _, hue, sat = _EMULATED_CT_ANCHORS[-1]
    return hue, sat
