#!/usr/bin/env python3
"""Analyseer de body van een GitHub Issue op een geldig ARVIS-rapport.

Alleen standaardbibliotheek (re, base64, zlib, json, sys, os).

Geaccepteerde invoer:
1. Volledig diagnoserapport (arvis_diagnose_*.txt) met het ARVIS_DIAG_B64-blok
   tussen === ARVIS_DIAG_B64_START === en === ARVIS_DIAG_B64_END ===.
2. diag.json met een ARVIS_DIAG_B64-sleutel (ook genest).
3. Los hardware-testrapport (hardware_test_audit.txt /
   hardware_test_report.json) met de sectie "1B. HARDWARE-TEST AUDIT".

Invoer, in deze volgorde:
1. Argument is een bestaand bestand -> dat bestand wordt gelezen.
2. Argument is geen bestand -> het argument zelf wordt als tekst gebruikt.
3. Anders: omgevingsvariabele ISSUE_BODY.
4. Anders: stdin.

Uitvoer:
- report_summary.md met ofwel de weigermelding (valid=false) of de
  Markdown-samenvatting van de kernwaarden en triage (valid=true). Bovenaan
  staat een HTML-comment-marker waarmee de workflow een bestaande
  bot-reactie kan herkennen en bijwerken in plaats van duplicaten te plaatsen.
- triage_labels.txt (een label per regel) en triage_result.json met
  {"valid": ..., "labels": [...], "source": ..., "findings": [...]} voor de
  workflow en lokale tests.
- Indien $GITHUB_OUTPUT gezet is: `valid=...` en `labels=...` (komma-gescheiden)
  ook daarheen geschreven.
- Exitcode 0 bij beide uitkomsten; de workflow baseert zich op `valid`.
"""

import base64
import json
import os
import re
import sys
import zlib

START_MARKER = "=== ARVIS_DIAG_B64_START ==="
END_MARKER = "=== ARVIS_DIAG_B64_END ==="
BOT_MARKER = "<!-- arvis-auto-triage -->"

HW_HEADER_RE = re.compile(
    r"(?im)^[ \t]*(?:={2,}[ \t]*)?(?:[0-9]+[A-Z]?[.)][ \t]*)?"
    r"HARDWARE[-\s]?TEST(?:[ \t]+AUDIT)?(?:[ \t]*={2,})?[ \t]*$"
)
SECTION_BREAK_RE = re.compile(
    r"(?m)^[ \t]*(?:={2,}.*={2,}[ \t]*$|"
    r"[0-9]+[A-Z]?[.)][ \t]+[A-Z][A-Z0-9 ,.&/\-]{3,}$)"
)
TRANSIENT_RE = re.compile(
    r"502\s*bad\s*gateway|bad\s*gateway|broken\s*pipe|connection\s*reset|"
    r"service\s*unavailable|upstream\s*connect\s*error",
    re.I,
)

TARGET_KEYS = (
    "doelvermogen", "doelvermogen_w", "target_power", "target_power_w",
    "setpoint", "setpoint_w", "gevraagd_vermogen", "dispatch_power",
    "opdracht_w", "commando_w", "power_setpoint", "doel_w",
)
MEASURED_KEYS = (
    "gemeten_vermogen", "gemeten_vermogen_w", "measured_power",
    "measured_power_w", "actueel_vermogen", "actual_power", "battery_w",
    "batterij_w", "accu_w", "gemeten_delta_w", "inverter_w", "omvormer_w",
    "p_accu", "battery_power", "accu_vermogen",
)
TOTAL_KEYS = (
    "totaal_w", "total_power", "p1_w", "net_w", "vermogen_w", "p_total",
    "netto_w", "huisverbruik_w",
)
BAD_HW_CODES = {
    "geblokkeerd_geen_kanaal", "geen_kanaal", "timeout", "omgekeerd_teken",
    "mislukt", "fout", "geblokkeerd", "niet_geslaagd",
}


# ---------- invoer ----------

def read_issue_text(argv):
    if len(argv) > 1:
        arg = argv[1]
        if os.path.isfile(arg):
            with open(arg, "r", encoding="utf-8", errors="replace") as fh:
                return fh.read()
        return arg
    env_body = os.environ.get("ISSUE_BODY")
    if env_body:
        return env_body
    return sys.stdin.read()


# ---------- helpers ----------

def find_key(data, candidates):
    """Zoek (case-insensitief) naar een van de kandidaten, in geneste dicts."""
    if isinstance(data, dict):
        lowered = {str(k).lower(): v for k, v in data.items()}
        for candidate in candidates:
            if candidate.lower() in lowered:
                return lowered[candidate.lower()]
        for value in data.values():
            found = find_key(value, candidates)
            if found is not None:
                return found
    elif isinstance(data, list):
        for item in data:
            found = find_key(item, candidates)
            if found is not None:
                return found
    return None


def walk_items(data):
    """Lever (key, value) voor alle geneste dicts/lijsten."""
    if isinstance(data, dict):
        for key, value in data.items():
            yield key, value
            for item in walk_items(value):
                yield item
    elif isinstance(data, list):
        for value in data:
            for item in walk_items(value):
                yield item


def walk_dicts(data):
    if isinstance(data, dict):
        yield data
        for value in data.values():
            for item in walk_dicts(value):
                yield item
    elif isinstance(data, list):
        for value in data:
            for item in walk_dicts(value):
                yield item


