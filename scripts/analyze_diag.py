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
  Markdown-samenvatting van de kernwaarden (valid=true).
- Indien $GITHUB_OUTPUT gezet is: `valid=...` ook daarheen geschreven.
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


def compact(value, limit=300):
    if value is None:
        return "—"
    if isinstance(value, (dict, list)):
        value = json.dumps(value, ensure_ascii=False)
    text = str(value).strip()
    if len(text) > limit:
        text = text[:limit].rstrip() + " …"
    return text.replace("\n", " ") or "—"


def format_warnings(data):
    warnings = find_key(
        data, ["warnings", "waarschuwingen", "last_warnings", "recent_warnings"]
    )
    if warnings is None:
        return "Geen waarschuwingen gevonden."
    if isinstance(warnings, str):
        return warnings
    if isinstance(warnings, list):
        if not warnings:
            return "Geen recente waarschuwingen."
        lines = []
        for item in warnings[-10:]:
            lines.append("- " + compact(item, 300))
        return "\n".join(lines)
    return compact(warnings)


def write_output(summary_md, valid):
    with open("report_summary.md", "w", encoding="utf-8") as fh:
        fh.write(summary_md)
        if not summary_md.endswith("\n"):
            fh.write("\n")

    flag = "valid=true" if valid else "valid=false"
    github_output = os.environ.get("GITHUB_OUTPUT")
    if github_output:
        with open(github_output, "a", encoding="utf-8") as fh:
            fh.write(flag + "\n")
    print(flag)
    return 0


# De samenvattingen staan in de tekst (markdown) zelf, zodat de workflow
# op de inhoud van report_summary.md kan beslissen.

def rejection_summary():
    return (
        "# ARVIS Support — diagnoserapport ontbreekt\n"
        "\n"
        "Bedankt voor uw ticket! Helaas hebben wij in uw bericht geen geldig "
        "**ARVIS DIAGNOSE RAPPORT** gevonden: het verplichte `ARVIS_DIAG_B64`-blok "
        f"(tussen `{START_MARKER}` en `{END_MARKER}`) ontbreekt.\n"
        "\n"
        "Zonder dit rapport kunnen wij uw installatie niet beoordelen, dus dit "
        "ticket wordt automatisch gesloten. Geen zorgen — voeg het volledige "
        "rapport toe en open gerust een nieuw ticket, dan helpen wij u direct "
        "verder.\n"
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
        ("Driver", ["driver", "driver_name", "stuurprogramma"]),
        ("Actie", ["action", "actie", "current_action", "mode"]),
        ("Gezondheid", ["health", "gezondheid", "health_status", "status"]),
        ("Batterij-temp", ["battery_temp", "batterij_temp", "battery_temperature", "temp"]),
        ("SoC", ["soc", "SoC", "state_of_charge", "laadpercentage"]),
        ("ETA-status (leermodus)", ["eta", "eta_status", "battery_eta", "batterij_eta"]),
        ("2R2C-status", ["2r2c_status", "2r2c", "2R2C", "2r2c_twin", "twin_status", "thermal_twin_status"]),
    ]
    lines = [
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
    return "\n".join(lines)


# ---------- hoofdprogramma ----------

def main(argv):
    issue_text = read_issue_text(argv)

    if START_MARKER not in issue_text or END_MARKER not in issue_text:
        return write_output(rejection_summary(), valid=False)

    try:
        summary = decode_summary(issue_text)
    except (ValueError, zlib.error, json.JSONDecodeError, UnicodeDecodeError) as exc:
        safe_exc = str(exc).splitlines()[0][:200] if str(exc) else exc.__class__.__name__
        summary = (
            "# ARVIS Support — diagnoserapport niet leesbaar\n"
            "\n"
            f"Het `ARVIS_DIAG_B64`-blok in uw bericht kon niet worden uitgepakt ({safe_exc}). "
            "Dit ticket wordt daarom automatisch gesloten. Plak het volledige, "
            "ongekorte rapport opnieuw in een nieuw ticket, dan helpen wij u "
            "direct verder.\n"
            "\n"
            "valid=false\n"
        )
        return write_output(summary, valid=False)

    return write_output(summary, valid=True)


if __name__ == "__main__":
    sys.exit(main(sys.argv))
