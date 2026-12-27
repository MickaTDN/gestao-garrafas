# Evidências da revisão da Fase 1

## Capturas da primeira entrega

Capturas originais do candidato `eb471728dd173873e9b6a2e4bcbdab8a24499dd7`,
obtidas em Chromium com dados fictícios.

- [Início](inicio.png)
- [Stock](stock.png)
- [Alertas de Stock](stock-alertas.png)

Os logs originais da primeira entrega, que indicou 95 testes incluindo quatro
ensaios Chromium, não estavam disponíveis como ficheiros ou artefactos de CI.

## Resultados da revisão

- [Regressões dirigidas em PostgreSQL 17.11, incluindo cinco ensaios Chromium](regressoes.txt).
  A execução aprovou 103 testes. O teste de transferências autónomas terminou
  com erro na preparação dos dados porque faltava a permissão de inventário
  ao operador que criava o movimento de teste.
- [Reexecução do teste de transferências após corrigir os dados de teste](transferencias.txt).
  O teste passou em PostgreSQL 17.11.

Foram validados 104 testes distintos. Nos dois cenários de concorrência, as
operações usaram ligações PostgreSQL independentes e apenas uma introduziu a
designação pretendida. Os códigos, saldos e linhas históricas foram preservados.
