"""Cópia do projeto no install/deploy (``copy_tree`` do radClock.sh, com rsync de verdade)."""
import shutil
import subprocess
from pathlib import Path

import pytest

SCRIPT = Path(__file__).parent.parent / "radClock.sh"

pytestmark = pytest.mark.skipif(shutil.which("rsync") is None or shutil.which("bash") is None,
                                reason="precisa de bash e rsync")


def copy_tree(source: Path, destination: Path) -> None:
    """Roda a mesma função que o install usa (o script carregado com source)."""
    # $0 = "bash": se fosse o caminho do script, o source rodaria o main
    subprocess.run(["bash", "-c", 'source "$1" && copy_tree "$2/" "$3/"',
                    "bash", str(SCRIPT), str(source), str(destination)], check=True)


@pytest.fixture
def trees(tmp_path):
    source = tmp_path / "clone"            # clone novo: sem data/aircraft.db (gitignored)
    (source / "radClock").mkdir(parents=True)
    (source / "radClock" / "app.py").write_text("novo")
    installed = tmp_path / "opt"           # o que já está no Pi
    (installed / "data").mkdir(parents=True)
    (installed / "data" / "aircraft.db").write_text("base do Pi")
    (installed / "radClock").mkdir()
    (installed / "radClock" / "removido.py").write_text("velho")
    (installed / ".venv").mkdir()
    return source, installed


def test_install_from_a_clone_without_the_db_keeps_the_installed_db(trees):
    source, installed = trees
    copy_tree(source, installed)
    assert (installed / "data" / "aircraft.db").read_text() == "base do Pi"
    assert (installed / "radClock" / "app.py").read_text() == "novo"
    assert not (installed / "radClock" / "removido.py").exists()   # --delete continua valendo
    assert (installed / ".venv").is_dir()                          # venv do Pi preservado


def test_db_from_the_source_still_replaces_the_installed_one(trees):
    source, installed = trees
    (source / "data").mkdir()
    (source / "data" / "aircraft.db").write_text("base nova")
    copy_tree(source, installed)
    assert (installed / "data" / "aircraft.db").read_text() == "base nova"


@pytest.mark.parametrize("generator, ok, shown", [
    ("printf 'cache hit a\\ncache hit b\\n'", True, ""),          # tudo do cache: não é erro
    ("printf 'cache hit a\\nbaixando x\\n'", True, "baixando x\n"),
    ("printf 'cache hit a\\n'; exit 3", False, ""),              # o gerador falhou: é erro
])
def test_data_generator_output_filter(generator, ok, shown):
    # com pipefail, "grep -v" sem nenhuma linha restante sai com 1 e o
    # "radClock.sh data" acusava falha mesmo com a geração certa
    result = subprocess.run(
        ["bash", "-c", 'source "$1" && { (eval "$2") | hide_cache_hits || exit 9; }',
         "bash", str(SCRIPT), generator], capture_output=True, text=True)
    assert (result.returncode == 0) is ok
    assert result.stdout == shown
