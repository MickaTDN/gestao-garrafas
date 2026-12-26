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