EPOCH_REPLACEMENT = "onbekend (sinds opstarten)"


def fix_epoch_dates(text):
    """Vervang ongeldige systeemdatums (jaartal < 2020, bijv. de 1970-epochbug)
    in de weergave door 'onbekend (sinds opstarten)'."""

    def repl(match):
        if int(match.group(1)) < 2020:
            return EPOCH_REPLACEMENT
        return match.group(0)

    return re.sub(r"\b(\d{4})-\d{2}-\d{2}(?:[T ]\d{2}:\d{2}(?::\d{2})?)?\b", repl, text)


def compact(value, limit=300):
    if value is None:
        return "—"
    if isinstance(value, (dict, list)):
        value = json.dumps(value, ensure_ascii=False)
    text = str(value).strip()
    if len(text) > limit:
        text = text[:limit].rstrip() + " …"
    return fix_epoch_dates(text.replace("\n", " ")) or "—"


def parse_number(value):
    """Eerste getal uit een waarde (komma als decimaalteken toegestaan)."""
    if isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        return float(value)
    if isinstance(value, str):
        match = re.search(r"-?\d+(?:[.,]\d+)?", value)
        if match:
            return float(match.group(0).replace(",", "."))
    return None


def bool_value(value):
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return value != 0
    if isinstance(value, str):
        text = value.strip().lower()
        if text in ("true", "yes", "ja", "actief", "active", "blocked", "geblokkeerd", "1", "aan"):
            return True
        if text in ("false", "no", "nee", "inactief", "inactive", "niet geblokkeerd", "not blocked", "geen", "0", "uit"):
            return False
    return None


def flag_true(data, candidates):
    """True als een sleutel uit de kandidaten expliciet True/actief is."""
    value = find_key(data, candidates)
    parsed = bool_value(value)
    if parsed is not None:
        return parsed
    flat = json.dumps(data, ensure_ascii=False).lower() if data is not None else ""
    for candidate in candidates:
        idx = flat.find(candidate.lower())
        if idx >= 0 and "true" in flat[idx: idx + 40]:
            return True
    return False


def warning_items(data):
    warnings = find_key(
        data, ["warnings", "waarschuwingen", "last_warnings", "recent_warnings"]
    )
    if warnings is None:
        return []
    if isinstance(warnings, str):
        return [warnings]
    if isinstance(warnings, list):
        return [str(item) for item in warnings]
    return [str(warnings)]


def try_json(text):
    """Parse JSON, ook uit een codeblok of een tekst met JSON erin."""
    if not isinstance(text, str):
        return None
    stripped = text.strip()
    if stripped.startswith("```"):
        stripped = re.sub(r"^```[a-zA-Z]*\s*", "", stripped)
        stripped = re.sub(r"\s*```$", "", stripped)
    try:
        return json.loads(stripped)
    except (ValueError, TypeError):
        pass
    start = stripped.find("{")
    end = stripped.rfind("}")
    if 0 <= start < end:
        try:
            return json.loads(stripped[start:end + 1])
        except (ValueError, TypeError):
            return None
    return None


# ---------- rapporten herkennen ----------

def extract_b64_payload(text):
    """Haal de ARVIS_DIAG_B64-payload uit markers, JSON of een losse sleutel."""
    text = text or ""
    match = re.search(
        re.escape(START_MARKER) + r"(.*?)" + re.escape(END_MARKER), text, re.DOTALL
    )
    if match:
        return re.sub(r"\s+", "", match.group(1))

    parsed = try_json(text)
    if parsed is not None:
        value = find_key(parsed, ["arvis_diag_b64", "diag_b64"])
        if isinstance(value, str) and value.strip():
            return re.sub(r"\s+", "", value)

    match = re.search(r"ARVIS_DIAG_B64[\"']?[ \t]*[:=][ \t]*[\"']?([A-Za-z0-9+/=_-]+)", text)
    if match:
        chunks = [match.group(1)]
        for line in text[match.end():].splitlines():
            candidate = line.strip().strip("\"',")
            if candidate and re.fullmatch(r"[A-Za-z0-9+/=_-]+", candidate):
                chunks.append(candidate)
            else:
                break
        return "".join(chunks)
    return None


def decode_b64_payload(payload):
    """Base64 (URL-safe) + zlib/deflate-raw -> JSON-object."""
    clean = re.sub(r"[^A-Za-z0-9+/=_-]", "", payload or "")
    clean = clean.replace("-", "+").replace("_", "/").rstrip("=")
    if not clean or len(clean) % 4 == 1:
        raise ValueError("Ongeldige base64-lengte")
    clean += "=" * (-len(clean) % 4)
    raw = base64.b64decode(clean)
    try:
        decoded = zlib.decompress(raw)
    except zlib.error:
        decoded = zlib.decompress(raw, -zlib.MAX_WBITS)
    return json.loads(decoded.decode("utf-8"))


def extract_hardware_section(text):
    """Geef de tekst van de sectie 1B. HARDWARE-TEST AUDIT terug (of None)."""
    text = text or ""
    match = HW_HEADER_RE.search(text)
    if not match:
        return None
    rest = text[match.end():]
    stop = SECTION_BREAK_RE.search(rest)
    end = match.end() + (stop.start() if stop else len(rest))
    return text[match.start():end].strip()


