# Revisão final dos testes P1

A reprodução usou o commit `ff048ec9285c8b55b88a48e3c1d97764fbd9732b`.
Foram selecionados os mesmos três testes nos dois ensaios, em PostgreSQL
descartável. O teste de migração restaura o esquema atual no bloco de limpeza.
O Django removeu a base de testes após cada ensaio.

## Reprodução antes da correção

O teste de seleção esperava HTTP 400 para uma seleção repetida válida e recebeu
HTTP 302. O teste de retoma esperava um bloqueio depois de já ter obtido uma
conferência válida para o novo dia. A preparação histórica invocava o modelo
atual e o PostgreSQL rejeitou a referência à coluna `exit_pdf_waived`.

Excerto do terminal com os resultados, sem corpos HTTP nem dados de sessão.

```text
postgres (PostgreSQL) 17.11 (Debian 17.11-1.pgdg12+2)
test_duplicate_or_out_of_search_reference_rejected (web.tests_a2.A2WebTests.test_duplicate_or_out_of_search_reference_rejected) ... FAIL
test_previous_day_http_confirmation_cannot_be_forged (web.tests_a2.A2WebTests.test_previous_day_http_confirmation_cannot_be_forged) ... FAIL
test_upgrade_keeps_a3_numbers_no_pdf_history_passwords_and_signed_evidence (inventory.tests.test_a4_migrations.A4MigrationCompatibilityTests.test_upgrade_keeps_a3_numbers_no_pdf_history_passwords_and_signed_evidence) ... ERROR
django.db.utils.ProgrammingError: column "exit_pdf_waived" of relation "inventory_movement" does not exist
AssertionError: 302 != 400
Ran 3 tests in 1.660s
FAILED (failures=2, errors=1)
```

## Verificação depois da correção

```text
test_duplicate_or_out_of_search_reference_rejected (web.tests_a2.A2WebTests.test_duplicate_or_out_of_search_reference_rejected) ... ok
test_previous_day_http_confirmation_cannot_be_forged (web.tests_a2.A2WebTests.test_previous_day_http_confirmation_cannot_be_forged) ... ok
test_upgrade_keeps_a3_numbers_no_pdf_history_passwords_and_signed_evidence (inventory.tests.test_a4_migrations.A4MigrationCompatibilityTests.test_upgrade_keeps_a3_numbers_no_pdf_history_passwords_and_signed_evidence) ... ok
Ran 3 tests in 3.315s
OK
Destroying test database for alias 'default' ('test_gva_p1')...
All checks passed!
No changes detected
```

## Validação técnica futura

- P2: comprovar a exclusão de escritas concorrentes durante a reversão.
- Ensaiar a interrupção real da migração 0015.
- Ensaiar a recuperação integral de um backup efetuado após a migração 0015.
- P3: confirmar visualmente os novos ícones.
