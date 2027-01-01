# Memória do time

A memória do time separa o que é de uma pessoa, o que é de um time e o que a organização inteira
pode ver. Cada parte fica numa instância própria. O conteúdo de uma memória do time só é aberto por
membros do time. A organização vê um índice com título, contexto, tags, importância e time, sem o
conteúdo.

Um membro também pode enviar uma memória ao time, de uma máquina cadastrada. O envio fica guardado à
espera de revisão e só vira memória do time quando um Arquiteto ou a Liderança aprova. Esses dois
perfis também gravam direto as memórias que não são obrigatórias. Da mesma máquina, qualquer membro lê
as memórias aprovadas, com a prova da aprovação, e o catálogo, que diz quais times, sistemas, plataformas,
componentes e ambientes uma memória pode citar.

Este guia mostra como preparar as instâncias, cadastrar máquinas, enviar e revisar memórias, ler o
catálogo e as memórias aprovadas, ler pelas tools do MCP, publicar o índice e entender as recusas. Os
nomes e as contas dos exemplos são fictícios. Se a sua instância já foi declarada por uma versão
anterior, comece por [Atualizar uma instância já declarada](#atualizar-uma-instância-já-declarada).

## Os três tipos de instância

| Instância | O que guarda | Quem lê | Quem grava |
| --- | --- | --- | --- |
| Builder | A memória privada, no OrkMind local | O dono da máquina | O dono da máquina |
| Time | O catálogo e as memórias com conteúdo, de um ou mais times, os pedidos recebidos e as decisões sobre eles | Catálogo e memórias: pessoa com vínculo ativo no time. Pedido e decisão da memória aprovada que vale: também pessoa com vínculo ativo no time. Os outros pedidos e decisões: só quem enviou, Arquiteto e Liderança do time e a operação | Catálogo: o login de operação. Memórias: a operação e, pela revisão, Arquiteto e Liderança do time. Pedidos: membro com perfil diferente de `reader` |
| Organização | O índice publicado pelos times | Pessoa ativa registrada nessa instância | O login de publicação, só nos times dele |

A instância Builder é a que você já usa, configurada em `ORKMIND_DATABASE_URL`. Nada sai dela para
as outras duas.

A instância do Time e a da Organização são bases PostgreSQL separadas. A do Time exige o PostgreSQL
14 ou mais novo. Cada uma declara o tipo e o tenant, e uma base sem declaração não responde às tools
do time. Cada time opera a sua instância.
Quem mantém o repositório da rede opera a da Organização.

## Logins

A pessoa é identificada pelo login com que se conecta ao banco. Nenhum argumento de tool ou de
comando escolhe pessoa, tenant ou conexão.

| Login | Instância | O que faz |
| --- | --- | --- |
| Operação | Time ou Organização | É o dono das tabelas. Declara a instância e cadastra os outros logins e as máquinas |
| Membro | Time | Lê o catálogo e as memórias dos times em que tem vínculo ativo, com o pedido e a decisão das aprovadas, e envia pedidos a eles. Com o perfil `architect` ou `leadership`, também revisa |
| Publicador | Organização | Publica o índice dos times para os quais foi cadastrado |
| Leitor | Organização | Lê o índice de todos os times |

O PostgreSQL aplica as mesmas regras a cada linha. Um membro que abre a conexão direto, com `psql`,
não lê mais memórias do que leria pelas tools. Também não grava pedido em nome de outra pessoa, nem de
máquina que não esteja cadastrada e ativa para ele. Decisão, memória aprovada e troca de perfil só são
aceitas de quem tem o perfil para isso, e um membro não altera nem apaga uma decisão gravada.

**Por conexão direta, todo membro do time lê o pedido inteiro de cada memória aprovada que vale**, com a
assinatura, a decisão e a evidência do merge, e o cadastro da máquina que o assinou. É o que
[`memory.list`](#ler-as-memórias-aprovadas-do-time) precisa para responder. Os pedidos que esperam decisão e
os recusados continuam só com quem enviou, Arquiteto e Liderança do time e a operação.

Essas regras não limitam o dono das tabelas, um superusuário nem um login com `BYPASSRLS`. Por isso
o cadastro de membro, publicador e leitor recusa esses logins e os que são membros do papel do
dono. Quem opera a instância e também precisa ler pelas tools usa um segundo login, comum.

## Variáveis de ambiente

| Variável | O que define | Quem usa |
| --- | --- | --- |
| `ORKMIND_TEAM_DATABASE_URL` | Conexão com a instância do Time | Tools de leitura do time, comandos do Time, pedidos e publicação |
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
   orkmind team-memory add-person --login login_ana --person github:github.com/9000000000000001
   orkmind team-memory add-member --person github:github.com/9000000000000001 --team time-alfa --profile builder
   ```

   O id da pessoa é a conta dela na forja: `github` ou `gitlab`, o host e o número da conta, como em
   `github:github.com/9000000000000001` ou `gitlab:gitlab.example.com/42`. O número é o `id` que a
   API da forja devolve, não o nome de usuário. `add-person` aceita outros ids, mas quem é cadastrado
   com um deles só lê pelas tools: não consegue enviar nem ler o catálogo com `request`.

   Os perfis são `reader`, `builder`, `maintainer`, `architect` e `leadership`. Os cinco leem as memórias
   e o catálogo, e todos menos `reader` enviam memórias para revisão. `architect` e `leadership` decidem
   os pedidos do time e gravam direto as memórias que não são obrigatórias. Só `leadership` troca o perfil
   de outra pessoa. Dê `architect` ou `leadership` a pelo menos uma pessoa do time: sem isso, nenhum
   pedido é aprovado.

3. A operação grava o catálogo e, se quiser, as primeiras memórias. Ainda não há comando para isso; use
   o `TeamMemoryStore`, com a mesma conexão:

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
           "author": {
               "person_id": "github:github.com/9000000000000001",
               "machine_id": "ed25519:06e3fd8fda29bb60ab59557de61edb0aecdb231134be30e75b455f8e1b792fa9",
               "profile": "builder",
           },
       })
   ```

   O time precisa estar no catálogo, assim como todo item citado em `context` e `layer_tags`. O
   contrato completo está em `src/orkmind/contracts/team-memory.v1.json`.

## Cadastrar a máquina de uma pessoa

A instância só recebe pedidos assinados por uma máquina cadastrada. Cada máquina tem uma chave Ed25519
própria, e a chave privada nunca sai dela. O id da máquina, no formato `ed25519:<64 dígitos>`, é
calculado a partir da chave pública.

O OrkMind confere os documentos, mas não cria chave, não assina e não consulta a forja. Quem faz isso
é o `ork`, do Orkastery, numa versão que use o contrato `orkmind.team-identity/v1`:

1. Na máquina da pessoa, o `ork` assina uma declaração e a publica, com a conta dela, num comentário
   do repositório privado da rede.
2. Na máquina da operação, o `ork` confere o autor do comentário e a assinatura, e monta o cadastro em
   JSON.
3. A operação inclui a pessoa com `add-person`, se ainda não incluiu, e entrega o cadastro na entrada
   padrão:

   ```bash
   export ORKMIND_TEAM_TENANT=empresa-exemplo
   export ORKMIND_TEAM_DATABASE_URL=postgresql://operacao_alfa@time.example:5432/memoria_alfa

   orkmind team-memory add-machine < cadastro.json
   ```

A resposta é `criado`, ou `igual` quando a máquina já está ativa para a mesma pessoa. A instância
guarda a declaração assinada e a referência ao comentário. Uma pessoa pode ter várias máquinas, e cada
máquina é de uma pessoa só.

Para encerrar os pedidos de uma máquina perdida ou trocada:

```bash
orkmind team-memory revoke-machine --machine ed25519:06e3fd8fda29bb60ab59557de61edb0aecdb231134be30e75b455f8e1b792fa9
```

A revogação é definitiva e vale para todas as operações de `request`. Os pedidos que a máquina já tinha
enviado continuam guardados, e quem revisa decide sobre eles.
Para voltar a usar o comando, a máquina cria outra chave e passa por outro cadastro. A leitura pelas
tools do MCP não depende da máquina: para encerrá-la, use `revoke-member` ou `deactivate-person`.

## Enviar uma memória ao time

O pedido também é um JSON montado e assinado pelo `ork`, na máquina da pessoa. O comando usa o login
dela, não o de operação, e lê até 262.144 bytes da entrada padrão:

```bash
export ORKMIND_TEAM_TENANT=empresa-exemplo
export ORKMIND_TEAM_DATABASE_URL=postgresql://login_ana@time.example:5432/memoria_alfa

orkmind team-memory request < pedido.json
```

O campo `operation` do pedido diz o que fazer:

| Operação | O que faz | `result` |
| --- | --- | --- |
| `identity.check` | Confere a pessoa, a máquina e o vínculo, sem gravar nada, e devolve o perfil em `profile` | `identificado` |
| `memory.submit` | Guarda o pedido, com uma memória, à espera de revisão | `recebido` ou `igual` |
| `catalog.read` | Lê o catálogo, sem gravar nada, e devolve o perfil em `profile` e os itens em `catalog` | `lido` |

`memory.list` está em [Ler as memórias aprovadas do time](#ler-as-memórias-aprovadas-do-time), e as outras
seis operações, em [Revisar as memórias do time](#revisar-as-memórias-do-time).

A resposta de um envio aceito:

```json
{"schema": "orkmind.team-memory-operation/v1", "state": "ok", "result": "recebido", "request_id": "22222222-2222-4222-8222-222222222222", "request_hash": "fded90c8e5a1b4bc47bb1b11cf43e8398b87b0ea885e5beda8ed4d578aa38d6a"}
```

- **Pedido recebido ainda não é memória do time.** Ele não aparece nas tools nem no índice publicado
  até ser aprovado. O autor acompanha os próprios pedidos com `review.list` e `scope` igual a `own`.
- **Repetir o envio é seguro.** O mesmo pedido responde `igual` e não é gravado de novo, mesmo que o
  catálogo ou o perfil tenha mudado depois.
- **Um pedido recusado não fica guardado.** Ele pode ser corrigido, assinado de novo e reenviado com o
  mesmo `request_id`.
- **O autor é conferido.** A pessoa e a máquina da memória precisam ser as do pedido, e o perfil, o do
  vínculo.

O contrato completo está em `src/orkmind/contracts/team-identity.v1.json`.

## Ler o catálogo do time

Uma memória só pode citar o que está no catálogo. Para saber o que existe nele, a pessoa envia um pedido
com a operação `catalog.read`, também montado e assinado pelo `ork`, numa versão que tenha essa
operação. O comando, o login e a máquina são os mesmos do envio:

```bash
orkmind team-memory request < leitura.json
```

A resposta sai numa linha só. Aqui ela está quebrada para facilitar a leitura:

```json
{
  "schema": "orkmind.team-memory-operation/v1",
  "state": "ok",
  "result": "lido",
  "profile": "builder",
  "catalog": [
    {"id": "carrinho", "kind": "component", "title": "Carrinho", "schema": "orkmind.team-memory-catalog-item/v1", "tenant_id": "empresa-exemplo"},
    {"id": "loja", "kind": "system", "title": "Loja", "schema": "orkmind.team-memory-catalog-item/v1", "tenant_id": "empresa-exemplo"},
    {"id": "time-alfa", "kind": "team", "title": "Time Alfa", "schema": "orkmind.team-memory-catalog-item/v1", "tenant_id": "empresa-exemplo"}
  ],
  "request_id": "33333333-3333-4333-8333-333333333333",
  "request_hash": "a89c7b8f1516b18b821607d0d3af6002950524b498ecfd186a8925ff873569cd"
}
```

- **Qualquer perfil lê o catálogo**, inclusive `reader`. É preciso ter vínculo ativo no time do pedido.
- **O catálogo vem inteiro.** Ele é um só para a instância e traz os itens de todos os times dela, não
  só os do time do pedido. Sem itens, `catalog` é uma lista vazia.
- **Nada é gravado.** O mesmo pedido pode ser repetido e devolve o catálogo daquele momento.
- **A resposta tem limite de 1.048.576 bytes (1 MiB).** O limite vale para a linha inteira, com todos os
  campos e a quebra do fim, e não só para os itens. Cada letra acentuada ocupa seis bytes, porque sai
  escrita como `\u00e9`. Acima do limite, a resposta é só a recusa `memory.catalog.too-large`: o
  catálogo nunca vem cortado.

## Ler as memórias aprovadas do time

Com a operação `memory.list`, qualquer membro recebe as memórias aprovadas de um time, com o conteúdo e a
prova da aprovação de cada uma. Ela serve ao `ork`, que confere a assinatura e a aprovação antes de usar
uma memória. O `ork` monta e assina o pedido, numa versão que tenha essa operação. O comando, o login e a
máquina são os mesmos do envio:

```bash
orkmind team-memory request < lista.json
```

O `payload` do pedido tem só `importance`, uma lista com um a quatro destes valores, sem repetir: `low`,
`medium`, `important` e `mandatory`. A resposta sai numa linha só. Aqui ela está quebrada para facilitar a
leitura:

```json
{
  "schema": "orkmind.team-memory-operation/v1",
  "state": "ok",
  "result": "listado",
  "total": 1,
  "items": [
    {
      "received_at": "2026-12-30T09:00:05Z",
      "status": "approved",
      "decision": {
        "person_id": "github:github.com/9000000000000002",
        "decided_at": "2026-12-30T14:00:20Z",
        "reason": null,
        "evidence": {
          "forge": "github",
          "host": "github.com",
          "id": 43,
          "endpoint": "repos/empresa-exemplo/rede/pulls/43",
          "commit": "2a1f0e3d4c5b6a798897a6b5c4d3e2f101234567",
          "merged_by": "github:github.com/9000000000000002",
          "sha256": "5b0679f7d1593816da4785fe8090c40523cdfbb02a23cdef3d752f0428dd42a2"
        }
      },
      "request": {
        "schema": "orkmind.team-identity-request/v1",
        "request_id": "66666666-6666-4666-8666-666666666666",
        "tenant_id": "empresa-exemplo",
        "team_id": "time-exemplo",
        "person_id": "github:github.com/9000000000000001",
        "machine_id": "ed25519:06e3fd8fda29bb60ab59557de61edb0aecdb231134be30e75b455f8e1b792fa9",
        "operation": "memory.submit",
        "created_at": "2026-12-30T09:00:00Z",
        "payload": {
          "schema": "orkmind.team-memory-record/v1",
          "tenant_id": "empresa-exemplo",
          "id": "memoria-exemplo-3",
          "title": "Prazo em toda chamada externa",
          "content": "Toda chamada a outro serviço tem prazo e trata a falta de resposta.\nSem prazo, a falha de um serviço para os que dependem dele.\nDocumentação: https://docs.example.com/engenharia/chamadas-externas",
          "importance": "mandatory",
          "context": {"kind": "component", "id": "componente-exemplo"},
          "layer_tags": [{"layer": "engineering", "context": {"kind": "platform", "id": "plataforma-exemplo"}}],
          "team_id": "time-exemplo",
          "author": {
            "person_id": "github:github.com/9000000000000001",
            "machine_id": "ed25519:06e3fd8fda29bb60ab59557de61edb0aecdb231134be30e75b455f8e1b792fa9",
            "profile": "builder"
          }
        },
        "signature": "8k+3mx/dkffVZJsUohdp/HBcrO3nohk/xCtDBLeJaYuRDdz+h0hlug6TurE74/QujFMnrjvK2LeeABJgXNahCw=="
      },
      "public_key": "MCowBQYDK2VwAyEA11qYAYKxCrfVS/7TyWQHOg7hcvPapiMlrwIaaPcHURo="
    }
  ],
  "request_id": "77777777-7777-4777-8777-777777777777",
  "request_hash": "b61bd2e29e784a1e6ddadd3d4d00102ccbcb1a1e00da7ac5a0351b9fb359dacf"
}
```

A memória é o `payload` de `request`. Os campos de cada item são os que `review.read` devolve.

- **Qualquer perfil recebe a mesma lista**, inclusive `reader`. É preciso ter vínculo ativo no time do
  pedido.
- **A ordem é da aprovação mais nova para a mais antiga.** No mesmo segundo, vale a ordem crescente do
  `request_hash` do pedido da memória.
- **Vêm até 50 memórias, numa linha de até 1.048.576 bytes (1 MiB)**, com a quebra do fim. Cada memória vem
  inteira ou não vem: a primeira que não cabe encerra a lista. `total` conta todas, também as que não
  vieram.
- **Nada é gravado.** O mesmo pedido pode ser repetido e devolve a lista daquele momento.
- **Sem memória aprovada nas importâncias pedidas, a resposta não é uma recusa**: `total` é 0 e `items` é uma
  lista vazia.

Não entram na lista nem no `total`:

- a memória que espera decisão e a recusada;
- a memória de outro time;
- a que a operação gravou com o `TeamMemoryStore`, sem pedido;
- a que a operação trocou ou apagou depois da aprovação, enquanto não for de novo igual à do pedido.

As tools do MCP continuam mostrando toda memória gravada no time, também a que não tem pedido, mas sem a
prova da aprovação.

## Revisar as memórias do time

Toda memória enviada com `memory.submit` está num destes estados:

| `status` | O que significa |
| --- | --- |
| `pending` | Recebida, sem decisão. Não é memória do time |
| `approved` | Aprovada. É memória do time: aparece nas tools e entra na próxima publicação do índice |
| `refused` | Recusada. Não é memória do time |

`approved` e `refused` são finais. Para tentar de novo, o autor envia outra memória. Os pedidos que a
instância recebeu antes de ter a revisão estão em `pending` e são decididos como os outros.

O que falta para uma memória valer depende da importância e do perfil de quem envia:

| Importância | De `builder` ou `maintainer` | De `architect` ou `leadership` |
| --- | --- | --- |
| `low`, `medium` e `important` | Vale depois da aprovação | Vale na hora, com `memory.write` |
| `mandatory` | Vale depois do merge de um PR e da aprovação com a evidência dele | Igual |

### As seis operações

Elas usam o mesmo comando, o mesmo login e a mesma máquina do envio. O `ork` monta e assina o pedido,
numa versão que tenha essas operações:

```bash
orkmind team-memory request < revisao.json
```

| Operação | O que faz | Quem pode | `result` |
| --- | --- | --- | --- |
| `review.list` | Com `scope` igual a `team`, lista os pedidos do time em `pending`. Com `own`, os da própria pessoa, em qualquer estado | `team`: Arquiteto e Liderança. `own`: qualquer perfil | `listado` |
| `review.read` | Devolve um pedido inteiro, em qualquer estado, e a chave pública da máquina que o assinou | Arquiteto e Liderança. Os outros, só o próprio pedido | `lido` |
| `review.approve` | Grava a aprovação e põe a memória, sem mudança, entre as do time | Arquiteto e Liderança | `aprovado` ou `igual` |
| `review.refuse` | Grava a recusa, com um motivo de 1 a 500 caracteres, que o autor lê | Arquiteto e Liderança | `recusado` ou `igual` |
| `memory.write` | Grava uma memória `low`, `medium` ou `important`, que vale na hora | Arquiteto e Liderança | `gravado` ou `igual` |
| `profile.change` | Troca o perfil de uma pessoa que já tem vínculo ativo no time | Liderança | `atualizado` ou `igual` |

- **A decisão cita o `request_hash`** que `review.list` devolve, e não o `id` da memória.
- **A decisão e a memória entram juntas.** Se uma não puder ser gravada, a outra também não é, e o pedido
  continua em `pending`. De duas decisões ao mesmo tempo, vale a primeira.
- **Quem tem o perfil pode aprovar a própria memória.**
- **Uma memória que já vale não é trocada.** Se o `id` já existe na instância, mesmo em outro time, a
  resposta é `memory.review.record-exists`.
- **Repetir um pedido é seguro.** As duas leituras não gravam nada. Nas outras quatro, o mesmo pedido
  responde `igual` e não grava de novo. Repetir uma troca de perfil antiga não desfaz uma mais nova.
- **O pedido de quem decidiu fica guardado inteiro**, com a assinatura, para conferência.

### A lista e a leitura

`review.list` devolve em `total` quantos pedidos existem nesse `scope` e, em `items`, até 50 deles: em
`team`, do mais antigo para o mais novo; em `own`, do mais novo para o mais antigo. Decida os primeiros
para ver os seguintes. A resposta sai numa linha só. Aqui ela está quebrada para facilitar a leitura:

```json
{
  "schema": "orkmind.team-memory-operation/v1",
  "state": "ok",
  "result": "listado",
  "total": 1,
  "items": [
    {
      "request_hash": "5b43ba8a98cc51ed11f81947f4fab256c299992fcf0e6b2187d48f28f8cd0348",
      "received_at": "2026-12-29T12:00:05Z",
      "status": "pending",
      "person_id": "github:github.com/9000000000000001",
      "title": "Migração de esquema antes do serviço",
      "importance": "mandatory",
      "context": {"id": "componente-exemplo", "kind": "component"},
      "layer_tags": [{"layer": "architecture", "context": {"id": "plataforma-exemplo", "kind": "platform"}}],
      "decision": null
    }
  ],
  "request_id": "66666666-6666-4666-8666-666666666666",
  "request_hash": "6cecce9acf96a4fa78ea8df3f5493fb56e947ecae5e39595d262923bea62973f"
}
```

A lista não traz o conteúdo. `review.read` traz o pedido inteiro em `request`, a chave em `public_key` e
os mesmos `received_at`, `status` e `decision`. Depois de decidido, `decision` diz quem decidiu, quando, o
motivo da recusa e a evidência do merge.

**Toda leitura de um pedido por Arquiteto e Liderança mostra o conteúdo inteiro**, também das memórias que
esperam decisão e das recusadas. Quem envia deve contar com isso. Com `review.read`, os outros membros leem
só os próprios pedidos. O pedido de uma memória aprovada que vale chega a todo membro do time por
[`memory.list`](#ler-as-memórias-aprovadas-do-time), com a decisão e a evidência.

### A memória obrigatória

A memória `mandatory` é enviada com `memory.submit`, por qualquer perfil que envia. Depois disso:

1. O `ork` do autor abre um PR no repositório privado da rede, com a conta dele. O PR mostra o título, o
   contexto, as tags, a importância, o time, o tenant e o hash do pedido, sem o conteúdo. Quem lê esse
   repositório vê esses campos antes da aprovação, e continua vendo se a memória for recusada.
2. Uma pessoa faz o merge na forja.
3. O `ork` de um Arquiteto ou da Liderança lê o merge na forja e assina a aprovação, com a evidência dele
   em `evidence`: a forja, o PR, o commit, quem fez o merge e o SHA-256 do documento.

Sem a evidência, a resposta é `memory.review.merge-required`. `memory.write` responde o mesmo para toda
obrigatória. Um PR fechado sem merge não muda nada: a memória continua em `pending` até alguém a recusar.

**A instância não fala com a forja.** Ela confere se a evidência combina com o pedido e a guarda, mas não
confere se o merge existiu. Um Arquiteto ou alguém da Liderança que assine uma evidência falsa consegue
aprovar sem merge. A evidência fica guardada na decisão, para conferência: `review.read` a devolve, e
qualquer pessoa com acesso ao repositório pode compará-la com o PR.

### Trocar o perfil de uma pessoa

`profile.change` troca só o perfil, no time do pedido, e vale no pedido seguinte. Não cria nem encerra
vínculo: isso continua com a operação, em `add-member` e `revoke-member`. Uma pessoa desativada não conta
como vínculo ativo, e a resposta é `memory.member.unknown`.

A Liderança pode trocar o próprio perfil. Se o time ficar sem Liderança, a operação dá esse perfil a
alguém com `add-member`.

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
   orkmind team-memory add-reader --login login_ana --person github:github.com/9000000000000001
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
| `declare --instance team` ou `organization` | A indicada | Cria as tabelas e declara o tipo e o tenant. Numa instância do Time já declarada, cria só o que falta |
| `add-person --login L --person P` | Time | Liga um login a uma pessoa, ou reativa a pessoa |
| `rename-person --person P --new-person N` | Time | Troca um id antigo pelo id da conta na forja |
| `add-member --person P --team T --profile F` | Time | Dá o vínculo com o time, ou troca o perfil |
| `revoke-member --person P --team T` | Time | Revoga o vínculo com esse time |
| `add-machine < cadastro.json` | Time | Cadastra a máquina de uma pessoa |
| `revoke-machine --machine M` | Time | Revoga a máquina em definitivo |
| `request < pedido.json` | Time | Confere a identidade, envia, revisa e lista memórias, lê o catálogo ou troca um perfil, com um pedido assinado e o login da pessoa |
| `add-reader --login L --person P` | Organização | Cadastra ou reativa quem lê o índice |
| `add-publisher --login L --team T` | Organização | Permite que o login publique o time |
| `revoke-publisher --login L --team T` | Organização | Encerra a publicação do time por esse login |
| `deactivate-person --instance team` ou `organization`, `--person P` | A indicada | Encerra toda leitura da pessoa nessa instância e, no Time, todo pedido dela |
| `publish --team T` | As duas | Publica o índice do time |

Todos começam com `orkmind team-memory`. Eles usam o login de operação da instância, com duas
exceções: o `publish`, que usa os dois logins mostrados acima, e o `request`, que usa o da pessoa.

A resposta é uma linha de JSON. Nas operações de cadastro, `result` é `criado`, `atualizado` ou
`igual`. Uma recusa sai com código 1 e só com o código do motivo:

```json
{"schema": "orkmind.team-memory-operation/v1", "state": "refused", "error": "memory.configuration.missing"}
```

Revogar um vínculo ou uma máquina, ou desativar uma pessoa, vale na chamada seguinte. Reativar uma
pessoa devolve os vínculos e as máquinas que não foram revogados. Revogar um publicador mantém no
índice o que ele já publicou.

## Recusas

As tools devolvem a recusa como resultado de erro, só com o código. A mensagem original do banco
nunca aparece, porque pode conter a conexão ou o conteúdo de uma memória. `add-machine` e `request`
também não repetem nenhum trecho do documento recebido.

| Código | Quando acontece | O que fazer |
| --- | --- | --- |
| `memory.configuration.missing` | Falta uma variável de ambiente | Definir as variáveis da tool ou do comando |
| `memory.query.invalid` | Argumento ausente, desconhecido ou fora do formato; login ou pessoa que não existe; login já ligado a outra pessoa; id que `rename-person` não aceita | Corrigir o comando ou cadastrar antes |
| `memory.query.importance-invalid` | `importance` tem um valor que não existe | Usar `low`, `medium`, `important` ou `mandatory` |
| `memory.access.forbidden` | A pessoa não tem vínculo ou cadastro ativo, ou o login do comando não é o de operação | Pedir o vínculo à operação, ou usar o login certo |
| `memory.record.not-found` | O membro pediu um `id` que não existe no time dele | Conferir o `id` na lista |
| `memory.instance.undeclared` | A base não declara o tipo, ou é uma instância do Time já declarada por uma versão anterior. Toda instância do Time já declarada precisa de um novo `declare` para responder a `memory.list` | Rodar `declare` com o login de operação |
| `memory.instance.kind-mismatch` | A conexão aponta para uma instância do outro tipo | Corrigir a variável de conexão |
| `memory.instance.tenant-mismatch` | O tenant da base, do pedido ou da declaração da máquina não é o de `ORKMIND_TEAM_TENANT` | Corrigir o tenant ou a conexão, ou assinar para o tenant certo |
| `memory.instance.conflict` | `declare` numa base com outro tipo, outro tenant ou registros de outro tenant | Usar outra base |
| `memory.instance.unavailable` | A conexão ou o banco falhou, ou `declare` encontrou um pedido guardado fora do formato | Conferir a conexão, a senha e o log do PostgreSQL. Se o log citar `team_memory_requests_document`, ver [Atualizar uma instância já declarada](#atualizar-uma-instância-já-declarada) |
| `memory.login.unrestricted` | O login a cadastrar não é limitado pelas regras por linha | Usar um login comum |
| `memory.index.invalid` | Uma memória não gera uma entrada válida do índice, ou uma entrada guardada está fora do contrato | Conferir a memória e os itens do catálogo que ela cita, ou pedir à operação da Organização que remova a entrada |
| `memory.publish.source-forbidden` | O login do Time não vê o time inteiro | Publicar com o login de operação do Time |
| `memory.publish.forbidden` | O login da Organização não publica esse time | Cadastrar com `add-publisher` |
| `memory.publish.team-unknown` | O time não está no catálogo da instância do Time | Gravar o time no catálogo |

Quem não tem vínculo recebe `memory.access.forbidden` tanto para um `id` que existe quanto para um
que não existe.

### Recusas de máquina e de pedido

Estas recusas são de `add-machine`, `revoke-machine` e `request`. A primeira regra que falha decide o
código.

| Código | Quando acontece | O que fazer |
| --- | --- | --- |
| `memory.identity.registration-invalid` | O cadastro está fora do formato, ou o id da máquina não é o da chave | Gerar o cadastro de novo no `ork` |
| `memory.identity.evidence-mismatch` | A referência ao comentário não é da forja da pessoa ou desta declaração | Gerar o cadastro de novo, a partir do comentário certo |
| `memory.identity.machine-conflict` | A máquina já foi cadastrada para outra pessoa | Criar outra chave na máquina e cadastrá-la |
| `memory.identity.request-invalid` | O pedido não é um JSON no formato do contrato ou passa do tamanho | Montar o pedido de novo |
| `memory.identity.person-missing` | O pedido não diz a pessoa | Montar o pedido de novo |
| `memory.identity.machine-missing` | O pedido não diz a máquina | Montar o pedido de novo |
| `memory.identity.signature-missing` | O pedido não tem assinatura | Assinar o pedido |
| `memory.identity.operation-unsupported` | Esta versão não conhece a operação pedida | Atualizar o OrkMind ou corrigir a operação |
| `memory.identity.person-unknown` | No pedido, o login não é de uma pessoa ativa, o que inclui o login de operação. No cadastro, a pessoa da declaração não está incluída ou foi desativada | Incluir a pessoa com `add-person`, ou usar o login dela |
| `memory.identity.person-mismatch` | O login é de outra pessoa, ou a pessoa ainda está cadastrada com um id antigo | Usar o login de quem assinou, ou trocar o id com `rename-person` |
| `memory.identity.machine-unknown` | A máquina não está cadastrada, ou não é desta pessoa | Conferir o id ou cadastrar com `add-machine` |
| `memory.identity.machine-revoked` | A máquina foi revogada | Criar outra chave na máquina e cadastrá-la |
| `memory.identity.signature-invalid` | A assinatura não confere com o documento e a chave da máquina | Assinar de novo, sem mudar o documento depois |
| `memory.identity.request-conflict` | O `request_id` já foi recebido com outro conteúdo ou de outra pessoa | Criar um pedido com outro `request_id` |
| `memory.identity.author-mismatch` | O tenant, o time, a pessoa ou a máquina da memória não são os do pedido, em `memory.submit` e `memory.write` | Corrigir a memória e assinar de novo |
| `memory.identity.profile-mismatch` | O perfil do autor não é o do vínculo | Usar o perfil que `identity.check` devolve e assinar de novo |

`request` também pode responder:

- `memory.access.forbidden`, quando a pessoa não tem vínculo ativo no time, o cadastro mudou durante o
  pedido ou a pessoa foi cadastrada por uma versão anterior depois do último `declare`. Confira o vínculo
  e, no último caso, repita o `add-person` com a versão nova. O mesmo pedido pode ser reenviado.
- `memory.catalog.too-large`, só em `catalog.read`, quando a resposta passaria de 1.048.576 bytes. Peça
  à operação que encurte os títulos do catálogo.
- Um código `memory.record.*`, em `memory.submit`, `memory.write` e `review.approve`, quando a memória está
  fora do contrato `orkmind.team-memory/v1`, cita um item que não está no catálogo da instância ou tem
  autor com perfil `reader`. Em `review.approve`, o catálogo é o do momento da aprovação, e o pedido
  continua em `pending`: a operação acerta o catálogo, ou alguém recusa a memória.

### Recusas da revisão

Estas recusas são só das seis operações da revisão, que também podem dar as da seção anterior. Um pedido
recusado não grava nada e não ocupa o `request_id`.

| Código | Quando acontece | O que fazer |
| --- | --- | --- |
| `memory.access.profile-forbidden` | O perfil da pessoa não permite a operação | Pedir a quem tem o perfil, ou pedir a troca de perfil à Liderança |
| `memory.review.request-unknown` | Nenhum pedido de memória deste time que a pessoa possa ler tem esse `request_hash` | Conferir o hash e o time com `review.list` |
| `memory.review.already-decided` | O pedido já foi aprovado ou recusado | Ler a decisão com `review.read`. Ela é final |
| `memory.review.request-invalid` | A assinatura ou o hash do pedido guardado não confere, ou a memória é de outro tenant, time, pessoa ou máquina que não os do pedido. Só uma gravação direta no banco cria um pedido assim | Recusar a memória e pedir ao autor que a envie de novo pelo `ork` |
| `memory.review.record-exists` | Já existe na instância uma memória com esse `id` | Recusar a memória, se ela está em `pending`, e enviar outra com um `id` novo |
| `memory.review.merge-required` | A memória é obrigatória e a aprovação veio sem evidência, ou ela veio por `memory.write` | Enviar com `memory.submit` e aprovar depois do merge do PR |
| `memory.review.evidence-mismatch` | A evidência não é da forja de quem assina, o endereço não é o do PR citado, o documento não é o deste pedido, ou a memória não é obrigatória | Ler o merge de novo no `ork` e assinar outra aprovação |
| `memory.member.unknown` | A pessoa de `profile.change` não tem vínculo ativo neste time | Conferir o id, ou pedir o vínculo à operação com `add-member` |

## Limites desta versão

- **A publicação é manual.** O índice só muda quando alguém roda `publish`.
- **Cada pessoa precisa do próprio login.** Num login compartilhado, o banco não distingue quem lê.
- **Quem administra o banco consegue ler o conteúdo.** Isso vale para o login de operação e para um
  superusuário do PostgreSQL, e inclui os pedidos que esperam revisão. As regras por linha não se
  aplicam a eles.
- **A instância não confere o merge na forja.** Ela guarda a evidência que um Arquiteto ou a Liderança
  assinou, como em [A memória obrigatória](#a-memória-obrigatória).
- **Ninguém é avisado de que há memória à espera.** Quem revisa precisa consultar `review.list`, que mostra
  50 pedidos por vez. Também não há lista das decisões já tomadas nem dos membros do time.
- **Uma memória que já vale não é retirada nem trocada pela revisão.** O `put_record` do
  `TeamMemoryStore`, usado pela operação, troca a memória de mesmo `id` do mesmo time.
- **O banco não confere assinatura nem calcula hash.** Quem faz isso é o comando `request`. Um membro que
  grava direto no banco pode deixar um pedido com assinatura ou hash inválido, mas só em nome próprio e de
  uma máquina dele. Esse pedido aparece em `review.list` e não pode ser aprovado pelo comando. Se ele
  repetir o hash de outro pedido, a decisão vale para o verdadeiro, e só a operação tira o falso da lista.
- **Quem revisa e grava direto no banco pode aprovar sem gravar a memória.** Pelo comando, as duas entram
  juntas. Se isso acontecer, o pedido fica em `approved` sem memória, e o autor envia outra.
- **`memory.list` não tem busca nem página seguinte.** Num time com mais de 50 memórias aprovadas nas
  importâncias pedidas, as mais antigas só aparecem num pedido com menos importâncias, se couberem. As tools
  do MCP leem todas.
- **O autor só é conferido nos pedidos.** Nas memórias gravadas pela operação, o campo `author` é o que ela
  gravou.
- **Não há comando para gravar itens do catálogo, nem para remover memórias ou itens.** `catalog.read` só
  lê. A operação grava o catálogo com o `TeamMemoryStore`, que não remove nada, como em
  [Preparar a instância do Time](#preparar-a-instância-do-time).

## Atualizar uma instância já declarada

**Toda instância do Time já declarada precisa de um novo `declare` para responder a `memory.list`.** Isso vale
para a 0.7.0 e para as versões anteriores. Numa instância anterior à 0.7.0, o mesmo `declare` também traz a
revisão. A instância da Organização não muda.

**Depois do `declare`, todo membro do time passa a ler, por conexão direta, o pedido inteiro de cada memória
aprovada que vale**, com a decisão e a evidência do merge. Isso inclui as memórias aprovadas antes do
`declare`. Nenhuma permissão de gravação muda.

1. Atualize o pacote na máquina da operação e na de quem vai enviar, revisar ou listar memórias.
2. Rode `declare` com o login de operação, que precisa ser o dono das tabelas:

   ```bash
   orkmind team-memory declare --instance team
   ```

   A resposta é `atualizado`. As memórias, as pessoas, os vínculos, as máquinas e os pedidos ficam como
   estão, e quem já estava cadastrado usa as operações novas sem outro cadastro. Rodar de novo responde `igual`.
3. Se a instância é da 0.6.0, siga também [Vindo da 0.6.0](#vindo-da-060). Se é da 0.5.0, comece por
   [Vindo da 0.5.0](#vindo-da-050).

Antes do `declare`, `memory.list` responde `memory.instance.undeclared`. Numa instância anterior à 0.7.0, as
seis operações da revisão respondem o mesmo. As que a instância já respondia continuam funcionando.

Depois do `declare`, use só a versão nova para cadastrar pessoas. Quem for incluído por uma versão
anterior à 0.7.0 continua lendo as memórias pelas tools do MCP, mas recebe `memory.access.forbidden` na
revisão e em `memory.list`. Para corrigir, repita o `add-person` com a versão nova, mesmo que a resposta seja `igual`.

Se `declare` responder `memory.instance.unavailable` e o log do PostgreSQL citar
`team_memory_requests_document`, a instância guarda um pedido fora do formato do contrato. O comando
`request` nunca grava um assim; ele veio de uma gravação direta no banco. `declare` não mudou nada. O log
não diz qual é o pedido. Este trecho, com o login de operação, escreve o `request_id` de cada um:

```python
import os

import psycopg
from pydantic import ValidationError

from orkmind.core.team_identity import REQUEST_ADAPTER
from orkmind.core.team_memory import RECORD_ADAPTER

with psycopg.connect(os.environ["ORKMIND_TEAM_DATABASE_URL"]) as connection:
    query = "SELECT request_id, request FROM team_memory_requests"
    for request_id, request in connection.execute(query):
        try:
            REQUEST_ADAPTER.validate_python(request)
            RECORD_ADAPTER.validate_python(request["payload"])
        except ValidationError:
            print(request_id)
```

Confira esses pedidos, apague-os da tabela `team_memory_requests` e rode `declare` de novo.

## Vindo da 0.6.0

A leitura pelas tools do MCP continua funcionando sem mudança. Para receber envios, responder à leitura
do catálogo e a `memory.list` e ter a revisão, a instância do Time precisa das tabelas de máquinas, de pedidos e de
decisões, e cada pessoa, do id da conta na forja e de uma máquina cadastrada. A instância da Organização
não muda. Siga esta ordem:

1. Atualize o pacote na máquina da operação e na de quem vai enviar, revisar ou listar memórias ou ler o catálogo.
2. Rode `declare` com o login de operação, que precisa ser o dono das tabelas. A resposta é
   `atualizado`, e as memórias, as pessoas e os vínculos ficam como estão. Um `declare` só cria tudo o que
   falta. Antes disso, os comandos novos respondem `memory.instance.undeclared`.

   ```bash
   orkmind team-memory declare --instance team
   ```

3. Troque o id de quem foi cadastrado com outro formato. O login e os vínculos continuam os mesmos, e
   as memórias antigas mantêm o autor gravado.

   ```bash
   orkmind team-memory rename-person --person ana --new-person github:github.com/9000000000000001
   ```

   Confira o número da conta antes: um id que já está no formato da forja não pode ser trocado.
4. Cadastre as máquinas, como em [Cadastrar a máquina de uma pessoa](#cadastrar-a-máquina-de-uma-pessoa).

Depois do passo 2, use só a versão nova para cadastrar pessoas. Quem for incluído pela CLI 0.6.0 fica
sem a permissão de usar `request`. Para corrigir, repita o `add-person` com a versão nova, mesmo que a
resposta seja `igual`.

## Vindo da 0.5.0

Na 0.5.0, `orkmind_team_memory_list` lia a base de `ORKMIND_DATABASE_URL`, e qualquer login com
`SELECT` nas tabelas via o conteúdo. Agora ela lê só a instância do Time, com vínculo ativo. Para
continuar usando uma base que já tem memórias do time:

1. Rode `declare --instance team` com o login dono das tabelas `team_memory_catalog` e
   `team_memory_records`. As memórias continuam na base, que precisa ter um único tenant.
2. Inclua cada pessoa com `add-person` e `add-member`. Depois do passo 1, um login comum sem
   vínculo não lê mais as memórias, nem com `SELECT` direto. Use já o id da conta na forja, como em
   [Preparar a instância do Time](#preparar-a-instância-do-time).
3. Defina `ORKMIND_TEAM_DATABASE_URL` no servidor MCP de cada pessoa, com o login dela.
