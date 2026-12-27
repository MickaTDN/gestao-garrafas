# App Fábio — Início, Stock e exportações

## Início e Stock

A pesquisa do Início abre o Stock com a designação, ano ou código pesquisado.
Os atalhos, a contagem de operações confirmadas no dia de Lisboa e os rascunhos
seguem as permissões do perfil. As entradas e saídas externas a validar aparecem
na área administrativa e seguem as listagens oficiais. Reenvios de uma folha já
recebida acrescentam recibos e conservam a contagem de uma proposta.

O painel dá prioridade aos alertas de stock zero e depois à maior insuficiência.
O acesso à lista completa abre o filtro **Stock baixo**. Um mínimo configurado
gera um alerta enquanto o saldo for igual ou inferior ao mínimo.

Nas Entradas, a pesquisa só inclui referências inativas para perfis com gestão
de catálogo. Se uma referência de um rascunho ficar inativa, os restantes perfis
podem cancelar o rascunho sem expor os dados da referência. Os movimentos
confirmados continuam disponíveis de acordo com as permissões de histórico.

O Stock abre com referências ativas, incluindo as de saldo zero. É possível
combinar texto, localização, setor, estado da referência, estado do stock e
ordenação. O total de referências e garrafas considera todas as páginas. Com
capacidade desconhecida, a quantidade em garrafas continua disponível e as
equivalências ficam por definir.

**Exportar Excel** no Stock usa a mesma consulta e ordem dos resultados. A
exportação inclui todas as páginas desse pedido. Os valores podem refletir
movimentos confirmados entre a consulta e a descarga.

## Acesso às exportações

A capacidade de exportação deve acompanhar a permissão de consultar os dados.

| Conjunto | Consulta exigida |
| --- | --- |
| Stock atual e Stock filtrado | Consulta de stock. Referências inativas no Stock filtrado exigem também gestão de catálogo. |
| Referências ativas e inativas | Gestão de catálogo. |
| Localizações e setores | Gestão de localizações. A pesquisa por referência obedece à sua visibilidade. |
| Histórico e transferências de movimentos | Histórico integral ou movimentos confirmados que o perfil pode consultar. |
| Transferências sem movimento associado | Histórico integral e gestão de catálogo e de localizações. |
| Exportação integral assinada para Android | Consulta de stock e histórico integral, porque o formato assinado inclui os recibos de entradas de toda a janela. |

O formato do Excel integral e o contrato assinado para Android mantêm-se. O
Excel escreve os textos fornecidos pelo utilizador como dados e conserva os
campos de conversão vazios quando a capacidade é desconhecida. O limite de
100 mil linhas continua a exigir filtros mais restritos para pedidos maiores.
