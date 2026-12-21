<!-- orkastery:begin -->
## Orkastery

Projeto: **orkmind** (okm). Branch base: `main`.

- Comece com `ork doctor`, `ork onboarding` e `ork thread status <thread>`.
- Conduza o ciclo GOAL → PLAN → GO → CHECK → SHIP → MASTER pelo `ork`.
- Respeite o modo da thread: #Classic, #Maestro, #Auto, #Fast.
- Edite produto somente na worktree vinculada; estado em `.orkastery/` pertence ao núcleo.
- PLAN não implementa. GO usa commits atômicos. CHECK não corrige. SHIP acontece por `ork ship`.
- Toda alegação exige claim e comando reproduzível; self-report não é evidência.
- MASTER por omissão só da sua thread: `ork master <thread> --aceitar-omissao`; sem a thread, fecha também as entregas de outras frentes.

Verificações do manifesto:

- build: `uv venv -q --allow-existing .venv && uv pip install -q --python .venv -e '.[dev,memory-provider,documents,qdrant,encryption]'`
- test: `.venv/bin/python -m pytest -m 'not integration' -q`
- security_scan: `ork security-scan`

Este bloco é mantido por `ork init`. Edite livremente o restante do arquivo.
<!-- orkastery:end -->
