"""A conferência do pacote cobra os SQL e os contratos da memória e da identidade do time no wheel.

A lista vive em `.github/scripts/conferir_pacote.py`. Fora de um checkout (o sdist não leva
`.github/`), os testes pulam.
"""

from __future__ import annotations

import importlib.util
import zipfile
from pathlib import Path
from types import ModuleType

import pytest

RAIZ = Path(__file__).resolve().parents[2]
CONFERENCIA = RAIZ / ".github" / "scripts" / "conferir_pacote.py"

if not CONFERENCIA.is_file():
    pytest.skip("conferência do pacote ausente (sdist)", allow_module_level=True)


def _carregar() -> ModuleType:
    spec = importlib.util.spec_from_file_location("conferir_pacote", CONFERENCIA)
    assert spec is not None and spec.loader is not None
    modulo = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(modulo)
    return modulo


conferir_pacote = _carregar()


def _do_time(nome: str) -> bool:
    return Path(nome).name.replace("-", "_").startswith(("team_memory", "team_identity"))


def _arquivos_do_time() -> set[str]:
    pacote = RAIZ / "src" / "orkmind"
    achados = [*pacote.rglob("*.sql"), *pacote.rglob("*.json")]
    nomes = {arquivo.relative_to(pacote.parent).as_posix() for arquivo in achados}
    return {nome for nome in nomes if _do_time(nome)}


def _wheel(pasta: Path, nomes: set[str]) -> Path:
    caminho = pasta / "orkmind-0.0.0-py3-none-any.whl"
    with zipfile.ZipFile(caminho, "w") as whl:
        for nome in sorted(nomes):
            whl.writestr(nome, "")
    return caminho


def test_required_list_matches_the_team_memory_files() -> None:
    existentes = _arquivos_do_time()
    assert {Path(nome).suffix for nome in existentes} == {".sql", ".json"}
    assert {nome for nome in conferir_pacote.DADOS_NO_WHEEL if _do_time(nome)} == existentes


def test_complete_wheel_passes(tmp_path: Path) -> None:
    completo = set(conferir_pacote.DADOS_NO_WHEEL)
    assert conferir_pacote.conferir_wheel(_wheel(tmp_path, completo)) == []


@pytest.mark.parametrize("ausente", sorted(_arquivos_do_time()))
def test_wheel_without_a_team_memory_file_is_refused(tmp_path: Path, ausente: str) -> None:
    wheel = _wheel(tmp_path, set(conferir_pacote.DADOS_NO_WHEEL) - {ausente})
    assert conferir_pacote.conferir_wheel(wheel) == [
        f"{wheel.name}: falta {ausente} no wheel"
    ]
