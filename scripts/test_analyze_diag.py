#!/usr/bin/env python3
"""Lokale tests voor scripts/analyze_diag.py (alleen standaardbibliotheek).

Uitvoeren vanuit de repository-root of scripts-map:

    python3 scripts/test_analyze_diag.py

Elke test schrijft naar een tijdelijke map, dus er blijven geen
report_summary.md / triage_result.json in de repository achter.
"""

import base64
import contextlib
import io
import json
import os
import sys
import tempfile
import unittest
import zlib

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import analyze_diag  # noqa: E402

DIAG = {
    "versie": "0.9.183",
    "driver": "GoodWe ET",
    "actie": "discharge",
    "battery_eta": 42.5,
    "2r2c_status": {"learning_hours": 51.2, "min_learning_hours": 48},
    "warnings": ["Anti-pendel houdtijd actief"],
    "hardware_test_audit": {
        "duur_s": 25.0, "max_duur_s": 120.0, "min_duur_s": 20.0,
        "eindoordeel": "geslaagd",
        "teken_en_plausibiliteit": {
            "invert_battery_sign": False, "invert_grid_sign": False,
            "p1_accu_consistent": True, "ramp_w_per_s": 120.0,
        },
        "stappen": [
            {"nummer": 2, "naam": "laadpuls", "commando_w": 800,
             "battery_w_na": 250.0, "net_w_na": -250.0, "latency_s": 1.0,
             "code": "geslaagd"},
        ],
    },
}


def b64(data):
    raw = zlib.compress(json.dumps(data, ensure_ascii=False).encode("utf-8"))
    return base64.b64encode(raw).decode("ascii")


def audit_text(audit):
    teken = audit["teken_en_plausibiliteit"]
    lines = [
        "=== 1B. HARDWARE-TEST AUDIT ===",
        "Duur           : %s s (max %s s)" % (audit.get("duur_s"), audit.get("max_duur_s")),
        "Eindoordeel    : %s" % audit.get("eindoordeel"),
        "invert_battery_sign=%s" % teken.get("invert_battery_sign"),
        "invert_grid_sign=%s" % teken.get("invert_grid_sign"),
    ]
    for stap in audit.get("stappen", []):
        lines.append(
            "  - %(nummer)s %(naam)s: commando=%(commando_w)s W | "
            "battery_w_na=%(battery_w_na)s W | net_w_na=%(net_w_na)s W | "
            "latency=%(latency_s)s s | code=%(code)s" % stap
        )
    return "\n".join(lines)


def full_report(data):
    return "\n".join([
        "=== ARVIS DIAGNOSE RAPPORT ===",
        "Versie         : %s" % data.get("versie"),
        audit_text(data.get("hardware_test_audit") or {}),
        "=== 2. ECONOMISCHE MPC-AUDIT ===",
        "=== ARVIS_DIAG_B64_START ===",
        b64(data),
        "=== ARVIS_DIAG_B64_END ===",
    ])


