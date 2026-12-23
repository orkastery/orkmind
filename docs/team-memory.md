# Memória do time

A memória do time separa o que é de uma pessoa, o que é de um time e o que a organização inteira
pode ver. Cada parte fica numa instância própria. O conteúdo de uma memória do time só é aberto por
membros do time. A organização vê um índice com título, contexto, tags, importância e time, sem o
conteúdo.

Este guia mostra como preparar as instâncias, ler pelas tools do MCP, publicar o índice e entender
as recusas. Os nomes dos exemplos são fictícios.

## Os três tipos de instância

| Instância | O que guarda | Quem lê | Quem grava |
| --- | --- | --- | --- |
| Builder | A memória privada, no OrkMind local | O dono da máquina | O dono da máquina |
| Time | O catálogo e as memórias com conteúdo, de um ou mais times | Pessoa com vínculo ativo no time | O login de operação |
| Organização | O índice publicado pelos times | Pessoa ativa registrada nessa instância | O login de publicação, só nos times dele |

A instância Builder é a que você já usa, configurada em `ORKMIND_DATABASE_URL`. Nada sai dela para
as outras duas.

A instância do Time e a da Organização são bases PostgreSQL separadas. Cada uma declara o tipo e o
tenant, e uma base sem declaração não responde às tools do time. Cada time opera a sua instância.
Quem mantém o repositório da rede opera a da Organização.

## Logins

A pessoa é identificada pelo login com que se conecta ao banco. Nenhum argumento de tool ou de
comando escolhe pessoa, tenant ou conexão.

| Login | Instância | O que faz |
| --- | --- | --- |
| Operação | Time ou Organização | É o dono das tabelas. Declara a instância e cadastra os outros logins |
| Membro | Time | Lê as memórias dos times em que tem vínculo ativo |
| Publicador | Organização | Publica o índice dos times para os quais foi cadastrado |
| Leitor | Organização | Lê o índice de todos os times |

O PostgreSQL aplica as mesmas regras a cada linha. Um membro que abre a conexão direto, com `psql`,
não lê mais memórias do que leria pelas tools.

Essas regras não limitam o dono das tabelas, um superusuário nem um login com `BYPASSRLS`. Por isso
o cadastro de membro, publicador e leitor recusa esses logins e os que são membros do papel do
dono. Quem opera a instância e também precisa ler pelas tools usa um segundo login, comum.

## Variáveis de ambiente

| Variável | O que define | Quem usa |
| --- | --- | --- |
| `ORKMIND_TEAM_DATABASE_URL` | Conexão com a instância do Time | Tools de leitura do time, comandos do Time e publicação |
| `ORKMIND_ORGANIZATION_DATABASE_URL` | Conexão com a instância da Organização | Tool do índice, comandos da Organização e publicação |
| `ORKMIND_TEAM_TENANT` | Tenant das duas instâncias | Todas as tools e todos os comandos |

As três são lidas só do ambiente, nunca do `~/.orkmind/config.toml`. O login de cada conexão muda
conforme a tarefa, e cada exemplo abaixo indica qual usar. As conexões dos exemplos não têm senha:
guarde a senha no `~/.pgpass`, com permissão `0600`.

## Preparar a instância do Time

1. O administrador do PostgreSQL cria os logins e a base. O login de operação é o dono da base:

   ```sql
   CREATE ROLE operacao_alfa LOGIN;
   CREATE ROLE login_ana LOGIN;
   CREATE DATABASE memoria_alfa OWNER operacao_alfa;
   ```

   Defina as senhas com `\password` no `psql`, para que elas não fiquem no histórico.

2. A operação declara a instância, inclui a pessoa e dá a ela um vínculo com o time:

   ```bash
   export ORKMIND_TEAM_TENANT=empresa-exemplo
   export ORKMIND_TEAM_DATABASE_URL=postgresql://operacao_alfa@time.example:5432/memoria_alfa

   orkmind team-memory declare --instance team
   orkmind team-memory add-person --login login_ana --person ana
   orkmind team-memory add-member --person ana --team time-alfa --profile builder
   ```

   Os perfis são `reader`, `builder`, `maintainer`, `architect` e `leadership`. Nesta versão, os
   cinco leem e nenhum grava.

