"""Evaluační benchmark nástrojů přepisu historických archiválií (CER / WER)."""

from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any, Sequence


def _normalize_text(text: str, *, normalize_ws: bool = True, ignore_case: bool = False) -> str:
    s = (text or "").strip()
    if normalize_ws:
        s = re.sub(r"\s+", " ", s)
    if ignore_case:
        s = s.lower()
    return s


def levenshtein_distance(seq_a: Sequence[Any], seq_b: Sequence[Any]) -> int:
    """Výpočet Editační (Levenshteinovy) vzdálenosti s paměťovou složitostí O(min(m, n))."""
    if len(seq_a) < len(seq_b):
        seq_a, seq_b = seq_b, seq_a
    if not seq_b:
        return len(seq_a)
    prev = list(range(len(seq_b) + 1))
    for i, ca in enumerate(seq_a, start=1):
        curr = [i]
        for j, cb in enumerate(seq_b, start=1):
            cost = 0 if ca == cb else 1
            curr.append(min(curr[j - 1] + 1, prev[j] + 1, prev[j - 1] + cost))
        prev = curr
    return prev[-1]


def compute_cer(
    reference: str,
    hypothesis: str,
    *,
    normalize_ws: bool = True,
    ignore_case: bool = False,
) -> float:
    """Character Error Rate (CER) = Levenshtein(znaky) / max(1, len(ref))."""
    ref_n = _normalize_text(reference, normalize_ws=normalize_ws, ignore_case=ignore_case)
    hyp_n = _normalize_text(hypothesis, normalize_ws=normalize_ws, ignore_case=ignore_case)
    if not ref_n and not hyp_n:
        return 0.0
    if not ref_n:
        return 1.0
    return levenshtein_distance(ref_n, hyp_n) / len(ref_n)


def compute_wer(
    reference: str,
    hypothesis: str,
    *,
    ignore_case: bool = False,
) -> float:
    """Word Error Rate (WER) = Levenshtein(slova) / max(1, len(ref_words))."""
    ref_n = _normalize_text(reference, normalize_ws=True, ignore_case=ignore_case)
    hyp_n = _normalize_text(hypothesis, normalize_ws=True, ignore_case=ignore_case)
    ref_w = ref_n.split() if ref_n else []
    hyp_w = hyp_n.split() if hyp_n else []
    if not ref_w and not hyp_w:
        return 0.0
    if not ref_w:
        return 1.0
    return levenshtein_distance(ref_w, hyp_w) / len(ref_w)


def evaluate_benchmark_dataset(
    dataset_path: str | Path,
    *,
    normalize_ws: bool = True,
    ignore_case: bool = False,
) -> dict[str, Any]:
    """Vyhodnotí JSON datovou sadu benchmarku a vrátí per-sample i souhrnné metriky CER / WER."""
    p = Path(dataset_path)
    data = json.loads(p.read_text(encoding="utf-8"))
    samples = data.get("samples") or []

    per_system: dict[str, list[dict[str, Any]]] = {}
    sample_reports: list[dict[str, Any]] = []

    for smp in samples:
        sid = str(smp.get("sample_id") or "")
        ref_text = str(smp.get("reference_text") or "")
        hyps = smp.get("hypotheses") or {}
        scores: dict[str, dict[str, float]] = {}
        for sys_name, hyp_text in hyps.items():
            cer = round(compute_cer(ref_text, str(hyp_text or ""), normalize_ws=normalize_ws, ignore_case=ignore_case), 4)
            wer = round(compute_wer(ref_text, str(hyp_text or ""), ignore_case=ignore_case), 4)
            scores[sys_name] = {"cer": cer, "wer": wer}
            per_system.setdefault(sys_name, []).append({"sample_id": sid, "cer": cer, "wer": wer})

        sample_reports.append(
            {
                "sample_id": sid,
                "archival_citation": smp.get("archival_citation") or "",
                "canonical_scan_uri": smp.get("canonical_scan_uri") or "",
                "permalink": smp.get("permalink") or "",
                "century": smp.get("century") or "",
                "language": smp.get("language") or "",
                "script": smp.get("script") or "",
                "reference_tier": smp.get("reference_tier") or "T4",
                "ref_chars": len(_normalize_text(ref_text, normalize_ws=normalize_ws, ignore_case=ignore_case)),
                "ref_words": len(_normalize_text(ref_text, normalize_ws=True, ignore_case=ignore_case).split()),
                "scores": scores,
            }
        )

    summary: list[dict[str, Any]] = []
    for sys_name, items in per_system.items():
        n = len(items)
        avg_cer = round(sum(x["cer"] for x in items) / n, 4) if n else 0.0
        avg_wer = round(sum(x["wer"] for x in items) / n, 4) if n else 0.0
        summary.append(
            {
                "system": sys_name,
                "samples_evaluated": n,
                "macro_cer": avg_cer,
                "macro_wer": avg_wer,
                "macro_cer_pct": round(avg_cer * 100, 2),
                "macro_wer_pct": round(avg_wer * 100, 2),
            }
        )
    summary.sort(key=lambda x: (x["macro_cer"], x["macro_wer"], x["system"]))

    return {
        "benchmark_name": data.get("benchmark_name") or p.stem,
        "dataset_path": str(p),
        "samples_count": len(samples),
        "systems": summary,
        "samples": sample_reports,
    }


def format_benchmark_markdown(report: dict[str, Any]) -> str:
    """Naformátuje výsledky benchmarku do přehledné Markdown tabulky."""
    lines: list[str] = [
        f"# Benchmark přepisu archiválií: {report.get('benchmark_name', '')}",
        "",
        f"- **Počet vzorků:** {report.get('samples_count', 0)}",
        "",
        "## Souhrnné pořadí systémů (makro-průměr)",
        "",
        "| Pořadí | Systém | Vzorků | CER (%) | WER (%) |",
        "|---:|---|---:|---:|---:|",
    ]
    for idx, row in enumerate(report.get("systems") or [], start=1):
        lines.append(
            f"| {idx}. | `{row['system']}` | {row['samples_evaluated']} | {row['macro_cer_pct']:.2f} % | {row['macro_wer_pct']:.2f} % |"
        )

    lines.extend(["", "## Detail po jednotlivých ukázkách", ""])
    for smp in report.get("samples") or []:
        lines.append(
            f"### `{smp['sample_id']}` — {smp.get('archival_citation') or smp.get('canonical_scan_uri')}"
        )
        if smp.get("century") or smp.get("language") or smp.get("script"):
            lines.append(
                f"- Parametry: {smp.get('century', '–')} · {smp.get('language', '–')} · {smp.get('script', '–')} · etalon `{smp.get('reference_tier', 'T4')}`"
            )
        if smp.get("permalink"):
            lines.append(f"- Archiv: {smp['permalink']}")
        lines.append("")
        lines.append("| Systém | CER (%) | WER (%) |")
        lines.append("|---|---:|---:|")
        for sname, sc in sorted((smp.get("scores") or {}).items(), key=lambda kv: kv[1]["cer"]):
            lines.append(f"| `{sname}` | {sc['cer'] * 100:.2f} % | {sc['wer'] * 100:.2f} % |")
        lines.append("")

    return "\n".join(lines)