def looks_like_hardware_json(obj):
    if not isinstance(obj, dict):
        return False
    keys = {str(k).lower() for k in obj}
    return bool(keys & {"eindoordeel", "teken_en_plausibiliteit", "stappen",
                        "faalreden", "max_duur_s", "hardware_test_audit"})


def _empty_hardware():
    return {
        "present": False,
        "source": None,
        "eindoordeel": None,
        "status": None,
        "duur_s": None,
        "min_duur_s": None,
        "max_duur_s": None,
        "latency_max_s": None,
        "invert_battery_sign": False,
        "invert_grid_sign": False,
        "blocked_no_channel": False,
        "codes": [],
        "p1_accu_consistent": None,
        "ramp_w_per_s": None,
        "faalreden": None,
        "klant_samenvatting": None,
    }


def _add_code(info, code):
    code = str(code or "").strip().lower()
    if code and code not in info["codes"]:
        info["codes"].append(code)


def _merge_hw_json(info, obj):
    info["present"] = True
    info["source"] = info["source"] or "json"
    if not isinstance(obj, dict):
        return

    def first(keys):
        return find_key(obj, keys)

    eindoordeel = first(["eindoordeel", "verdict"])
    if eindoordeel:
        info["eindoordeel"] = str(eindoordeel)
    status = first(["status", "test_status"])
    if status:
        info["status"] = str(status)
    for field, keys in (
        ("duur_s", ["duur_s", "duur", "duration_s", "duration"]),
        ("min_duur_s", ["min_duur_s", "min_duration_s"]),
        ("max_duur_s", ["max_duur_s", "max_duration_s"]),
    ):
        number = parse_number(first(keys))
        if number is not None:
            info[field] = number
    consistent = bool_value(first(["p1_accu_consistent", "p1_accu_ok"]))
    if consistent is not None:
        info["p1_accu_consistent"] = consistent
    ramp = parse_number(first(["ramp_w_per_s", "ramp"]))
    if ramp is not None:
        info["ramp_w_per_s"] = ramp
    faal = first(["faalreden"])
    if faal:
        info["faalreden"] = compact(faal)
    samenvatting = first(["klant_samenvatting", "samenvatting", "summary"])
    if samenvatting:
        info["klant_samenvatting"] = compact(samenvatting)

    if bool_value(first(["invert_battery_sign", "battery_teken_omgekeerd"])):
        info["invert_battery_sign"] = True
    if bool_value(first(["invert_grid_sign", "net_teken_omgekeerd"])):
        info["invert_grid_sign"] = True

    for key, value in walk_items(obj):
        key_low = str(key).lower()
        if "latency" in key_low:
            number = parse_number(value)
            if number is not None:
                if key_low.endswith("ms"):
                    number /= 1000.0
                if info["latency_max_s"] is None or number > info["latency_max_s"]:
                    info["latency_max_s"] = number
        if key_low == "code" or key_low.endswith("_code"):
            if isinstance(value, str):
                _add_code(info, value)
        if isinstance(value, str) and (
            "geblokkeerd_geen_kanaal" in value.lower() or "geen_kanaal" in value.lower()
        ):
            info["blocked_no_channel"] = True


def _text_float(section, pattern):
    match = re.search(pattern, section, re.I)
    return parse_number(match.group(1)) if match else None


def _flag_in_text(section, names):
    for name in names:
        if re.search(name + r"\s*[:=]\s*[\"']?(true|ja|yes|1|aan|actief|omgekeerd)\b",
                     section, re.I):
            return True
    return False


