# Gateways Windows, chaves e origem das cópias

A autorização de cada gateway reside no SCM e está vinculada à instância e à
configuração aprovada. Depois de atualizar uma instalação aprovada pelo mecanismo
anterior, a informática tem de confirmar novamente a configuração no destino.
As autorizações SCM vigentes sobrevivem ao reinício do Windows. A desativação
revoga a autorização antes de pedir a paragem. Se houver um processo, Job ou
listener por reconciliar, preservar os dados e identificar o proprietário antes
de voltar a tentar. A aplicação não termina processos externos.

## Reinício em VM Windows descartável

1. Usar uma VM isolada com a fixture sintética e os três gateways configurados
   e ativos. Confirmar previamente HTTPS, mTLS, CRL e CSRF com os certificados da
   fixture. Copiar o checkout de teste para um caminho local acessível a SYSTEM.
2. Com o Python e as dependências do ambiente de testes, executar do checkout
   `python -m tests.native_windows.gateway_reboot_probe <raiz> <pasta-nova> before`
   com `GVA_DISPOSABLE_REBOOT_VM=1`. A pasta nova deve ficar num disco local
   persistente, fora da raiz da aplicação.
3. Na VM, criar uma tarefa ao arrancar, como SYSTEM, com o mesmo diretório de
   trabalho, Python, variável e argumentos, trocando `before` por `after`.
   Reiniciar e deixar a tarefa terminar antes de iniciar uma sessão. Preservar
   `before.json`, `after.json` e o resultado da tarefa. O teste verifica a mudança
   do arranque, SCM, membros dos Jobs, listeners, exclusão do PostgreSQL, limpeza
   das configurações anteriores e renovação dos segredos transitórios.

## Chaves privadas

| Ficheiro | Identidades de serviço com leitura | Preservação e rotação |
| --- | --- | --- |
| `signing/signing.pem` | Web, Backup, Receiver, Wi-Fi | Cópia cifrada e restauro da identidade existente. Planear rotação com sobreposição da confiança pública e preservação do histórico. |
| `signing/pending-reception.pem` | Web, Backup, Receiver, Wi-Fi | Preservar para abrir propostas pendentes após o restauro. Manter a chave anterior enquanto houver propostas dependentes. |
| `tls/server.key` | Publisher, Backup | Recuperar material na cópia cifrada. Confirmar certificado, DNS, mTLS e CRL antes de ativar no destino. Rodar com a informática. |
| `secrets/sheet-receiver/server.key` | Receiver, Backup | Recuperar material na cópia cifrada e confirmar o par certificado/chave e o controlo de dispositivos antes de ativar. |
| `secrets/management-wifi/server.key` | Wi-Fi, Backup | Recuperar material na cópia cifrada e confirmar certificado, CRL, acesso por dispositivo e CSRF antes de ativar. |

As chaves operacionais dependem de ACLs NTFS e conservam o formato exigido pelos
consumidores. Os testes verificam proprietário e acessos dos seis SIDs e de um
utilizador comum. Um administrador, SYSTEM ou uma identidade consumidora
comprometida pode ler as chaves que usa. O material temporário de Nginx pode
persistir após um corte até à próxima limpeza segura. A autorização e o segredo
de proxy são verificados no processo que recebe o pedido.

## Prova de origem e recibo

O manifesto da cópia assina a instância, versão, SHA-256 do manifesto do
pacote, ficheiros e prova lógica da base de dados. `source_digest` é o SHA-256
dos bytes canónicos assinados da cópia. O SHA-256 do ficheiro cifrado identifica
o contentor. Obter por via independente o UUID e a impressão SHA-256 da chave
pública SPKI da origem antes de um incidente. O pedido autenticado do assistente
via stdin aceita `origin_anchor` com `instance` e `sha256`. O operador deve obter a
âncora fora da cópia. O assistente verifica também qualquer confiança local já
registada. Uma assinatura sem âncora conserva o estado `signed-unpinned`, e os
backups antigos continuam identificados como `legacy`.

O recibo local de recuperação é evidência operacional. Para um recibo
independente, o auditor deve comparar a âncora externa, o contentor, a prova
assinada, a versão e hash do pacote, o identificador da operação, o destino e os
resultados da verificação de dados, histórico e assinaturas. Deve guardar e
assinar esse registo com a sua própria autoridade e carimbo temporal fora da GVA.
Não existe emissão independente automática. Se faltar uma evidência antiga,
registar a lacuna e reconciliar os registos conservados em modo de leitura.

### Matriz de aceitação antes da homologação (ainda não executada)

Executar numa VM Windows descartável, com snapshots e apenas dados sintéticos,
antes de autorizar o perfil físico. Não reutilizar instalações físicas nem
instaladores não aprovados. A prova de CI não substitui este ensaio.

- **Ronda A:** os três gateways aprovados, serviços PostgreSQL/Web/Backup ativos.
  Registar instância, máquina, boot, modo SCM, estado, PID/Job por gateway,
  portas, hashes das configurações e dos tokens (nunca os tokens).
- **Ronda B:** desativar oficialmente pelo menos um gateway (repetir até cobrir
  cada um dos três). Confirmar ausência de consentimento, Start=disabled,
  listener, Job e configuração transitória; manter os restantes aprovados.
  O mesmo probe nas fases before/after verifica a matriz mista.
- Em cada ronda, a tarefa SYSTEM no arranque deve terminar sem sessão iniciada;
  exigir mudança de boot, mesma instância, serviços autorizados em execução,
  desautorizados parados, listeners pertencentes exclusivamente ao respetivo
  Job, PostgreSQL fora dos Jobs e nenhum resíduo de configuração antiga.