3. A operação grava o catálogo e as memórias. Ainda não há comando para isso; use o
   `TeamMemoryStore`, com a mesma conexão:

   ```python
   import os

   import psycopg

   from orkmind.store.team_memory import TeamMemoryStore


   def item(kind, id, title):
       return {
           "schema": "orkmind.team-memory-catalog-item/v1",
           "tenant_id": "empresa-exemplo",
           "kind": kind,
           "id": id,
           "title": title,
       }


   with psycopg.connect(os.environ["ORKMIND_TEAM_DATABASE_URL"], autocommit=True) as connection:
       store = TeamMemoryStore(connection)
       store.put_catalog([
           item("team", "time-alfa", "Time Alfa"),
           item("system", "loja", "Loja"),
           item("component", "carrinho", "Carrinho"),
       ])
       store.put_record({
           "schema": "orkmind.team-memory-record/v1",
           "tenant_id": "empresa-exemplo",
           "id": "limite-do-carrinho",
           "title": "Limite de itens do carrinho",
           "content": "O carrinho aceita até 50 itens por pedido.",
           "importance": "important",
           "context": {"kind": "system", "id": "loja"},
           "layer_tags": [
               {"layer": "engineering", "context": {"kind": "component", "id": "carrinho"}},
           ],
           "team_id": "time-alfa",
           "author": {"person_id": "ana", "machine_id": "maquina-ana", "profile": "builder"},
       })
   ```

   O time precisa estar no catálogo, assim como todo item citado em `context` e `layer_tags`. O
   contrato completo está em `src/orkmind/contracts/team-memory.v1.json`.

## Preparar a instância da Organização

1. O administrador cria os logins e a base:

   ```sql
   CREATE ROLE operacao_org LOGIN;
   CREATE ROLE publicacao_alfa LOGIN;
   CREATE ROLE login_ana LOGIN;
   CREATE DATABASE indice_org OWNER operacao_org;
   ```

2. A operação declara a instância, cadastra quem publica o time e quem lê o índice:

   ```bash
   export ORKMIND_TEAM_TENANT=empresa-exemplo
   export ORKMIND_ORGANIZATION_DATABASE_URL=postgresql://operacao_org@org.example:5432/indice_org

   orkmind team-memory declare --instance organization
   orkmind team-memory add-publisher --login publicacao_alfa --team time-alfa
   orkmind team-memory add-reader --login login_ana --person ana
   ```

## Publicar o índice de um time

A publicação lê a instância do Time com o login de operação e grava na Organização com o login de
publicação:

```bash
export ORKMIND_TEAM_TENANT=empresa-exemplo
export ORKMIND_TEAM_DATABASE_URL=postgresql://operacao_alfa@time.example:5432/memoria_alfa
export ORKMIND_ORGANIZATION_DATABASE_URL=postgresql://publicacao_alfa@org.example:5432/indice_org

orkmind team-memory publish --team time-alfa
```

A resposta conta as entradas criadas, atualizadas, removidas e mantidas:

```json
{"schema": "orkmind.team-memory-operation/v1", "state": "ok", "created": 1, "updated": 0, "removed": 0, "kept": 0}
```

- O índice do time passa a ser igual às memórias dele. Uma memória removida no Time sai do índice
  na publicação seguinte.
- Repetir sem mudança não altera nada, e as entradas de outros times não são tocadas.
- Uma falha mantém o índice anterior inteiro.
- Todas as memórias do time entram no índice, e o título fica visível para toda a organização.
  Confira os títulos antes de publicar.

## Ler pelas tools do MCP

Cada pessoa configura o servidor MCP com os próprios logins. `ORKMIND_DATABASE_URL` continua sendo a
memória local:

```json
{
  "mcpServers": {
    "orkmind": {
      "command": "python",
      "args": ["-m", "orkmind.mcp"],
      "env": {
        "ORKMIND_DATABASE_URL": "postgresql://orkmind@localhost:5432/orkmind",
        "ORKMIND_TEAM_TENANT": "empresa-exemplo",
        "ORKMIND_TEAM_DATABASE_URL": "postgresql://login_ana@time.example:5432/memoria_alfa",
        "ORKMIND_ORGANIZATION_DATABASE_URL": "postgresql://login_ana@org.example:5432/indice_org"
      }
    }
  }
}
```

| Tool | Argumentos | O que devolve | Instância |
| --- | --- | --- | --- |
| `orkmind_team_memory_list` | `team_id`; `importance`, opcional | As memórias do time com conteúdo, as obrigatórias primeiro, e o catálogo | Time |
| `orkmind_team_memory_get` | `team_id` e `id` | Uma memória com conteúdo | Time |
| `orkmind_team_memory_index` | `team_id`, opcional | O índice agrupado por time, sem conteúdo | Organização |

Configure só as conexões que a pessoa usa. Para ler o índice, ela também precisa ser cadastrada na
Organização com `add-reader`. No exemplo, a Ana usa o mesmo nome de login nos dois servidores.

## Comandos de operação