def _merge_hw_text(info, section):
    info["present"] = True
    info["source"] = info["source"] or "tekst"
    low = section.lower()

    for match in re.finditer(r"latency([_a-z]*)\s*[:=]\s*(-?\d+(?:[.,]\d+)?)", section, re.I):
        suffix = (match.group(1) or "").lower()
        number = float(match.group(2).replace(",", "."))
        tail = section[match.end(): match.end() + 4].lower()
        if suffix.endswith("ms") or tail.strip().startswith("ms"):
            number /= 1000.0
        if info["latency_max_s"] is None or number > info["latency_max_s"]:
            info["latency_max_s"] = number

    if _flag_in_text(section, [r"invert[_\s-]?battery[_\s-]?sign",
                               r"battery[_\s-]?teken[_\s-]?omgekeerd"]):
        info["invert_battery_sign"] = True
    if _flag_in_text(section, [r"invert[_\s-]?grid[_\s-]?sign",
                               r"net[_\s-]?teken[_\s-]?omgekeerd"]):
        info["invert_grid_sign"] = True

    if "geblokkeerd_geen_kanaal" in low or re.search(r"geen[_\s-]?kanaal|no[_\s-]?channel", low):
        info["blocked_no_channel"] = True

    for match in re.finditer(r"code\s*[:=]\s*([a-zA-Z0-9_]+)", section):
        _add_code(info, match.group(1))

    if info["eindoordeel"] is None:
        match = re.search(r"eindoordeel\s*[:=]\s*([^\s|,;]+)", section, re.I)
        if match:
            info["eindoordeel"] = match.group(1).strip()
    if info["status"] is None:
        match = re.search(r"(?im)^\s*status\s*[:=]\s*([^\s|,;]+)", section)
        if match:
            info["status"] = match.group(1).strip()

    for field, pattern in (
        ("duur_s", r"(?im)^\s*duur(?:[_\s-]?s)?\s*[:=]\s*(-?\d+(?:[.,]\d+)?)"),
        ("min_duur_s", r"min(?:imum)?[_\s-]?duur(?:[_\s-]?s)?\s*[:=]?\s*(-?\d+(?:[.,]\d+)?)"),
        ("max_duur_s", r"max(?:imum)?[_\s-]?duur(?:[_\s-]?s)?\s*[:=]?\s*(-?\d+(?:[.,]\d+)?)"),
        ("ramp_w_per_s", r"ramp[^:\n]{0,30}[:=]\s*(-?\d+(?:[.,]\d+)?)\s*W/s"),
    ):
        if info[field] is None:
            number = _text_float(section, pattern)
            if number is not None:
                info[field] = number

    # Vangnet voor regels als "Duur: 25.0 s (max 120.0 s)" of "min 20 s".
    for field, pattern in (
        ("min_duur_s", r"\bmin(?:imum)?\b[^0-9\n]{0,12}(-?\d+(?:[.,]\d+)?)\s*s"),
        ("max_duur_s", r"\bmax(?:imum)?\b[^0-9\n]{0,12}(-?\d+(?:[.,]\d+)?)\s*s"),
    ):
        if info[field] is None:
            number = _text_float(section, pattern)
            if number is not None:
                info[field] = number

    if info["klant_samenvatting"] is None:
        match = re.search(r"(?:klant[_\s-]?)?samenvatting\s*[:=]\s*(.+)$", section, re.I | re.M)
        if match:
            info["klant_samenvatting"] = compact(match.group(1))
    if info["faalreden"] is None:
        match = re.search(r"(?im)^\s*faalreden\s*[:=]?\s*(.+)$", section)
        if match:
            info["faalreden"] = compact(match.group(1))
    if info["p1_accu_consistent"] is None:
        match = re.search(r"p1[_\s-]?accu[_\s-]?(?:consistent|ok)\s*[:=]\s*(true|false|ja|nee)",
                          section, re.I)
        if match:
            info["p1_accu_consistent"] = bool_value(match.group(1))


def collect_hardware(data, issue_text):
    """Combineer 1B-gegevens uit de B64-JSON en uit de leesbare tekst."""
    info = _empty_hardware()
    if data is not None:
        hw_obj = find_key(
            data, ["hardware_test_audit", "hardware_test_report", "hardware_test"]
        )
        if isinstance(hw_obj, dict):
            _merge_hw_json(info, hw_obj)
    section = extract_hardware_section(issue_text)
    if section:
        _merge_hw_text(info, section)
    parsed = try_json(issue_text)
    if looks_like_hardware_json(parsed):
        _merge_hw_json(info, parsed)
    return info


def hardware_incomplete(info):
    if not info or not info.get("present"):
        return False
    if info.get("blocked_no_channel"):
        return True
    if info.get("latency_max_s") is not None and info["latency_max_s"] > 30:
        return True
    if info.get("invert_battery_sign") or info.get("invert_grid_sign"):
        return True
    if any(code in BAD_HW_CODES for code in info.get("codes") or []):
        return True
    if str(info.get("status") or "").lower() in ("mislukt", "fout", "onvolledig", "geblokkeerd"):
        return True
    if (info.get("duur_s") is not None and info.get("min_duur_s") is not None
            and info["duur_s"] + 0.5 < info["min_duur_s"]):
        return True
    return False


# ---------- triage ----------

def founder_id(text):
    match = re.search(r"\bFOUNDER[\s_-]?0*(\d{1,4})\b", text or "", re.I)
    if match:
        number = int(match.group(1))
        if 1 <= number <= 10:
            return "FOUNDER-%04d" % number
    return None


UNAVAILABLE_RE = re.compile(r"unavailable|niet beschikbaar|onbeschikbaar", re.I)
NEGATED_UNAVAILABLE_RE = re.compile(r"niet\s+unavailable|not\s+unavailable|geen\s+unavailable", re.I)
ENTITY_RE = re.compile(
    r"\b(?:sensor|binary_sensor|number|select|input_number|input_boolean|climate|switch)\.[a-z0-9_]+\b",
    re.I,
)
CRITICAL_ENTITY_RE = re.compile(
    r"(p1|omvormer|inverter|warmtepomp|wp[_\s-]|goodwe|huawei|solaredge|victron|sessy|"
    r"marstek|accu|batterij|battery|netmeter|energiemeter)",
    re.I,
)


def unavailable_sensors(data, issue_text=""):
    """True als sensoren unavailable/ontbrekend zijn gemeld."""
    if data is not None:
        value = find_key(
            data,
            ["ontbrekende_sensoren", "missing_sensors", "unavailable_entities", "unavailable_sensors"],
        )
        if isinstance(value, (list, dict)) and value:
            return True
        if isinstance(value, str):
            cleaned = value.strip().strip("[]").strip().lower()
            if cleaned and cleaned not in ("geen", "none", "null", "-", "0", "leeg"):
                return True

    for line in (issue_text or "").splitlines():
        if not UNAVAILABLE_RE.search(line) or NEGATED_UNAVAILABLE_RE.search(line):
            continue
        if ENTITY_RE.search(line) or CRITICAL_ENTITY_RE.search(line):
            return True

    loose = re.search(
        r"[^\n.]{0,80}\b(?:sensor|entiteit|entity|p1|omvormer|warmtepomp)"
        r"[^\n.]{0,40}\b(?:is|zijn|staat|staan)?[^\n.]{0,20}(?:unavailable|niet beschikbaar)\b[^\n.]{0,80}",
        issue_text or "", re.I,
    )
    return bool(loose) and not NEGATED_UNAVAILABLE_RE.search(loose.group(0))


