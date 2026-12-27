"""Calibrated colour and colour-temperature mapping for RGB-only iLUX lamps.

iLUX ``LIGHT_RGB`` floodlights drive their red, green and blue LEDs with heavily unequal
luminous gains (blue ~9x green, red ~2x green) and non-linear firmware gamma/deadzones
(so ``sat_byte = 0`` emits violet-blue, yellow shifts orange, and cyan shifts deep blue).

This table was measured with a locked-white-balance 4K Rec.709 camera across 366
``(hue_byte, sat_byte)`` points, sunlight-subtracted via spatial regression, corrected for
surface reflectance against a neutral white baseboard, and white-balanced against a
calibrated CCT reference bulb (1801-6500 K). Each grid entry stores ``(r_milli, g_milli)``
of the resulting D65 white-balanced linear LED chromaticity (``b_milli = 1000 - r - g``).
"""

from __future__ import annotations

from bisect import bisect_right
import colorsys
import itertools

from .const import EMULATED_MAX_COLOR_TEMP_KELVIN, EMULATED_MIN_COLOR_TEMP_KELVIN

# Calibrated (kelvin, hue_byte, sat_byte) anchors for RGB-only iLUX lamps (fw 7),
# matched against a calibrated CCT bulb on a neutral white surface (1801-6500 K,
# with candle extrapolation down to 1000 K) and eye-verified at 4000 K.
_EMULATED_CT_ANCHORS: tuple[tuple[int, int, int], ...] = (
    (1000, 14, 255),
    (1800, 19, 255),
    (1900, 20, 255),
    (2000, 22, 255),
    (2200, 28, 255),
    (2500, 34, 245),
    (2700, 36, 232),
    (3000, 38, 214),
    (3500, 40, 198),
    (4000, 42, 184),
    (4500, 44, 174),
    (5000, 45, 168),
    (5500, 46, 163),
    (6500, 48, 155),
)

# Older RGB-only firmware (fw <= 5) ramps green earlier in the hue wheel than fw 7,
# shifting emulated white tones green unless compensated.
_LEGACY_FW_MAX_VERSION = 5
_LEGACY_FW_CT_HUE_OFFSET = -3

# fmt: off
_H_KNOTS: tuple[int, ...] = (0, 11, 16, 21, 24, 28, 32, 36, 39, 42, 45, 47, 49, 51, 53, 55, 57, 64, 85, 88, 96, 104, 107, 112, 117, 120, 128, 139, 149, 160, 168, 171, 176, 181, 184, 192, 213, 224, 232, 235, 240, 245, 248)
_S_KNOTS: tuple[int, ...] = (0, 64, 112, 138, 156, 178, 200, 216, 232, 245, 255)

