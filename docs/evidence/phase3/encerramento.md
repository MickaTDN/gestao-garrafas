# Encerramento da Fase 3

Validação dirigida em Linux com dados fictícios. Os registos e as capturas da
primeira entrega da Fase 3 continuam no mesmo diretório.

| Prioridade | Critério | Resultado |
| --- | --- | --- |
| P0 | A falha no INSERT do ficheiro PDF reverte o stock, a transferência, o documento, a numeração e a auditoria da confirmação. | PASS |
| P1 | Alterações ABA de capacidade, localização e estado invalidam as contagens. Alterações de designação ou de mínimo preservam as contagens válidas. A alteração e reposição da composição do âmbito exige reconciliação. | PASS |
| P1 | A reconciliação preserva 460 contagens válidas, regista as retiradas e invalidadas em auditoria e deixa pendentes as referências acrescentadas ou invalidadas. Só o titular do rascunho com permissão de inventário pode aprová-la no próprio dia. | PASS |
| P1 | Ligações PostgreSQL independentes para alterações concorrentes e confirmações repetidas. Repetição do pedido depois de se perder a resposta HTTP comprovada em Chromium. | PASS |
| P2 | Pesquisa e listagem distinguem pendente, registada e desatualizada. | PASS |
| P3 | Uma diferença negativa inferior a uma caixa apresenta o sinal nas unidades, por exemplo `−2 un.`. | PASS |

A versão monotónica existente da referência deteta alterações de stock e de
configuração. Os eventos de auditoria registam também a revisão do âmbito
afetado. Uma reconciliação invalida o token anterior e exige nova conferência.
O operador pode reconciliar apenas inventários de âmbito fixo. Se a localização
ou o setor do âmbito deixou de estar disponível, o rascunho fica bloqueado.

Foram aprovados **168 testes em PostgreSQL 17.11** e **quatro ensaios Chromium
distintos**. O cenário da diferença negativa foi reexecutado após o ajuste de
formatação. Ruff, a verificação de migrações e `git diff --check` passaram.

- [Terminal PostgreSQL](encerramento-postgresql.txt)
- [Terminal Chromium](encerramento-chromium.txt)
- [Reexecução da formatação](encerramento-chromium-format.txt)

## Capturas

- [Contagem desatualizada](contagem-desatualizada.png)
- [Pré-visualização da reconciliação](reconciliacao-previsualizacao.png)
- [Rascunho após reconciliação](reconciliacao-aplicada.png)
- [Divergência negativa](divergencia-negativa.png)

**NOT TESTED:** CI integral, Windows, homologação física, exclusão de escritas
concorrentes durante a reversão da migração 0015, interrupção real da migração e
recuperação integral de um backup pós-0015. Os bloqueios de distribuição e
homologação física mantêm-se.
