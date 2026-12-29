# Revisão independente da Fase 4

Os testes de reprodução foram executados sobre `fc72020445d9e089fde1d53878a80104c39c32aa`, com PostgreSQL 17.11, em Linux e com dados fictícios.

| Prioridade | Critério e teste em `web.tests_phase4.Phase4Tests` | Antes | Depois |
| --- | --- | --- | --- |
| P0 | A ficha só consulta as contagens iniciais e a reconciliação com histórico integral, inclusive após revogação na mesma sessão. `test_reference_opening_balances_require_full_history_even_after_revocation` | FAIL. A data histórica continuava visível. | PASS |
| P1 | O Excel filtrado inclui a origem das transferências e conserva a ordem e as quantidades da listagem. `test_history_xlsx_includes_transfer_origin_without_counting_a_second_row` | FAIL. O teste terminou com `ValueError` porque faltavam as colunas anteriores. | PASS |
| P2 | O detalhe e o Excel distinguem valores conhecidos, ausência registada e informação desconhecida. `test_missing_historical_position_keys_and_explicit_nulls_have_distinct_labels` | FAIL. Uma transferência antiga não apresentava a informação como desconhecida. | PASS |
| — | CI integral, execução Windows e homologação física | NOT TESTED | NOT TESTED |

As regressões dirigidas incluem permissões e revogação, transferências autónomas, movimentos históricos de referências inativas, saldos, paginação e integridade de documentos. Passaram 42 testes em PostgreSQL 17.11 e dois ensaios em Chromium 154. Os logs finais incluem os nomes e resultados de todos os testes executados. O ensaio visual abriu pelo teclado uma transferência antiga e uma transferência com ausência de setor registada, verificou os rótulos e descarregou o Excel.

Os registos que não conservam informação suficiente são apresentados como desconhecidos. O Excel filtrado conserva uma linha por referência e movimento. Quando existem várias transferências nessa linha, as posições anteriores são apresentadas na ordem em que foram registadas.

- [Reprodução na base, com os corpos HTTP omitidos](revisao-antes.txt)
- [Log final PostgreSQL](revisao-postgresql.txt)
- [Log final Chromium](revisao-chromium.txt) e [captura do Histórico com dados fictícios](revisao-historico.png)
- [Ruff, verificação de migrações e `git diff --check`](revisao-verificacoes.txt)