# Shape: len(_H_KNOTS) x len(_S_KNOTS) of (r_milli, g_milli), b_milli = 1000 - r - g.
_CHROM_GRID: tuple[tuple[tuple[int, int], ...], ...] = (
    ((223, 105), (360, 47), (458, 17), (494, 29), (528, 34), (596, 34), (697, 24), (787, 15), (886, 7), (946, 4), (1000, 0)),  # h=0
    ((223, 105), (371, 76), (473, 66), (519, 70), (561, 66), (636, 56), (733, 45), (810, 37), (899, 30), (951, 27), (1000, 0)),  # h=11
    ((223, 105), (371, 84), (486, 94), (520, 102), (557, 102), (624, 100), (707, 101), (765, 102), (837, 100), (886, 91), (923, 77)),  # h=16
    ((223, 105), (371, 94), (497, 114), (519, 120), (553, 123), (615, 128), (690, 136), (737, 142), (795, 149), (830, 145), (862, 138)),  # h=21
    ((223, 105), (369, 100), (499, 124), (518, 128), (549, 133), (611, 140), (682, 151), (727, 159), (779, 168), (808, 167), (836, 164)),  # h=24
    ((223, 105), (361, 111), (496, 140), (513, 144), (540, 151), (600, 163), (666, 179), (706, 188), (751, 198), (775, 200), (798, 202)),  # h=28
    ((223, 105), (353, 120), (482, 161), (498, 168), (525, 175), (584, 190), (644, 211), (678, 224), (714, 240), (728, 249), (739, 261)),  # h=32
    ((223, 105), (341, 122), (490, 180), (491, 184), (519, 191), (578, 210), (634, 232), (666, 248), (696, 264), (706, 272), (718, 282)),  # h=36
    ((223, 105), (290, 145), (452, 206), (457, 205), (485, 218), (538, 244), (594, 273), (628, 290), (658, 308), (667, 317), (674, 326)),  # h=39
    ((223, 105), (290, 151), (399, 222), (416, 233), (445, 249), (489, 286), (537, 323), (567, 347), (595, 369), (611, 375), (623, 377)),  # h=42
    ((223, 105), (287, 152), (370, 247), (372, 261), (396, 286), (433, 331), (477, 376), (502, 409), (522, 442), (529, 455), (539, 461)),  # h=45
    ((223, 105), (271, 155), (340, 286), (337, 288), (351, 321), (386, 367), (422, 423), (443, 465), (459, 505), (462, 522), (467, 533)),  # h=47
    ((223, 105), (228, 178), (302, 314), (306, 313), (316, 346), (345, 398), (366, 474), (380, 526), (393, 573), (398, 589), (406, 594)),  # h=49
    ((223, 105), (213, 191), (257, 326), (269, 338), (273, 374), (289, 439), (305, 534), (316, 586), (324, 642), (321, 668), (326, 674)),  # h=51
    ((223, 105), (210, 193), (223, 338), (227, 365), (232, 402), (233, 482), (243, 593), (252, 647), (242, 723), (214, 777), (186, 814)),  # h=53
    ((223, 105), (209, 194), (190, 371), (182, 394), (185, 434), (174, 532), (167, 661), (164, 733), (136, 832), (104, 890), (75, 925)),  # h=55
    ((223, 105), (202, 203), (141, 421), (137, 423), (132, 473), (107, 589), (84, 732), (70, 825), (50, 921), (38, 957), (0, 1000)),  # h=57
    ((223, 105), (96, 240), (64, 449), (63, 476), (59, 532), (48, 635), (38, 768), (31, 865), (24, 949), (20, 976), (0, 1000)),  # h=64
    ((223, 105), (14, 295), (1, 448), (1, 546), (1, 600), (5, 689), (7, 794), (1, 871), (3, 942), (9, 966), (0, 1000)),  # h=85
    ((223, 105), (13, 288), (0, 432), (1, 522), (0, 572), (4, 652), (6, 748), (1, 818), (3, 893), (8, 936), (0, 960)),  # h=88
    ((223, 105), (12, 256), (0, 367), (0, 418), (0, 445), (2, 490), (3, 546), (1, 585), (0, 632), (1, 682), (0, 713)),  # h=96
    ((223, 105), (28, 219), (2, 299), (0, 327), (0, 343), (1, 370), (1, 401), (0, 421), (0, 443), (0, 455), (0, 459)),  # h=104
    ((223, 105), (34, 209), (2, 278), (0, 301), (0, 314), (0, 337), (0, 361), (0, 376), (0, 395), (0, 408), (0, 413)),  # h=107
    ((223, 105), (44, 193), (4, 247), (0, 264), (0, 273), (0, 289), (0, 302), (0, 311), (0, 324), (0, 334), (0, 338)),  # h=112
    ((223, 105), (56, 178), (8, 219), (4, 231), (3, 237), (3, 245), (2, 251), (2, 254), (2, 262), (1, 269), (0, 272)),  # h=117
    ((223, 105), (63, 171), (15, 207), (12, 217), (11, 221), (10, 227), (8, 229), (7, 230), (6, 236), (5, 242), (0, 246)),  # h=120
    ((223, 105), (86, 153), (46, 174), (45, 180), (42, 180), (37, 178), (32, 175), (28, 173), (27, 174), (29, 177), (0, 184)),  # h=128
    ((223, 105), (105, 128), (57, 136), (51, 138), (51, 141), (51, 144), (51, 146), (50, 146), (50, 146), (50, 146), (0, 154)),  # h=139
    ((223, 105), (119, 112), (65, 121), (52, 125), (50, 127), (50, 131), (52, 135), (52, 137), (51, 137), (51, 136), (0, 144)),  # h=149
    ((223, 105), (148, 99), (101, 100), (74, 99), (58, 91), (48, 80), (52, 82), (51, 89), (48, 83), (40, 66), (0, 56)),  # h=160
    ((223, 105), (183, 91), (158, 77), (129, 63), (110, 51), (89, 38), (77, 42), (55, 46), (35, 26), (21, 14), (0, 0)),  # h=168
    ((223, 105), (194, 88), (177, 71), (149, 54), (130, 42), (107, 30), (97, 27), (74, 24), (44, 15), (32, 9), (0, 0)),  # h=171
    ((223, 105), (211, 85), (210, 66), (185, 50), (170, 41), (149, 31), (144, 21), (131, 12), (93, 14), (82, 14), (81, 0)),  # h=176
    ((223, 105), (227, 82), (239, 63), (217, 50), (206, 44), (191, 36), (178, 22), (164, 12), (145, 18), (145, 21), (150, 0)),  # h=181
    ((223, 105), (235, 80), (247, 62), (225, 50), (218, 44), (210, 37), (196, 24), (183, 16), (170, 21), (173, 24), (181, 0)),  # h=184
    ((223, 105), (257, 75), (259, 57), (242, 41), (255, 39), (257, 38), (252, 32), (245, 29), (237, 29), (236, 29), (243, 0)),  # h=192
    ((223, 105), (279, 69), (263, 42), (256, 34), (258, 34), (260, 33), (261, 31), (261, 31), (261, 31), (261, 31), (270, 0)),  # h=213
    ((223, 105), (290, 60), (287, 40), (282, 38), (279, 36), (273, 33), (267, 33), (269, 33), (275, 34), (285, 37), (304, 0)),  # h=224
    ((223, 105), (298, 54), (329, 37), (337, 54), (338, 59), (337, 62), (338, 62), (345, 63), (353, 65), (356, 66), (382, 0)),  # h=232
    ((223, 105), (305, 50), (329, 37), (337, 54), (338, 59), (337, 62), (338, 62), (345, 63), (354, 65), (368, 67), (405, 0)),  # h=235
    ((223, 105), (294, 61), (357, 34), (372, 51), (379, 59), (391, 67), (410, 68), (435, 66), (478, 66), (492, 66), (529, 0)),  # h=240
    ((223, 105), (332, 43), (385, 30), (407, 48), (420, 59), (443, 72), (481, 73), (519, 68), (571, 64), (637, 49), (708, 0)),  # h=245
    ((223, 105), (323, 48), (385, 30), (407, 48), (420, 59), (444, 72), (481, 73), (522, 68), (626, 51), (732, 27), (780, 0)),  # h=248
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


# Precompute coarse cell-center sRGB coordinates (43x10 cells) and 255-entry s=255 rim at import time.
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
        return (48, 156)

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

    # Stage 1: rank all 43x10 cell centers and inspect the top 10 cells (+ neighbors).
    scored: list[tuple[float, int, int]] = []
    for ih, is_, r, g, b in _CELL_CENTERS:
        dr, dg, db = r - tr, g - tg, b - tb
        scored.append((dr * dr + dg * dg + db * db, ih, is_))
    scored.sort(key=lambda item: item[0])

    n_h = len(_H_KNOTS)
    n_s = len(_S_KNOTS)
    seen_cells: set[tuple[int, int]] = set()
    best_hb, best_sb = 48, 156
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


def kelvin_to_emulated_hs_bytes(
    kelvin: float, *, firmware_version: int | None = None
) -> tuple[int, int]:
    """Map a kelvin colour temperature to calibrated RGB-only lamp (hue, sat) bytes."""
    kelvin = min(
        max(kelvin, EMULATED_MIN_COLOR_TEMP_KELVIN), EMULATED_MAX_COLOR_TEMP_KELVIN
    )
    mired = 1_000_000.0 / kelvin
    hue, sat = _EMULATED_CT_ANCHORS[-1][1], _EMULATED_CT_ANCHORS[-1][2]
    for (k_lo, h_lo, s_lo), (k_hi, h_hi, s_hi) in itertools.pairwise(
        _EMULATED_CT_ANCHORS
    ):
        if kelvin <= k_hi:
            m_lo = 1_000_000.0 / k_lo
            m_hi = 1_000_000.0 / k_hi
            t = (m_lo - mired) / (m_lo - m_hi) if m_lo != m_hi else 0.0
            hue = round(h_lo + t * (h_hi - h_lo))
            sat = round(s_lo + t * (s_hi - s_lo))
            break
    if firmware_version is not None and firmware_version <= _LEGACY_FW_MAX_VERSION:
        hue = max(0, hue + _LEGACY_FW_CT_HUE_OFFSET)
    return hue, sat
