#!/usr/bin/env python3
"""Analyseer de body van een GitHub Issue op een geldig ARVIS-diagnoserapport.

Alleen standaardbibliotheek (re, base64, zlib, json, sys, os).

Invoer, in deze volgorde:
1. Argument is een bestaand bestand -> dat bestand wordt gelezen.
2. Argument is geen bestand -> het argument zelf wordt als tekst gebruikt.
3. Anders: omgevingsvariabele ISSUE_BODY.
4. Anders: stdin.

Uitvoer:
- report_summary.md met ofwel de weigermelding (valid=false) of de
  Markdown-samenvatting van de kernwaarden (valid=true). Bovenaan staat een
  HTML-comment-marker waarmee de workflow een bestaande bot-reactie kan
  herkennen en bijwerken in plaats van duplicaten te plaatsen.
- triage_labels.txt (een label per regel) en triage_result.json met
  {"valid": ..., "labels": [...]} voor de workflow en lokale tests.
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
        if text in ("true", "yes", "ja", "actief", "active", "blocked", "geblokkeerd", "1"):
            return True
        if text in ("false", "no", "nee", "inactief", "inactive", "niet geblokkeerd", "not blocked", "geen", "0"):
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


def compute_labels(data, valid):
    """Automatische GitHub-labels op basis van de bevindingen."""
    labels = ["rapport-compleet" if valid else "rapport-incompleet"]
    if not valid or data is None:
        return labels
    flat = json.dumps(data, ensure_ascii=False).lower()
    warn_text = "\n".join(warning_items(data)).lower()
    both = flat + "\n" + warn_text

    if re.search(r"ct_|stroomklem|current[_\s-]?clamp|plausib", both) and re.search(
        r"implaus|omgekeerd|reversed|negatief|negative|ongeldig|mismatch", both
    ):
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

    return labels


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


def write_output(summary_md, valid, labels):
    with open("report_summary.md", "w", encoding="utf-8") as fh:
        fh.write(summary_md)
        if not summary_md.endswith("\n"):
            fh.write("\n")

    with open("triage_labels.txt", "w", encoding="utf-8") as fh:
        for label in labels:
            fh.write(label + "\n")

    with open("triage_result.json", "w", encoding="utf-8") as fh:
        json.dump({"valid": valid, "labels": labels}, fh, ensure_ascii=False, indent=2)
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


# De samenvattingen staan in de tekst (markdown) zelf, zodat de workflow
# op de inhoud van report_summary.md kan beslissen.

def rejection_summary():
    return (
        BOT_MARKER + "\n"
        "# ARVIS Support — diagnoserapport ontbreekt\n"
        "\n"
        "Bedankt voor uw ticket! Helaas hebben wij in uw bericht geen geldig "
        "**ARVIS DIAGNOSE RAPPORT** gevonden: het verplichte `ARVIS_DIAG_B64`-blok "
        f"(tussen `{START_MARKER}` en `{END_MARKER}`) ontbreekt. Dit ticket heeft "
        "daarom het label `rapport-incompleet` gekregen.\n"
        "\n"
        "Geen zorgen — sleep uw gedownloade `.txt`-diagnosebestand alsnog in dit "
        "ticket (of in een reactie hieronder), of plak de volledige tekst uit het "
        "ARVIS Support-portaal. Zodra het rapport erbij staat, draait de "
        "automatische triage opnieuw en helpen wij u direct verder met de "
        "uitgepakte diagnose.\n"
        "\n"
        "valid=false\n"
    )


def decode_summary(issue_text):
    match = re.search(
        re.escape(START_MARKER) + r"(.*?)" + re.escape(END_MARKER),
        issue_text,
        re.DOTALL,
    )
    payload = re.sub(r"\s+", "", match.group(1))
    # Robuust tegen ontbrekende padding.
    payload += "=" * (-len(payload) % 4)
    decoded = zlib.decompress(base64.b64decode(payload))
    data = json.loads(decoded.decode("utf-8"))

    rows = [
        ("Versie", ["version", "arvis_version", "versie"]),
        ("Driver / Profiel", ["driver", "driver_name", "profiel", "profile", "stuurprogramma"]),
        ("Actie", ["action", "actie", "current_action", "mode"]),
        ("Gezondheid", ["health", "gezondheid", "health_status", "status"]),
        ("Batterij-temp", ["battery_temp", "batterij_temp", "battery_temperature", "temp"]),
        ("SoC", ["soc", "SoC", "state_of_charge", "laadpercentage"]),
        ("ETA-status (leermodus)", ["eta", "eta_status", "battery_eta", "batterij_eta"]),
        ("2R2C-status (leermodus)", ["2r2c_status", "2r2c", "2R2C", "2r2c_twin", "twin_status", "thermal_twin_status"]),
        (
            "Dispatch-mismatch",
            ["mismatch", "ct_mismatch", "dispatch_mismatch"],
        ),
        (
            "Discharge-blokkade",
            ["discharge_blockade", "discharge-blokkade", "discharge_blocked",
             "ontladen_geblokkeerd", "blockade", "blocked"],
        ),
    ]
    lines = [
        BOT_MARKER,
        "# ARVIS Diagnose — samenvatting",
        "",
        "| Onderdeel | Waarde |",
        "|---|---|",
    ]
    for label, candidates in rows:
        lines.append(f"| {label} | {compact(find_key(data, candidates))} |")

    lines += [
        "",
        "## Laatste waarschuwingen",
        "",
        format_warnings(data),
        "",
        "valid=true",
        "",
    ]
    return "\n".join(lines), data


# ---------- hoofdprogramma ----------

def main(argv):
    issue_text = read_issue_text(argv)

    if START_MARKER not in issue_text or END_MARKER not in issue_text:
        return write_output(rejection_summary(), False, compute_labels(None, False))

    try:
        summary, data = decode_summary(issue_text)
    except (ValueError, zlib.error, json.JSONDecodeError, UnicodeDecodeError) as exc:
        safe_exc = str(exc).splitlines()[0][:200] if str(exc) else exc.__class__.__name__
        summary = (
            BOT_MARKER + "\n"
            "# ARVIS Support — diagnoserapport niet leesbaar\n"
            "\n"
            f"Het `ARVIS_DIAG_B64`-blok in uw bericht kon niet worden uitgepakt ({safe_exc}). "
            "Sleep uw gedownloade `.txt`-diagnosebestand in dit ticket (of in een "
            "reactie hieronder), of plak het volledige, ongekorte rapport opnieuw. "
            "Zodra het rapport leesbaar is, draait de automatische triage opnieuw.\n"
            "\n"
            "valid=false\n"
        )
        return write_output(summary, False, compute_labels(None, False))

    return write_output(summary, True, compute_labels(data, True))


if __name__ == "__main__":
    sys.exit(main(sys.argv))
