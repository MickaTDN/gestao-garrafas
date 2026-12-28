# Evidências da Fase 3

Branch baseada no PR #51 em `783eae6122d3dfecc8465fad79af0418799aef02`.
Validação com dados fictícios em Linux, PostgreSQL 17.11 descartável e Chromium 154.

| Critério | Evidência |
| --- | --- |
| Âmbito completo independente dos filtros e da paginação, âmbito por localização e setor, seleção de referências e stock zero | [PostgreSQL](postgresql.txt) |
| Permissões de transferência verificadas no servidor, incluindo pedidos manipulados e revogação depois da conferência | [PostgreSQL](postgresql.txt) |
| Stock alterado e reposto (ABA), inventários concorrentes e alteração concorrente do catálogo | [PostgreSQL](postgresql.txt) |
| Capacidade alterada, referência desativada, localização mudada, confirmação noutro dia e falha do PDF | [PostgreSQL](postgresql.txt) |
| Teclado, foco, contagem zero, perda da resposta HTTP, confirmação repetida e regressão de Saída móvel | [Chromium](chromium.txt) |

## Capturas

- [Contagem por localização](contagem-localizacao.png)
- [Conferência final por localização](conferencia-localizacao.png)
- [Contagem de inventário completo em ecrã móvel](inventario-completo-movel.png)

O âmbito por localização inclui o setor escolhido, quando aplicável. O
inventário completo inclui todas as referências ativas. Quando a composição
de um âmbito fixo muda, a confirmação é bloqueada e o rascunho é preservado.
Isto inclui rascunhos completos anteriores preparados sobre um catálogo filtrado.
Uma mudança de stock ou configuração requer nova conferência explícita da
contagem afetada. O âmbito por localização é guardado nos metadados existentes
do movimento.

As primeiras regressões identificaram expectativas antigas de âmbito completo
filtrado. Esses testes passaram a verificar o âmbito oficial e a independência
da paginação. A revisão também conservou a pesquisa de inventário por designação.
Permanecem pendentes a CI integral, os ensaios Windows, a homologação física e
os riscos de recuperação e reversão da migração 0015 já registados na Fase 2.
