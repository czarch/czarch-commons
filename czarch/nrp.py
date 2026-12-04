"""Automatizovaný upload RO-Crate 1.1 balíčků do Národní repozitářové platformy (InvenioRDM REST API)."""

from __future__ import annotations

import json
import os
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any

from .exporters.rocrate import validate_rocrate

DEFAULT_NRP_API_URL = "https://data.narodni-repozitar.cz/api"
DEFAULT_NRP_COMMUNITY = "czarch-commons"


def _http_json(
    method: str,
    url: str,
    *,
    token: str,
    payload: Any | None = None,
) -> Any:
    body = None if payload is None else json.dumps(payload, ensure_ascii=False).encode("utf-8")
    headers = {
        "Authorization": f"Bearer {token}",
        "Accept": "application/json",
        "User-Agent": "czarch/0.2.0",
    }
    if body is not None:
        headers["Content-Type"] = "application/json"
    req = urllib.request.Request(url, data=body, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=60) as resp:
            raw = resp.read().decode("utf-8")
            return json.loads(raw) if raw.strip() else {}
    except urllib.error.HTTPError as exc:
        err_body = exc.read().decode("utf-8", errors="ignore")
        raise RuntimeError(f"NRP API chyba HTTP {exc.code} na {method} {url}: {err_body}") from exc


def _http_upload_bytes(url: str, *, token: str, data: bytes) -> Any:
    headers = {
        "Authorization": f"Bearer {token}",
        "Content-Type": "application/octet-stream",
        "Accept": "application/json",
        "User-Agent": "czarch/0.2.0",
    }
    req = urllib.request.Request(url, data=data, headers=headers, method="PUT")
    try:
        with urllib.request.urlopen(req, timeout=120) as resp:
            raw = resp.read().decode("utf-8")
            return json.loads(raw) if raw.strip() else {}
    except urllib.error.HTTPError as exc:
        err_body = exc.read().decode("utf-8", errors="ignore")
        raise RuntimeError(f"NRP upload chyba HTTP {exc.code} na PUT {url}: {err_body}") from exc


def publish_to_nrp(
    crate_dir: str | Path,
    *,
    api_url: str = DEFAULT_NRP_API_URL,
    token: str = "",
    community: str = "",
    existing_record_id: str = "",
    submit_review: bool = True,
    dry_run: bool = False,
) -> dict[str, Any]:
    """Ověří RO-Crate 1.1 balíček a nahraje jej do NRP / InvenioRDM komunity přes REST API."""
    root = Path(crate_dir)
    val = validate_rocrate(root)
    if not val["ok"]:
        raise ValueError("Validace RO-Crate před nahráním do NRP selhala:\n- " + "\n- ".join(val["errors"]))

    nrp_meta = json.loads((root / "nrp-metadata.json").read_text(encoding="utf-8"))
    target_community = community.strip() or str(nrp_meta.get("community") or DEFAULT_NRP_COMMUNITY).strip()
    base_url = api_url.rstrip("/")

    upload_files: list[Path] = []
    for candidate in ("czarch-rocrate.zip", "ro-crate-metadata.json", "ro-crate-preview.html", "nrp-metadata.json"):
        p = root / candidate
        if p.exists():
            upload_files.append(p)

    record_payload = {
        "access": nrp_meta.get("access") or {"record": "public", "files": "public"},
        "files": nrp_meta.get("files") or {"enabled": True},
        "metadata": nrp_meta.get("metadata") or {},
    }

    if dry_run:
        steps = [
            f"POST {base_url}/records/{existing_record_id}/versions" if existing_record_id else f"POST {base_url}/records",
            f"POST {base_url}/records/<id>/draft/files ({len(upload_files)} souborů)",
            *[f"PUT + POST commit pro {p.name} ({p.stat().st_size} B)" for p in upload_files],
        ]
        if target_community and submit_review:
            steps.append(f"PUT review + POST submit-review pro komunitu '{target_community}'")
        return {
            "dry_run": True,
            "api_url": base_url,
            "community": target_community,
            "existing_record_id": existing_record_id or None,
            "files": [{"name": p.name, "size": p.stat().st_size} for p in upload_files],
            "record_payload": record_payload,
            "steps": steps,
        }

    auth_token = (token or os.environ.get("NRP_API_TOKEN", "")).strip()
    if not auth_token:
        raise ValueError("Chybí API token pro NRP: předejte --token nebo nastavte proměnnou NRP_API_TOKEN.")

    if existing_record_id:
        draft = _http_json("POST", f"{base_url}/records/{existing_record_id}/versions", token=auth_token)
        rec_id = str(draft["id"])
        draft = _http_json("PUT", f"{base_url}/records/{rec_id}/draft", token=auth_token, payload=record_payload)
    else:
        draft = _http_json("POST", f"{base_url}/records", token=auth_token, payload=record_payload)
        rec_id = str(draft["id"])

    _http_json(
        "POST",
        f"{base_url}/records/{rec_id}/draft/files",
        token=auth_token,
        payload=[{"key": p.name} for p in upload_files],
    )

    uploaded_names: list[str] = []
    for p in upload_files:
        _http_upload_bytes(f"{base_url}/records/{rec_id}/draft/files/{p.name}/content", token=auth_token, data=p.read_bytes())
        _http_json("POST", f"{base_url}/records/{rec_id}/draft/files/{p.name}/commit", token=auth_token)
        uploaded_names.append(p.name)

    review_resp: Any = None
    review_submitted = False
    if target_community and submit_review:
        _http_json(
            "PUT",
            f"{base_url}/records/{rec_id}/draft/review",
            token=auth_token,
            payload={"receiver": {"community": target_community}, "type": "community-submission"},
        )
        review_resp = _http_json(
            "POST",
            f"{base_url}/records/{rec_id}/draft/actions/submit-review",
            token=auth_token,
            payload={"payload": {"content": "Automatizované vydání z repozitáře czarch-commons.", "format": "html"}},
        )
        review_submitted = True

    return {
        "dry_run": False,
        "api_url": base_url,
        "record_id": rec_id,
        "community": target_community,
        "uploaded_files": uploaded_names,
        "review_submitted": review_submitted,
        "links": draft.get("links") or {},
        "review": review_resp,
    }
