# Memória do time

A memória do time separa o que é de uma pessoa, o que é de um time e o que a organização inteira
pode ver. Cada parte fica numa instância própria. O conteúdo de uma memória do time só é aberto por
membros do time. A organização vê um índice com título, contexto, tags, importância e time, sem o
conteúdo.

Um membro também pode enviar uma memória ao time, de uma máquina cadastrada. O envio fica guardado à
espera de revisão e ainda não é memória do time. Da mesma máquina, ele lê o catálogo, que diz quais
times, sistemas, plataformas, componentes e ambientes uma memória pode citar.

Este guia mostra como preparar as instâncias, cadastrar máquinas, enviar memórias, ler o catálogo, ler
pelas tools do MCP, publicar o índice e entender as recusas. Os nomes e as contas dos exemplos são
fictícios. Se a sua instância foi criada numa versão anterior, comece por
[Vindo da 0.6.0](#vindo-da-060) ou [Vindo da 0.5.0](#vindo-da-050).

## Os três tipos de instância

| Instância | O que guarda | Quem lê | Quem grava |
| --- | --- | --- | --- |
| Builder | A memória privada, no OrkMind local | O dono da máquina | O dono da máquina |
| Time | O catálogo e as memórias com conteúdo, de um ou mais times, e os pedidos recebidos | Catálogo e memórias: pessoa com vínculo ativo no time. Pedidos: quem enviou e a operação | Catálogo e memórias: o login de operação. Pedidos: membro com perfil diferente de `reader` |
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
| Membro | Time | Lê o catálogo e as memórias dos times em que tem vínculo ativo e envia pedidos a eles |
| Publicador | Organização | Publica o índice dos times para os quais foi cadastrado |
| Leitor | Organização | Lê o índice de todos os times |

O PostgreSQL aplica as mesmas regras a cada linha. Um membro que abre a conexão direto, com `psql`,
não lê mais memórias do que leria pelas tools. Também não grava pedido em nome de outra pessoa, nem de
máquina que não esteja cadastrada e ativa para ele.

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
   e o catálogo, e todos menos `reader` enviam memórias para revisão. Nenhum grava direto nas memórias
   do time.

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

A revogação é definitiva e vale para o envio de memórias e para a leitura do catálogo com `request`.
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

A resposta de um envio aceito:

```json
{"schema": "orkmind.team-memory-operation/v1", "state": "ok", "result": "recebido", "request_id": "22222222-2222-4222-8222-222222222222", "request_hash": "fded90c8e5a1b4bc47bb1b11cf43e8398b87b0ea885e5beda8ed4d578aa38d6a"}
```

- **Pedido recebido ainda não é memória do time.** Ele não aparece nas tools nem no índice publicado.
  A revisão virá numa versão futura; até lá, o pedido fica guardado.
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
| `declare --instance team` ou `organization` | A indicada | Cria as tabelas e declara o tipo e o tenant. Numa instância do Time da 0.6.0, cria só o que falta |
| `add-person --login L --person P` | Time | Liga um login a uma pessoa, ou reativa a pessoa |
| `rename-person --person P --new-person N` | Time | Troca um id antigo pelo id da conta na forja |
| `add-member --person P --team T --profile F` | Time | Dá o vínculo com o time, ou troca o perfil |
| `revoke-member --person P --team T` | Time | Revoga o vínculo com esse time |
| `add-machine < cadastro.json` | Time | Cadastra a máquina de uma pessoa |
| `revoke-machine --machine M` | Time | Revoga a máquina em definitivo |
| `request < pedido.json` | Time | Envia uma memória, lê o catálogo ou confere a identidade, com um pedido assinado e o login da pessoa |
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
| `memory.instance.undeclared` | A base não declara o tipo, ou é uma instância do Time da 0.6.0 que ainda não foi atualizada | Rodar `declare` com o login de operação |
| `memory.instance.kind-mismatch` | A conexão aponta para uma instância do outro tipo | Corrigir a variável de conexão |
| `memory.instance.tenant-mismatch` | O tenant da base, do pedido ou da declaração da máquina não é o de `ORKMIND_TEAM_TENANT` | Corrigir o tenant ou a conexão, ou assinar para o tenant certo |
| `memory.instance.conflict` | `declare` numa base com outro tipo, outro tenant ou registros de outro tenant | Usar outra base |
| `memory.instance.unavailable` | A conexão ou o banco falhou | Conferir a conexão, a senha e o log do PostgreSQL |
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
| `memory.identity.author-mismatch` | O tenant, o time, a pessoa ou a máquina da memória não são os do pedido | Corrigir a memória e assinar de novo |
| `memory.identity.profile-mismatch` | O perfil do autor não é o do vínculo | Usar o perfil que `identity.check` devolve e assinar de novo |

`request` também pode responder:

- `memory.access.forbidden`, quando a pessoa não tem vínculo ativo no time ou o cadastro mudou durante
  o pedido. Depois de conferir o vínculo, o mesmo pedido pode ser reenviado.
- `memory.catalog.too-large`, só em `catalog.read`, quando a resposta passaria de 1.048.576 bytes. Peça
  à operação que encurte os títulos do catálogo.
- Um código `memory.record.*`, só em `memory.submit`, quando a memória está fora do contrato
  `orkmind.team-memory/v1`, cita um item que não está no catálogo da instância ou tem autor com perfil
  `reader`.

## Limites desta versão

- **A publicação é manual.** O índice só muda quando alguém roda `publish`.
- **Cada pessoa precisa do próprio login.** Num login compartilhado, o banco não distingue quem lê.
- **Quem administra o banco consegue ler o conteúdo.** Isso vale para o login de operação e para um
  superusuário do PostgreSQL, e inclui os pedidos que esperam revisão. As regras por linha não se
  aplicam a eles.
- **O pedido recebido ainda não tem revisão.** Não há comando para listar, aprovar ou recusar pedidos.
- **O banco não confere assinatura.** Quem confere é o comando `request`. Um membro que grava direto no
  banco pode deixar um pedido com assinatura inválida, mas só em nome próprio e de uma máquina dele.
  Por isso o pedido é guardado inteiro, para a assinatura ser conferida de novo antes da aprovação.
- **O autor só é conferido no envio.** Nas memórias gravadas pela operação, o campo `author` é o que ela
  gravou.
- **Não há comando para gravar ou remover memórias do time, nem itens do catálogo.** `catalog.read`
  só lê. A operação grava os dois com o `TeamMemoryStore`, que não remove nenhum, como em
  [Preparar a instância do Time](#preparar-a-instância-do-time).

## Vindo da 0.6.0

A leitura pelas tools do MCP continua funcionando sem mudança. Para receber envios e responder à leitura
do catálogo, a instância do Time precisa das tabelas de máquinas e de pedidos, e cada pessoa, do id da
conta na forja e de uma máquina cadastrada. A instância da Organização não muda. Siga esta ordem:

1. Atualize o pacote na máquina da operação e na de quem vai enviar memórias ou ler o catálogo.
2. Rode `declare` com o login de operação, que precisa ser o dono das tabelas. A resposta é
   `atualizado`, e as memórias, as pessoas e os vínculos ficam como estão. Antes disso, os comandos
   novos respondem `memory.instance.undeclared`.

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
