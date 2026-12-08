"""Export ověřených i navrhovaných přepisů do archivních standardů ALTO-XML v4.2 a PAGE-XML 2019."""

from __future__ import annotations

import datetime
import json
from collections import defaultdict
from pathlib import Path
from typing import Any

from lxml import etree

from ..db import CzarchDB
from ..privacy import DEFAULT_EXCLUDED_EXPORT_ARCHIVES
from ..quality import TIER_ORDER
from ..util import safe_write_bytes, slugify

ALTO_NS = "http://www.loc.gov/standards/alto/ns-v4#"
PAGE_NS = "http://schema.primaresearch.org/PAGE/gts/pagecontent/2019-07-15"
XSI_NS = "http://www.w3.org/2001/XMLSchema-instance"

DEFAULT_VIRTUAL_W = 3000
DEFAULT_VIRTUAL_H = 2200


def _load_exportable_by_scan(
    db: CzarchDB,
    min_tier: str,
    excluded_archives: set[str] | None = None,
) -> dict[str, dict[str, Any]]:
    excl = DEFAULT_EXCLUDED_EXPORT_ARCHIVES if excluded_archives is None else excluded_archives
    min_rank = TIER_ORDER.get(min_tier, 1)
    rows = db.conn.execute(
        """SELECT c.*, v.archive_code, v.signature, v.title AS vol_title, v.url AS vol_url,
                  s.image_width, s.image_height, s.scan_label, s.permalink AS scan_permalink
           FROM consensus_entries c
           JOIN volumes v ON c.volume_uid = v.volume_uid
           LEFT JOIN scans s ON c.scan_uid = s.scan_uid
           WHERE c.is_public_eligible = 1
             AND NOT EXISTS (
                 SELECT 1 FROM readings r
                 WHERE r.entry_uid = c.entry_uid
                   AND (COALESCE(r.data_license, 'CC0-1.0') != 'CC0-1.0' OR r.source_adapter = 'matriky_index')
             )
           ORDER BY v.archive_code, c.volume_uid, COALESCE(c.scan_index, 999999), c.entry_uid"""
    ).fetchall()

    grouped: dict[str, dict[str, Any]] = {}
    for row in rows:
        r = dict(row)
        if (r["archive_code"] or "local") in excl:
            continue
        if TIER_ORDER.get(r["final_tier"], 1) < min_rank:
            continue
        text_body = (r.get("merged_orig") or r.get("merged_summary") or r.get("merged_cs") or "").strip()
        if not text_body:
            continue
        suid = r["scan_uid"]
        bucket = grouped.setdefault(
            suid,
            {
                "scan_uid": suid,
                "volume_uid": r["volume_uid"],
                "archive_code": r["archive_code"],
                "signature": r["signature"] or r["vol_title"] or r["volume_uid"],
                "scan_index": r["scan_index"],
                "scan_label": r.get("scan_label") or str(r["scan_index"] or "scan"),
                "width": int(r["image_width"]) if r.get("image_width") else DEFAULT_VIRTUAL_W,
                "height": int(r["image_height"]) if r.get("image_height") else DEFAULT_VIRTUAL_H,
                "is_virtual_dims": not bool(r.get("image_width") and r.get("image_height")),
                "permalink": r.get("permalink") or r.get("scan_permalink") or r.get("vol_url") or "",
                "entries": [],
            },
        )
        bucket["entries"].append(r)
    return grouped


def _entry_box_px(entry: dict[str, Any], w: int, h: int) -> tuple[int, int, int, int]:
    raw_box = json.loads(entry["crop_box_json"]) if entry.get("crop_box_json") else [0.02, 0.02, 0.98, 0.95]
    x0 = max(0, int(round(raw_box[0] * w)))
    y0 = max(0, int(round(raw_box[1] * h)))
    x1 = min(w, max(x0 + 10, int(round(raw_box[2] * w))))
    y1 = min(h, max(y0 + 10, int(round(raw_box[3] * h))))
    return x0, y0, x1, y1