- Realizar HTTPS **depois** do reinício, a partir de cliente de teste autorizado:
  validação de CA/DNS, dispositivo válido, certificado revogado, sem certificado,
  rejeição de token sintético anterior nos backends (conservar apenas em memória
  num controlador de ensaio independente, ou proteção DPAPI da identidade SYSTEM
  na VM descartável, nunca em ficheiro claro; não registar o valor), CSRF para gestão, recibo assinado e
  idempotência para receção, GET-only para Stock. Guardar códigos e hashes das
  evidências, sem chaves ou tokens. Não desativar a revogação. Qualquer falha de
  autorização ou exposição inesperada é bloqueio.
- Recuperar uma cópia portátil autorizada numa segunda VM, sem acesso ao DPAPI
  nem à instalação da origem. Exigir instância e chave de assinatura idênticas,
  chave Django e histórico preservados, credenciais PostgreSQL novas, gateways
  desativados e nenhuma alteração ao DDN. Confrontar a evidência lógica das
  tabelas e sequências, stock por referência, movimentos, documentos/PDFs e
  respetivos hashes, assinaturas, recibos e propostas pendentes. Não reativar a
  origem nem publicar os dados restaurados enquanto a conferência estiver
  pendente.
- A fixture de migração do PR #48 verifica as cinco chaves antes da migração,
  após a rotação e após recuperação legada com todos os gateways previamente
  configurados, sem os ativar automaticamente. Usar NTFS/Authz e conta comum
  real, documentar os SIDs efetivos e preservar os hashes das chaves. A prova
  do DDN independente continua obrigatória na validação integral.

### Procedimento de recibo independente

Os percursos `recover` e `recovery-restore` entregam um restauro isolado com
PostgreSQL local para conferência. `recovery-preview` informa que a operação
exige aprovação separada. Conservar `recovery-verified.json` e o diário. A
contraprova do recibo fica no diretório `RecoveryControl` reservado à informática.

Fornecer `origin_anchor` previamente registada por canal independente. No
assistente, introduzir o UUID e a impressão digital SHA-256 do SPKI ou importar
um JSON com `instance` e `sha256`.
`approve-recovery` só abre o diário após nova comparação da prova lógica,
verificação do pacote e conferência explícita da informática. Para prova
`signed-unpinned` ou `legacy`, a autoridade já autorizada do pacote pode
atestar evidência histórica recolhida separadamente. Em Manutenção, importar
só o ficheiro `.sig` ou `.txt` com a assinatura Base64, durante a aprovação.
A entrada JSON por stdin
de `approve-recovery` inclui `confirmed_identity_history: true` e
`historical_receipt`, a assinatura ECDSA P-256/SHA-256 em Base64 dos bytes
canónicos do recibo local, com o prefixo de domínio definido em
`recovery_cutover.py`. A assinatura vale para aquela cópia, destino, operação
e reconciliação. Exigir a conferência independente antes de pedir a assinatura
pelos meios existentes da autoridade. Preservar instalações isoladas antigas
que tenham apenas o recibo anterior para avaliação com a cópia original.

Para homologação, exigir status=verified com âncora independente; preservar a
cópia imutável do contentor e a prova externa correspondente. O auditor deve
verificar independentemente a assinatura ECDSA P-256 sobre o manifesto canónico,
incluindo o contexto de domínio definido em backup_origin.py, e calcular o
source_digest. Verificar os hashes dos membros e do contentor e confrontar a
prova de origem com os recibos locais e a reconciliação do destino.

Registar, num documento JSON ou equivalente canónico conservado fora da GVA:

| Campo obrigatório | Fonte de verificação |
| --- | --- |
| operation_id, source_instance, origin_spki_sha256 | Registo externo da intenção e âncora previamente preservada, ID em recovery-verified.json |
| backup_sha256, source_digest | Hash independente do contentor cifrado e do manifesto lógico assinado |
| source_version, source_package_sha256, target_package_sha256 | Manifestos assinados e pacote autorizado |
| destination_instance, destination_machine, destination_channel | Identidade do destino recolhida independentemente |
| completed_at_utc, evidence_hashes | Data e hashes do recibo de recuperação, estado e prova de reconciliação |
| result, reconciled, signatures_verified | Conferência independente de dados, histórico, assinaturas e identidade; aprovado/falhado/não executado |
| auditor_identity, auditor_signature | Assinatura separada da autoridade do auditor sobre o recibo completo |

O recibo local não demonstra independência e o hash do contentor não substitui
o source_digest. Se faltar uma evidência antiga, não produzir um novo restauro
só para recriar um recibo: reconciliar em leitura e classificar como não
comprovado. A homologação exige âncora independente, vinculação ao destino e
operação, e evidência externa da reconciliação.

### Ensaios pendentes em Windows descartável

- Recuperar num destino novo com âncora introduzida manualmente e repetir com
  importação de JSON numa fixture nova. Testar UUID ou SHA-256 divergentes,
  ficheiro adulterado e troca da âncora entre pré-visualização e confirmação.
- Em Manutenção, ensaiar a aprovação com o recibo correspondente, um recibo
  inválido e recibos de outra cópia, destino e operação. Cancelar com a assinatura
  importada e confirmar que os dados e comprovativos se mantêm e que a aplicação
  continua bloqueada.
- Interromper a aprovação antes de libertar o diário e voltar à opção de
  aprovação. Confirmar que não se repete o restauro, que se usa o mesmo recibo e
  que só se anuncia a disponibilidade após validar os serviços. Se houver uma
  interrupção abrupta depois de retirar o diário, preservar o recibo durável da
  aprovação e reconciliar os serviços com a informática antes de qualquer
  intervenção. Esse intervalo exige validação específica.
- Confirmar que o percurso silencioso também termina em isolamento e deixa
  a entrada em funcionamento dependente da aprovação em Manutenção.
