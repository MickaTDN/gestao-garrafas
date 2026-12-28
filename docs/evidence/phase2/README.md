# Evidências da Fase 2

Validação dirigida em Linux, com base de dados descartável PostgreSQL 17.11,
Chromium 154 e dados fictícios. A branch parte do PR #50 em
`b5e51267425bc6b13da3f2a5b6746399a7b6a58f`.

## Resultados

| Verificação | Estado | Evidência |
| --- | --- | --- |
| Retoma local, validade diária do token, mudança de ano, revogação de permissões e revalidação do catálogo | PASS | [Integridade final](integridade-final.txt) |
| Stock insuficiente, saídas concorrentes, PDF simples com e sem dispensa, assinatura e PDF obrigatório em inventário | PASS | [PostgreSQL](postgresql.txt) |
| Migração sobre comprovativos históricos, guarda SQL, números e hashes | PASS | [Integridade final](integridade-final.txt) |
| Propostas externas, reenvios, contrato de exportação Android no servidor e regressões da Fase 1 | PASS | [PostgreSQL](postgresql.txt) |
| Falha documental durante confirmação externa, reversão e repetição | PASS | [PDF com receção Wi-Fi](wifi-pdf.txt) |
| Teclado, foco, linha existente, perda da resposta HTTP, revisão em desktop e móvel | PASS | [Chromium](chromium.txt), [Chromium final](chromium-final.txt) |
| CI integral, Windows, dispositivos Android físicos e homologação física | NOT TESTED | Fora da execução dirigida |

A execução PostgreSQL de 199 testes aprovou 198. No teste de falha documental
com receção Wi-Fi, o pedido de teste dispensava o PDF, pelo que o gerador não
era invocado. O teste passou após pedir explicitamente o PDF. Numa primeira
execução Chromium, 10 de 11 ensaios passaram. O cenário de teclado não
preenchia a pessoa que entregou o material e não chegava à conferência. O
cenário corrigido passou, incluindo a perda da resposta após confirmação e a
repetição do pedido. A validação final cobriu nove testes de integridade e dois
ensaios Chromium. Foram aprovados 201 testes PostgreSQL e 11 ensaios Chromium
**distintos**, sem somar as reexecuções.

A migração protege a reversão para a versão anterior depois de existirem saídas
com dispensa de PDF. A identidade anual dessas saídas permanece consultável.
Nenhum instalador foi publicado. A CI integral e a homologação física continuam
pendentes.
