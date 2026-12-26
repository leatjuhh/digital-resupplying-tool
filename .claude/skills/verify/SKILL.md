---
name: verify
description: Use when a DRT code change must be confirmed in the running app, before claiming it works, committing or merging - especially changes to PDF-extractie, herverdelingsalgoritme, filiaal- of BV-configuratie, proposals, assignments, auth or the frontend screens that show them.
---

# DRT-kernflow verifiëren

Unittests bewijzen niet dat de keten werkt. Dit script start de echte backend met een tijdelijke database en uploadmap, en loopt via HTTP van PDF tot winkelopdracht. `backend/database.db` blijft ongemoeid; het script controleert dat zelf.

## Altijd: kernflow (circa 10 seconden)

Vanuit de repo-root:

```powershell
backend\venv\Scripts\python.exe .claude\skills\verify\scripts\verify_kernflow.py
```

Linux/cloud: gebruik de Python van de eigen venv, met `requirements.txt` en `requirements-dev.txt` geïnstalleerd.

Alleen `GESLAAGD` met exitcode 0 telt. Bij `MISLUKT` noemt de laatste regel de controle, staat het serverlog erboven en blijft de werkmap bewaard. Zoek de oorzaak in de code; pas een controle alleen aan als de domeinregel zelf bewust is gewijzigd.

## Aanvullend, per soort wijziging

| Gewijzigd | Doe ook |
|---|---|
| `pdf_extract/`, `pdf_ingest_*` | Draai met `--pdf <pad> [<pad> ...]` op echte rapporten en vergelijk de uitkomst met de PDF |
| `redistribution/`, `bv_mapping.json` | Draai met `--pdf` en beoordeel of de getoonde verplaatsingen logisch zijn |
| `frontend/`, of een API-respons die een scherm toont | UI-controle hieronder |
| Gedrag dat het script niet raakt | Roep het nieuwe gedrag zelf aan op een `--serve`-backend |

Gebruik PDF's van ná 5 november 2026. Een oudere PDF wordt bij inlezen met de huidige filiaalnummering verwerkt, waardoor 14, 15, 31 en 38 een verkeerde betekenis krijgen.

## UI-controle

1. Controleer dat poort 8000 en 3000 vrij zijn. Draait daar iets dat je niet zelf startte, vraag het dan aan de gebruiker.
2. Start op de achtergrond de backend, met een open voorstel klaar in batch "Verify UI":
   `backend\venv\Scripts\python.exe -u .claude\skills\verify\scripts\verify_kernflow.py --serve 15`
3. Wacht op `KLAAR` in de uitvoer en start daarna op de achtergrond de frontend:
   `powershell -ExecutionPolicy Bypass -File scripts\dev-frontend.ps1`
   Dit script ruimt eerst `.next` op; zonder die stap crasht Next.js in OneDrive met `EINVAL readlink`.
4. Open `http://localhost:3000`, log in met een testaccount uit `backend/seed_database.py`, doorloop het gewijzigde scherm en bekijk de console op fouten.
5. Maak het `STOP`-bestand uit de uitvoer van stap 2 aan en stop de frontend die je zelf startte.

## Rapporteer

- welke commando's draaiden en met welk resultaat;
- welk gewijzigd gedrag je zelf hebt gezien;
- wat niet is gecontroleerd.
