#!/usr/bin/env python3
"""Lokale tests voor scripts/analyze_diag.py (alleen standaardbibliotheek).

Uitvoeren vanuit de repository-root of scripts-map:

    python3 scripts/test_analyze_diag.py

Elke test schrijft naar een tijdelijke map, dus er blijven geen
report_summary.md / triage_result.json in de repository achter.
"""

import ast
import base64
import contextlib
import io
import json
import os
import re
import shutil
import subprocess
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

    def test_markdown_escaping_van_dynamische_waarden(self):
        data = self.variant(versie="0.9.204 | @admin <b>x</b>")
        result, summary = self.run_analysis(full_report(data))
        self.assertTrue(result["valid"])
        self.assertIn("0.9.204 \\| @\u200badmin &lt;b&gt;x&lt;/b&gt;", summary)

    def test_gezondheidsregel_met_pipe_verbreekt_tabel_niet(self):
        data = self.variant(health="pauze=False | mismatch=False")
        _, summary = self.run_analysis(full_report(data))
        self.assertIn("pauze=False \\| mismatch=False", summary)

    def test_sensor_id_wordt_niet_als_meetwaarde_getoond(self):
        data = self.variant(
            battery_temp="sensor.huis_goodwe_battery_temperature",
            koude_status={"battery_temp_c": 13.8},
        )
        result, summary = self.run_analysis(full_report(data))
        self.assertTrue(result["valid"])
        self.assertNotIn("sensor.huis_goodwe_battery_temperature", summary)
        self.assertIn("13.8", summary)

    def test_snapshot_gaat_voor_op_losse_waarden(self):
        data = self.variant(snapshot={"soc_pct": 42.0}, soc="99")
        _, summary = self.run_analysis(full_report(data))
        self.assertIn("| SoC | 42.0 |", summary)
        self.assertNotIn("| SoC | 99 |", summary)

    def test_decompressie_limiet_tegen_zipbom(self):
        big = {"x": "A" * (analyze_diag.MAX_DECOMPRESSED_BYTES + 1024)}
        result, summary = self.run_analysis(
            "=== ARVIS_DIAG_B64_START ===\n" + b64(big) + "\n=== ARVIS_DIAG_B64_END ===")
        self.assertFalse(result["valid"])
        self.assertIn("te groot", summary)

    def test_ct_omgekeerd_label_bij_verdachte_balans(self):
        data = self.variant(
            ct_status="implausibel",
            p1={"l1_w": 1200, "l2_w": 800, "l3_w": -1323, "totaal_w": 5000},
        )
        result, _ = self.run_analysis(full_report(data))
        self.assertIn("CT_OMGEKEERD", result["labels"])
        self.assertNotIn("CT_FASE_BALANS_INFO", result["labels"])

    def test_support_template_herkenning(self):
        template = "\n".join([
            "### Categorie", "Hardware-test / Omvormer-koppeling",
            "### Founding Tester (Tweakers)", "Geen / niet van toepassing",
            "### Wat gebeurt er en wat verwachtte je?", "Accu laadt niet",
            "### ARVIS Diagnose- of hardware-testrapport", "…",
            "### Pre-flight (verplicht)", "- [x] aangevinkt",
        ])
        self.assertTrue(analyze_diag.is_support_template(template))
        self.assertFalse(analyze_diag.is_support_template("Kort bericht zonder rapport"))
        self.assertFalse(analyze_diag.is_support_template("### Categorie\nx"))

    def test_alle_uitgegeven_labels_zijn_beheerd(self):
        self.assertTrue(python_label_constants() <= analyze_diag.MANAGED_LABELS)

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

    def test_een_negatieve_fase_met_kloppend_totaal_is_informatief(self):
        data = self.variant(p1={"l1_w": 1200, "l2_w": 800, "l3_w": -1323, "totaal_w": 677})
        result, _ = self.run_analysis(full_report(data))
        self.assertIn("CT_FASE_BALANS_INFO", result["labels"])
        for foutlabel in ("ct-waarschuwing", "DISPATCH_SIGN_MISMATCH", "dispatch-mismatch"):
            self.assertNotIn(foutlabel, result["labels"])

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

    # --- v0.9.205: red-team fixes -----------------------------------------

    def test_contract_status_en_mismatch_false_geven_geen_ct_waarschuwing(self):
        data = self.variant(
            contract_status={"contract_type": "dynamisch"},
            dispatch_status={"mismatch": False, "afwijking_w": 0.0,
                             "opeenvolgend": 0},
        )
        result, _ = self.run_analysis(full_report(data))
        self.assertNotIn("CT_OMGEKEERD", result["labels"])

    def test_echte_ct_warning_blijft_werken(self):
        tekst = ("pv=0 W en accu in standby, maar de net-fasevermogens "
                 "hebben tegengestelde tekens (L1 500 W, L2 -300 W); "
                 "controleer CT/p1-meting")
        result, _ = self.run_analysis(full_report(DIAG) + "\n" + tekst)
        self.assertIn("CT_OMGEKEERD", result["labels"])

    def test_ct_mismatch_true_waarschuwt_wel(self):
        data = self.variant(ct_mismatch=True)
        result, _ = self.run_analysis(full_report(data))
        self.assertIn("CT_OMGEKEERD", result["labels"])

    def test_ct_context_regex_negeert_contract_status(self):
        self.assertIsNone(
            analyze_diag.CT_CONTEXT_RE.search('"contract_status": {}'))
        self.assertIsNotNone(
            analyze_diag.CT_CONTEXT_RE.search("controleer CT/p1-meting"))

    def _audit_met(self, **velden):
        audit = json.loads(json.dumps(DIAG["hardware_test_audit"]))
        audit.update(velden)
        return audit

    def test_geblokkeerd_soc_korte_duur_is_veilige_voorzorg(self):
        audit = self._audit_met(
            duur_s=0.6, min_duur_s=20.0, max_duur_s=120.0,
            eindoordeel="mislukt", status="geblokkeerd_veiligheid")
        audit["stappen"] = [{
            "nummer": 1, "naam": "nulmeting", "duur_s": 0.0,
            "commando_w": 0.0, "battery_w_na": None, "net_w_na": None,
            "latency_s": 0.0,
            "code": "geblokkeerd_soc", "richting_ok": False}]
        result, summary = self.run_analysis(full_report(
            {"versie": "0.9.204", "hardware_test_audit": audit}))
        self.assertIn("HW_TEST_SOC_OVERGESLAGEN", result["labels"])
        self.assertNotIn("HW_TEST_ONVOLLEDIG", result["labels"])
        hw = analyze_diag.collect_hardware(
            {"hardware_test_audit": audit}, "")
        self.assertTrue(hw["blocked_soc"])
        self.assertFalse(analyze_diag.hardware_incomplete(hw))
        self.assertIn("geen hardwarefout", summary)

    def test_korte_duur_zonder_blokkade_blijft_onvolledig(self):
        audit = self._audit_met(
            duur_s=0.6, min_duur_s=20.0, max_duur_s=120.0,
            eindoordeel="geslaagd", status="geslaagd")
        audit["stappen"] = [{
            "nummer": 1, "naam": "nulmeting", "duur_s": 0.6,
            "commando_w": 0.0, "battery_w_na": 0.0, "net_w_na": 0.0,
            "latency_s": 0.6,
            "code": "geslaagd", "richting_ok": True}]
        result, _ = self.run_analysis(full_report(
            {"versie": "0.9.204", "hardware_test_audit": audit}))
        self.assertIn("HW_TEST_ONVOLLEDIG", result["labels"])