def unavailable_notice(data, issue_text):
    if not unavailable_sensors(data, issue_text):
        return ""
    return (
        "## Sensoren unavailable of ontbrekend\n"
        "\n"
        "Dit is meestal een installatie- of koppelingsvraag en geen ARVIS-bug. "
        "Open hiervoor een vraag in **GitHub Discussions → Q&A**: "
        "https://github.com/markvliegen2-arch/arvis-support/discussions/categories/q-a\n"
    )


def _object_sign_mismatch(obj, path="", hits=None):
    hits = hits if hits is not None else []
    if isinstance(obj, dict):
        target = next((parse_number(obj[k]) for k in obj
                       if str(k).lower() in TARGET_KEYS and parse_number(obj[k]) is not None), None)
        measured = next((parse_number(obj[k]) for k in obj
                         if str(k).lower() in MEASURED_KEYS and parse_number(obj[k]) is not None), None)
        if (target is not None and measured is not None
                and abs(target) >= 50 and abs(measured) >= 50 and target * measured < 0):
            hits.append((path or "root", target, measured))
        for key, value in obj.items():
            _object_sign_mismatch(value, path + "/" + str(key), hits)
    elif isinstance(obj, list):
        for index, value in enumerate(obj):
            _object_sign_mismatch(value, path + "[%d]" % index, hits)
    return hits


def _labeled_number(line, labels):
    for label in labels:
        match = re.search(label + r"\s*[:=]\s*(-?\d+(?:[.,]\d+)?)", line, re.I)
        if match:
            return float(match.group(1).replace(",", "."))
    return None


TARGET_TEXT = (r"doelvermogen", r"target[_\s-]?power", r"setpoint", r"commando[_\s-]?w",
               r"opdracht[_\s-]?w", r"gevraagd[_\s-]?vermogen")
MEASURED_TEXT = (r"gemeten[_\s-]?vermogen", r"measured[_\s-]?power", r"batterij[_\s-]?w",
                 r"battery[_\s-]?w", r"accu[_\s-]?w", r"actueel[_\s-]?vermogen",
                 r"inverter[_\s-]?w", r"omvormer[_\s-]?w")


def _text_sign_mismatch(text):
    lines = (text or "").splitlines()
    for index, line in enumerate(lines):
        target = _labeled_number(line, TARGET_TEXT)
        if target is None or abs(target) < 50:
            continue
        for offset in range(0, 4):
            if index + offset >= len(lines):
                break
            measured = _labeled_number(lines[index + offset], MEASURED_TEXT)
            if measured is not None and abs(measured) >= 50 and target * measured < 0:
                return target, measured
    return None


def dispatch_sign_mismatch(data, text):
    if data is not None and _object_sign_mismatch(data):
        return True
    return _text_sign_mismatch(text) is not None


def _phase_values(obj):
    values = {"1": None, "2": None, "3": None}
    for key, value in obj.items():
        key_low = re.sub(r"[^a-z0-9]", "", str(key).lower())
        for phase in ("1", "2", "3"):
            if key_low in ("l%s" % phase, "fase%s" % phase, "fase_l%s" % phase,
                           "l%sw" % phase, "l%spower" % phase, "strooml%s" % phase,
                           "ctl%s" % phase, "p1l%s" % phase, "phase%s" % phase):
                number = parse_number(value)
                if number is not None:
                    values[phase] = number
    if all(values[p] is not None for p in ("1", "2", "3")):
        return [values["1"], values["2"], values["3"]]
    return None


def _mixed_sign(values):
    positive = any(value > 0 for value in values)
    negative = any(value < 0 for value in values)
    return positive and negative


def _sum_matches_total(phases, total):
    if total is None:
        return True
    return abs(sum(phases) - total) <= max(100.0, 0.15 * abs(total))


def ct_phase_balance(data, text):
    if data is not None:
        for obj in walk_dicts(data):
            phases = _phase_values(obj)
            if not phases or not _mixed_sign(phases):
                continue
            total = next((parse_number(obj[k]) for k in obj
                          if str(k).lower() in TOTAL_KEYS and parse_number(obj[k]) is not None), None)
            if total is None:
                total = next((parse_number(v) for k, v in walk_items(data)
                              if str(k).lower() in TOTAL_KEYS and parse_number(v) is not None), None)
            if _sum_matches_total(phases, total):
                return True

    phases = {}
    total = None
    for line in (text or "").splitlines():
        match = re.search(r"\b(?:L|Fase[ _-]?)([123])\b\s*[:=]\s*(-?\d+(?:[.,]\d+)?)", line, re.I)
        if match:
            phases[match.group(1)] = float(match.group(2).replace(",", "."))
        total_match = re.search(r"\b(?:totaal|total|p1|net)[_\s-]?(?:w|vermogen)?\b\s*[:=]\s*(-?\d+(?:[.,]\d+)?)",
                                line, re.I)
        if total_match:
            total = float(total_match.group(1).replace(",", "."))
    if len(phases) == 3:
        ordered = [phases["1"], phases["2"], phases["3"]]
        if _mixed_sign(ordered) and _sum_matches_total(ordered, total):
            return True
    return False


