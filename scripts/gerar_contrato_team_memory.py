"""Grava src/orkmind/contracts/team-memory.v1.json a partir dos modelos Pydantic (RM-121 F1).

uso: python scripts/gerar_contrato_team_memory.py [--conferir]   (--conferir sai 1 se o arquivo difere)
"""
import json
import sys
from pathlib import Path

from orkmind.core.team_memory import contract_schema

DESTINO = Path(__file__).resolve().parents[1] / 'src/orkmind/contracts/team-memory.v1.json'
texto = json.dumps(contract_schema(), indent=2, ensure_ascii=False) + '\n'
if '--conferir' in sys.argv:
    sys.exit(0 if DESTINO.read_text() == texto else 1)
DESTINO.write_text(texto)
print(DESTINO)