def export_alto_xml(
    db: CzarchDB,
    out_dir: str | Path,
    min_tier: str = "T1",
    *,
    excluded_archives: set[str] | None = None,
) -> dict[str, int]:
    """Vygeneruje validní ALTO-XML v4.2 soubory pro každý veřejný přečtený sken."""
    base = Path(out_dir)
    base.mkdir(parents=True, exist_ok=True)
    by_scan = _load_exportable_by_scan(db, min_tier=min_tier, excluded_archives=excluded_archives)
    now_iso = datetime.datetime.now(datetime.timezone.utc).replace(microsecond=0).isoformat()
    files_written = 0
    blocks_written = 0

    for suid, sdata in by_scan.items():
        w, h = sdata["width"], sdata["height"]
        nsmap = {None: ALTO_NS, "xsi": XSI_NS}
        alto = etree.Element(f"{{{ALTO_NS}}}alto", nsmap=nsmap)

        desc = etree.SubElement(alto, f"{{{ALTO_NS}}}Description")
        etree.SubElement(desc, f"{{{ALTO_NS}}}MeasurementUnit").text = "pixel"
        src_info = etree.SubElement(desc, f"{{{ALTO_NS}}}sourceImageInformation")
        etree.SubElement(src_info, f"{{{ALTO_NS}}}fileName").text = suid
        if sdata["permalink"]:
            fid = etree.SubElement(src_info, f"{{{ALTO_NS}}}fileIdentifier")
            fid.set("fileIdentifierLocation", sdata["permalink"])
            fid.text = suid

        proc = etree.SubElement(desc, f"{{{ALTO_NS}}}OCRProcessing", ID="OCR_CZARCH")
        step = etree.SubElement(proc, f"{{{ALTO_NS}}}ocrProcessingStep")
        etree.SubElement(step, f"{{{ALTO_NS}}}processingDateTime").text = now_iso
        dims_note = "virtual-3000x2200" if sdata["is_virtual_dims"] else f"measured-{w}x{h}"
        etree.SubElement(step, f"{{{ALTO_NS}}}processingStepSettings").text = (
            f"czarch CC0-1.0 | min_tier={min_tier} | coords={dims_note} | wc=Q-Score"
        )
        sw = etree.SubElement(step, f"{{{ALTO_NS}}}processingSoftware")
        etree.SubElement(sw, f"{{{ALTO_NS}}}softwareCreator").text = "czarch"
        etree.SubElement(sw, f"{{{ALTO_NS}}}softwareName").text = "czarch Exporter"
        etree.SubElement(sw, f"{{{ALTO_NS}}}softwareVersion").text = "0.2.0"

        layout = etree.SubElement(alto, f"{{{ALTO_NS}}}Layout")
        page = etree.SubElement(
            layout,
            f"{{{ALTO_NS}}}Page",
            ID="PAGE_1",
            WIDTH=str(w),
            HEIGHT=str(h),
            PHYSICAL_IMG_NR=str(sdata["scan_index"] if sdata["scan_index"] is not None else 1),
        )
        ps = etree.SubElement(page, f"{{{ALTO_NS}}}PrintSpace", ID="PS_1", HPOS="0", VPOS="0", WIDTH=str(w), HEIGHT=str(h))

        for b_idx, entry in enumerate(sdata["entries"], start=1):
            x0, y0, x1, y1 = _entry_box_px(entry, w, h)
            tb = etree.SubElement(
                ps,
                f"{{{ALTO_NS}}}TextBlock",
                ID=f"TB_{b_idx}_{entry['entry_uid']}",
                HPOS=str(x0),
                VPOS=str(y0),
                WIDTH=str(x1 - x0),
                HEIGHT=str(y1 - y0),
            )
            wc_val = f"{float(entry['final_q_score']):.3f}"
            text_body = (entry.get("merged_orig") or entry.get("merged_summary") or entry.get("merged_cs") or "").strip()
            lines = [ln.strip() for ln in text_body.splitlines() if ln.strip()] or [text_body]
            line_h = max(12, (y1 - y0) // max(1, len(lines)))

            for l_idx, line_txt in enumerate(lines, start=1):
                ly = min(y1 - 10, y0 + (l_idx - 1) * line_h)
                tl = etree.SubElement(
                    tb,
                    f"{{{ALTO_NS}}}TextLine",
                    ID=f"TL_{b_idx}_{l_idx}",
                    HPOS=str(x0),
                    VPOS=str(ly),
                    WIDTH=str(x1 - x0),
                    HEIGHT=str(line_h),
                )
                words = line_txt.split()
                word_w = max(8, (x1 - x0) // max(1, len(words)))
                for w_idx, word in enumerate(words):
                    wx = x0 + w_idx * word_w
                    etree.SubElement(
                        tl,
                        f"{{{ALTO_NS}}}String",
                        ID=f"STR_{b_idx}_{l_idx}_{w_idx}",
                        CONTENT=word,
                        WC=wc_val,
                        HPOS=str(wx),
                        VPOS=str(ly),
                        WIDTH=str(word_w),
                        HEIGHT=str(line_h),
                    )
                    if w_idx + 1 < len(words):
                        etree.SubElement(tl, f"{{{ALTO_NS}}}SP", WIDTH="4", VPOS=str(ly), HPOS=str(wx + word_w))
            blocks_written += 1

        vol_slug = slugify(f"{sdata['signature']}_{sdata['volume_uid'].split(':')[-1]}")[:64]
        scan_part = f"sn_{sdata['scan_index']:04d}" if sdata["scan_index"] is not None else slugify(sdata["scan_label"])[:32]
        target = base / sdata["archive_code"] / vol_slug / f"{scan_part}.alto.xml"
        safe_write_bytes(target, etree.tostring(alto, xml_declaration=True, encoding="utf-8", pretty_print=True))
        files_written += 1

    return {"files": files_written, "blocks": blocks_written}


def export_page_xml(
    db: CzarchDB,
    out_dir: str | Path,
    min_tier: str = "T1",
    *,
    excluded_archives: set[str] | None = None,
) -> dict[str, int]:
    """Vygeneruje validní PAGE-XML (2019-07-15) s regiony, řádky a atributem jistoty `conf`."""
    base = Path(out_dir)
    base.mkdir(parents=True, exist_ok=True)
    by_scan = _load_exportable_by_scan(db, min_tier=min_tier, excluded_archives=excluded_archives)
    now_iso = datetime.datetime.now(datetime.timezone.utc).replace(microsecond=0).isoformat()
    files_written = 0
    regions_written = 0

    for suid, sdata in by_scan.items():
        w, h = sdata["width"], sdata["height"]
        nsmap = {None: PAGE_NS, "xsi": XSI_NS}
        pc = etree.Element(f"{{{PAGE_NS}}}PcGts", nsmap=nsmap)

        meta = etree.SubElement(pc, f"{{{PAGE_NS}}}Metadata")
        etree.SubElement(meta, f"{{{PAGE_NS}}}Creator").text = "czarch 0.2.0"
        etree.SubElement(meta, f"{{{PAGE_NS}}}Created").text = now_iso
        etree.SubElement(meta, f"{{{PAGE_NS}}}LastChange").text = now_iso
        etree.SubElement(meta, f"{{{PAGE_NS}}}Comments").text = f"URI={suid} | Permalink={sdata['permalink']}"

        page = etree.SubElement(
            pc,
            f"{{{PAGE_NS}}}Page",
            imageFilename=suid,
            imageWidth=str(w),
            imageHeight=str(h),
        )

        for r_idx, entry in enumerate(sdata["entries"], start=1):
            x0, y0, x1, y1 = _entry_box_px(entry, w, h)
            conf_str = f"{float(entry['final_q_score']):.3f}"
            custom = (
                f"structure {{type:entry; record_type:{entry['record_type']}; "
                f"tier:{entry['final_tier']}; q_score:{conf_str}; entry_uid:{entry['entry_uid']};}}"
            )
            region = etree.SubElement(
                page,
                f"{{{PAGE_NS}}}TextRegion",
                id=f"reg_{r_idx}_{entry['entry_uid']}",
                custom=custom,
            )
            etree.SubElement(region, f"{{{PAGE_NS}}}Coords", points=f"{x0},{y0} {x1},{y0} {x1},{y1} {x0},{y1}")

            text_body = (entry.get("merged_orig") or entry.get("merged_summary") or entry.get("merged_cs") or "").strip()
            lines = [ln.strip() for ln in text_body.splitlines() if ln.strip()] or [text_body]
            row_boxes = json.loads(entry["row_boxes_json"]) if entry.get("row_boxes_json") else []

            line_h = max(12, (y1 - y0) // max(1, len(lines)))
            for l_idx, line_txt in enumerate(lines, start=1):
                if l_idx - 1 < len(row_boxes) and row_boxes[l_idx - 1].get("box"):
                    rb = row_boxes[l_idx - 1]["box"]
                    lx0, ly0 = int(round(rb[0] * w)), int(round(rb[1] * h))
                    lx1, ly1 = int(round(rb[2] * w)), int(round(rb[3] * h))
                else:
                    lx0, lx1 = x0, x1
                    ly0 = min(y1 - 10, y0 + (l_idx - 1) * line_h)
                    ly1 = min(y1, ly0 + line_h)
                tl = etree.SubElement(region, f"{{{PAGE_NS}}}TextLine", id=f"tl_{r_idx}_{l_idx}")
                etree.SubElement(tl, f"{{{PAGE_NS}}}Coords", points=f"{lx0},{ly0} {lx1},{ly0} {lx1},{ly1} {lx0},{ly1}")
                te = etree.SubElement(tl, f"{{{PAGE_NS}}}TextEquiv", conf=conf_str)
                etree.SubElement(te, f"{{{PAGE_NS}}}Unicode").text = line_txt

            te_reg = etree.SubElement(region, f"{{{PAGE_NS}}}TextEquiv", conf=conf_str)
            etree.SubElement(te_reg, f"{{{PAGE_NS}}}Unicode").text = text_body
            regions_written += 1

        vol_slug = slugify(f"{sdata['signature']}_{sdata['volume_uid'].split(':')[-1]}")[:64]
        scan_part = f"sn_{sdata['scan_index']:04d}" if sdata["scan_index"] is not None else slugify(sdata["scan_label"])[:32]
        target = base / sdata["archive_code"] / vol_slug / f"{scan_part}.page.xml"
        safe_write_bytes(target, etree.tostring(pc, xml_declaration=True, encoding="utf-8", pretty_print=True))
        files_written += 1

    return {"files": files_written, "regions": regions_written}