def shadow_mode_active(data, text):
    shadow_flag = flag_true(data, ["shadow_mode", "schaduwmodus", "shadow", "inleerfase"])
    mode_value = find_key(data, ["mode", "modus", "current_mode", "besturing"])
    mode_shadow = isinstance(mode_value, str) and re.search(r"shadow|schaduw", mode_value, re.I)
    days = parse_number(find_key(data, ["dagen_geleerd", "leer_dagen", "dagen_in_leerfase",
                                        "learning_days", "days_learning", "dagen_sinds_start"]))
    question = re.search(
        r"waarom|stuurt(?:\s+\w+){0,3}\s+niet|nog niet sturen|wanneer gaat|inleer|leerfase|"
        r"shadow|schaduw", text or "", re.I)
    if shadow_flag or mode_shadow:
        return True
    if days is not None and days < 7 and question:
        return True
    return False


def compute_labels(data, valid, issue_text="", hardware=None):
    """Automatische GitHub-labels op basis van de bevindingen."""
    labels = ["rapport-compleet" if valid else "rapport-incompleet"]

    founder = founder_id(issue_text)
    if founder and "FOUNDER_TESTER" not in labels:
        labels.append("FOUNDER_TESTER")

    if unavailable_sensors(data, issue_text):
        labels.append("hardware-setup")

    if not valid:
        return labels

    flat = json.dumps(data, ensure_ascii=False).lower() if data is not None else ""
    warn_text = "\n".join(warning_items(data)).lower() if data is not None else ""
    both = flat + "\n" + warn_text + "\n" + (issue_text or "").lower()

    if hardware_incomplete(hardware):
        labels.append("HW_TEST_ONVOLLEDIG")

    if dispatch_sign_mismatch(data, issue_text):
        labels.append("DISPATCH_SIGN_MISMATCH")

    if TRANSIENT_RE.search(both):
        labels.append("HA_RESTART_TRANSIENT")

    if ct_phase_balance(data, issue_text):
        labels.append("CT_FASE_BALANS_INFO")

    if shadow_mode_active(data, issue_text):
        labels.append("SHADOW_MODE_ACTIEF")

    # Bij een kloppende fasebalans (CT_FASE_BALANS_INFO) is "mogelijk omgekeerde
    # CT" misleidend: de tekens heffen elkaar dan juist normaal op.
    if "CT_FASE_BALANS_INFO" not in labels and re.search(
        r"ct[_\s-]|stroomklem|current[_\s-]?clamp|ct[_\s-]?plausib", both
    ) and re.search(r"implaus|omgekeerd|reversed|negatief|negative|ongeldig|mismatch", both):
        labels.append("ct-waarschuwing")

    eta = parse_number(find_key(data, ["eta", "eta_status", "battery_eta", "batterij_eta"]))
    twin = parse_number(
        find_key(data, ["2r2c_status", "2r2c", "2r2c_twin", "twin_status", "thermal_twin_status", "leeruren"])
    )
    if (eta is not None and eta < 15) or (twin is not None and twin < 48):
        labels.append("leermodus")

    if flag_true(data, ["mismatch", "ct_mismatch", "dispatch_mismatch"]):
        labels.append("dispatch-mismatch")

    if flag_true(
        data,
        ["discharge_blockade", "discharge-blokkade", "discharge_blocked",
         "ontladen_geblokkeerd", "blockade", "blocked"],
    ):
        labels.append("discharge-blokkade")

    # Dedupliceer met behoud van volgorde.
    seen = set()
    unique = []
    for label in labels:
        if label not in seen:
            seen.add(label)
            unique.append(label)
    return unique


LABEL_MEANINGS = {
    "HW_TEST_ONVOLLEDIG":
        "De hardware-test is niet volledig of niet betrouwbaar afgerond "
        "(geblokkeerd kanaal, latency > 30 s of een omgekeerd batterij-/net-teken). "
        "Draai de adaptieve 120s Hardware-Test opnieuw en voeg het volledige rapport bij.",
    "DISPATCH_SIGN_MISMATCH":
        "Het doelvermogen en het gemeten vermogen hebben een tegengesteld teken. "
        "Controleer de richting/tekenconventie van de omvormer- en accu-enteiten.",
    "HA_RESTART_TRANSIENT":
        "502 Bad Gateway / Broken pipe hoort bij een Home Assistant-herstart of "
        "add-on rebuild. Dit is meestal tijdelijk en geen ARVIS-bug: controleer of "
        "het na de herstart weer werkt.",
    "CT_FASE_BALANS_INFO":
        "Tegengestelde tekens op L1/L2/L3 bij 1-fase teruglevering of verbruik is "
        "normaal op een 3-fase aansluiting (de fasen heffen elkaar op). Geen CT-fout.",
    "SHADOW_MODE_ACTIEF":
        "ARVIS zit in de 7-daagse inleerfase (shadow mode) en stuurt nog niet. "
        "Dat is normaal: ARVIS leert eerst uw huis en accu kennen.",
    "FOUNDER_TESTER":
        "Tweakers Founding Tester — prioriteit voor Brightlands-validatie.",
    "ct-waarschuwing":
        "Mogelijke omgekeerde stroomklem (CT) op L1/L2/L3. Een stroomklem zit in de "
        "meterkast: laat dit nooit zelf aanpassen zonder erkende elektricien.",
    "leermodus":
        "ARVIS is nog aan het leren (minder dan 15 kWh doorvoer of minder dan 48 leeruren). "
        "Dit is normaal en geen storing.",
    "dispatch-mismatch":
        "ARVIS rapporteert een mismatch tussen gewenste en gemeten sturing.",
    "discharge-blokkade":
        "Het ontladen van de accu is (tijdelijk) geblokkeerd, bijvoorbeeld door BMS-limieten "
        "of de veilige ondergrens.",
}


