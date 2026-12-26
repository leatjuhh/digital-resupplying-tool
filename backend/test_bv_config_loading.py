"""BV-configuratie moet altijd de echte mapping zijn, of met een fout stoppen.

Een ontbrekend bestand leverde voorheen stil een voorbeeldconfiguratie op,
waardoor geen enkele winkel een BV had en de cross-BV-blokkade wegviel.
"""
import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

from redistribution.bv_config import BVConfig, BVConfigError

BACKEND_DIR = Path(__file__).resolve().parent


def test_default_config_is_onafhankelijk_van_werkmap(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)

    config = BVConfig()

    assert not config.can_redistribute("5", "6")
    assert config.can_redistribute("14", "15")
    assert list(tmp_path.iterdir()) == []


def test_ontbrekend_bestand_geeft_fout_en_schrijft_niets(tmp_path):
    path = tmp_path / "bv_mapping.json"

    with pytest.raises(BVConfigError, match="bv_mapping.json"):
        BVConfig(str(path))

    assert not path.exists()


@pytest.mark.parametrize("content", [
    "{geen json",
    "[]",
    "{}",
    json.dumps({"store_to_bv": {}}),
    json.dumps({"store_to_bv": {"6": ""}}),
    json.dumps({"store_to_bv": {"6": 1}}),
])
def test_ongeldig_bestand_geeft_fout_en_blijft_ongewijzigd(tmp_path, content):
    path = tmp_path / "bv_mapping.json"
    path.write_text(content, encoding="utf-8")

    with pytest.raises(BVConfigError):
        BVConfig(str(path))

    assert path.read_text(encoding="utf-8") == content


def test_app_start_niet_zonder_geldige_bv_config(tmp_path):
    code = (
        "import redistribution.bv_config as bv; from pathlib import Path; "
        "bv.DEFAULT_CONFIG_PATH = Path('ontbreekt.json').resolve(); import main"
    )
    env = {
        **os.environ,
        "DATABASE_URL": f"sqlite:///{(tmp_path / 'test.db').as_posix()}",
        "SECRET_KEY": "test-secret-key-not-for-production-use",
        "PYTHONPATH": str(BACKEND_DIR),
    }

    result = subprocess.run([sys.executable, "-c", code], cwd=tmp_path, env=env,
                            capture_output=True, text=True, timeout=60)

    assert result.returncode != 0
    assert "BVConfigError" in result.stderr