| Comando | Instância | O que faz |
| --- | --- | --- |
| `declare --instance team` ou `organization` | A indicada | Cria as tabelas e declara o tipo e o tenant |
| `add-person --login L --person P` | Time | Liga um login a uma pessoa, ou reativa a pessoa |
| `add-member --person P --team T --profile F` | Time | Dá o vínculo com o time, ou troca o perfil |
| `revoke-member --person P --team T` | Time | Revoga o vínculo com esse time |
| `add-reader --login L --person P` | Organização | Cadastra ou reativa quem lê o índice |
| `add-publisher --login L --team T` | Organização | Permite que o login publique o time |
| `revoke-publisher --login L --team T` | Organização | Encerra a publicação do time por esse login |
| `deactivate-person --instance team` ou `organization`, `--person P` | A indicada | Encerra toda leitura da pessoa nessa instância |
| `publish --team T` | As duas | Publica o índice do time |

Todos começam com `orkmind team-memory`. Eles usam o login de operação da instância, menos o
`publish`, que usa os dois logins mostrados acima.

A resposta é uma linha de JSON. Nas operações de cadastro, `result` é `criado`, `atualizado` ou
`igual`. Uma recusa sai com código 1 e só com o código do motivo:

```json
{"schema": "orkmind.team-memory-operation/v1", "state": "refused", "error": "memory.configuration.missing"}
```

Revogar um vínculo ou desativar uma pessoa vale na chamada seguinte. Reativar uma pessoa devolve os
vínculos que não foram revogados. Revogar um publicador mantém no índice o que ele já publicou.

## Recusas

As tools devolvem a recusa como resultado de erro, só com o código. A mensagem original do banco
nunca aparece, porque pode conter a conexão ou o conteúdo de uma memória.

| Código | Quando acontece | O que fazer |
| --- | --- | --- |
| `memory.configuration.missing` | Falta uma variável de ambiente | Definir as variáveis da tool ou do comando |
| `memory.query.invalid` | Argumento ausente, desconhecido ou fora do formato; login ou pessoa que não existe; login já ligado a outra pessoa | Corrigir o comando ou cadastrar antes |
| `memory.query.importance-invalid` | `importance` tem um valor que não existe | Usar `low`, `medium`, `important` ou `mandatory` |
| `memory.access.forbidden` | A pessoa não tem vínculo ou cadastro ativo, ou o login do comando não é o de operação | Pedir o vínculo à operação, ou usar o login certo |
| `memory.record.not-found` | O membro pediu um `id` que não existe no time dele | Conferir o `id` na lista |
| `memory.instance.undeclared` | A base não declara o tipo | Rodar `declare` |
| `memory.instance.kind-mismatch` | A conexão aponta para uma instância do outro tipo | Corrigir a variável de conexão |
| `memory.instance.tenant-mismatch` | O tenant da base não é o de `ORKMIND_TEAM_TENANT` | Corrigir o tenant ou a conexão |
| `memory.instance.conflict` | `declare` numa base com outro tipo, outro tenant ou registros de outro tenant | Usar outra base |
| `memory.instance.unavailable` | A conexão ou o banco falhou | Conferir a conexão, a senha e o log do PostgreSQL |
| `memory.login.unrestricted` | O login a cadastrar não é limitado pelas regras por linha | Usar um login comum |
| `memory.index.invalid` | Uma memória não gera uma entrada válida do índice, ou uma entrada guardada está fora do contrato | Conferir a memória e os itens do catálogo que ela cita, ou pedir à operação da Organização que remova a entrada |
| `memory.publish.source-forbidden` | O login do Time não vê o time inteiro | Publicar com o login de operação do Time |
| `memory.publish.forbidden` | O login da Organização não publica esse time | Cadastrar com `add-publisher` |
| `memory.publish.team-unknown` | O time não está no catálogo da instância do Time | Gravar o time no catálogo |

Quem não tem vínculo recebe `memory.access.forbidden` tanto para um `id` que existe quanto para um
que não existe.

## Limites desta versão

- **A publicação é manual.** O índice só muda quando alguém roda `publish`.
- **Cada pessoa precisa do próprio login.** Num login compartilhado, o banco não distingue quem lê.
- **Quem administra o banco consegue ler o conteúdo.** Isso vale para o login de operação e para um
  superusuário do PostgreSQL. As regras por linha não se aplicam a eles.
- **O autor da memória não é conferido.** O campo `author` é o que a operação gravou.
- **Não há comando para gravar ou remover memórias do time.**

## Vindo da 0.5.0

Na 0.5.0, `orkmind_team_memory_list` lia a base de `ORKMIND_DATABASE_URL`, e qualquer login com
`SELECT` nas tabelas via o conteúdo. Agora ela lê só a instância do Time, com vínculo ativo. Para
continuar usando uma base que já tem memórias do time:

1. Rode `declare --instance team` com o login dono das tabelas `team_memory_catalog` e
   `team_memory_records`. As memórias continuam na base, que precisa ter um único tenant.
2. Inclua cada pessoa com `add-person` e `add-member`. Depois do passo 1, um login comum sem
   vínculo não lê mais as memórias, nem com `SELECT` direto.
3. Defina `ORKMIND_TEAM_DATABASE_URL` no servidor MCP de cada pessoa, com o login dela.