def _label_meanings(labels):
    lines = []
    for label in labels:
        meaning = LABEL_MEANINGS.get(label)
        if meaning:
            lines.append("- **%s** — %s" % (label, meaning))
    return lines


# ---------- samenvatting ----------

def core_rows(data):
    return [
        ("Versie", ["version", "arvis_version", "versie"]),
        ("Driver / Profiel", ["driver", "driver_name", "profiel", "profile", "stuurprogramma"]),
        ("Actie", ["action", "actie", "current_action", "mode"]),
        ("Gezondheid", ["health", "gezondheid", "health_status", "status"]),
        ("Batterij-temp", ["battery_temp", "batterij_temp", "battery_temperature", "temp"]),
        ("SoC", ["soc", "SoC", "state_of_charge", "laadpercentage"]),
        ("ETA-status (leermodus)", ["eta", "eta_status", "battery_eta", "batterij_eta"]),
        ("2R2C-status (leermodus)", ["2r2c_status", "2r2c", "2R2C", "2r2c_twin", "twin_status", "thermal_twin_status"]),
        ("Dispatch-mismatch", ["mismatch", "ct_mismatch", "dispatch_mismatch"]),
        ("Discharge-blokkade", ["discharge_blockade", "discharge-blokkade", "discharge_blocked",
                                "ontladen_geblokkeerd", "blockade", "blocked"]),
    ]


def hardware_rows(hardware):
    if not hardware or not hardware.get("present"):
        return []
    rows = [
        ("Hardware-test eindoordeel", hardware.get("eindoordeel")),
        ("Hardware-test status", hardware.get("status")),
        ("Hardware-test duur", _duration_text(hardware.get("duur_s"), hardware.get("max_duur_s"))),
        ("Hardware-test latency (max)", _latency_text(hardware.get("latency_max_s"))),
        ("Hardware-test teken batterij", _yes_no(hardware.get("invert_battery_sign"), "omgekeerd", "normaal")),
        ("Hardware-test teken net/P1", _yes_no(hardware.get("invert_grid_sign"), "omgekeerd", "normaal")),
        ("Hardware-test P1/accu consistent", _yes_no(hardware.get("p1_accu_consistent"), "ja", "nee")),
        ("Hardware-test faalreden", hardware.get("faalreden")),
        ("Hardware-test samenvatting", hardware.get("klant_samenvatting")),
    ]
    if hardware.get("blocked_no_channel"):
        rows.insert(4, ("Hardware-test kanaal", "geblokkeerd (geen kanaal)"))
    return [(label, value) for label, value in rows if value not in (None, "", "—")]


def _duration_text(duration, maximum):
    if duration is None and maximum is None:
        return None
    text = "%.1f s" % duration if duration is not None else "?"
    if maximum is not None:
        text += " (max %.1f s)" % maximum
    return text


def _latency_text(latency):
    if latency is None:
        return None
    return "%.2f s" % latency


def _yes_no(value, yes, no):
    if value is None:
        return None
    return yes if value else no


def format_warnings(data):
    warnings = find_key(
        data, ["warnings", "waarschuwingen", "last_warnings", "recent_warnings"]
    )
    if warnings is None:
        return "Geen waarschuwingen gevonden."
    if isinstance(warnings, str):
        return fix_epoch_dates(warnings)
    if isinstance(warnings, list):
        if not warnings:
            return "Geen recente waarschuwingen."
        lines = []
        for item in warnings[-10:]:
            lines.append("- " + compact(item, 300))
        return "\n".join(lines)
    return compact(warnings)


def build_summary(data, labels, source, hardware=None, founder=None, issue_text=""):
    source_text = {
        "diagnose": "volledig diagnoserapport (ARVIS_DIAG_B64)",
        "hardware": "hardware-testrapport (1B. HARDWARE-TEST AUDIT)",
        "json": "diagnose-JSON met ARVIS_DIAG_B64",
    }.get(source, source or "onbekend")

    lines = [
        BOT_MARKER,
        "# ARVIS Support — automatische triage",
        "",
        "**Bron:** %s" % source_text,
        "",
        "**Triage:** %s" % " · ".join("`%s`" % label for label in labels),
        "",
    ]
    if founder:
        lines += ["> **Founding Tester %s** — prioriteit voor Brightlands-validatie." % founder, ""]

    meanings = _label_meanings(labels)
    if meanings:
        lines += ["## Triage-bevindingen", ""] + meanings + [""]

    notice = unavailable_notice(data, issue_text)
    if notice:
        lines += [notice, ""]

    core = [(label, compact(find_key(data or {}, candidates)))
            for label, candidates in core_rows(data or {})]
    core = [(label, value) for label, value in core if value != "—"]
    if core:
        lines += ["## 10-seconden samenvatting", "", "| Onderdeel | Waarde |", "|---|---|"]
        for label, value in core:
            lines.append("| %s | %s |" % (label, value))

    hw_rows = hardware_rows(hardware)
    if hw_rows:
        lines += ["## Hardware-test (1B)", "", "| Onderdeel | Waarde |", "|---|---|"]
        for label, value in hw_rows:
            lines.append("| %s | %s |" % (label, compact(value)))

    lines += ["", "## Laatste waarschuwingen", "", format_warnings(data or {}),
              "", "valid=true", ""]
    return "\n".join(lines)


