# Security Policy / Veiligheidsbeleid

## Nederlands

### Responsible disclosure

Wij nemen de veiligheid van het **ARVIS Support-portaal** (deze repository,
inclusief de GitHub Pages-webapp) en van de **commerciële ARVIS Home Assistant
Add-on** serieus. Dat geldt ook voor de **Ed25519-licentievalidatie** van ARVIS.

- **Meld kwetsbaarheden nooit via openbare GitHub Issues, Discussions,
  pull requests of sociale media.**
- Mail naar **dev@arrowenergie.nl** met een duidelijke omschrijving, stappen om
  het probleem te reproduceren, de impact en eventueel een proof-of-concept.
- U ontvangt op werkdagen doorgaans **binnen 48–72 uur** een eerste reactie.
  Complexe meldingen kunnen daarna meer tijd vragen; wij houden u op de hoogte.
- Geef ons redelijke tijd om het probleem te onderzoeken en op te lossen
  voordat u uw bevindingen openbaar maakt. Wij stemmen de openbaarmaking graag
  met u af.
- Doe alleen veilig en legaal onderzoek: richt geen schade aan, schend de
  privacy van anderen niet, verstoer de werking van systemen niet en test
  uitsluitend op uw eigen installatie.
- Deel geen persoonsgegevens, sleutels of licentiegegevens van anderen in uw
  melding.

### Wat wij van u vragen

Vermeld waar mogelijk: de ARVIS-versie, de Home Assistant-versie, het
betrokken onderdeel (supportportaal, add-on of licentievalidatie), de ernst,
reproductiestappen en relevante logregels met gevoelige gegevens weggelaten.

### Privacy van diagnosebestanden

De webapp in `docs/index.html` verwerkt diagnoserapporten **volledig
client-side in uw browser**: er wordt niets naar een server verzonden. Voordat
een AI-prompt wordt gekopieerd, worden gevoelige waarden automatisch
gemaskeerd, waaronder Ed25519-sleutels, API-tokens/JWT's, e-mailadressen,
GPS-coördinaten en interne IP-adressen. Controleer een rapport altijd zelf
voordat u het met wie dan ook deelt.

### Ondersteunde versies

| Onderdeel | Ondersteund |
|---|---|
| ARVIS Support-portaal (`main`) | ✅ |
| ARVIS Home Assistant Add-on (actuele releaseserie) | ✅ |
| Oudere ARVIS-releases | ❌ — update eerst |

## English

### Responsible disclosure

We take the security of the **ARVIS Support Portal** (this repository,
including the GitHub Pages web app) and the **commercial ARVIS Home Assistant
Add-on** seriously, including the **Ed25519 license validation** used by ARVIS.

- **Never report vulnerabilities through public GitHub Issues, Discussions,
  pull requests or social media.**
- Email **dev@arrowenergie.nl** with a clear description, reproduction steps,
  impact and, if possible, a proof of concept.
- On business days you can expect an initial response **within 48–72 hours**.
  Complex reports may take longer after that; we will keep you informed.
- Please give us reasonable time to investigate and fix the issue before
  disclosing it publicly. We are happy to coordinate disclosure with you.
- Only conduct safe and lawful research: do not cause damage, violate other
  people's privacy, disrupt systems, or test anything other than your own
  installation.
- Do not include other people's personal data, keys or license details in your
  report.

### What to include

Where possible: ARVIS version, Home Assistant version, affected component
(support portal, add-on or license validation), severity, reproduction steps
and relevant log lines with sensitive data removed.

### Diagnostic file privacy

The web app in `docs/index.html` processes diagnostic reports **entirely
client-side in your browser**: nothing is sent to a server. Before an AI prompt
is copied, sensitive values are automatically masked, including Ed25519 keys,
API tokens/JWTs, email addresses, GPS coordinates and internal IP addresses.
Always review a report yourself before sharing it with anyone.

### Supported versions

| Component | Supported |
|---|---|
| ARVIS Support Portal (`main`) | ✅ |
| ARVIS Home Assistant Add-on (current release series) | ✅ |
| Older ARVIS releases | ❌ — update first |