# ---------- pariteit: Python-triage, webapp en support-prompt ----------

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
INDEX_HTML = os.path.join(REPO_ROOT, "docs", "index.html")
SUPPORT_PROMPT_MD = os.path.join(REPO_ROOT, "SUPPORT_BOT_PROMPT.md")


def read_file(path):
    with open(path, encoding="utf-8") as fh:
        return fh.read()


def embedded_prompt(html):
    """De ingebouwde kopie van SUPPORT_BOT_PROMPT.md in docs/index.html."""
    match = re.search(
        r'<script type="text/plain" id="supportBotPrompt">(.*?)</script>', html, re.S)
    return match.group(1) if match else None


def js_script_blocks(html):
    """Alle inline JavaScript-blokken (dus zonder type="text/plain" e.d.)."""
    blocks = []
    for attrs, body in re.findall(r"<script\b([^>]*)>(.*?)</script>", html, re.S):
        if "type=" in attrs and not re.search(
                r'type=["\']?(?:text/javascript|module|application/javascript)', attrs):
            continue
        blocks.append(body)
    return blocks


def extract_js_function(source, name, next_name):
    """Knip één JS-functie uit de bron tussen twee opeenvolgende functies."""
    start = source.find("function %s(" % name)
    end = source.find("function %s(" % next_name, start + 1)
    if start < 0 or end < 0:
        raise AssertionError("kon functie %s niet uit docs/index.html halen" % name)
    snippet = source[start:end].rstrip()
    assert snippet.endswith("}"), "onvolledige functie-extractie voor %s" % name
    return snippet


