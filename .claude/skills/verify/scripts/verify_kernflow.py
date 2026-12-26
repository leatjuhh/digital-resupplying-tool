"""End-to-end controle van de DRT-kernflow tegen een geïsoleerde backend.

Start een echte uvicorn-server met een tijdelijke werkmap (eigen SQLite-database
en uploadmap) en loopt via HTTP door: login -> PDF-ingest -> voorstellen ->
goedkeuren/afkeuren -> winkelopdrachten. backend/database.db wordt niet gebruikt;
het script controleert dat met een hash vooraf en achteraf.

Gebruik (vanuit de repo-root, met de Python van backend/venv):
    python .claude/skills/verify/scripts/verify_kernflow.py
    python .claude/skills/verify/scripts/verify_kernflow.py --pdf pad/naar/echt.pdf
    python .claude/skills/verify/scripts/verify_kernflow.py --serve 15
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import secrets
import shutil
import socket
import sqlite3
import subprocess
import sys
import tempfile
import time
from collections import defaultdict
from contextlib import closing
from pathlib import Path

import httpx

REPO = Path(__file__).resolve().parents[4]
START_TIMEOUT_S = 40
MAX_SERVE_MINUTES = 60
UI_PORT = 8000  # frontend/contexts/auth-context.tsx gebruikt deze poort hardcoded
MIN_BUNDLE = 3

# Volledige reeks zoals in echte rapporten: de tekstparser herkent lettermaten
# alleen als de kopregel met XXS begint.
SIZES = ["XXS", "XS", "S", "M", "L", "XL", "XXL", "XXXL"]
LUMITEX = {"6", "8", "9", "11", "12", "13", "14", "15"}
STORES = {
    "0": "Centraal M", "5": "Panningen", "6": "Echt", "8": "Weert", "9": "Stein",
    "11": "Brunssum", "12": "Kerkrade", "13": "Budel", "14": "Tilburg",
    "15": "Tegelen", "39": "OL Blerick", "42": "OL Weert", "43": "OL Sittard",
    "44": "OL Roermon", "45": "OL Tilburg", "98": "Klachten",
}
# Per filiaal: (voorraad in S/M/L/XL, verkocht). Stein (9) is donor, zodat de
# geseede winkelgebruiker een opdracht krijgt. Tilburg (14) en Tegelen (15)
# verkopen het best en moeten ontvangen. Panningen (5, andere B.V.), Centraal (0)
# en de outlets 42 en 43 hebben voorraad die niet mag bewegen.
CORE_STOCK = {
    "0": ([1, 0, 0, 0], 0), "5": ([1, 1, 0, 0], 6),
    "42": ([1, 1, 0, 0], 9), "43": ([0, 0, 1, 0], 2),
    "6": ([1, 0, 0, 0], 0), "8": ([0, 1, 0, 0], 1), "9": ([1, 0, 1, 0], 0),
    "11": ([0, 0, 1, 0], 0), "12": ([0, 0, 0, 1], 1), "13": ([1, 1, 0, 0], 0),
    "14": ([0, 1, 1, 0], 9), "15": ([1, 0, 0, 1], 8),
}
STOCK = {code: ([0, 0, *CORE_STOCK.get(code, ([0] * 4, 0))[0], 0, 0],
                CORE_STOCK.get(code, ([0] * 4, 0))[1]) for code in STORES}


class VerifyError(Exception):
    """Een controle is mislukt."""


def check(condition: bool, label: str, detail: object = "") -> None:
    if not condition:
        raise VerifyError(f"{label}: {detail}" if detail != "" else label)
    print(f"  [OK] {label}")


def build_pdf(volgnummer: int, omschrijving: str) -> bytes:
    """Maak een PDF met dezelfde opbouw als het EasyPOS-interfiliaalrapport."""
    def row(code: str, name: str, stock: list[int], sold: int) -> str:
        cells = "".join(f"{(str(v) if v else '.'):>5}" for v in stock)
        return f"{code:<3}{name:<12}{cells}{'.':>5}{'.':>5}{sold:>5}."

    totals = [sum(stock[i] for stock, _ in STOCK.values()) for i in range(len(SIZES))]
    lines = [
        "Lumitex B.V.                  26/12/2026   10:00 Blad  1",
        "Overzicht: Interfiliaalverdeling",
        f"Volgnummer : {volgnummer} Leverancier : 109 TEST Kleur : 50 blue",
        "Hoofdgroep : 149 D T-Shirt Diversen Artikelgroep : 0",
        "Seizoenjaar: 2026 Collectie : 11 Voorjaar Bestelcode : 1234 Test",
        f"Omschrijving : {omschrijving} Laatste leverdatum:",
        "Filiaal        <   Voorraad per maat       > Verkocht",
        " " * 15 + "".join(f"{s:>5}" for s in SIZES),
        row("", "Totaal", totals, sum(sold for _, sold in STOCK.values())),
        *(row(code, name, *STOCK[code]) for code, name in STORES.items()),
        row("99", "Verschil", [0] * len(SIZES), 0),
    ]
    text = "\n".join(
        f"1 0 0 1 40 {800 - i * 16} Tm ({line}) Tj" for i, line in enumerate(lines)
    )
    stream = f"BT /F1 10 Tf\n{text}\nET".encode("latin-1")
    objects = [
        b"<< /Type /Catalog /Pages 2 0 R >>",
        b"<< /Type /Pages /Kids [3 0 R] /Count 1 >>",
        b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 595 842] /Contents 4 0 R "
        b"/Resources << /Font << /F1 5 0 R >> >> >>",
        b"<< /Length %d >>\nstream\n%s\nendstream" % (len(stream), stream),
        b"<< /Type /Font /Subtype /Type1 /BaseFont /Courier >>",
    ]
    out = bytearray(b"%PDF-1.4\n")
    offsets = []
    for number, body in enumerate(objects, 1):
        offsets.append(len(out))
        out += b"%d 0 obj\n%s\nendobj\n" % (number, body)
    xref = len(out)
    out += b"xref\n0 %d\n0000000000 65535 f \n" % (len(objects) + 1)
    out += b"".join(b"%010d 00000 n \n" % offset for offset in offsets)
    out += b"trailer << /Size %d /Root 1 0 R >>\nstartxref\n%d\n%%%%EOF\n" % (
        len(objects) + 1, xref)
    return bytes(out)


def fingerprint(backend: Path) -> tuple[str, int]:
    """Hash van de echte database en het aantal echte uploads."""
    db = backend / "database.db"
    digest = hashlib.sha256(db.read_bytes()).hexdigest() if db.exists() else "afwezig"
    uploads = [backend / "uploads", backend.parent / "uploads",
               backend.parent / "backend" / "backend" / "uploads"]
    return digest, sum(1 for folder in uploads if folder.exists() for _ in folder.rglob("*"))


def copy_bv_mapping(backend: Path, workdir: Path) -> None:
    """Zet de echte BV-configuratie in de werkmap.

    De app zoekt bv_mapping.json in de huidige map. Ontbreekt het bestand, dan
    schrijft bv_config.py een voorbeeldconfiguratie en vervalt de BV-grens.
    """
    source = backend / "bv_mapping.json"
    root_copy = backend.parent / "bv_mapping.json"
    if root_copy.exists() and json.loads(root_copy.read_text("utf-8")) != json.loads(
            source.read_text("utf-8")):
        raise VerifyError("bv_mapping.json in de root en in backend/ verschillen")
    shutil.copy(source, workdir)


def port_in_use(port: int) -> bool:
    with socket.socket() as sock:
        sock.settimeout(1)
        return sock.connect_ex(("127.0.0.1", port)) == 0


def free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


def wait_healthy(client: httpx.Client, server: subprocess.Popen) -> None:
    deadline = time.monotonic() + START_TIMEOUT_S
    while time.monotonic() < deadline:
        if server.poll() is not None:
            raise VerifyError(f"server stopte bij het starten (exit {server.returncode})")
        try:
            response = client.get("/health")
            if response.status_code == 200 and response.json().get("status") == "healthy":
                return
            raise VerifyError(f"/health gaf {response.status_code}: {response.text[:300]}")
        except httpx.TransportError:
            pass  # server luistert nog niet
        time.sleep(0.25)
    raise VerifyError(f"server niet gezond binnen {START_TIMEOUT_S}s")


def call(client: httpx.Client, method: str, url: str, token: str | None = None,
         expect: int = 200, **kwargs) -> dict:
    headers = {"Authorization": f"Bearer {token}"} if token else {}
    response = client.request(method, url, headers=headers, **kwargs)
    if response.status_code != expect:
        raise VerifyError(f"{method} {url} gaf {response.status_code}, verwacht {expect}: "
                          f"{response.text[:300]}")
    return response.json()


def login(client: httpx.Client, username: str, password: str) -> str:
    return call(client, "POST", "/api/auth/login",
                data={"username": username, "password": password})["access_token"]


def ingest(client: httpx.Client, token: str, name: str,
           pdfs: list[tuple[str, bytes]]) -> tuple[dict, list[dict]]:
    files = [("files", (filename, data, "application/pdf")) for filename, data in pdfs]
    result = call(client, "POST", "/api/pdf/ingest", token,
                  data={"batch_name": name}, files=files)
    proposals = call(client, "GET", f"/api/pdf/batches/{result['batch_id']}/proposals", token)
    return result, proposals["proposals"]


def check_moves(proposal: dict) -> None:
    """Toets de moves aan de domeinregels, los van de code van het algoritme."""
    stock = {code: dict(zip(SIZES, STOCK[code][0])) for code in STORES}
    moves = proposal["moves"]
    check(bool(moves), "voorstel bevat verplaatsingen")
    touched = {m["from_store"] for m in moves} | {m["to_store"] for m in moves}
    check(touched <= LUMITEX, "alleen reguliere Lumitex-winkels doen mee",
          sorted(touched - LUMITEX))
    check({"14", "15"} & {m["to_store"] for m in moves} != set(),
          "Tilburg (14) of Tegelen (15) ontvangt voorraad")
    for move in moves:
        stock[move["from_store"]][move["size"]] -= move["qty"]
        stock[move["to_store"]][move["size"]] += move["qty"]
    negative = {c: s for c, s in stock.items() if min(s.values()) < 0}
    check(not negative and all(m["qty"] > 0 for m in moves),
          "donoren hebben genoeg voorraad", negative)
    totals = {c: sum(stock[c].values()) for c in LUMITEX}
    broken = {c: t for c, t in totals.items() if 0 < t < MIN_BUNDLE}
    check(not broken, f"elke winkel eindigt op 0 of minstens {MIN_BUNDLE} stuks", broken)


def assignment_items(client: httpx.Client, token: str, batch_id: int) -> list[dict]:
    series = [s for s in call(client, "GET", "/api/assignments", token)["series"]
              if s["batch_id"] == batch_id]
    return [item for s in series
            for item in call(client, "GET", f"/api/assignments/{s['id']}", token)["items"]]


def by_route(rows: list[dict]) -> dict[tuple[str, str, str], int]:
    result: dict[tuple[str, str, str], int] = defaultdict(int)
    for origin, target, size, qty in rows:
        result[(origin, target, size)] += qty
    return dict(result)


def read_records(db_path: Path, batch_id: int, volgnummer: str) -> list[tuple]:
    """Lees de opgeslagen voorraad; de batch-API geeft maximaal 100 records terug."""
    with closing(sqlite3.connect(db_path)) as db:
        return db.execute(
            "SELECT filiaal_code, maat, voorraad, verkocht FROM artikel_voorraad "
            "WHERE batch_id = ? AND volgnummer = ?", (batch_id, volgnummer)).fetchall()


def verify_flow(client: httpx.Client, db_path: Path) -> str:
    print("Toegang")
    pdf_a = ("990001.pdf", build_pdf(990001, "Verify Top A"))
    pdf_b = ("990002.pdf", build_pdf(990002, "Verify Top B"))
    call(client, "POST", "/api/pdf/ingest", expect=401,
         files=[("files", (*pdf_a, "application/pdf"))])
    check(True, "ingest zonder token wordt geweigerd")
    # Openbare testaccounts uit backend/seed_database.py, alleen in de tijdelijke database.
    admin = login(client, "admin", "Admin123!")
    store = login(client, "store", "Store123!")

    print("PDF-ingest")
    result, proposals = ingest(client, admin, "Verify", [pdf_a, pdf_b])
    batch_id = result["batch_id"]
    check(result["status"] == "SUCCESS" and result["success_count"] == 2,
          "beide PDF's ingelezen", result["results"])
    records = read_records(db_path, batch_id, "990001")
    parsed = {(code, size): qty for code, size, qty, _ in records}
    expected = {(c, size): qty for c, (stock, _) in STOCK.items()
                for size, qty in zip(SIZES, stock)}
    # Nulvoorraad wordt niet als record opgeslagen: een ontbrekende regel telt als 0.
    wrong = {k: (expected.get(k, 0), parsed.get(k, 0)) for k in expected.keys() | parsed.keys()
             if expected.get(k, 0) != parsed.get(k, 0)}
    check(not wrong, "voorraad per filiaal en maat klopt met de PDF", wrong)
    # Verkoop is een filiaaltotaal en staat alleen in het eerste record per filiaal.
    sold: dict[str, int] = defaultdict(int)
    for code, _, _, verkocht in records:
        sold[code] += verkocht
    check(all(sold[c] == s for c, (_, s) in STOCK.items()), "verkoopcijfers kloppen",
          dict(sold))

    print("Voorstellen")
    check(sorted(p["artikelnummer"] for p in proposals) == ["990001", "990002"],
          "één voorstel per artikel", [p["artikelnummer"] for p in proposals])
    approve, reject = sorted(proposals, key=lambda p: p["artikelnummer"])
    check(approve["status"] == "pending", "voorstel wacht op beoordeling")
    check_moves(approve)
    check(assignment_items(client, admin, batch_id) == [], "nog geen opdrachten vóór goedkeuring")

    print("Beoordeling")
    call(client, "POST", f"/api/pdf/proposals/{approve['id']}/approve", store, expect=403)
    check(True, "winkelgebruiker mag niet goedkeuren")
    for proposal in (approve, reject):
        call(client, "POST", f"/api/pdf/proposals/{proposal['id']}/approve", admin)
    call(client, "POST", f"/api/pdf/proposals/{approve['id']}/approve", admin)
    call(client, "POST", f"/api/pdf/proposals/{reject['id']}/reject", admin,
         json={"reason": "verify"})

    print("Opdrachten")
    items = assignment_items(client, admin, batch_id)
    check({i["proposal_id"] for i in items} == {approve["id"]},
          "alleen het goedgekeurde voorstel heeft opdrachten")
    planned = by_route([(m["from_store"], m["to_store"], m["size"], m["qty"])
                        for m in approve["moves"]])
    assigned = by_route([(i["from_store_code"], i["to_store_code"], q["size"], q["qty"])
                         for i in items for q in i["size_quantities"]])
    check(planned == assigned, "opdrachten zijn gelijk aan de goedgekeurde verplaatsingen",
          {"voorstel": planned, "opdrachten": assigned})
    own = assignment_items(client, store, batch_id)
    check(bool(own) and {i["from_store_code"] for i in own} == {"9"},
          "winkelgebruiker Stein ziet alleen eigen opdrachten",
          [i["from_store_code"] for i in own])
    other = next((i for i in items if i["from_store_code"] != "9"), None)
    check(other is not None, "er is ook een opdracht van een ander filiaal")
    call(client, "POST", f"/api/assignments/items/{other['id']}/complete", store, expect=403)
    check(True, "opdracht van ander filiaal afronden wordt geweigerd")
    call(client, "POST", f"/api/assignments/items/{own[0]['id']}/complete", store)
    status = {i["id"]: i["status"] for i in assignment_items(client, store, batch_id)}
    check(status[own[0]["id"]] == "completed", "afgeronde opdracht blijft afgerond")
    return admin


def report_real_pdfs(client: httpx.Client, token: str, paths: list[Path]) -> None:
    print("Eigen PDF's")
    result, proposals = ingest(client, token, "Verify eigen PDF",
                               [(p.name, p.read_bytes()) for p in paths])
    for row in result["results"]:
        print(f"  {row['filename']}: {row['status']}, {row['artikel_count']} records "
              f"{row.get('errors') or ''}")
    for proposal in proposals:
        print(f"  voorstel {proposal['artikelnummer']}: {proposal['total_quantity']} stuks")
        for m in proposal["moves"]:
            print(f"    {m['from_store']} -> {m['to_store']}  {m['size']} x{m['qty']}")
    check(result["status"] == "SUCCESS", "eigen PDF's ingelezen")


def serve(client: httpx.Client, token: str, minutes: int, workdir: Path) -> None:
    ingest(client, token, "Verify UI", [("990003.pdf", build_pdf(990003, "Verify Top C"))])
    stop_file = workdir / "STOP"
    print(f"\nKLAAR: backend draait op http://localhost:{UI_PORT}, maximaal {minutes} minuten.")
    print(f"Stoppen: maak het bestand {stop_file.as_posix()}", flush=True)
    deadline = time.monotonic() + minutes * 60
    while time.monotonic() < deadline and not stop_file.exists():
        time.sleep(1)


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Controleer de DRT-kernflow geïsoleerd.")
    parser.add_argument("--pdf", type=Path, nargs="+", default=[],
                        help="lees daarna ook deze echte PDF's in en toon de voorstellen")
    parser.add_argument("--serve", type=int, metavar="MINUTEN", default=0,
                        help=f"houd de backend open op poort {UI_PORT} voor een UI-controle")
    parser.add_argument("--backend", type=Path, default=REPO / "backend",
                        help="andere backend-map (standaard die van deze repo)")
    args = parser.parse_args()
    if not 0 <= args.serve <= MAX_SERVE_MINUTES:
        parser.error(f"--serve moet tussen 0 en {MAX_SERVE_MINUTES} liggen")
    for path in args.pdf:
        if not path.is_file():
            parser.error(f"PDF niet gevonden: {path}")
    return args


def main() -> int:
    for output in (sys.stdout, sys.stderr):
        output.reconfigure(encoding="utf-8", errors="replace")
    args = parse_args()
    backend = args.backend.resolve()
    if args.serve and port_in_use(UI_PORT):
        print(f"MISLUKT: poort {UI_PORT} is al in gebruik; stop eerst die backend.")
        return 1
    port = UI_PORT if args.serve else free_port()
    before = fingerprint(backend)
    workdir = Path(tempfile.mkdtemp(prefix="drt_verify_"))
    db_path = workdir / "verify.db"
    env = {
        **os.environ,
        "DATABASE_URL": f"sqlite:///{db_path.as_posix()}",
        "SECRET_KEY": secrets.token_hex(32),
        "ALGORITHM_ASSIST_MODE": "off",
        "ALLOWED_ORIGINS": "http://localhost:3000,http://127.0.0.1:3000",
        "PYTHONIOENCODING": "utf-8",
        "PYTHONPATH": str(backend),
    }
    log_path = workdir / "server.log"
    server: subprocess.Popen | None = None
    error = ""
    try:
        copy_bv_mapping(backend, workdir)
        with log_path.open("w", encoding="utf-8") as log:
            subprocess.run([sys.executable, str(backend / "seed_database.py")], cwd=workdir,
                           env=env, stdout=log, stderr=log, check=True, timeout=60)
            server = subprocess.Popen(
                [sys.executable, "-m", "uvicorn", "main:app", "--host", "127.0.0.1",
                 "--port", str(port), "--app-dir", str(backend)],
                cwd=workdir, env=env, stdout=log, stderr=log)
            with httpx.Client(base_url=f"http://127.0.0.1:{port}", timeout=60,
                              trust_env=False) as client:
                wait_healthy(client, server)
                token = verify_flow(client, db_path)
                if args.pdf:
                    report_real_pdfs(client, token, args.pdf)
                if args.serve:
                    serve(client, token, args.serve, workdir)
    except (VerifyError, httpx.HTTPError, subprocess.SubprocessError, OSError,
            KeyError) as exc:
        error = f"{type(exc).__name__}: {exc}"
    except KeyboardInterrupt:
        error = "afgebroken"
    finally:
        if server is not None:
            server.terminate()
            server.wait(timeout=15)

    if fingerprint(backend) != before:
        error = f"{error}\nEchte database of uploads zijn gewijzigd tijdens de run".strip()
    if error:
        log_text = log_path.read_text("utf-8", errors="replace") if log_path.exists() else ""
        tail = log_text.splitlines()[-25:]
        print("\nServerlog (laatste regels):\n" + "\n".join(tail))
        print(f"\nMISLUKT: {error}\nWerkmap bewaard: {workdir}")
        return 1
    shutil.rmtree(workdir, ignore_errors=True)
    print("\nGESLAAGD: kernflow werkt; database.db en uploads zijn ongewijzigd.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
