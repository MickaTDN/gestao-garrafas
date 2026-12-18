# Correções de homologação Windows 11 (base #39)

A pasta releases/1.1.0 era criada antes de verificar/preparar a atualização.
Uma falha anterior às migrações deixava a cópia incompleta e a guarda NSIS
recusava qualquer repetição. Agora o preflight verifica assinatura, versão,
canal, ausência de manutenção e disponibilidade do cofre antes da cópia.
Quando existe uma pasta da versão pretendida, confirma registo da versão
anterior e hash do manifesto ativo e escolhe uma pasta nova com GUID. A pasta
anterior fica intacta, sem renomear, apagar, reutilizar ou executar os seus bytes.
O destino novo continua sujeito à verificação completa do pacote assinado.
Não há retry sobre uma versão ativa, downgrade ou manutenção pós-migração.

A ausência/perda do cofre produz orientação Cópias de segurança antes de copiar
para Program Files. A atualização continua a criar backup cifrado e restaurá-lo
numa base nova antes de migrar. Não se alterou retenção, ACL ou confiança.

A recuperação aceitava um intervalo de versões, mas restaurava sem migrações e
exigia schema atual. O pacote sintético 1.1.0 inclui uma migração de ensaio que
não existe no backup 1.0.0: a falha era detetada tarde, em schema/identidade.
Agora autentica a cópia e recusa antecipadamente versões diferentes ou código
não correspondente ao hash do pacote original. Usar o instalador exato da cópia,
recuperar e conferir os dados, e só depois atualizar normalmente. Nunca migrar
no assistente de recuperação ou arrancar schema incompatível. Backups antigos
mantêm credenciais/procedimentos existentes; conservar o instalador original.

Testes preparados: guardas .NET de retry/manifesto adulterado/diário, EXE real
com pasta órfã adulterada preservada, atualização para destino novo, rejeição
antecipada autenticada de 1.0→1.1 sem alterações ao root, restauro exato seguido
de atualização e restantes provas Windows/backup/rollback já existentes.
## Homologação final do #43

Na primeira instalação, escolher uma pasta nova diretamente em Program Files
ou na raiz de uma unidade fixa NTFS com permissões adequadas. O destino fica
registado em HKLM e em ProgramData. Atualizações, reposição do programa com o
mesmo pacote autenticado e desinstalação reutilizam-no. Pastas de tentativas
incompletas e ficheiros fora do inventário autenticado são preservados.

Em manutenção de atualização interrompida, abrir o instalador autorizado e
selecionar recuperação. Deixar o ficheiro em branco para procurar a cópia
anterior comprovada. Comparar identidade, versão, data e resumo de dados,
isolar a origem e conferir movimentos/exportações posteriores à cópia. O
assistente pode reutilizar o pacote original ainda presente e autenticado.
Um diário antigo com `backup-restored-and-verified` pode corresponder a uma
migração já iniciada. Se faltar uma prova ou a própria recuperação for
interrompida, preservar ambas as pastas e pedir assistência à informática.

Guardar externamente a cópia portátil e o instalador exato. Guardar a frase
em local autorizado separado. Para cópias antigas sem credencial portátil,
conservar a chave cifrada e frase originais ou o kit sintético e respetivo
código. O cofre DPAPI é recriado no destino depois da verificação.

Nas duas VMs Windows 11, repetir com movimentos de stock, inventários,
documentos e assinaturas. Conferir os dados e identidade Android antes/depois
de atualização, reposição e restauro. Testar UAC com outra conta administrativa,
cofre inacessível, caminho rejeitado e corte de energia durante migração e
recuperação. Confirmar serviços, exclusividade das portas GVA e ausência de
impacto no DDN. Registar RAM física, pico de memória comprometida e memória
disponível durante uso, backup, restauro e atualização com carga representativa.
Os testes anteriores em VM de 8 GB não mediram estes picos. O mínimo de
produção de 16 GB permanece enquanto faltar essa evidência.

## Ensaio físico no Clevo com Windows 10 22H2

1. Confirmar Windows 10 Home x64, build 19045, atualizações de segurança e
   espaço livre nas unidades do programa, ProgramData e temporários. Isolar o
   Clevo da rede de produção. Conferir os hashes e guardar juntos os dois EXEs
   sintéticos da mesma execução. Se o sistema bloquear a execução, registar a
   mensagem e suspender o ensaio.
2. No 1.0.0, escolher configuração manual e dados fictícios. Confirmar UAC
   com outra conta administrativa, pasta NTFS protegida, serviços após
   reinício e recusa de cofre inválido. Se os gateways forem ensaiados, usar
   rede de teste e validar TLS 1.2/mTLS, incluindo recusa de cliente sem
   certificado autorizado e de certificado revogado.
