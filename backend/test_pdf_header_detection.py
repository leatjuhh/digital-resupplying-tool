"""
Regressie: find_header_row mag de kopregel "Lumitex B.V. 07/12/2026 10:02" niet
als maatkop zien. pdfplumber splitst die soms in cellen 'L' / '07' / '02', die
alle drie op KNOWN_SIZE_PATTERNS lijken (zie 55349.pdf, outlet-batch week 50).
"""
import logging
from pathlib import Path

import pytest

from pdf_extract.pipeline import find_header_row, parse_pdf_to_records

PDF_55349 = Path(
    r"C:\Users\alain\OneDrive\Werk\.codex\Outlet retouropdrachten\batches\2026-week50\55349.pdf"
)


def test_lumitex_kopregel_is_geen_maatkop():
    rows = [
        ['L', 'umitex B.V.', '', '07', '/12/', '2026', '10:', '02', 'Blad 1'],
        ['', 'Volgnummer : 55349', 'Leveranc', 'ier', ':', '70'],
        ['', 'Filiaal', '<', 'V', 'oorraa', 'd per', 'maat', '> Ve', 'rkocht'],
        ['', '', 'XXS', 'XS', 'S', 'M', 'L X', 'L XX', 'L XXX', 'L'],
        ['', 'Totaal', '.', '.', '2', '1', '4', '2', '2', '1'],
    ]
    assert find_header_row(rows) == 2


def test_maatrij_zonder_filiaal_keyword_blijft_werken():
    rows = [
        ['', 'Volgnummer : 1'],
        ['', '', '34', '36', '38', '40'],
        ['', '5 Panningen', '.', '1', '.', '.'],
    ]
    assert find_header_row(rows) == 1


@pytest.mark.skipif(not PDF_55349.exists(), reason="batch-PDF 55349 niet beschikbaar")
def test_55349_parset_zonder_fouten():
    logging.disable(logging.CRITICAL)
    try:
        doc = parse_pdf_to_records(str(PDF_55349))
    finally:
        logging.disable(logging.NOTSET)

    assert doc.errors == []
    assert doc.sizes == ['XXS', 'XS', 'S', 'M', 'L', 'XL', 'XXL', 'XXXL']
    by_code = {r['filiaal_code']: r for r in doc.rows}
    assert by_code['42']['voorraad_per_maat'] == {
        'XXS': 0, 'XS': 0, 'S': 1, 'M': 1, 'L': 4, 'XL': 0, 'XXL': 0, 'XXXL': 0,
    }
    assert by_code['45']['voorraad_per_maat']['XXL'] == 2
    assert by_code['45']['voorraad_per_maat']['XXXL'] == 1
    assert doc.totals['verkocht'] == 44
