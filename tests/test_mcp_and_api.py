"""Testy MCP serveru (stdio JSON-RPC 2.0) a HTTP serveru Korektovny."""

from __future__ import annotations

import json
import subprocess
import sys
import tempfile
import threading
import unittest
import urllib.request
from pathlib import Path

from czarch.adapters import ingest_matriky_index, ingest_vzoha_project
from czarch.db import CzarchDB
from czarch.korektovna.server import create_server
from czarch.quality import recompute_consensus

ROOT = Path(__file__).resolve().parent.parent
FIXTURE_VZOHA = Path(__file__).parent / "fixtures" / "vzoha_ukazka"


class TestMcpAndKorektovnaApi(unittest.TestCase):
    def test_mcp_stdio_roundtrip(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            t = Path(tmp)
            db_path = t / "mcp_test.db"
            db = CzarchDB(db_path)
            ingest_vzoha_project(db, FIXTURE_VZOHA, project_name="VzohaDemo", reference_year=2026)
            recompute_consensus(db)
            db.close()

            requests = [
                {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": "2024-11-05"}},
                {"jsonrpc": "2.0", "method": "notifications/initialized"},
                {"jsonrpc": "2.0", "id": 2, "method": "tools/list"},
                {"jsonrpc": "2.0", "id": 3, "method": "tools/call", "params": {"name": "lookup_volume", "arguments": {"place": "Holice", "year": 1890}}},
                {"jsonrpc": "2.0", "id": 4, "method": "tools/call", "params": {"name": "lookup_scan", "arguments": {"volume_or_url": "https://aron.vychodoceskearchivy.cz/apu/1a0b2337-1111-2222-3333-444455556666", "scan_index": 57}}},
                {"jsonrpc": "2.0", "id": 5, "method": "tools/call", "params": {"name": "search_archive_memory", "arguments": {"query": "Novak Holice"}}},
                {"jsonrpc": "2.0", "id": 6, "method": "tools/call", "params": {"name": "get_scribe_profile", "arguments": {"volume_or_url": "1a0b2337-1111-2222-3333-444455556666", "format": "markdown"}}},
            ]
            stdin_payload = "\n".join(json.dumps(r, ensure_ascii=False) for r in requests) + "\n"
            proc = subprocess.run(
                [sys.executable, "-X", "utf8", str(ROOT / "czarch.py"), "--db", str(db_path), "mcp"],
                input=stdin_payload,
                capture_output=True,
                text=True,
                encoding="utf-8",
                check=True,
            )
            responses = [json.loads(line) for line in proc.stdout.splitlines() if line.strip()]
            self.assertEqual(len(responses), 6)  # notifications/initialized nevrací odpověď
            self.assertEqual(responses[0]["result"]["serverInfo"]["name"], "czarch")
            tool_names = {tool["name"] for tool in responses[1]["result"]["tools"]}
            # Výchozí hybridní režim MCP zpřístupňuje čtení + submit_landmark (bez submit_reading)
            self.assertEqual(tool_names, {"lookup_volume", "lookup_scan", "search_archive_memory", "get_scribe_profile", "submit_landmark"})

            vol_res = json.loads(responses[2]["result"]["content"][0]["text"])
            self.assertGreaterEqual(len(vol_res["volumes"]), 1)

            scan_res = json.loads(responses[3]["result"]["content"][0]["text"])
            self.assertEqual(scan_res["entries"][0]["final_tier"], "T1")
            self.assertIn("verification_instruction", scan_res["entries"][0])

            search_res = json.loads(responses[4]["result"]["content"][0]["text"])
            self.assertGreaterEqual(search_res["count"], 1)

            scribe_res = json.loads(responses[5]["result"]["content"][0]["text"])
            self.assertTrue(scribe_res["found"])
            self.assertIn("Písařský tahák", scribe_res["markdown"])

            # Volání submit_reading bez --allow-reading-writes musí být zamítnuto, zatímco s flagem projde
            blocked_req = json.dumps(
                {
                    "jsonrpc": "2.0",
                    "id": 99,
                    "method": "tools/call",
                    "params": {
                        "name": "submit_reading",
                        "arguments": {"volume_or_url": "1a0b2337-1111-2222-3333-444455556666", "scan_index": 58, "record_type": "N", "orig_text": "Test"},
                    },
                },
                ensure_ascii=False,
            ) + "\n"
            proc_blocked = subprocess.run(
                [sys.executable, "-X", "utf8", str(ROOT / "czarch.py"), "--db", str(db_path), "mcp"],
                input=blocked_req,
                capture_output=True,
                text=True,
                encoding="utf-8",
                check=True,
            )
            blocked_resp = json.loads(proc_blocked.stdout.splitlines()[0])
            self.assertIn("error", blocked_resp)

            list_full_req = json.dumps({"jsonrpc": "2.0", "id": 100, "method": "tools/list"}) + "\n"
            proc_full = subprocess.run(
                [sys.executable, "-X", "utf8", str(ROOT / "czarch.py"), "--db", str(db_path), "mcp", "--allow-reading-writes"],
                input=list_full_req,
                capture_output=True,
                text=True,
                encoding="utf-8",
                check=True,
            )
            full_resp = json.loads(proc_full.stdout.splitlines()[0])
            self.assertIn("submit_reading", {t["name"] for t in full_resp["result"]["tools"]})

    def test_korektovna_http_api_and_verify(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            t = Path(tmp)
            db_path = t / "api_test.db"
            commons_dir = t / "commons"
            commons_dir.mkdir()
            db = CzarchDB(db_path)
            ingest_vzoha_project(db, FIXTURE_VZOHA, project_name="VzohaDemo", reference_year=2026)
            recompute_consensus(db)
            db.close()

            server, app = create_server(db_path, host="127.0.0.1", port=0, commons_dir=commons_dir)
            port = server.server_address[1]
            th = threading.Thread(target=server.serve_forever, daemon=True)
            th.start()
            try:
                base = f"http://127.0.0.1:{port}"
                stats = json.loads(urllib.request.urlopen(f"{base}/api/stats").read().decode("utf-8"))
                self.assertEqual(stats["entries_total"], 3)

                queue = json.loads(urllib.request.urlopen(f"{base}/api/review-queue?tier=T1").read().decode("utf-8"))
                self.assertGreaterEqual(queue["count"], 1)
                first_uid = queue["items"][0]["entry_uid"]

                req = urllib.request.Request(
                    f"{base}/api/verify",
                    data=json.dumps(
                        {
                            "entry_uid": first_uid,
                            "target_tier": "T3",
                            "reviewer": "test-user",
                            "chosen_orig": queue["items"][0]["merged_orig"],
                            "note": "Ověřeno v testu",
                        }
                    ).encode("utf-8"),
                    headers={"Content-Type": "application/json"},
                    method="POST",
                )
                ver_resp = json.loads(urllib.request.urlopen(req).read().decode("utf-8"))
                self.assertEqual(ver_resp["status"], "ok")
                self.assertEqual(ver_resp["entry"]["final_tier"], "T3")
                self.assertTrue((commons_dir / "verifications.jsonl").exists())

                scan_resp = json.loads(
                    urllib.request.urlopen(
                        f"{base}/api/scan?url=https://aron.vychodoceskearchivy.cz/apu/1a0b2337-1111-2222-3333-444455556666&scan=57"
                    ).read().decode("utf-8")
                )
                self.assertTrue(scan_resp["found"])
                self.assertGreaterEqual(len(scan_resp["entries"]), 1)

                # Nové endpointy: /api/filters, /api/review-queue s filtrem, /api/privacy, /api/corrections-report, /api/split
                filters = json.loads(urllib.request.urlopen(f"{base}/api/filters").read().decode("utf-8"))
                self.assertIn("VzohaDemo", filters["projects"])

                q_filtered = json.loads(
                    urllib.request.urlopen(f"{base}/api/review-queue?tier=T1&project=VzohaDemo").read().decode("utf-8")
                )
                self.assertGreaterEqual(q_filtered["count"], 1)

                priv_req = urllib.request.Request(
                    f"{base}/api/privacy",
                    data=json.dumps({"entry_uid": first_uid, "force_private": True, "reason": "test_lock"}).encode("utf-8"),
                    headers={"Content-Type": "application/json"},
                    method="POST",
                )
                priv_resp = json.loads(urllib.request.urlopen(priv_req).read().decode("utf-8"))
                self.assertTrue(priv_resp["force_private"])
                self.assertEqual(priv_resp["entry"]["is_public_eligible"], 0)

                md_rep = urllib.request.urlopen(f"{base}/api/corrections-report?format=markdown").read().decode("utf-8")
                self.assertIn("VzohaDemo", md_rep)
                json_rep = json.loads(urllib.request.urlopen(f"{base}/api/corrections-report?format=json").read().decode("utf-8"))
                self.assertGreaterEqual(json_rep["totals"]["verifications"], 1)

                # Přidej druhý záznam na týž snímek se sporem a otestuj POST /api/split
                vuid_test = scan_resp["volume_uid"]
                suid_57 = app.db.upsert_scan(volume_uid=vuid_test, scan_index=57)
                app.db.upsert_reading(
                    {
                        "volume_uid": vuid_test,
                        "scan_uid": suid_57,
                        "scan_index": 57,
                        "source_project": "VzohaDemo2",
                        "source_adapter": "test",
                        "source_record_key": "novak_alt",
                        "record_type": "N",
                        "event_date_iso": "1890-02-15",
                        "event_year": 1890,
                        "settlement": "Holice",
                        "house_number": "112",
                        "orig_text": "[Křtěnec] Jan Novák, 15. února 1890",
                        "structured": {"persons": [{"name": "Jan Novák"}], "house_numbers": ["112"]},
                        "q_score": 0.70,
                    }
                )
                recompute_consensus(app.db)
                disputes = json.loads(urllib.request.urlopen(f"{base}/api/disputes").read().decode("utf-8"))
                self.assertGreaterEqual(disputes["count"], 1)
                disp_uid = disputes["items"][0]["entry_uid"]
                split_req = urllib.request.Request(
                    f"{base}/api/split",
                    data=json.dumps({"entry_uid": disp_uid, "note": "Test rozdělení"}).encode("utf-8"),
                    headers={"Content-Type": "application/json"},
                    method="POST",
                )
                split_resp = json.loads(urllib.request.urlopen(split_req).read().decode("utf-8"))
                self.assertEqual(split_resp["status"], "ok")
                disputes_after = json.loads(urllib.request.urlopen(f"{base}/api/disputes").read().decode("utf-8"))
                self.assertEqual(disputes_after["count"], 0)
            finally:
                server.shutdown()
                server.server_close()
                app.db.close()

    def test_korektovna_matriky_index_dispute_and_tsv_export(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            t = Path(tmp)
            idx_dir = t / "idx" / "knihy" / "portafontium" / "kozlany-22"
            idx_dir.mkdir(parents=True)
            (idx_dir / "kniha.yaml").write_text(
                'archiv: "portafontium"\nkniha: "kozlany-22"\nnazev: "Kožlany 22"\nfarnost: "Kožlany"\nurl: "https://www.portafontium.eu/register/soap-pn/kozlany-22"\n',
                encoding="utf-8",
            )
            (idx_dir / "precteno.tsv").write_text(
                "\n".join(
                    [
                        "snimek\tdatum\ttyp\tobec\tosoby\tostatni\tjistota\tcetl\todkaz",
                        "74\t1918-01-17\tZ\tKožlany 303\tzemřelý: Josef Novák\t50 let\tvysoká\tJan Novák + claude-opus-5-5/high 2026-11-11\thttps://www.portafontium.eu/register/soap-pn/kozlany-22",
                        "74\t1918-01-17\tZ\tKožlany 303\tzemřelý: Josef Kovář\t50 let\tstřední\tpe-pan + claude-sonnet-5-5/high 2026-11-12\thttps://www.portafontium.eu/register/soap-pn/kozlany-22",
                    ]
                )
                + "\n",
                encoding="utf-8",
            )

            db_path = t / "idx_korektovna.db"
            db = CzarchDB(db_path)
            ingest_matriky_index(db, t / "idx", only_disputes=True, reference_year=2026)
            recompute_consensus(db)
            db.close()

            server, app = create_server(db_path, host="127.0.0.1", port=0)
            port = server.server_address[1]
            th = threading.Thread(target=server.serve_forever, daemon=True)
            th.start()
            try:
                base = f"http://127.0.0.1:{port}"
                disp_idx = json.loads(urllib.request.urlopen(f"{base}/api/disputes?source=matriky-index").read().decode("utf-8"))
                self.assertEqual(disp_idx["count"], 1)
                item = disp_idx["items"][0]
                self.assertEqual(item["data_license"], "CC-BY-4.0")
                self.assertTrue(item["attributions"])

                disp_local = json.loads(urllib.request.urlopen(f"{base}/api/disputes?source=local").read().decode("utf-8"))
                self.assertEqual(disp_local["count"], 0)

                ver_req = urllib.request.Request(
                    f"{base}/api/verify",
                    data=json.dumps(
                        {
                            "entry_uid": item["entry_uid"],
                            "target_tier": "T3",
                            "reviewer": "Karel Berka",
                            "chosen_orig": "zemřelý: Josef Novák | 50 let",
                            "note": "Ověřeno v Korektovně",
                        }
                    ).encode("utf-8"),
                    headers={"Content-Type": "application/json"},
                    method="POST",
                )
                ver_resp = json.loads(urllib.request.urlopen(ver_req).read().decode("utf-8"))
                self.assertEqual(ver_resp["entry"]["final_tier"], "T3")

                tsv_out = urllib.request.urlopen(f"{base}/api/matriky-index-tsv").read().decode("utf-8")
                self.assertIn("# knihy/portafontium/kozlany-22/precteno.tsv", tsv_out)
                self.assertIn(", ověřil Karel Berka ", tsv_out)
                data_lines = [ln for ln in tsv_out.splitlines() if ln and not ln.startswith("#") and not ln.startswith("snimek\t")]
                self.assertEqual(len(data_lines), 1)
                self.assertEqual(len(data_lines[0].split("\t")), 10)
            finally:
                server.shutdown()
                server.server_close()
                app.db.close()


if __name__ == "__main__":
    unittest.main()
