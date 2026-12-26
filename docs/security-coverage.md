# Cobertura da cadeia de segurança

A verificação de dependências é uma condição necessária, não uma certificação
de todos os componentes distribuídos. Não há exceções ou exclusões de CVEs.

| Âmbito | Verificação |
| --- | --- |
| Python de produção | Exportação congelada e hashes de uv.lock, sem dev, pip-audit |
| Desenvolvimento e testes | Exportação separada --only-group dev, incluindo pypdf e dependências transitivas |
| Ferramentas de auditoria | Exportação --only-group security, incluindo filelock transitivo de CacheControl/pip-audit |
| JavaScript e CI | npm ci com scripts desativados, npm audit, ações fixadas por SHA, regras e zizmor |
| Host Windows .NET | NuGetAudit de dependências diretas/transitivas com fonte de vulnerabilidades oficial explícita no restore de empacotamento; falha se advisories ou dados da auditoria indisponíveis |
| Binários e empacotamento | Identificação de fontes, versões, hashes, assinatura CRT e manifesto de todos os ficheiros; validação separada das versões exatas e avisos oficiais obrigatória antes de distribuição |

O último grupo inclui Python embebido (e bibliotecas incluídas), PostgreSQL,
NGINX, CRT Microsoft, runtime .NET autónomo, NSIS e ferramentas de
construção/runner. Os hashes e assinaturas comprovam proveniência/integridade,
não ausência de vulnerabilidades. Antes do par final, registar versão exata,
origem/autenticidade, SHA-256, dependências incorporadas e avisos aplicáveis
dessas entradas (incluindo componentes do SO/imagem de compilação). Usar as
fontes oficiais de cada fornecedor; marcar qualquer componente não identificado
ou não coberto como não verificado; não publicar até à resolução. Não confundir
o fixture sintético do runner com o lock de fornecedores aprovado para produção.
A auditoria Python/JavaScript não cobre CVEs nativos de todos esses binários,
nem a cadeia do runner. Não foi realizada uma auditoria integral de binários
nesta intervenção; nenhuma distribuição está autorizada.

## Alterações de dependências (26/12/2026)

- pypdf 7.4.2 (dev, Python >=3.10); wheel SHA-256
  50c057d2928b337757944aff50d9da4f72666381f9f94f3684f490f1380bd3f7;
  sdist f1051628b0743fbbb547b7d2a2cfac8a66dafd038605502b8a0f5fd815ce9f59.
- filelock 4.7.0 (security, Python >=3.11); wheel SHA-256
  4683ff145006a0a568ae9ebcacedab5b7c36974ff1852beb8d24eb543b68769b;
  sdist e8bd243a446fc6d5b72beaf66ea9c8fe861b9c9282cd22866c41e9899182c076.

Metadados e hashes conferidos no PyPI oficial e resolvidos em uv.lock sem
alterar versões das restantes dependências. Auditoria local dos três grupos:
produção reprovada exclusivamente por Pillow 13.0.0 (CVE-2026-137940);
desenvolvimento/testes e ferramentas de auditoria sem vulnerabilidades
reportadas. Pillow 13.1.0 ainda não publicada; não alterar nem aplicar exceção.
Fontes: https://pypi.org/project/pypdf/7.4.2/ ,
https://pypi.org/project/filelock/4.7.0/ ,
https://pypi.org/project/pillow/ ,
https://github.com/python-pillow/Pillow/security/advisories/GHSA-rr9w-vmjp-9cg9 .
