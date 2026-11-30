"""Práce se souřadnicemi výřezů, rozměry snímků a odhadem řádkových boxů."""

from __future__ import annotations

import hashlib
from pathlib import Path
from typing import Any

import numpy as np
from PIL import Image


def inspect_image_meta(path: str | Path) -> dict[str, Any]:
    """Zjistí rozměry obrázku a SHA-256 otisk bez modifikace zdrojového souboru."""
    p = Path(path)
    if not p.exists() or not p.is_file():
        return {"exists": False}
    sha = hashlib.sha256()
    with p.open("rb") as f:
        for chunk in iter(lambda: f.read(65536), b""):
            sha.update(chunk)
    with Image.open(p) as im:
        width, height = im.size
    return {
        "exists": True,
        "width": int(width),
        "height": int(height),
        "sha256": sha.hexdigest(),
    }


def normalize_box(box: list[float] | tuple[float, ...] | None) -> list[float] | None:
    """Ověří a ořízne normalizovaný box [x0, y0, x1, y1] do intervalu [0.0, 1.0]."""
    if not box or len(box) != 4:
        return None
    try:
        x0, y0, x1, y1 = (float(v) for v in box)
    except (TypeError, ValueError):
        return None
    x0 = max(0.0, min(1.0, x0))
    y0 = max(0.0, min(1.0, y0))
    x1 = max(0.0, min(1.0, x1))
    y1 = max(0.0, min(1.0, y1))
    if x1 <= x0 or y1 <= y0:
        return None
    return [round(x0, 4), round(y0, 4), round(x1, 4), round(y1, 4)]


def locate_crop_in_page(
    page_img_path: str | Path,
    crop_img_path: str | Path,
    target_page_width: int = 480,
) -> tuple[list[float] | None, float]:
    """Najde normalizovaný obdélník [x0, y0, x1, y1] výřezu uvnitř celé stránky pomocí FFT korelace.

    Vrátí (box_0_to_1, correlation_score). Pokud snímky nesedí (skóre < 0.35), vrátí (None, score).
    """
    p_page = Path(page_img_path)
    p_crop = Path(crop_img_path)
    if not (p_page.exists() and p_crop.exists()):
        return None, 0.0

    with Image.open(p_page) as im_page, Image.open(p_crop) as im_crop:
        pw, ph = im_page.size
        cw, ch = im_crop.size
        if pw <= 0 or ph <= 0 or cw <= 0 or ch <= 0 or cw > pw * 1.05 or ch > ph * 1.05:
            return None, 0.0

        # Pokud má výřez téměř stejné rozměry jako celá stránka
        if cw >= pw * 0.96 and ch >= ph * 0.96:
            return [0.0, 0.0, 1.0, 1.0], 0.99

        scale = min(1.0, target_page_width / float(pw))
        sw = max(32, int(round(pw * scale)))
        sh = max(32, int(round(ph * scale)))
        tcw = max(12, min(sw - 1, int(round(cw * scale))))
        tch = max(12, min(sh - 1, int(round(ch * scale))))

        page_arr = np.asarray(im_page.convert("L").resize((sw, sh), Image.Resampling.BILINEAR), dtype=np.float64)
        crop_arr = np.asarray(im_crop.convert("L").resize((tcw, tch), Image.Resampling.BILINEAR), dtype=np.float64)

    # Normalizovaná křížová korelace pomocí 2D FFT (v float64 kvůli přesnosti integrálního obrazu)
    crop_zm = crop_arr - float(crop_arr.mean())
    crop_norm = float(np.sqrt(np.sum(crop_zm ** 2)))
    if crop_norm < 1e-6:
        return None, 0.0

    fh = sh + tch - 1
    fw = sw + tcw - 1
    fft_page = np.fft.rfft2(page_arr, s=(fh, fw))
    fft_crop = np.fft.rfft2(crop_zm[::-1, ::-1], s=(fh, fw))
    num_full = np.fft.irfft2(fft_page * fft_crop, s=(fh, fw))

    # Platné pozice levého horního rohu uvnitř stránky
    valid_h = sh - tch + 1
    valid_w = sw - tcw + 1
    num = num_full[tch - 1 : tch - 1 + valid_h, tcw - 1 : tcw - 1 + valid_w]

    # Lokální rozptyl okna přes integrální obraz (float64 zabraňuje ztrátě přesnosti)
    p_pad = np.pad(page_arr, ((1, 0), (1, 0)), mode="constant")
    p2_pad = np.pad(page_arr ** 2, ((1, 0), (1, 0)), mode="constant")
    cs1 = p_pad.cumsum(axis=0).cumsum(axis=1)
    cs2 = p2_pad.cumsum(axis=0).cumsum(axis=1)
    area = float(tcw * tch)
    win_sum = cs1[tch:, tcw:] - cs1[:-tch, tcw:] - cs1[tch:, :-tcw] + cs1[:-tch, :-tcw]
    win_sum2 = cs2[tch:, tcw:] - cs2[:-tch, tcw:] - cs2[tch:, :-tcw] + cs2[:-tch, :-tcw]
    win_var = np.maximum(win_sum2 - (win_sum ** 2) / area, area * 1.0)
    ncc = num / (np.sqrt(win_var) * crop_norm)

    best_idx = int(np.argmax(ncc))
    by, bx = divmod(best_idx, valid_w)
    best_score = float(ncc[by, bx])
    if best_score < 0.35:
        return None, round(best_score, 4)

    x0 = bx / float(sw)
    y0 = by / float(sh)
    x1 = (bx + tcw) / float(sw)
    y1 = (by + tch) / float(sh)
    return normalize_box([x0, y0, x1, y1]), round(best_score, 4)


def estimate_census_row_boxes(
    row_labels: list[str],
    header_end: float = 0.24,
    footer_start: float = 0.92,
) -> list[dict[str, Any]]:
    """Odhadne normalizované řádkové boxy [x0, y0, x1, y1] pro sčítací arch domácnosti."""
    boxes: list[dict[str, Any]] = [
        {"role": "header", "label": "Záhlaví sčítacího archu", "box": [0.02, 0.02, 0.98, round(header_end, 4)]}
    ]
    n = len(row_labels)
    if n <= 0:
        return boxes
    usable_h = max(0.2, footer_start - header_end)
    step = usable_h / float(max(n, 8))
    for i, label in enumerate(row_labels):
        y0 = header_end + i * step
        y1 = min(footer_start, y0 + step)
        if y1 > y0:
            boxes.append(
                {
                    "role": "inhabitant",
                    "row_index": i + 1,
                    "label": label,
                    "box": [0.02, round(y0, 4), 0.98, round(y1, 4)],
                }
            )
    return boxes
