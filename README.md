# ARVIS Support

> **1-klik Support Web-app:** <https://markvliegen2-arch.github.io/arvis-support/> — plak uw diagnoserapport, bekijk direct de status en kopieer met één klik de complete AI-analyse prompt. 100% lokaal in uw browser; er wordt niets verzonden.

Welkom bij het ondersteuningportaal voor het **ARVIS Home Energy Management System**.

Heeft u een vraag, ziet u iets onverwachts in uw ARVIS-installatie, of werkt er iets niet zoals verwacht? Dan helpen wij u graag verder. Om u snel en correct te kunnen helpen, hebben wij altijd het diagnoserapport van uw systeem nodig. Zonder dat rapport kunnen wij uw situatie niet goed beoordelen.

## Zo krijgt u support — 2 opties

### Optie 1: Plak uw diagnoserapport in de 1-klik AI Support-Bot (aanbevolen)

De snelste manier:

1. Open de ARVIS AI Support-Bot op onze website.
2. Kopieer daar het volledige **ARVIS DIAGNOSE RAPPORT** van uw systeem.
3. Plak het rapport in de Support-Bot en klik op verzenden.

De bot leest het rapport uit en geeft u direct antwoord in duidelijke taal, met hooguit twee concrete vervolgstappen. U hoeft zelf niets te installeren of te begrijpen van de technische details in het rapport.

### Optie 2: Open een GitHub Issue

Wilt u liever schriftelijk contact via GitHub? Open dan een issue via het supportformulier in deze repository.

Let op: het formulier vraagt om twee verplichte gegevens:

1. Een korte omschrijving van uw vraag of observatie.
2. Een **diagnosebestand**: het volledige **ARVIS DIAGNOSE RAPPORT** (`arvis_diagnose_*.txt` of `diag.json`), inclusief het blok tussen:

```
=== ARVIS_DIAG_B64_START ===
... (versleutelde diagnosegegevens) ...
=== ARVIS_DIAG_B64_END ===
```

Dit blok bevat de `ARVIS_DIAG_B64`-gegevens die nodig zijn om uw installatie automatisch uit te lezen. Plak het rapport altijd in zijn geheel — dus inclusief de regels `=== ARVIS_DIAG_B64_START ===` en `=== ARVIS_DIAG_B64_END ===`.

**Alleen het hardware-testrapport?** Dat kan ook: `hardware_test_audit.txt` met de sectie `1B. HARDWARE-TEST AUDIT` wordt op dezelfde manier herkend en getrieerd.

**Sensoren `unavailable`?** Dat is meestal een installatie- of koppelingsvraag en geen ARVIS-bug. Open daarvoor geen supportticket, maar een vraag in [GitHub Discussions → Q&A](https://github.com/markvliegen2-arch/arvis-support/discussions/categories/q-a). Het supportportaal blokkeert het ticket in dat geval automatisch.

## Tickets zonder diagnoserapport worden automatisch gesloten

Om iedereen snel te kunnen helpen, werken wij uitsluitend met complete diagnoserapporten. Een ticket **zonder geldig diagnoserapport** (dus zonder het `ARVIS_DIAG_B64`-blok) wordt daarom **automatisch gesloten**, met een vriendelijke melding waarin staat hoe u het rapport alsnog kunt toevoegen.

Dit is geen afwijzing van uw vraag — zonder het rapport kunnen wij simpelweg niet zien wat er in uw installatie gebeurt, en zouden wij u alleen maar kunnen vragen om precies dát rapport alsnog aan te leveren. Voeg het rapport toe en open opnieuw een ticket; wij helpen u dan direct verder.

> **Tip:** Kopieer het rapport altijd vers van uw systeem en plak het in één keer mee. Een ingekort, handmatig overgetypt of deels verwijderd rapport herkennen wij niet als geldig.

## Wat u kunt verwachten

- **Via de AI Support-Bot:** direct antwoord, in het Nederlands, Engels of Duits.
- **Via een GitHub Issue met geldig rapport:** een reactie met een samenvatting van de diagnose en een automatische triage. De triage herkent onder andere:
  - `HW_TEST_ONVOLLEDIG` — hardware-test geblokkeerd, latency > 30 s of omgekeerd batterij-/net-teken;
  - `DISPATCH_SIGN_MISMATCH` — doel- en gemeten vermogen met tegengesteld teken;
  - `HA_RESTART_TRANSIENT` — 502/Broken pipe tijdens een HA-herstart of add-on rebuild (geen ARVIS-bug);
  - `CT_FASE_BALANS_INFO` — tegengestelde tekens op L1/L2/L3 bij 1-fase gebruik (normaal op 3-fase);
  - `SHADOW_MODE_ACTIEF` — de 7-daagse inleerfase is nog bezig;
  - `FOUNDER_TESTER` — Tweakers Founding Tester (`FOUNDER-0001` t/m `FOUNDER-0010`), prioriteit voor Brightlands-validatie.
- **Via een GitHub Issue zonder rapport:** automatische sluiting met uitleg hoe u het juiste rapport toevoegt.

## Privacy

De web-app werkt volledig lokaal in uw browser. Voordat u een AI-prompt kopieert, maskeert de pagina automatisch gevoelige waarden die in een handmatig geplakte log kunnen staan: Ed25519-sleutels, e-mailadressen, API-tokens en GPS-coördinaten. Uw rapport wordt nooit naar een server verstuurd.

## Veiligheid voorop

Sommige diagnoses wijzen op een mogelijke oorzaak in de meterkast, bijvoorbeeld omgekeerd aangesloten stroomklemmen. Open een meterkast **nooit** zelf als u niet weet wat u doet: de spanning in een meterkast kan levensgevaarlijk zijn. Schakel bij twijfel altijd een erkende elektricien in.