def js_string_array(source, variable):
    match = re.search(r"var\s+%s\s*=\s*\[(.*?)\];" % re.escape(variable), source, re.S)
    if not match:
        raise AssertionError("JS-array %s niet gevonden in docs/index.html" % variable)
    return re.findall(r'"([^"]+)"', match.group(1))


def python_label_constants():
    """Alle vaste labels die analyze_diag.py kan uitgeven, via AST (geen tekstgok)."""
    tree = ast.parse(read_file(analyze_diag.__file__))
    labels = set()
    for node in ast.walk(tree):
        if (isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute)
                and node.func.attr == "append"
                and isinstance(node.func.value, ast.Name)
                and node.func.value.id == "labels"
                and node.args and isinstance(node.args[0], ast.Constant)
                and isinstance(node.args[0].value, str)):
            labels.add(node.args[0].value)
        if (isinstance(node, ast.Assign)
                and any(isinstance(target, ast.Name) and target.id == "LABEL_MEANINGS"
                        for target in node.targets)
                and isinstance(node.value, ast.Dict)):
            labels.update(
                key.value for key in node.value.keys
                if isinstance(key, ast.Constant) and isinstance(key.value, str))
    return labels


def run_node(script, *args):
    result = subprocess.run(
        ["node", script] + list(args), capture_output=True, text=True, timeout=60)
    if result.returncode != 0:
        raise AssertionError("node faalde: %s" % result.stderr.strip())
    return result.stdout


class PariteitTriageWebappTests(unittest.TestCase):
    """Bewaakt dat de Python-triage en de webapp niet stil uit elkaar lopen."""

    @classmethod
    def setUpClass(cls):
        cls.html = read_file(INDEX_HTML)
        cls.python_source = read_file(analyze_diag.__file__)

    def test_alle_vaste_hoofdletterlabels_bestaan_in_webapp(self):
        labels = {label for label in python_label_constants()
                  if label == label.upper() and "_" in label}
        # Sanity: de AST-ontleding moet echt labels vinden.
        self.assertIn("HW_TEST_ONVOLLEDIG", labels)
        missing = sorted(label for label in labels if label not in self.html)
        self.assertEqual(missing, [], "labels ontbreken in docs/index.html: %s" % missing)

    def test_hardware_test_codes_zijn_gelijk_in_python_en_js(self):
        self.assertEqual(set(js_string_array(self.html, "safe")),
                         set(analyze_diag.SAFE_HW_CODES))
        self.assertEqual(set(js_string_array(self.html, "bad")),
                         set(analyze_diag.BAD_HW_CODES))

    def test_kerndrempels_zijn_gelijk_in_python_en_js(self):
        pairs = (
            ("latency_max_s", r'latency_max_s"\]\s*>\s*(\d+)', r"latency_max_s\s*>\s*(\d+)"),
            ("eta", r"\beta\s*<\s*(\d+)", r"etaNum\s*<\s*(\d+)"),
            ("twin", r"\btwin\s*<\s*(\d+)", r"twinNum\s*<\s*(\d+)"),
        )
        for name, py_pattern, js_pattern in pairs:
            py_values = set(re.findall(py_pattern, self.python_source))
            js_values = set(re.findall(js_pattern, self.html))
            self.assertTrue(py_values, "drempel %s niet gevonden in analyze_diag.py" % name)
            self.assertTrue(js_values, "drempel %s niet gevonden in docs/index.html" % name)
            self.assertEqual(py_values, js_values, "drempel %s wijkt af" % name)

    def test_ct_label_pariteit_python_js_en_prompt(self):
        self.assertIn("CT_OMGEKEERD", self.python_source)
        self.assertIn('"CT_OMGEKEERD"', self.html)
        self.assertIn("CT_OMGEKEERD", read_file(SUPPORT_PROMPT_MD))
        self.assertNotIn("CT-WAARSCHUWING", self.html)

    @unittest.skipUnless(shutil.which("node"), "node is niet beschikbaar")
    def test_is_sensor_id_pariteit_python_en_js(self):
        function_source = extract_js_function(self.html, "isSensorId", "scalarOrText")
        runner = function_source + "\n" + (
            "const cases = JSON.parse(require('fs').readFileSync(process.argv[2], 'utf8'));\n"
            "process.stdout.write(JSON.stringify(cases.map(isSensorId)));\n"
        )
        cases = [
            "sensor.foo", "binary_sensor.bar", "number.x", "input_boolean.y",
            "climate.thermostat", "switch.plug", "FOUNDER-0001", "13.8", "", None,
        ]
        with tempfile.TemporaryDirectory() as tmp:
            runner_path = os.path.join(tmp, "sensor_runner.js")
            cases_path = os.path.join(tmp, "cases.json")
            with open(runner_path, "w", encoding="utf-8") as fh:
                fh.write(runner)
            with open(cases_path, "w", encoding="utf-8") as fh:
                json.dump(cases, fh)
            output = json.loads(run_node(runner_path, cases_path))
        self.assertEqual(output, [analyze_diag.is_sensor_id(case) for case in cases])