def rejection_summary(issue_text=""):
    notice = unavailable_notice(None, issue_text)
    notice_block = ("\n" + notice) if notice else ""
    return (
        BOT_MARKER + "\n"
        "# ARVIS Support — diagnosebestand ontbreekt\n"
        "\n"
        "Bedankt voor uw ticket! Helaas hebben wij in uw bericht geen geldig "
        "**ARVIS-rapport** gevonden. Wij accepteren twee vormen:\n"
        "\n"
        "1. Het volledige **ARVIS DIAGNOSE RAPPORT** (`arvis_diagnose_*.txt`) met het "
        "`ARVIS_DIAG_B64`-blok tussen `" + START_MARKER + "` en `" + END_MARKER + "` "
        "(of een `diag.json` met `ARVIS_DIAG_B64`).\n"
        "2. Het losse **hardware-testrapport** (`hardware_test_audit.txt`) met de sectie "
        "`1B. HARDWARE-TEST AUDIT`.\n"
        "\n"
        "Dit ticket heeft daarom het label `rapport-incompleet` gekregen. Sleep het "
        "gedownloade `.txt`-bestand alsnog in dit ticket (of in een reactie hieronder). "
        "Zodra het rapport erbij staat, draait de automatische triage opnieuw.\n"
        + notice_block +
        "\nvalid=false\n"
    )


def unreadable_summary(detail, issue_text=""):
    notice = unavailable_notice(None, issue_text)
    notice_block = ("\n" + notice) if notice else ""
    return (
        BOT_MARKER + "\n"
        "# ARVIS Support — diagnosebestand niet leesbaar\n"
        "\n"
        "Het `ARVIS_DIAG_B64`-blok in uw bericht kon niet worden uitgepakt (" + detail + "). "
        "Sleep uw gedownloade `.txt`-diagnosebestand in dit ticket (of in een reactie "
        "hieronder), of plak het volledige, ongekorte rapport opnieuw. Zodra het "
        "rapport leesbaar is, draait de automatische triage opnieuw.\n"
        + notice_block +
        "\nvalid=false\n"
    )


def write_output(summary_md, valid, labels, source=None, findings=None):
    with open("report_summary.md", "w", encoding="utf-8") as fh:
        fh.write(summary_md)
        if not summary_md.endswith("\n"):
            fh.write("\n")

    with open("triage_labels.txt", "w", encoding="utf-8") as fh:
        for label in labels:
            fh.write(label + "\n")

    with open("triage_result.json", "w", encoding="utf-8") as fh:
        json.dump(
            {"valid": valid, "labels": labels, "source": source,
             "findings": findings or []},
            fh, ensure_ascii=False, indent=2,
        )
        fh.write("\n")

    flag = "valid=true" if valid else "valid=false"
    labels_flag = "labels=" + ",".join(labels)
    github_output = os.environ.get("GITHUB_OUTPUT")
    if github_output:
        with open(github_output, "a", encoding="utf-8") as fh:
            fh.write(flag + "\n")
            fh.write(labels_flag + "\n")
    print(flag)
    print(labels_flag)
    return 0


# ---------- hoofdprogramma ----------

def main(argv):
    issue_text = read_issue_text(argv)
    founder = founder_id(issue_text)
    hardware = collect_hardware(None, issue_text)
    payload = extract_b64_payload(issue_text)

    if payload is None and not hardware["present"]:
        labels = compute_labels(None, False, issue_text, None)
        return write_output(rejection_summary(issue_text), False, labels, source=None)

    data = None
    source = "hardware" if payload is None else "diagnose"
    if payload is not None:
        try:
            data = decode_b64_payload(payload)
        except (ValueError, zlib.error, json.JSONDecodeError, UnicodeDecodeError) as exc:
            safe_exc = str(exc).splitlines()[0][:200] if str(exc) else exc.__class__.__name__
            labels = compute_labels(None, False, issue_text, None)
            return write_output(unreadable_summary(safe_exc, issue_text), False, labels, source="diagnose")
        if not isinstance(data, dict):
            labels = compute_labels(None, False, issue_text, None)
            return write_output(
                unreadable_summary("geen JSON-object in het B64-blok", issue_text), False, labels,
                source="diagnose",
            )
        if START_MARKER not in issue_text and END_MARKER not in issue_text:
            source = "json"
        hardware = collect_hardware(data, issue_text)

    labels = compute_labels(data, True, issue_text, hardware)
    findings = [label for label in labels
                if label not in ("rapport-compleet", "rapport-incompleet")]
    summary = build_summary(data, labels, source, hardware, founder, issue_text)
    return write_output(summary, True, labels, source=source, findings=findings)


if __name__ == "__main__":
    sys.exit(main(sys.argv))
