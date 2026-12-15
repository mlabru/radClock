"""Validação do config.toml: valor que derrubaria o app depois vira erro na partida."""
import json
from pathlib import Path

import pytest

from radClock.core import config

ROOT = Path(__file__).parent.parent


@pytest.mark.parametrize("preset", ["config.example.toml", "config.dev.toml", "config.api.toml"])
def test_shipped_configs_load(preset):
    config.load(ROOT / preset)


@pytest.mark.parametrize("body, msg", [
    ("[display]\nfps = 0\n", "fps"),
    ("[display]\nwidth = 0\n", "width"),
    ("[source]\ninterval_s = 0\n", "interval_s"),
    ("[radar]\nranges_km = [-10, 50]\n", "positivos"),
    ("[radar]\nrange_km = 0\n", "positivos"),
    ("[radar]\nstale_s = 60\ndrop_s = 60\n", "stale_s < drop_s"),
    ("[radar]\nstale_s = 0\n", "stale_s < drop_s"),
    ("[api]\nprovider = 'custom'\nurl = 'http://x/{lat}/{raio}'\n", "url inválida"),
    ("[api]\nprovider = 'custom'\nurl = 'http://x/{lat'\n", "url inválida"),
    ("[map]\ncamadas = []\n", r"\[map\] chaves desconhecidas"),
    ("[echo]\nrefresh_s = 0\n", r"\[echo\] refresh_s deve ser >= 60"),
    ("[echo]\nrefresh_s = 59.9\n", r"\[echo\] refresh_s deve ser >= 60"),
    ("[frames]\nport = 70000\n", r"\[frames\] port deve estar entre 0"),
    ("[frames]\nport = -1\n", r"\[frames\] port deve estar entre 0"),
    ("[frames]\nmax_fps = 0\n", r"\[frames\] max_fps deve ser > 0"),
    ("[frames]\nporta = 8000\n", "porta"),
])
def test_bad_values_are_errors(tmp_path, body, msg):
    f = tmp_path / "c.toml"
    f.write_text(body)
    with pytest.raises(ValueError, match=msg):
        config.load(f)


@pytest.mark.parametrize("content", ["não é json", "[]", json.dumps({"clientId": "a"})])
def test_bad_opensky_credentials_file_is_an_error_at_startup(tmp_path, content):
    # antes só se descobria ao escolher OPENSKY na tela, e o app caía
    credentials = tmp_path / "credentials.json"
    credentials.write_text(content)
    f = tmp_path / "c.toml"
    f.write_text(f"[opensky]\ncredentials = '{credentials}'\n")
    with pytest.raises(ValueError, match="credentials"):
        config.load(f)


ZONE = "[[radar.inhibit]]\nlat = -23.2\nlon = -45.8\nradius_km = 5.0\n"


@pytest.mark.parametrize("body, msg", [
    # passavam pelo load() e quebravam depois (ex.: a zona derrubava o desenho
    # na 1ª aeronave, e o systemd reiniciava o app no mesmo erro sem fim)
    (ZONE + "ceiling_ft = '3000'\n", r"\[InhibitCfg\] ceiling_ft deve ser um número"),
    ("[source]\nmax_age_s = '10'\n", "max_age_s deve ser um número"),
    ("[display]\nfullscreen = 'false'\n", "fullscreen deve ser true ou false"),
    ("[display]\nfps = 15.5\n", "fps deve ser um número inteiro"),
    ("[display]\nfps = true\n", "fps deve ser um número inteiro"),
    ("[station]\nlon = 'x'\n", "lon deve ser um número"),
    ("[station]\nname = 5\n", "name deve ser um texto"),
    ("[radar]\nranges_km = [10, '50']\n", "ranges_km deve ser uma lista de um número inteiro"),
    ("[radar]\ninhibit = [1]\n", "inhibit deve ser uma lista de tabelas"),
    ("[network]\nstrict_tls = 'false'\n", "strict_tls deve ser true ou false"),
    ("[station]\nlat = 123.0\n", r"\[station\] lat deve estar entre"),
    ("[station]\nlon = -200\n", r"\[station\] lat deve estar entre"),
])
def test_wrong_types_and_station_position_are_errors(tmp_path, body, msg):
    f = tmp_path / "c.toml"
    f.write_text(body)
    with pytest.raises(ValueError, match=msg):
        config.load(f)


def test_integer_is_accepted_where_a_number_is_expected(tmp_path):
    f = tmp_path / "c.toml"
    f.write_text("[station]\nlat = -23\nlon = -46\n" + ZONE + "ceiling_ft = 3000\n")
    cfg = config.load(f)
    assert (cfg.station.lat, cfg.radar.inhibit[0].ceiling_ft) == (-23, 3000)


def test_frames_is_off_by_default(tmp_path):
    # sem [frames] o app não abre porta nenhuma: tudo como antes
    assert config.load(None).frames.port == 0
    f = tmp_path / "c.toml"
    f.write_text("[frames]\nport = 8000\nmax_fps = 1\n")
    frames = config.load(f).frames
    assert (frames.port, frames.bind, frames.max_fps) == (8000, "0.0.0.0", 1.0)
