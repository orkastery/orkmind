"""Grava os contratos da memória do time a partir dos modelos Pydantic (RM-121 F1, F2 e F3).

uso: python scripts/gerar_contrato_team_memory.py [--conferir]
(--conferir não grava e sai 1 se algum arquivo falta ou difere)
"""

import json
import sys
from pathlib import Path

from orkmind.core.team_identity import identity_contract_schema
from orkmind.core.team_memory import contract_schema
from orkmind.core.team_memory_index import index_entry_contract_schema

CONTRATOS = Path(__file__).resolve().parents[1] / "src/orkmind/contracts"
GERADOS = {
    "team-memory.v1.json": contract_schema,
    "team-memory-index-entry.v1.json": index_entry_contract_schema,
    "team-identity.v1.json": identity_contract_schema,
}

diferentes = []
for nome, gerar in GERADOS.items():
    destino = CONTRATOS / nome
    texto = json.dumps(gerar(), indent=2, ensure_ascii=False) + "\n"
    if "--conferir" not in sys.argv:
        destino.write_text(texto, encoding="utf-8")
        print(destino)
    elif not destino.is_file() or destino.read_text(encoding="utf-8") != texto:
        diferentes.append(nome)
if diferentes:
    sys.exit("contrato diferente do gerado: " + ", ".join(diferentes))