class AnalyzeDiagTests(unittest.TestCase):

    def run_analysis(self, text):
        with tempfile.TemporaryDirectory() as tmp:
            previous = os.getcwd()
            os.chdir(tmp)
            try:
                with contextlib.redirect_stdout(io.StringIO()):
                    analyze_diag.main(["analyze_diag.py", text])
                with open("triage_result.json", encoding="utf-8") as fh:
                    result = json.load(fh)
                with open("report_summary.md", encoding="utf-8") as fh:
                    summary = fh.read()
            finally:
                os.chdir(previous)
        return result, summary

    def variant(self, **changes):
        data = json.loads(json.dumps(DIAG))
        for key, value in changes.items():
            if key == "hardware":
                data["hardware_test_audit"].update(value)
            else:
                data[key] = value
        return data

    def test_volledig_diagnosebestand(self):
        result, summary = self.run_analysis(full_report(DIAG))
        self.assertTrue(result["valid"])
        self.assertEqual(result["source"], "diagnose")
        self.assertIn("rapport-compleet", result["labels"])
        self.assertIn("valid=true", summary)

    def test_diag_json_met_b64_sleutel(self):
        result, _ = self.run_analysis(json.dumps({"ARVIS_DIAG_B64": b64(DIAG)}))
        self.assertTrue(result["valid"])
        self.assertEqual(result["source"], "json")

    def test_los_hardware_testrapport(self):
        result, summary = self.run_analysis(audit_text(DIAG["hardware_test_audit"]))
        self.assertTrue(result["valid"])
        self.assertEqual(result["source"], "hardware")
        self.assertIn("Hardware-test (1B)", summary)

    def test_hardware_zonder_kanaal_is_onvolledig(self):
        result, _ = self.run_analysis(
            "1B. HARDWARE-TEST AUDIT\nStatus: geblokkeerd_geen_kanaal\n")
        self.assertTrue(result["valid"])
        self.assertIn("HW_TEST_ONVOLLEDIG", result["labels"])

    def test_hardware_latency_boven_30s(self):
        audit = json.loads(json.dumps(DIAG["hardware_test_audit"]))
        audit["stappen"][0]["latency_s"] = 42.5
        result, _ = self.run_analysis(audit_text(audit))
        self.assertIn("HW_TEST_ONVOLLEDIG", result["labels"])

    def test_hardware_latency_precies_30s_is_ok(self):
        audit = json.loads(json.dumps(DIAG["hardware_test_audit"]))
        audit["stappen"][0]["latency_s"] = 30
        result, _ = self.run_analysis(audit_text(audit))
        self.assertNotIn("HW_TEST_ONVOLLEDIG", result["labels"])

    def test_hardware_omgekeerd_teken(self):
        audit = json.loads(json.dumps(DIAG["hardware_test_audit"]))
        audit["teken_en_plausibiliteit"]["invert_grid_sign"] = True
        result, _ = self.run_analysis(audit_text(audit))
        self.assertIn("HW_TEST_ONVOLLEDIG", result["labels"])

    def test_dispatch_teken_mismatch(self):
        data = self.variant(dispatch={"doelvermogen_w": 1500, "gemeten_vermogen_w": -1200})
        result, _ = self.run_analysis(full_report(data))
        self.assertIn("DISPATCH_SIGN_MISMATCH", result["labels"])

    def test_ha_restart_transient(self):
        data = self.variant(warnings=["502 Bad Gateway tijdens herstart", "Broken pipe"])
        result, _ = self.run_analysis(full_report(data))
        self.assertIn("HA_RESTART_TRANSIENT", result["labels"])

    def test_ct_fase_balans(self):
        data = self.variant(p1={"l1_w": 1200, "l2_w": -300, "l3_w": -250, "totaal_w": 650})
        result, _ = self.run_analysis(full_report(data))
        self.assertIn("CT_FASE_BALANS_INFO", result["labels"])
        self.assertNotIn("ct-waarschuwing", result["labels"])

    def test_shadow_mode(self):
        data = self.variant(shadow_mode=True, dagen_geleerd=3)
        result, _ = self.run_analysis(full_report(data) + "\nWaarom stuurt ARVIS nog niet?")
        self.assertIn("SHADOW_MODE_ACTIEF", result["labels"])

    def test_founder_tester_bereik(self):
        for founder in ("FOUNDER-0001", "FOUNDER-0007", "FOUNDER-0010"):
            result, _ = self.run_analysis(full_report(DIAG) + "\n" + founder)
            self.assertIn("FOUNDER_TESTER", result["labels"], founder)
        result, _ = self.run_analysis(full_report(DIAG) + "\nFOUNDER-0011")
        self.assertNotIn("FOUNDER_TESTER", result["labels"])

    def test_ontbrekend_rapport(self):
        result, summary = self.run_analysis("Kort bericht zonder rapport")
        self.assertFalse(result["valid"])
        self.assertIn("rapport-incompleet", result["labels"])
        self.assertIn("valid=false", summary)

    def test_unavailable_sensor_geeft_setup_label_en_uitleg(self):
        result, summary = self.run_analysis(
            "Mijn P1: sensor.p1_meter_stroom is unavailable\n" + full_report(DIAG))
        self.assertIn("hardware-setup", result["labels"])
        self.assertIn("Discussions", summary)

    def test_niet_unavailable_is_geen_blokkade(self):
        result, _ = self.run_analysis(
            "Alle entiteiten zijn niet unavailable.\n" + full_report(DIAG))
        self.assertNotIn("hardware-setup", result["labels"])

    def test_onleesbaar_b64_blok(self):
        result, summary = self.run_analysis(
            "=== ARVIS_DIAG_B64_START ===\n!!!!\n=== ARVIS_DIAG_B64_END ===")
        self.assertFalse(result["valid"])
        self.assertIn("niet leesbaar", summary)

    # --- v0.9.204-statusblokken -------------------------------------------

    def v09204(self):
        data = json.loads(json.dumps(DIAG))
        data.update({
            "versie": "0.9.204",
            "pendel": {
                "aantal": 11, "drempel": 10, "venster_s": 3600,
                "vergrendeld": False, "gedetecteerd": 1,
                "laatste_modus": "discharge",
            },
            "twin_stagnatie": {
                "uren": 168.0, "pct": 79.0, "vergrendeld": True,
                "venster_uren": 168, "drempel_pct": 80.0, "checks": 12,
            },
            "eta_wacht": {
                "geslaagd": True, "drempel_delta": 0.05, "vergrendeld": True,
                "metingen": 8, "laatste_eta": 0.91, "laatste_ingreep_ts": None,
                "span_uren": 72.5, "delta": 0.001,
            },
            "dispatch_status": {
                "bms_guard": {
                    "actief": True, "gevraagd_w": -2400, "bms_limiet_w": -1800,
                    "reden": "BMS-ontlaadlimiet", "laatste_cap_ts": None,
                    "leeftijd_s": 12.5,
                },
            },
            "koude_status": {
                "battery_temp_c": 77.0, "temp_eenheid_bron": "°f",
            },
            "netlimiet_per_fase_w": 5750.0,
            "netlimiet_totaal_w": 17250.0,
            "aantal_fasen": 3,
            "besparing_counterfactual_eur": 12.345,
        })
        return data

    def test_v09204_statusblokken_uit_json(self):
        result, summary = self.run_analysis(full_report(self.v09204()))
        self.assertTrue(result["valid"])
        for label in ("PENDEL_WACHT_INGEGREPEN", "TWIN_WACHT_VERGRENDELD",
                      "ETA_WACHT_VERGRENDELD", "BMS_GUARD_ACTIEF"):
            self.assertIn(label, result["labels"], label)
        self.assertIn("Zelf-genezende PendelWacht greep veilig in", summary)
        self.assertIn("Twin-wacht", summary)
        self.assertIn("Eta-wacht", summary)
        self.assertIn("3-fase", summary)
        self.assertIn("5750", summary)
        self.assertIn("EUR 12.35", summary)

    def test_v09204_statusblokken_uit_leesbare_2b(self):
        tekst = "\n".join([
            "=== 2B. 2R2C-TWIN, ANTI-PENDEL & DIEPE STATUS ===",
            'Pendel-wacht  : {"aantal": 11, "gedetecteerd": 2, "vergrendeld": false, "laatste_modus": "charge"}',
            'Twin-wacht    : {"pct": 81.5, "uren": 170.0, "vergrendeld": false}',
            'Eta-wacht     : {"laatste_eta": 0.9, "span_uren": 74.0, "vergrendeld": false}',
            "Land & Limiet  : NL (bron=p1) | totaal=17250.0W | fase=5750.0W | 3-fase",
            "Batterij-temp  : 25.0 C | temp-bron: °f",
            "=== ARVIS_DIAG_B64_START ===",
            b64(DIAG),
            "=== ARVIS_DIAG_B64_END ===",
        ])
        result, summary = self.run_analysis(tekst)
        self.assertIn("PENDEL_WACHT_INGEGREPEN", result["labels"])
        self.assertIn("Pendel-wacht", summary)
        self.assertIn("170", summary)
        self.assertIn("74", summary)

    def test_geblokkeerd_soc_is_veilige_voorzorg(self):
        audit = json.loads(json.dumps(DIAG["hardware_test_audit"]))
        audit["eindoordeel"] = "geblokkeerd"
        audit["status"] = "geblokkeerd"
        audit["stappen"][0]["code"] = "geblokkeerd_soc"
        result, summary = self.run_analysis(audit_text(audit))
        self.assertIn("HW_TEST_SOC_OVERGESLAGEN", result["labels"])
        self.assertNotIn("HW_TEST_ONVOLLEDIG", result["labels"])
        self.assertIn("geen hardwarefout", summary)
        self.assertIn("30%", summary)

    def test_geblokkeerd_soc_met_timeout_blijft_echte_fout(self):
        audit = json.loads(json.dumps(DIAG["hardware_test_audit"]))
        audit["stappen"][0]["code"] = "geblokkeerd_soc"
        audit["stappen"].append({
            "nummer": 3, "naam": "ontlaadpuls", "commando_w": -800,
            "battery_w_na": -250.0, "net_w_na": 250.0, "latency_s": 2.0,
            "code": "timeout",
        })
        result, _ = self.run_analysis(audit_text(audit))
        self.assertIn("HW_TEST_ONVOLLEDIG", result["labels"])

    def test_mismatch_en_error_code_zijn_echte_fouten(self):
        for fout in ("mismatch", "timeout"):
            audit = json.loads(json.dumps(DIAG["hardware_test_audit"]))
            audit["stappen"][0]["code"] = fout
            result, _ = self.run_analysis(audit_text(audit))
            self.assertIn("HW_TEST_ONVOLLEDIG", result["labels"], fout)
        result, _ = self.run_analysis(
            "1B. HARDWARE-TEST AUDIT\nerror_code=7\n")
        self.assertIn("HW_TEST_ONVOLLEDIG", result["labels"])
        result, _ = self.run_analysis(
            "1B. HARDWARE-TEST AUDIT\nerror_code=0\n")
        self.assertNotIn("HW_TEST_ONVOLLEDIG", result["labels"])

    def test_nachtelijke_backup_timeout_is_onschuldig(self):
        log = "\n".join([
            "=== 4. LAATSTE LOGREGELS ===",
            "2026-12-23 04:00:01 ERROR TimeoutError: call timed out",
            "2026-12-23 04:00:05 WARNING websocket: Connection timed out",
            "Gezondheid: pauze=False | mismatch=False",
        ])
        result, summary = self.run_analysis(log + "\n" + full_report(DIAG))
        self.assertIn("HA_TIMEOUT_TRANSIENT", result["labels"])
        self.assertIn("automatisch", summary)

    def test_timeout_met_mismatch_is_niet_onschuldig(self):
        log = "\n".join([
            "=== 4. LAATSTE LOGREGELS ===",
            "2026-12-23 04:00:01 ERROR TimeoutError: call timed out",
            "Gezondheid: pauze=False | mismatch=True",
        ])
        result, _ = self.run_analysis(log + "\n" + full_report(DIAG))
        self.assertNotIn("HA_TIMEOUT_TRANSIENT", result["labels"])

    def test_temp_fahrenheit_wordt_eenmalig_omgerekend(self):
        blocks = analyze_diag.collect_status_blocks(
            None, "Batterij-temp : 77.0 °F | temp-bron: °f")
        self.assertEqual(blocks["temp"]["waarde_c"], 25.0)
        self.assertTrue(blocks["temp"]["omgerekend"])

    def test_temp_eenheid_bron_fahrenheit_niet_dubbel(self):
        blocks = analyze_diag.collect_status_blocks(
            {"battery_temp_c": 25.0, "temp_eenheid_bron": "°f"}, "")
        self.assertEqual(blocks["temp"]["waarde_c"], 25.0)
        self.assertFalse(blocks["temp"]["omgerekend"])
        self.assertEqual(blocks["temp"]["bron"], "°f")

    def test_founder_0000_en_zonder_streepje(self):
        result, _ = self.run_analysis(full_report(DIAG) + "\nFOUNDER-0000")
        self.assertIn("FOUNDER_OPRICHTER", result["labels"])
        result, _ = self.run_analysis(full_report(DIAG) + "\nFOUNDER0010")
        self.assertIn("FOUNDER_TESTER", result["labels"])
        result, _ = self.run_analysis(full_report(DIAG) + "\nFOUNDER0011")
        self.assertNotIn("FOUNDER_TESTER", result["labels"])
        self.assertNotIn("FOUNDER_OPRICHTER", result["labels"])


if __name__ == "__main__":
    unittest.main(verbosity=2)
