"""De afdrukdatum in de PDF bepaalt wat een filiaalnummer betekent.

14 en 15 waren tot 5 november 2026 outlets en zijn sindsdien Tilburg en Tegelen.
Een oude PDF die na de filiaalwissel wordt geüpload, moet de oude betekenis houden.
"""
import io
from types import SimpleNamespace

import pytest

import db_models
import pdf_ingest_service as svc
from database import Base, SessionLocal, engine
from pdf_extract import ParsedDoc
from pdf_extract.pipeline import extract_metadata
from redistribution.algorithm import load_article_data
from redistribution.bv_config import BVConfig
from redistribution.data_loading import calculate_batch_store_totals

Base.metadata.create_all(bind=engine)

STORES = ["5", "6", "14", "15", "17", "31", "38"]


@pytest.fixture
def db():
    session = SessionLocal()
    yield session
    session.rollback()
    session.close()


def _page(header: str) -> SimpleNamespace:
    text = f"{header}\nOverzicht: Interfiliaalverdeling\nVolgnummer : 425288 Kleur : 50 blue"
    return SimpleNamespace(extract_text=lambda: text)


def _parsed(volgnummer: str, afdrukdatum: str | None) -> ParsedDoc:
    meta = {"Volgnummer": volgnummer, "Omschrijving": "Test"}
    if afdrukdatum:
        meta["Afdrukdatum"] = afdrukdatum
    return ParsedDoc(meta=meta, rows=[
        {"filiaal_code": code, "filiaal_naam": code,
         "voorraad_per_maat": {"M": 3}, "verkocht": 1}
        for code in STORES
    ])


def _ingest(db, monkeypatch, tmp_path, *docs: ParsedDoc) -> int:
    queue = iter(docs)
    monkeypatch.setattr(svc, "parse_pdf_to_records", lambda path: next(queue))
    names = [f"{i}.pdf" for i in range(len(docs))]
    files = [SimpleNamespace(file=io.BytesIO(b"%PDF-1.4"), filename=n) for n in names]
    return svc.run_batch_ingest(db, files, names, "Test", None, str(tmp_path))["batch_id"]


@pytest.mark.parametrize("header, expected", [
    ("Lumitex B.V. 13/04/2026 09:29 Blad 1", "2026-04-13"),
    ("Lumitex B.V.      07/12/2026   10:02 Blad  1", "2026-12-07"),
    ("Lumitex B.V. 31/02/2026 09:29 Blad 1", None),
    ("Lumitex B.V.", None),
    ("Laatste leverdatum: 13/04/2026", None),
])
def test_afdrukdatum_uit_kopregel(header, expected):
    meta = extract_metadata(_page(header))

    assert meta.get("Afdrukdatum") == expected
    assert meta["Volgnummer"].startswith("425288")


@pytest.mark.parametrize("afdrukdatum, expected", [
    ("2026-11-04", {"5", "6", "31", "38"}),
    ("2026-11-05", {"5", "6", "14", "15", "17", "31", "38"}),
])
def test_pdf_datum_bepaalt_deelnemende_filialen(db, monkeypatch, tmp_path, afdrukdatum, expected):
    batch_id = _ingest(db, monkeypatch, tmp_path, _parsed("1", afdrukdatum))

    article = load_article_data(db, "1", batch_id)

    assert set(article.stores) == expected
    assert set(calculate_batch_store_totals(db, batch_id)) == expected


def test_gemengde_batch_beoordeelt_elk_artikel_op_eigen_datum(db, monkeypatch, tmp_path):
    batch_id = _ingest(
        db, monkeypatch, tmp_path, _parsed("1", "2026-04-13"), _parsed("2", "2026-12-07"),
    )

    assert "14" not in load_article_data(db, "1", batch_id).stores
    assert "14" in load_article_data(db, "2", batch_id).stores
    # De 3 stuks van de oude outlet 14 tellen niet mee als voorraad van Tilburg.
    assert calculate_batch_store_totals(db, batch_id)["14"] == 3


def test_zonder_pdf_datum_geldt_uploaddatum_met_waarschuwing(db, monkeypatch, tmp_path):
    batch_id = _ingest(db, monkeypatch, tmp_path, _parsed("1", None))

    assert "14" in load_article_data(db, "1", batch_id).stores
    warnings = db.query(db_models.PDFParseLog).filter_by(batch_id=batch_id, level="WARNING").all()
    assert len(warnings) == 1 and "afdrukdatum" in warnings[0].message.lower()


def test_met_pdf_datum_geen_waarschuwing(db, monkeypatch, tmp_path):
    batch_id = _ingest(db, monkeypatch, tmp_path, _parsed("1", "2026-04-13"))

    assert db.query(db_models.PDFParseLog).filter_by(batch_id=batch_id, level="WARNING").count() == 0


@pytest.mark.parametrize("oude_code", ["31", "38"])
def test_oude_winkelcodes_vallen_onder_bv_grens(oude_code):
    config = BVConfig()

    assert not config.can_redistribute(oude_code, "5")
    assert config.can_redistribute(oude_code, "6")
