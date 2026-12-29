# Evidências da Fase 4

Base verificada no PR #52 em `a06769d943cf5f7f469d23d54a563d1a78a8d8bf`.
Foram usados Linux, PostgreSQL 17.11, Chromium 154 e dados fictícios.

| Prioridade | Critério | Resultado |
| --- | --- | --- |
| P0 | Acesso por sessão e por identificador, recusa de exportação e download não autorizados, revogação, escalada e bloqueio perante falha de integridade | PASS |
| P1 | Pesquisa, filtros e ordenação comuns no Histórico, Documentos e Excel filtrado, incluindo resultados para além da primeira página | PASS |
| P1 | Reconstrução quantitativa com entradas, saídas, inventário, transferência e correção, preservando a capacidade e localizações registadas | PASS |
| P1 | Identidade anual, PDF e assinatura originais, dispensa de PDF, recuperação byte a byte e remoção do percurso web de eliminação | PASS |
| P1 | Definições e auditoria, operações administrativas concorrentes, referências em uso, ABA e bloqueio quando um âmbito está indisponível | PASS |
| P2 | Regressões do contrato Android no servidor e dos percursos que partilham serviços das fases anteriores | PASS |
| P3 | Percursos Chromium em computador e telemóvel | PASS |
| Pendente | CI integral, Windows, homologação física, Android físico e ensaios técnicos das migrações 0014 e 0015 | NOT TESTED |

O Histórico separa os movimentos confirmados dos próprios rascunhos e
cancelados. As propostas externas continuam no circuito administrativo
existente, acessível a partir do Histórico com o perfil autorizado. O Excel
integral e a exportação de transferências continuam disponíveis conforme as
permissões existentes.

As novas confirmações guardam a localização, o setor e o responsável nos
metadados imutáveis do movimento. O histórico anterior usa a informação
conservada nos PDFs e nos registos de transferência, quando disponível.
Quando o valor original da localização ou do setor é desconhecido, é exibido
um traço, sem recorrer aos valores atuais. A integridade dos documentos é
verificada na abertura ou descarga e as falhas detetadas são auditadas.

Não foi necessária migração. Permanecem pendentes os ensaios de interrupção,
reversão, concorrência e recuperação de backup referentes às migrações 0014 e
0015. Mantêm-se o bloqueio Pillow e os bloqueios de distribuição e homologação.

## Execuções

135 testes distintos passaram em PostgreSQL 17.11. Quatro ensaios Chromium
passaram. As verificações dirigidas finais repetiram os cenários afetados pelos
ajustes de apresentação e acrescentaram o teste de paginação do Excel. Ruff,
a verificação de migrações e `git diff --check` passaram.

Os quatro resultados negativos no excerto da base são anteriores a esta fase:
dois testes refletiam o Stock anterior à Fase 1, um preparava uma transferência
sem a autorização exigida na Fase 3 e um esperava 403 no POST de uma rota que
só aceita GET. As asserções foram alinhadas mantendo os controlos de acesso e a
rejeição dos pedidos indevidos.

- [Terminal PostgreSQL](postgresql.txt) e [verificação dirigida final](postgresql-final.txt)
- [Terminal Chromium](chromium.txt) e [verificação visual final](chromium-final.txt)
- [Reprodução dos quatro resultados na base, excerto sem corpos HTTP](base-excerto.txt)
- [Histórico](historico.png), [Documentos](documentos.png), [Definições](definicoes.png) e [Auditoria](auditoria.png)

Os resultados e a apresentação revistos após a auditoria independente estão registados nas [evidências da revisão](revisao.md).