3. Reutilizar o ciclo do #46 com movimentos fictícios: backups repetidos,
   atualização 1.0.0 → 1.1.0, restauro exato em destino isolado, recuperação
   após interrupção, reparação e desinstalação/reinstalação. Comparar stocks,
   documentos, assinaturas e identidade, verificar o isolamento do DDN e
   registar RAM, paginação e espaço livre. CI Windows Server e a matriz de
   admissão NSIS não substituem este ensaio. A produção continua a exigir
   Windows 11 e os requisitos originais.

### Retomar a primeira instalação interrompida no Clevo

1. Manter a instalação, o programa original e `maintenance.json` no lugar.
   Confirmar que os seis serviços GVA estão parados e desativados. Ter à mão
   o ficheiro `.pem` cifrado original e a frase de recuperação usada na
   primeira instalação. A palavra-passe administrativa da aplicação é outra.
2. Descarregar o novo par do #47 e conferir `SHA256SUMS.txt` e `PROVENANCE.json`.
   No Clevo isolado, abrir o novo **1.0.0** e aceitar o UAC habitual. O ecrã
   **Retomar primeira instalação sintética** deve aparecer. Escolher a chave
   original, introduzir a frase original e preencher a conta inicial com uma
   nova palavra-passe que passe a validação Django. Premir **Verificar e retomar
   instalação sintética**. O instalador reconhece apenas o manifesto e a
   autoridade da execução antiga `47094652745/1` ou o pacote sintético autorizado
   da mesma autoridade. Preserva a identidade, o cofre e a chave externa.
3. Após o sucesso, entrar na aplicação e conferir os dados fictícios e os
   serviços. Criar uma cópia e atualizar apenas com o **1.1.0 do novo par**.
   Se houver recusa, falta da chave original, ou interrupção depois de a conta
   ter sido gravada, guardar o diário e a mensagem, manter os serviços parados
   e pedir assistência. A retoma bloqueia se detetar contas ou outros dados
   operacionais e não recria o cluster. Não apagar o diário, o programa antigo,
   as chaves ou o cofre.

### Frase perdida — quarentena sintética no mesmo Windows

Confirme o SHA-256 do novo instalador sintético **1.0.0**. Este procedimento
destina-se à falha `account-provisioning` no Clevo, com os seis serviços GVA
parados e desativados e programa e dados GVA na mesma unidade fixa NTFS.
Mantenha o PEM original no seu suporte externo. O assistente não o solicita
e não abre o cofre antigo. Reserve espaço para uma cópia integral além dos
originais.

Prepare um JSON com caminhos absolutos e reais e os **nomes de serviço**
(não os nomes de apresentação). Substitua todos os valores abaixo pelo
inventário confirmado no Clevo. `runtime` deve abranger o executável dos
titulares das quatro portas se estes não estiverem em `program` (por
exemplo o runtime de contentores). Caso as categorias estejam distribuídas
por várias pastas, cada campo de `paths` aceita uma lista de caminhos.
Se não conseguir confirmar o inventário, solicite revisão da informática
antes de avançar.

```json
{
  "paths": {
    "program": "C:\\DDN\\programa",
    "data": "C:\\DDN\\dados",
    "certificates": "C:\\DDN\\certificados",
    "backups": "D:\\DDN\\backups",
    "runtime": "C:\\DDN\\runtime"
  },
  "services": ["NomeRealDoServicoDDN"]
}
```

Abra o novo EXE com a opção `/QuarentenaSintetica` (sem `/S`) e aceite o
UAC. No assistente selecione o JSON, confira manifesto, identidade e
destinos e digite a identidade completa para confirmar. A pré-visualização
não altera o programa, ProgramData, registos ou serviços. A operação compara
conteúdo e DACLs da cópia e dos originais. Guarda os descritores originais no
inventário e restringe todos os objetos arquivados a administradores e SYSTEM,
porque o Windows reutiliza os SIDs dos serviços GVA na instalação nova.
Também verifica os titulares das portas
55433, 8100, 8447 e 8480 e os serviços declarados. Não lê bases, chaves,
certificados ou backups do DDN. Mantém o caminho de programa GVA registado
para o novo instalador e remove apenas as seis matrículas GVA verificadas.

Após sucesso, guarde `completed.json` e os originais e cópias em
`%ProgramData%\GestaoVertenteAveludada-Teste-QuarantineControl`. Volte a
abrir o **mesmo 1.0.0 sem a opção**, e use dados fictícios, uma conta e uma
frase de recuperação novas e um **novo caminho PEM**. Confirme a nova
identidade, a aplicação local e um backup. Se houver divergência, falta de
espaço, matrícula pendente, interrupção ou subsistir `pending.json`, pare.
Guarde o registo e todas as árvores existentes e peça assistência. A
quarentena parcial não se repete automaticamente. Não mova o DDN, não
remova o marcador e não use uma versão antiga para tentar prosseguir.
