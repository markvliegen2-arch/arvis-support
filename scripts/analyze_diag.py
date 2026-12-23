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
  {"valid": ..., "labels": [...], "managed_labels": [...],
   "support_template": ..., "source": ..., "findings": [...]} voor de
  workflow en lokale tests.
- Indien $GITHUB_OUTPUT gezet is: `valid=...`, `labels=...` (komma-gescheiden)
  en `support_template=...` ook daarheen geschreven.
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

# Bovengrens voor uitgepakte diagnose-JSON (bescherming tegen zip-bombs).
MAX_DECOMPRESSED_BYTES = 2 * 1024 * 1024

# Herkenbare kopjes van .github/ISSUE_TEMPLATE/support.yml. Alleen tickets die
# via dit formulier zijn aangemaakt mogen automatisch gesloten worden.
SUPPORT_TEMPLATE_MARKERS = (
    "### Categorie",
    "### Founding Tester",
    "### Wat gebeurt er en wat verwachtte je?",
    "### ARVIS Diagnose- of hardware-testrapport",
    "Pre-flight (verplicht)",
)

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
    "geblokkeerd_geen_kanaal", "geen_kanaal", "timeout", "mismatch",
    "omgekeerd_teken", "mislukt", "fout", "geblokkeerd", "niet_geslaagd",
}
# Een SoC-/temperatuur-/BMS-blokkade is een veilige voorzorgsblokkade, geen
# hardwarefout. Deze codes mogen de duurcheck nooit tot een "onvolledige test"
# maken: ARVIS stopt dan direct bij stap 1 (duur_s ~0 s < min_duur_s).
SAFE_HW_CODES = {"geblokkeerd_soc", "geblokkeerd_veiligheid", "geblokkeerd_temp"}
NIGHT_TIMEOUT_RE = re.compile(
    r"TimeoutError|asyncio[^\n]{0,40}timeout|websocket[^\n]{0,40}timed\s*out|"
    r"connection\s+timed\s*out",
    re.I,
)
NIGHT_CONTEXT_RE = re.compile(
    r"\b0?[34]:\d{2}\b|backup|recorder|nachteilijk|nacht|onderhoud", re.I
)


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


SENSOR_ID_RE = re.compile(
    r"^(?:sensor|binary_sensor|number|select|input_number|input_boolean)\.",
    re.I,
)


def is_sensor_id(value):
    """True voor een rauwe Home Assistant entity-ID (dat is geen meetwaarde)."""
    return isinstance(value, str) and bool(SENSOR_ID_RE.match(value.strip()))


def find_values(data, candidates):
    """Alle geneste waarden voor de kandidaten, in documentvolgorde."""
    wanted = {candidate.lower() for candidate in candidates}
    found = []

    def walk(node):
        if isinstance(node, dict):
            for key, value in node.items():
                if str(key).lower() in wanted:
                    found.append(value)
                walk(value)
        elif isinstance(node, list):
            for item in node:
                walk(item)

    walk(data)
    return found


def find_measurement(data, candidates):
    """Eerste kandidatwaarde die geen entity-ID is; scalars gaan voor objecten."""
    values = find_values(data, candidates)
    for value in values:
        if not is_sensor_id(value) and not isinstance(value, (dict, list)):
            return value
    for value in values:
        if not is_sensor_id(value):
            return value
    return values[0] if values else None


def find_snapshot(data, candidates):
    """Waarde uit het live snapshot-blok, als dat aanwezig is."""
    if not isinstance(data, dict):
        return None
    snapshot = None
    for key, value in data.items():
        if str(key).lower() == "snapshot" and isinstance(value, dict):
            snapshot = value
            break
    if snapshot is None:
        return None
    return find_measurement(snapshot, candidates)


def pick_value(data, candidates):
    """Snapshot (live meting) eerst, daarna het volledige rapport."""
    value = find_snapshot(data, candidates)
    if value is not None:
        return value
    return find_measurement(data, candidates)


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


ZWSP = "\u200b"


def md_cell(value, limit=300):
    """Veilige Markdown-tabelcel: geen pipe-, newline-, mention- of HTML-injectie."""
    text = compact(value, limit)
    text = re.sub(r"[\r\n\u2028\u2029]+", " ", text)
    text = text.replace("|", "\\|")
    text = text.replace("@", "@" + ZWSP)
    text = text.replace("<", "&lt;").replace(">", "&gt;")
    return text.replace("`", "\\`")


def text_field(text, patterns):
    """Eerste waarde van een 'Label : waarde'-regel in de leesbare tekst."""
    for pattern in patterns or ():
        match = re.search(pattern, text or "", re.M)
        if match:
            value = match.group(1).strip()
            if value:
                return value
    return None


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