class PromptPariteitTests(unittest.TestCase):
    """Bewaakt dat de ingebouwde support-prompt gelijk blijft aan het .md-bestand."""

    KERNPATRONEN = (
        "502 Bad Gateway",
        "Broken pipe",
        "HW_TEST_ONVOLLEDIG",
        "CT_FASE_BALANS_INFO",
        "SHADOW_MODE_ACTIEF",
        "CT-plausibiliteit",
        "Home Assistant YAML-automations",
        "meterkast",
        "maximaal 2 concrete vervolgstappen",
        "Nederlands, Engels",
    )

    @classmethod
    def setUpClass(cls):
        cls.html = read_file(INDEX_HTML)
        cls.markdown = read_file(SUPPORT_PROMPT_MD)
        cls.embedded = embedded_prompt(cls.html) or ""

    def test_ingebouwde_prompt_is_gelijk_aan_support_bot_prompt_md(self):
        self.assertTrue(self.embedded, "supportBotPrompt-blok ontbreekt in docs/index.html")
        self.assertEqual(
            " ".join(self.markdown.split()), " ".join(self.embedded.split()),
            "docs/index.html bevat een verouderde kopie van SUPPORT_BOT_PROMPT.md")

    def test_kerninstructies_zitten_in_beide_prompts(self):
        for pattern in self.KERNPATRONEN:
            self.assertIn(pattern, self.markdown, "ontbreekt in SUPPORT_BOT_PROMPT.md: %s" % pattern)
            self.assertIn(pattern, self.embedded, "ontbreekt in docs/index.html: %s" % pattern)

    def test_verouderde_thermal_twin_uitleg_komt_niet_meer_voor(self):
        verouderd = "het model dat voorspelt hoe warm of koud de accu wordt"
        self.assertNotIn(verouderd, self.markdown, "SUPPORT_BOT_PROMPT.md bevat nog de oude thermal-twin-uitleg")
        self.assertNotIn(verouderd, self.embedded, "docs/index.html bevat nog de oude thermal-twin-uitleg")

    def test_thermal_twin_uitleg_en_opstart_snapshot_zijn_bijgewerkt(self):
        for pattern in (
            "het zelflerende warmtemodel (2R2C) dat berekent hoe snel uw woning afkoelt en opwarmt",
            "niet naar de oude opstartwaarden onder `ontdekking.entities_waarden`",
        ):
            self.assertIn(pattern, self.markdown, "ontbreekt in SUPPORT_BOT_PROMPT.md: %s" % pattern)
            self.assertIn(pattern, self.embedded, "ontbreekt in docs/index.html: %s" % pattern)

    def test_ct_uitleg_1_fase_omvormer_op_3_fase(self):
        for pattern in (
            "1-fase omvormer",
            "CT_FASE_BALANS_INFO",
            "`huisverbruik - PV - accu-ontlading`",
            "CT_OMGEKEERD",
            "geen meterkastwaarschuwing",
        ):
            self.assertIn(pattern, self.markdown, "ontbreekt in SUPPORT_BOT_PROMPT.md: %s" % pattern)
            self.assertIn(pattern, self.embedded, "ontbreekt in docs/index.html: %s" % pattern)


@unittest.skipUnless(shutil.which("node"), "node is niet beschikbaar")
class WebappJavaScriptTests(unittest.TestCase):
    """JS-syntax en gedrag van de client-side privacy-sanitizer."""

    @classmethod
    def setUpClass(cls):
        cls.html = read_file(INDEX_HTML)

    def test_inline_scriptblokken_zijn_geldige_javascript(self):
        blocks = js_script_blocks(self.html)
        self.assertGreaterEqual(len(blocks), 1)
        with tempfile.TemporaryDirectory() as tmp:
            for index, block in enumerate(blocks):
                path = os.path.join(tmp, "script_%d.js" % index)
                with open(path, "w", encoding="utf-8") as fh:
                    fh.write(block)
                result = subprocess.run(
                    ["node", "--check", path], capture_output=True, text=True, timeout=60)
                self.assertEqual(
                    result.returncode, 0,
                    "node --check faalde voor scriptblok %d: %s" % (index, result.stderr))

    def test_privacy_sanitizer_maskeert_en_behoudt(self):
        cases = {
            "email": "Mail naar jan.jansen@example.nl voor support.",
            "api_token": "api_key: abcdef1234567890XYZ",
            "jwt": "eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiIxMjM0NTY3ODkwIn0.abcdefghijklmnop",
            "gps": "locatie: 51.9244, 4.4777",
            "ip_10": "server op 10.0.0.5",
            "ip_172": "gateway 172.16.3.4",
            "ip_192": "HA draait op http://192.168.1.50:8123",
            "ip_localhost": "http://127.0.0.1:8123",
            "mac": "interface aa:bb:cc:dd:ee:ff up",
            "ipv6_compressed": "link-local fe80::1",
            "ipv6_full": "addr 2001:db8:85a3:0:0:8a2e:370:7334",
            "tijdbereik": "Van 16:45-22:15 gepland",
            "kloktijd": "om 12:30:45 klaar",
            "private_key": "-----BEGIN PRIVATE KEY-----\nMC4CAQAwBQYDK2VwBCIEIabcdef\n-----END PRIVATE KEY-----",
        }
        for number in range(11):
            for founder in ("FOUNDER-%04d" % number, "FOUNDER%04d" % number):
                cases["founder_" + founder] = "Founder-ID: %s" % founder

        function_source = extract_js_function(self.html, "sanitizeText", "fallbackCopy")
        runner = function_source + "\n" + (
            "const fs = require('fs');\n"
            "const cases = JSON.parse(fs.readFileSync(process.argv[2], 'utf8'));\n"
            "const out = {};\n"
            "for (const key of Object.keys(cases)) out[key] = sanitizeText(cases[key]).text;\n"
            "process.stdout.write(JSON.stringify(out));\n"
        )
        with tempfile.TemporaryDirectory() as tmp:
            runner_path = os.path.join(tmp, "sanitizer_runner.js")
            cases_path = os.path.join(tmp, "cases.json")
            with open(runner_path, "w", encoding="utf-8") as fh:
                fh.write(runner)
            with open(cases_path, "w", encoding="utf-8") as fh:
                json.dump(cases, fh, ensure_ascii=False)
            output = json.loads(run_node(runner_path, cases_path))

        self.assertIn("[E-MAIL GEMASKEERD]", output["email"])
        self.assertNotIn("jan.jansen@example.nl", output["email"])
        self.assertIn("[GEMASKEERD]", output["api_token"])
        self.assertNotIn("abcdef1234567890XYZ", output["api_token"])
        self.assertIn("[JWT GEMASKEERD]", output["jwt"])
        self.assertIn("[GPS GEMASKEERD]", output["gps"])
        self.assertIn("[ED25519-SLEUTEL GEMASKEERD]", output["private_key"])
        for key in ("ip_10", "ip_172", "ip_192", "ip_localhost"):
            self.assertIn("[INTERN IP GEMASKEERD]", output[key], key)
        self.assertIn("[MAC GEMASKEERD]", output["mac"])
        self.assertIn("[IPv6 GEMASKEERD]", output["ipv6_compressed"])
        self.assertIn("[IPv6 GEMASKEERD]", output["ipv6_full"])
        self.assertEqual(output["tijdbereik"], "Van 16:45-22:15 gepland")
        self.assertEqual(output["kloktijd"], "om 12:30:45 klaar")
        for number in range(11):
            for founder in ("FOUNDER-%04d" % number, "FOUNDER%04d" % number):
                self.assertEqual(output["founder_" + founder], "Founder-ID: %s" % founder)

    def test_sanitize_report_laat_b64_intact_en_maskeert_leesbare_delen(self):
        payload = b64(DIAG)
        text = ("ARVIS DIAGNOSE RAPPORT\nmail jan.jansen@example.nl\n"
                "=== ARVIS_DIAG_B64_START ===\n" + payload +
                "\n=== ARVIS_DIAG_B64_END ===\neinde")
        functions = "\n".join([
            extract_js_function(self.html, "sanitizeText", "sanitizeReport"),
            extract_js_function(self.html, "sanitizeReport", "fallbackCopy"),
        ])
        runner = functions + "\n" + (
            "const fs = require('fs');\n"
            "const text = fs.readFileSync(process.argv[2], 'utf8');\n"
            "process.stdout.write(JSON.stringify(sanitizeReport(text)));\n"
        )
        with tempfile.TemporaryDirectory() as tmp:
            runner_path = os.path.join(tmp, "report_runner.js")
            text_path = os.path.join(tmp, "report.txt")
            with open(runner_path, "w", encoding="utf-8") as fh:
                fh.write(runner)
            with open(text_path, "w", encoding="utf-8") as fh:
                fh.write(text)
            output = json.loads(run_node(runner_path, text_path))
        self.assertIn(payload, output["text"])
        self.assertNotIn("jan.jansen@example.nl", output["text"])
        self.assertIn("[E-MAIL GEMASKEERD]", output["text"])
        self.assertEqual(output["total"], 1)

    def test_ct_fase_balans_logica_is_informatief_bij_1_negatieve_fase(self):
        functions = "\n".join(
            extract_js_function(self.html, name, next_name)
            for name, next_name in (
                ("firstNumber", "escapeHtml"),
                ("walkObjects", "signMismatch"),
                ("phaseValues", "mixedSign"),
                ("mixedSign", "sumMatchesTotal"),
                ("sumMatchesTotal", "totalNumber"),
                ("totalNumber", "ctPhaseBalance"),
                ("ctPhaseBalance", "shadowModeActive"),
            ))
        runner = (
            'var reportEl = { value: "" };\n' + functions + "\n" +
            "const cases = JSON.parse(require('fs').readFileSync(process.argv[2], 'utf8'));\n"
            "const out = {};\n"
            "for (const key of Object.keys(cases)) out[key] = ctPhaseBalance(cases[key], '');\n"
            "process.stdout.write(JSON.stringify(out));\n"
        )
        cases = {
            "kloppend": {"p1": {"l1_w": 1200, "l2_w": 800, "l3_w": -1323, "totaal_w": 677}},
            "onverklaarbaar": {"p1": {"l1_w": 1200, "l2_w": 800, "l3_w": -1323, "totaal_w": 5000}},
        }
        with tempfile.TemporaryDirectory() as tmp:
            runner_path = os.path.join(tmp, "ct_runner.js")
            cases_path = os.path.join(tmp, "cases.json")
            with open(runner_path, "w", encoding="utf-8") as fh:
                fh.write(runner)
            with open(cases_path, "w", encoding="utf-8") as fh:
                json.dump(cases, fh)
            output = json.loads(run_node(runner_path, cases_path))
        self.assertTrue(output["kloppend"])
        self.assertFalse(output["onverklaarbaar"])
        # De badge-logica onderdrukt de CT-waarschuwing bij een kloppende fasebalans.
        self.assertIn("if (!phaseInfo &&", self.html)
        self.assertIn('label: "CT_FASE_BALANS_INFO"', self.html)


if __name__ == "__main__":
    unittest.main(verbosity=2)