def _inflate(raw, wbits):
    """Pak één zlib/deflate-stream uit met een harde bovengrens."""
    decompressor = zlib.decompressobj(wbits)
    decoded = decompressor.decompress(raw, MAX_DECOMPRESSED_BYTES + 1)
    if len(decoded) > MAX_DECOMPRESSED_BYTES or decompressor.unconsumed_tail:
        raise ValueError(
            "Uitgepakte diagnosegegevens zijn te groot (max %d MB)"
            % (MAX_DECOMPRESSED_BYTES // (1024 * 1024)))
    return decoded


def decode_b64_payload(payload):
    """Base64 (URL-safe) + zlib/deflate-raw -> JSON-object."""
    clean = re.sub(r"[^A-Za-z0-9+/=_-]", "", payload or "")
    clean = clean.replace("-", "+").replace("_", "/").rstrip("=")
    if not clean or len(clean) % 4 == 1:
        raise ValueError("Ongeldige base64-lengte")
    clean += "=" * (-len(clean) % 4)
    raw = base64.b64decode(clean)
    try:
        decoded = _inflate(raw, zlib.MAX_WBITS)
    except zlib.error:
        decoded = _inflate(raw, -zlib.MAX_WBITS)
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
        "blocked_soc": False,
        "error_code": None,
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
        if key_low in ("blocked_soc", "geblokkeerd_soc") and bool_value(value):
            info["blocked_soc"] = True
        if isinstance(value, str) and re.search(r"geblokkeerd[_\s-]?soc", value, re.I):
            info["blocked_soc"] = True
        if key_low in ("error_code", "foutcode", "err_code", "errorcode"):
            number = parse_number(value)
            if number is not None:
                info["error_code"] = number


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
    if re.search(r"geblokkeerd[_\s-]?soc", low):
        info["blocked_soc"] = True
    if re.search(r"\bmismatch\b\s*[:=]\s*(true|ja|yes|1)\b", section, re.I):
        _add_code(info, "mismatch")
    for match in re.finditer(
            r"error[_\s-]?code\s*[:=]\s*(-?\d+(?:[.,]\d+)?)", section, re.I):
        info["error_code"] = parse_number(match.group(1))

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


def hardware_soc_blocked(info):
    """True bij een veilige SoC-voorzorgsblokkade (geen hardwarefout)."""
    return bool(info and info.get("present") and info.get("blocked_soc"))


def hardware_incomplete(info):
    if not info or not info.get("present"):
        return False
    echte_fout = False
    if info.get("blocked_no_channel"):
        echte_fout = True
    if info.get("latency_max_s") is not None and info["latency_max_s"] > 30:
        echte_fout = True
    if info.get("invert_battery_sign") or info.get("invert_grid_sign"):
        echte_fout = True
    if info.get("error_code") is not None and info["error_code"] != 0:
        echte_fout = True
    if any(code in BAD_HW_CODES and code not in SAFE_HW_CODES
           for code in info.get("codes") or []):
        echte_fout = True
    status = str(info.get("status") or "").lower()
    if status in ("mislukt", "fout", "onvolledig"):
        echte_fout = True
    if status == "geblokkeerd" and not info.get("blocked_soc"):
        echte_fout = True
    # Een veilige voorzorgsblokkade (SoC/temperatuur/BMS) stopt direct bij
    # stap 1: duur_s ~0 s is dan géén "onvolledige test". Zonder deze
    # uitzondering overschreef de duurcheck het HW_TEST_SOC_OVERGESLAGEN-label.
    veilige_blokkade = bool(
        info.get("blocked_soc")
        or status == "geblokkeerd_veiligheid"
        or any(str(code).strip().lower() in SAFE_HW_CODES
               for code in info.get("codes") or []))
    if (not veilige_blokkade
            and info.get("duur_s") is not None
            and info.get("min_duur_s") is not None
            and info["duur_s"] + 0.5 < info["min_duur_s"]):
        echte_fout = True
    if info.get("blocked_soc") and not echte_fout:
        return False
    return echte_fout


# ---------- triage ----------

def founder_id(text):
    """Founder-/tester-ID: FOUNDER-0000 (oprichter) t/m FOUNDER-0010."""
    match = re.search(r"\bFOUNDER[\s_-]?0*(\d{1,4})\b", text or "", re.I)
    if match:
        number = int(match.group(1))
        if 0 <= number <= 10:
            return "FOUNDER-%04d" % number
    return None


def _parse_scalar(raw):
    """Kleine tekstwaarde -> bool/getal/tekst (voor niet-JSON statusregels)."""
    text = str(raw).strip().strip("\"'")
    low = text.lower()
    if low in ("true", "ja", "yes", "aan", "actief", "active"):
        return True
    if low in ("false", "nee", "no", "uit", "inactief", "inactive"):
        return False
    if low in ("none", "null", "nan", "-", ""):
        return None
    number = parse_number(text)
    return number if number is not None else text


def _text_json_after_label(text, labels):
    """JSON-object (of key=value-regel) na een label als 'Pendel-wacht :'."""
    if isinstance(labels, str):
        labels = [labels]
    for label in labels:
        match = re.search(
            r"(?im)^\s*%s\s*[:=]\s*(.+?)\s*$" % re.escape(label), text or "")
        if not match:
            continue
        raw = match.group(1).strip()
        parsed = try_json(raw)
        if isinstance(parsed, dict):
            return parsed
        obj = {}
        for key, value in re.findall(
                r"([A-Za-z_][\w-]*)\s*[:=]\s*"
                r"(\"[^\"]*\"|'[^']*'|[-+]?\d+(?:[.,]\d+)?|true|false|none|null)",
                raw, re.I):
            obj[key] = _parse_scalar(value)
        if obj:
            return obj
    return None


def _merge_block(base, extra):
    merged = dict(base) if isinstance(base, dict) else {}
    if isinstance(extra, dict):
        for key, value in extra.items():
            if value is not None or key not in merged:
                merged[key] = value
    return merged or None


def _normalize_temp_source(source):
    text = str(source or "").strip().lower().replace("º", "°")
    if "f" in text or "fahrenheit" in text:
        return "°f"
    if "c" in text or "celsius" in text or "celcius" in text:
        return "°c"
    return None


def _text_flag(text, names):
    for name in names:
        match = re.search(
            r"\b%s\b\s*[:=]\s*[\"']?(true|false)\b" % name, text or "", re.I)
        if match:
            return match.group(1).lower() == "true"
    return None


def night_timeout_transient(data, issue_text):
    """Eenmalige TimeoutError/websocket-timeout rond 04:00 (HA-backup/recorder).

    Alleen onschuldig als gezondheid niet gepauzeerd is en er geen mismatch is.
    """
    text = issue_text or ""
    matches = list(NIGHT_TIMEOUT_RE.finditer(text))
    if not matches or len(matches) > 2:
        return False
    pauze = bool_value(find_key(data, ["gezondheid_pauze", "pauze", "pause", "paused"])) \
        if data is not None else None
    if pauze is None:
        pauze = _text_flag(text, [r"gezondheid[_\s-]?pauze", "pauze", "pause", "paused"])
    mismatch = bool_value(find_key(data, ["mismatch", "ct_mismatch", "dispatch_mismatch"])) \
        if data is not None else None
    if mismatch is None:
        mismatch = _text_flag(text, ["mismatch", r"ct[_\s-]?mismatch"])
    if pauze is True or mismatch is True:
        return False
    for match in matches:
        context = text[max(0, match.start() - 250):match.end() + 250]
        if NIGHT_CONTEXT_RE.search(context):
            return True
    return False


def collect_status_blocks(data, issue_text=""):
    """Alle v0.9.204-statusblokken uit 2B/JSON, met tekstfallback."""
    blocks = {
        "pendel": None, "twin": None, "eta": None, "bms_guard": None,
        "temp": None, "netlimiet": None, "besparing_counterfactual_eur": None,
    }
    if data is not None:
        for name, keys, kenmerken in (
            ("pendel", ["pendel", "pendel_wacht", "pendelwacht", "pendel_status"],
             ("gedetecteerd", "vergrendeld", "aantal", "drempel")),
            ("twin", ["twin_stagnatie", "twin_wacht", "twinwacht", "twin_status"],
             ("pct", "uren", "vergrendeld", "venster_uren")),
            ("eta", ["eta_wacht", "etawacht"],
             ("laatste_eta", "span_uren", "vergrendeld", "metingen")),
            ("bms_guard", ["bms_guard", "bmsguard"],
             ("actief", "bms_limiet_w", "gevraagd_w", "reden")),
        ):
            value = find_key(data, keys)
            if isinstance(value, dict) and any(k in value for k in kenmerken):
                blocks[name] = dict(value)
        blocks["besparing_counterfactual_eur"] = parse_number(
            find_key(data, ["besparing_counterfactual_eur", "counterfactual_eur"]))

    for name, labels in (
        ("pendel", ["Pendel-wacht", "Pendelwacht"]),
        ("twin", ["Twin-wacht", "Twinwacht"]),
        ("eta", ["Eta-wacht", "Etawacht"]),
        ("bms_guard", ["bms_guard", "BMS-guard", "BMS guard"]),
    ):
        blocks[name] = _merge_block(
            blocks[name], _text_json_after_label(issue_text, labels))

    # Temperatuur + eenheid: °F nooit dubbel omrekenen als de waarde al °C is.
    raw_temp = None
    source = None
    if data is not None:
        raw_temp = find_key(
            data, ["battery_temp_c", "battery_temp", "batterij_temp", "accu_temp", "temp"])
        source = find_key(
            data, ["temp_eenheid_bron", "temp_unit_source", "temperature_unit_source"])
    if source is None:
        match = re.search(
            r"temp[_\s-]?(?:eenheid|unit)[_\s-]?(?:bron|source)\s*[:=]\s*[\"']?([^\s|,;]+)",
            issue_text or "", re.I)
        if match:
            source = match.group(1)
    if source is None:
        match = re.search(r"temp[_\s-]?bron\s*[:=]\s*[\"']?([^\s|,;]+)",
                          issue_text or "", re.I)
        if match:
            source = match.group(1)
    if raw_temp is None:
        match = re.search(
            r"batterij[-\s_]?temp\s*[:=]\s*(-?[\d.,]+)\s*(°?\s*[CF])?",
            issue_text or "", re.I)
        if match:
            raw_temp = match.group(1) + (" " + match.group(2) if match.group(2) else "")
    temp_number = parse_number(raw_temp)
    bron = _normalize_temp_source(source)
    if bron is None and isinstance(raw_temp, str):
        bron = _normalize_temp_source(raw_temp)
    expliciet_f = bool(
        isinstance(raw_temp, str) and re.search(r"°?\s*f\b|fahrenheit", raw_temp, re.I))
    if data is not None and find_key(data, ["battery_temp_f"]) is not None:
        expliciet_f = True
    if temp_number is not None:
        converted = (bron == "°f" and expliciet_f)
        waarde_c = ((temp_number - 32.0) * 5.0 / 9.0) if converted else temp_number
        blocks["temp"] = {
            "waarde": temp_number, "bron": bron,
            "waarde_c": round(waarde_c, 2), "omgerekend": converted,
        }

    # Netlimiet: per fase en totaal, inclusief 3-fase-detectie.
    per_fase = totaal = fasen = None
    if data is not None:
        per_fase = parse_number(find_key(
            data, ["netlimiet_per_fase_w", "netlimiet_fase_w", "per_fase_w",
                   "max_per_fase_w"]))
        totaal = parse_number(find_key(
            data, ["netlimiet_totaal_w", "netlimiet_w", "max_net_w"]))
        fasen = parse_number(find_key(
            data, ["aantal_fasen", "fasen", "fase_aantal"]))
        drie = find_key(data, ["is_drie_fase", "drie_fase", "drie_fase_aansluiting"])
        if fasen is None and drie is not None:
            fasen = 3 if bool_value(drie) else 1
    text = issue_text or ""
    match = re.search(r"\bfase\s*=\s*(-?\d+(?:[.,]\d+)?)\s*W", text, re.I)
    if match and per_fase is None:
        per_fase = parse_number(match.group(1))
    match = re.search(r"\btotaal\s*=\s*(-?\d+(?:[.,]\d+)?)\s*W", text, re.I)
    if match and totaal is None:
        totaal = parse_number(match.group(1))
    if fasen is None:
        match = re.search(r"\b([13])\s*-\s*fase\b", text, re.I)
        if match:
            fasen = int(match.group(1))
    if fasen is None and per_fase and totaal:
        fasen = 3 if totaal / per_fase > 2.5 else 1
    if per_fase is not None or totaal is not None or fasen is not None:
        consistent = None
        if per_fase is not None and totaal is not None and fasen:
            consistent = abs(per_fase * fasen - totaal) <= max(150.0, 0.1 * abs(totaal))
        blocks["netlimiet"] = {
            "per_fase_w": per_fase, "totaal_w": totaal,
            "fasen": int(fasen) if fasen else None, "consistent": consistent,
        }

    if blocks["besparing_counterfactual_eur"] is None:
        match = re.search(
            r"besparing[_\s-]?counterfactual[_\s-]?eur\s*[:=]\s*(-?\d+(?:[.,]\d+)?)",
            text, re.I)
        if match:
            blocks["besparing_counterfactual_eur"] = parse_number(match.group(1))
    return blocks


def pendel_detected(blocks, issue_text=""):
    pendel = blocks.get("pendel") or {}
    aantal = parse_number(pendel.get("gedetecteerd"))
    if aantal is not None and aantal > 0:
        return True
    return bool(re.search(r"PENDEL\s+gedetecteerd", issue_text or "", re.I))


def block_locked(blocks, name):
    block = blocks.get(name) or {}
    return bool_value(block.get("vergrendeld")) is True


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


# Een CT-context is alleen een écht CT-signaal: het losse woord "CT"
# (bijv. "CT-plausibiliteit"), stroomklem, current clamp of CT-plausibiliteit.
# `ct[\s_-]` matchte ook "contract_status" en gaf daardoor op élk rapport een
# valse waarschuwing.
CT_CONTEXT_RE = re.compile(
    r"(?:^|[^a-z])ct(?![a-z])(?![_\s-]?fase_balans)|stroomklem|"
    r"current[_\s-]?clamp|ct[_\s-]?plausib", re.IGNORECASE)
CT_STERK_RE = re.compile(
    r"implaus|omgekeerd|reversed|negatief|negative|ongeldig|tegengesteld",
    re.IGNORECASE)
# Alleen een mismatch die écht aan staat telt; `"mismatch": false` niet.
CT_MISMATCH_TEKST_RE = re.compile(
    r"mismatch\s*[:=]\s*[\"']?(?:true|ja|1|[1-9]\d*)", re.IGNORECASE)


def ct_mismatch_actief(data, text=""):
    """True als een mismatch-veld daadwerkelijk true of een getal > 0 is."""
    waarde = (find_key(data, ["mismatch", "ct_mismatch", "dispatch_mismatch"])
              if data is not None else None)
    if bool_value(waarde) is True:
        return True
    getal = parse_number(waarde)
    if getal is not None and getal > 0:
        return True
    return bool(CT_MISMATCH_TEKST_RE.search(text or ""))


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


def compute_labels(data, valid, issue_text="", hardware=None, blocks=None):
    """Automatische GitHub-labels op basis van de bevindingen."""
    labels = ["rapport-compleet" if valid else "rapport-incompleet"]

    founder = founder_id(issue_text)
    if founder == "FOUNDER-0000":
        labels.append("FOUNDER_OPRICHTER")
    elif founder:
        labels.append("FOUNDER_TESTER")

    if unavailable_sensors(data, issue_text):
        labels.append("hardware-setup")

    if not valid:
        return labels

    flat = json.dumps(data, ensure_ascii=False).lower() if data is not None else ""
    warn_text = "\n".join(warning_items(data)).lower() if data is not None else ""
    both = flat + "\n" + warn_text + "\n" + (issue_text or "").lower()

    blocks = blocks or collect_status_blocks(data, issue_text)

    if hardware_incomplete(hardware):
        labels.append("HW_TEST_ONVOLLEDIG")
    elif hardware_soc_blocked(hardware):
        labels.append("HW_TEST_SOC_OVERGESLAGEN")

    if pendel_detected(blocks, issue_text):
        labels.append("PENDEL_WACHT_INGEGREPEN")
    if block_locked(blocks, "twin"):
        labels.append("TWIN_WACHT_VERGRENDELD")
    if block_locked(blocks, "eta"):
        labels.append("ETA_WACHT_VERGRENDELD")
    if bool_value((blocks.get("bms_guard") or {}).get("actief")) is True:
        labels.append("BMS_GUARD_ACTIEF")
    if (blocks.get("netlimiet") or {}).get("consistent") is False:
        labels.append("NETLIMIET_INCONSISTENT")
    if night_timeout_transient(data, issue_text):
        labels.append("HA_TIMEOUT_TRANSIENT")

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
    if ("CT_FASE_BALANS_INFO" not in labels
            and CT_CONTEXT_RE.search(both)
            and (CT_STERK_RE.search(both)
                 or ct_mismatch_actief(data, both))):
        labels.append("CT_OMGEKEERD")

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
    "HW_TEST_SOC_OVERGESLAGEN":
        "Hardware-test veilig overgeslagen omdat de accu-SoC buiten het veilige "
        "bereik lag voor een laad-/ontlaadpuls (ARVIS blokkeert onder 20% en boven 90%). "
        "Wacht tot de accu boven ~20–30% is geladen en draai de test opnieuw. "
        "Dit is een veilige voorzorgsblokkade, geen hardwarefout.",
    "PENDEL_WACHT_INGEGREPEN":
        "Zelf-genezende PendelWacht greep veilig in na >10 mode-wissels/uur "
        "(bijv. micro-pieken in zero_export) en zette de omvormer in standby.",
    "TWIN_WACHT_VERGRENDELD":
        "Twin-wacht is vergrendeld: de leervoortgang bleef over een volledig venster "
        "onder de drempel. De twin is veilig gereset; controleer de leeruren en het percentage.",
    "ETA_WACHT_VERGRENDELD":
        "Eta-wacht is vergrendeld: de accu-eta bleef over een volledig venster vrijwel "
        "constant. ARVIS heeft veilig één kalibratiecyclus geforceerd.",
    "BMS_GUARD_ACTIEF":
        "De BMS-guard begrenst het gevraagde vermogen tot de actuele BMS-limiet. "
        "Dit is accubescherming, geen fout.",
    "NETLIMIET_INCONSISTENT":
        "De per-fase netlimiet maal het aantal fasen wijkt af van de totale netlimiet. "
        "Controleer de netaansluiting (bijv. 3x25A = 17.250 W, 5.750 W per fase).",
    "HA_TIMEOUT_TRANSIENT":
        "Eenmalige TimeoutError/websocket-timeout rond 04:00 tijdens een HA-backup of "
        "recorder-onderhoud. Home Assistant herstelde dit automatisch; geen ARVIS-storing.",
    "FOUNDER_OPRICHTER":
        "ARVIS-oprichter (FOUNDER-0000) — prioriteit voor Brightlands-validatie.",
    "FOUNDER_TESTER":
        "Tweakers Founding Tester — prioriteit voor Brightlands-validatie.",
    "CT_OMGEKEERD":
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

# Alle labels die de triage zelf beheert. De workflow verwijdert labels uit deze
# lijst die niet meer in triage_labels.txt staan (reconciliatie). De oude naam
# ct-waarschuwing staat erbij zodat die eenmalig wordt opgeruimd.
MANAGED_LABELS = frozenset({
    "rapport-compleet", "rapport-incompleet",
    "FOUNDER_OPRICHTER", "FOUNDER_TESTER",
    "hardware-setup", "HW_TEST_ONVOLLEDIG", "HW_TEST_SOC_OVERGESLAGEN",
    "PENDEL_WACHT_INGEGREPEN", "TWIN_WACHT_VERGRENDELD",
    "ETA_WACHT_VERGRENDELD", "BMS_GUARD_ACTIEF",
    "NETLIMIET_INCONSISTENT", "HA_TIMEOUT_TRANSIENT",
    "DISPATCH_SIGN_MISMATCH", "HA_RESTART_TRANSIENT",
    "CT_FASE_BALANS_INFO", "CT_OMGEKEERD", "SHADOW_MODE_ACTIEF",
    "leermodus", "dispatch-mismatch", "discharge-blokkade",
    "ct-waarschuwing",
})


def _label_meanings(labels):
    lines = []
    for label in labels:
        meaning = LABEL_MEANINGS.get(label)
        if meaning:
            lines.append("- **%s** — %s" % (label, meaning))
    return lines


# ---------- samenvatting ----------

def core_rows(data, issue_text=""):
    rows = [
        ("Versie", ["version", "arvis_version", "versie"],
         [r"(?im)^\s*versie\s*[:=]\s*(.+)$"]),
        ("Driver / Profiel", ["driver", "driver_name", "profiel", "profile", "stuurprogramma"],
         [r"(?im)^\s*driver(?:/profiel)?\s*[:=]\s*(.+)$"]),
        ("Actie", ["action", "actie", "current_action", "mode"],
         [r"(?im)^\s*(?:huidige\s+)?actie\s*[:=]\s*(.+)$"]),
        ("Gezondheid", ["health", "gezondheid", "health_status", "status"],
         [r"(?im)^\s*(?:[-*]\s*)?gezondheid\s*[:=]\s*(.+)$"]),
        ("Batterij-temp",
         ["battery_temp_c", "battery_temp", "batterij_temp", "temp_c", "temperature_c",
          "battery_temperature", "temp"],
         [r"(?im)^\s*batterij[-\s_]?temp\s*[:=]\s*(.+)$"]),
        ("SoC", ["soc_pct", "soc", "SoC", "soc_percent", "state_of_charge", "laadpercentage"],
         [r"(?im)\bsoc\b\s*[:=]\s*([^|\n]+)"]),
        ("ETA-status (leermodus)", ["eta", "eta_status", "battery_eta", "batterij_eta"],
         [r"(?im)^\s*batterij-eta\s*[:=]\s*(.+)$"]),
        ("2R2C-status (leermodus)",
         ["2r2c_status", "2r2c", "2R2C", "2r2c_twin", "twin_status", "thermal_twin_status"],
         [r"(?im)^\s*2r2c\s+status\s*[:=]\s*(.+)$"]),
        ("Dispatch-mismatch", ["mismatch", "ct_mismatch", "dispatch_mismatch"],
         [r"(?im)\bmismatch\s*[:=]\s*([^|\n]+)"]),
        ("Discharge-blokkade", ["discharge_blockade", "discharge-blokkade", "discharge_blocked",
                                "ontladen_geblokkeerd", "blockade", "blocked"],
         [r"(?im)^\s*discharge-blokkade\s*[:=]\s*(.+)$"]),
    ]
    result = []
    for label, candidates, patterns in rows:
        value = pick_value(data, candidates)
        if label == "Gezondheid":
            # De exacte gezondheidsregel uit sectie 1 is betrouwbaarder dan een
            # willekeurig genest "status"-veld.
            value = text_field(issue_text, patterns) or value
        elif value is None:
            value = text_field(issue_text, patterns)
        result.append((label, value))
    return result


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
        ("Hardware-test error_code", hardware.get("error_code")),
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
        return md_cell(warnings)
    if isinstance(warnings, list):
        if not warnings:
            return "Geen recente waarschuwingen."
        lines = []
        for item in warnings[-10:]:
            lines.append("- " + md_cell(item, 300))
        return "\n".join(lines)
    return md_cell(warnings)


def _status_text(value):
    if value is None or value == "":
        return "—"
    if isinstance(value, bool):
        return "ja" if value else "nee"
    return compact(value, 120)


def status_rows(blocks, founder=None):
    """Leesbare regels voor de v0.9.204-statusblokken."""
    blocks = blocks or {}
    rows = []

    pendel = blocks.get("pendel") or {}
    if pendel:
        rows.append((
            "Pendel-wacht",
            "gedetecteerd=%s · vergrendeld=%s · aantal=%s · modus=%s" % (
                _status_text(pendel.get("gedetecteerd")),
                _status_text(pendel.get("vergrendeld")),
                _status_text(pendel.get("aantal")),
                _status_text(pendel.get("laatste_modus"))),
        ))
    twin = blocks.get("twin") or {}
    if twin:
        rows.append((
            "Twin-wacht",
            "pct=%s · uren=%s · vergrendeld=%s" % (
                _status_text(twin.get("pct")), _status_text(twin.get("uren")),
                _status_text(twin.get("vergrendeld"))),
        ))
    eta = blocks.get("eta") or {}
    if eta:
        rows.append((
            "Eta-wacht",
            "laatste_eta=%s · span_uren=%s · vergrendeld=%s" % (
                _status_text(eta.get("laatste_eta")), _status_text(eta.get("span_uren")),
                _status_text(eta.get("vergrendeld"))),
        ))
    guard = blocks.get("bms_guard") or {}
    if guard:
        rows.append((
            "BMS-guard",
            "actief=%s · limiet=%s W · gevraagd=%s W · reden=%s" % (
                _status_text(guard.get("actief")), _status_text(guard.get("bms_limiet_w")),
                _status_text(guard.get("gevraagd_w")), _status_text(guard.get("reden"))),
        ))
    temp = blocks.get("temp") or {}
    if temp:
        suffix = ""
        if temp.get("bron") == "°f":
            suffix = (" (omgerekend uit °F)" if temp.get("omgerekend")
                      else " (bron °F, al genormaliseerd)")
        rows.append(("Batterij-temp", "%s °C%s" % (_status_text(temp.get("waarde_c")), suffix)))
    net = blocks.get("netlimiet") or {}
    if net:
        fase_tekst = ("%s-fase" % net.get("fasen")) if net.get("fasen") else "fase onbekend"
        rows.append((
            "Netlimiet",
            "%s · fase=%s W · totaal=%s W%s" % (
                fase_tekst, _status_text(net.get("per_fase_w")),
                _status_text(net.get("totaal_w")),
                " · INCONSISTENT" if net.get("consistent") is False else ""),
        ))
    besparing = blocks.get("besparing_counterfactual_eur")
    if besparing is not None:
        rows.append(("Besparing (counterfactual)", "EUR %.2f" % besparing))
    if founder:
        rows.append(("Founder-ID", founder))
    return rows


def triage_notes(labels, hardware=None, blocks=None, issue_text=""):
    """Korte, expliciete uitleg naast de labels (voor tester en oprichter)."""
    blocks = blocks or {}
    notes = []
    if "PENDEL_WACHT_INGEGREPEN" in labels:
        notes.append(
            "**Pendel-wacht:** Zelf-genezende PendelWacht greep veilig in na "
            ">10 mode-wissels/uur (bijv. micro-pieken in zero_export) en zette de "
            "omvormer in standby.")
    if "HW_TEST_SOC_OVERGESLAGEN" in labels:
        notes.append(
            "**Hardware-test (1B):** veilig overgeslagen omdat de accu-SoC te laag was "
            "voor een ontlaadpuls (`geblokkeerd_soc`). Dit is geen hardwarefout: wacht tot "
            "de accu boven ~30% is geladen en draai de test opnieuw.")
    if "HA_TIMEOUT_TRANSIENT" in labels:
        notes.append(
            "**Nachtelijke HA-timeout:** eenmalige `TimeoutError`/"
            "`websocket: Connection timed out` rond 04:00 tijdens een HA-backup of "
            "recorder-onderhoud, terwijl `gezondheid_pauze=False` en `mismatch=False` "
            "zijn. Home Assistant herstelde dit automatisch; geen kritieke storing.")
    return notes


def build_summary(data, labels, source, hardware=None, founder=None, issue_text="",
                 blocks=None):
    blocks = blocks or collect_status_blocks(data or {}, issue_text)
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
        rol = "Oprichter" if founder == "FOUNDER-0000" else "Founding Tester"
        lines += ["> **%s %s** — prioriteit voor Brightlands-validatie." % (rol, founder), ""]

    meanings = _label_meanings(labels)
    if meanings:
        lines += ["## Triage-bevindingen", ""] + meanings + [""]

    notes = triage_notes(labels, hardware, blocks, issue_text)
    if notes:
        lines += ["## Toelichting per bevinding", ""] + notes + [""]

    notice = unavailable_notice(data, issue_text)
    if notice:
        lines += [notice, ""]

    core = [(label, value) for label, value in core_rows(data or {}, issue_text)
            if value is not None and compact(value) != "—"]
    if core:
        lines += ["## 10-seconden samenvatting", "", "| Onderdeel | Waarde |", "|---|---|"]
        for label, value in core:
            lines.append("| %s | %s |" % (label, md_cell(value)))

    hw_rows = hardware_rows(hardware)
    if hw_rows:
        lines += ["## Hardware-test (1B)", "", "| Onderdeel | Waarde |", "|---|---|"]
        for label, value in hw_rows:
            lines.append("| %s | %s |" % (label, md_cell(value)))

    extra_rows = status_rows(blocks, founder)
    if extra_rows:
        lines += ["", "## Status- en bewakingsblokken", "", "| Onderdeel | Waarde |", "|---|---|"]
        for label, value in extra_rows:
            lines.append("| %s | %s |" % (label, md_cell(value)))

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
        "Dit ticket heeft daarom het label `rapport-incompleet` gekregen. Plak de "
        "volledige tekst van het gedownloade `.txt`-bestand alsnog in dit ticket (of in "
        "een reactie hieronder). "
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
        "Plak de volledige tekst van uw gedownloade `.txt`-diagnosebestand in dit ticket "
        "(of in een reactie hieronder), of plak het volledige, ongekorte rapport opnieuw. "
        "Zodra het rapport leesbaar is, draait de automatische triage opnieuw.\n"
        + notice_block +
        "\nvalid=false\n"
    )


def is_support_template(text):
    """True als het issue via .github/ISSUE_TEMPLATE/support.yml is aangemaakt."""
    text = text or ""
    return sum(1 for marker in SUPPORT_TEMPLATE_MARKERS if marker in text) >= 2


def write_output(summary_md, valid, labels, source=None, findings=None,
                 support_template=False):
    with open("report_summary.md", "w", encoding="utf-8") as fh:
        fh.write(summary_md)
        if not summary_md.endswith("\n"):
            fh.write("\n")

    with open("triage_labels.txt", "w", encoding="utf-8") as fh:
        for label in labels:
            fh.write(label + "\n")

    with open("triage_result.json", "w", encoding="utf-8") as fh:
        json.dump(
            {"valid": valid, "labels": labels,
             "managed_labels": sorted(MANAGED_LABELS),
             "support_template": bool(support_template),
             "source": source, "findings": findings or []},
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
            fh.write("support_template=%s\n" % ("true" if support_template else "false"))
    print(flag)
    print(labels_flag)
    return 0


# ---------- hoofdprogramma ----------

def main(argv):
    issue_text = read_issue_text(argv)
    support_template = is_support_template(issue_text)
    founder = founder_id(issue_text)
    hardware = collect_hardware(None, issue_text)
    payload = extract_b64_payload(issue_text)

    if payload is None and not hardware["present"]:
        labels = compute_labels(None, False, issue_text, None)
        return write_output(rejection_summary(issue_text), False, labels, source=None,
                            support_template=support_template)

    data = None
    source = "hardware" if payload is None else "diagnose"
    if payload is not None:
        try:
            data = decode_b64_payload(payload)
        except (ValueError, zlib.error, json.JSONDecodeError, UnicodeDecodeError) as exc:
            safe_exc = str(exc).splitlines()[0][:200] if str(exc) else exc.__class__.__name__
            labels = compute_labels(None, False, issue_text, None)
            return write_output(unreadable_summary(safe_exc, issue_text), False, labels,
                                source="diagnose", support_template=support_template)
        if not isinstance(data, dict):
            labels = compute_labels(None, False, issue_text, None)
            return write_output(
                unreadable_summary("geen JSON-object in het B64-blok", issue_text), False, labels,
                source="diagnose", support_template=support_template,
            )
        if START_MARKER not in issue_text and END_MARKER not in issue_text:
            source = "json"
        hardware = collect_hardware(data, issue_text)

    blocks = collect_status_blocks(data, issue_text)
    labels = compute_labels(data, True, issue_text, hardware, blocks)
    findings = [label for label in labels
                if label not in ("rapport-compleet", "rapport-incompleet")]
    summary = build_summary(data, labels, source, hardware, founder, issue_text, blocks)
    return write_output(summary, True, labels, source=source, findings=findings,
                        support_template=support_template)


if __name__ == "__main__":
    sys.exit(main(sys.argv))
