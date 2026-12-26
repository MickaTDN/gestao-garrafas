; Native EXE wizard. NSIS has a zlib/libpng license, including commercial use.
Unicode true
!include "MUI2.nsh"
!include "x64.nsh"
!include "WinVer.nsh"
!include "WindowsGate.nsh"
!include "FileFunc.nsh"
!include "TextFunc.nsh"
!include "WinMessages.nsh"
!ifndef Version
  !error "Version required"
!endif
!ifndef Bundle
  !error "Bundle required"
!endif
!ifndef Channel
  !error "Channel required"
!endif
!if "${Channel}" == "release"
!ifndef SignCommand
  !error "Release requires an authorized Authenticode SignCommand (no secrets in command line)"
!endif
!finalize '${SignCommand} "%1"' = 0
!uninstfinalize '${SignCommand} "%1"' = 0
!endif
Name "Gestão Vertente Aveludada (${Channel})"
OutFile "${Bundle}\..\artifacts\GVA-${Channel}-${Version}-win-x64.exe"
InstallDir "$PROGRAMFILES64\GestaoVertenteAveludada-${Channel}"
RequestExecutionLevel admin
!if "${Channel}" == "synthetic"
SetCompressor zlib
!else
SetCompressor /SOLID lzma
!endif
Icon "..\..\static\branding\copo-com-vida.ico"
UninstallIcon "..\..\static\branding\copo-com-vida.ico"
VIProductVersion "${Version}.0"
VIAddVersionKey "ProductName" "Gestão Vertente Aveludada"
VIAddVersionKey "FileDescription" "Instalação e atualização nativa (${Channel})"
VIAddVersionKey "FileVersion" "${Version}"
VIAddVersionKey "LegalCopyright" "Copo com Vida"
!define MUI_WELCOMEPAGE_TEXT "Instala Python privado, PostgreSQL 17, aplicação e backups. Guarda dados separados do programa. Requer informática para serviços e NTFS. Não altera DNS ou firewall. Canal ${Channel}; os pacotes synthetic servem apenas para dados fictícios."
!define MUI_PAGE_CUSTOMFUNCTION_SHOW WelcomeShow
!insertmacro MUI_PAGE_WELCOME
!define MUI_PAGE_CUSTOMFUNCTION_PRE ProgramDirectoryShow
!insertmacro MUI_PAGE_DIRECTORY
!insertmacro MUI_PAGE_INSTFILES
!define MUI_FINISHPAGE_TEXT "Operação concluída. Consulte a informação apresentada pelo assistente para confirmar o estado dos serviços."
!insertmacro MUI_PAGE_FINISH
!insertmacro MUI_UNPAGE_CONFIRM
!insertmacro MUI_UNPAGE_INSTFILES
!insertmacro MUI_LANGUAGE "Portuguese"
Var Result
Var Arguments
Var CIRequest
Var ReleaseName
Var StageRoot
Var QuarantineMode
Function ProgramDirectoryShow
  IfFileExists "$PLUGINSDIR\program-fixed.txt" 0 +2
  Abort
FunctionEnd
Function WelcomeShow
  GetDlgItem $0 $HWNDPARENT 1
  SendMessage $0 ${WM_SETTEXT} 0 "STR:Instalar"
FunctionEnd
Function ShowFailure
  ${Switch} $Result
    ${Case} 10
      StrCpy $1 "O cofre de cópias está ausente, danificado ou inacessível. Abra Cópias de segurança e configure a frase original antes de atualizar."
      ${Break}
    ${Case} 11
      StrCpy $1 "O pacote não é compatível ou a assinatura não é autorizada. Confirme a versão, o canal e a origem do instalador."
      ${Break}
    ${Case} 12
      StrCpy $1 "Há manutenção ou recuperação pendente. Preserve os dados e contacte a informática para confirmar a fase e o procedimento autorizado."
      ${Break}
    ${Case} 13
      StrCpy $1 "Espaço livre insuficiente para concluir em segurança. Preserve os dados e reserve espaço para o programa, cópias e restauro."
      ${Break}
    ${Case} 14
      StrCpy $1 "Acesso recusado ou pasta de programa insegura. Confirme as permissões e escolha uma pasta local NTFS protegida."
      ${Break}
    ${Case} 15
      StrCpy $1 "Conflito com uma instalação, serviço ou destino existente. Preserve os ficheiros e contacte a informática."
      ${Break}
    ${Case} 16
      StrCpy $1 "O instalador de produção exige pelo menos 16 GB de RAM."
      ${Break}
    ${Default}
      StrCpy $1 "Não foi possível concluir a operação. Preserve os dados e contacte a informática."
  ${EndSwitch}
  DetailPrint "$1"
  MessageBox MB_OK|MB_ICONSTOP "$1" /SD IDOK
  SetErrorLevel $Result
FunctionEnd
Function .onInit
  StrCpy $CIRequest ""
!if "${Channel}" == "synthetic"
  ${IfNot} ${Silent}
    ${GetParameters} $0
    ${GetOptions} $0 "/QuarentenaSintetica" $1
    ${IfNot} ${Errors}
      StrCpy $QuarantineMode "1"
    ${EndIf}
  ${EndIf}
  ${If} ${Silent}
    ReadEnvStr $0 "GITHUB_ACTIONS"
    ${If} $0 == "true"
      ReadEnvStr $CIRequest "GVA_CI_REQUEST"
      ${GetParameters} $0
      ${GetOptions} $0 "/CITestRequest=" $CIRequest
    ${EndIf}
  ${EndIf}
!endif
  ${If} ${Silent}
  ${AndIf} $CIRequest == ""
    SetErrorLevel 1
    Abort
  ${EndIf}
  System::Call 'kernel32::CreateMutexW(p 0, i 0, w "Global\GVA.Install.${Channel}") p .r0 ?e'
  Pop $1
  ${If} $0 == 0
    SetErrorLevel 1
    Abort "Não foi possível obter o bloqueio de instalação. Contacte a informática."
  ${EndIf}
  ${If} $1 == 183
    SetErrorLevel 1
    Abort "Já existe uma instalação ou desinstalação em curso."
  ${EndIf}
  SetRegView 64
  SetShellVarContext all
  !insertmacro GvaCheckWindows
  InitPluginsDir
  SetOutPath "$PLUGINSDIR"
  File /oname=GVA.Native.exe "${Bundle}\payload\host\GVA.Native.exe"
  File /oname=package.json "${Bundle}\package.json"
  File /oname=package.sig "${Bundle}\package.sig"
  ClearErrors
  ExecWait '"$PLUGINSDIR\GVA.Native.exe" --preflight "$PLUGINSDIR\package.json" "$EXEPATH"' $Result
  ${If} ${Errors}
    StrCpy $Result 1
  ${EndIf}
  ${If} $Result != 0
    Call ShowFailure
    Abort
  ${EndIf}
  StrCpy $INSTDIR ""
  FileOpen $0 "$PLUGINSDIR\program-path.txt" r
  FileRead $0 $INSTDIR
  FileClose $0
  StrCmp $INSTDIR "" 0 +3
    SetErrorLevel 1
    Abort "Destino não validado."
  ${If} $CIRequest != ""
    ReadEnvStr $1 "GVA_CI_PROGRAM"
    ${If} $1 != ""
      StrCpy $INSTDIR $1
    ${EndIf}
  ${EndIf}
FunctionEnd
Section "Instalar ou atualizar"
  ${If} $QuarantineMode == "1"
    StrCpy $1 "--quarantine-stage"
  ${Else}
    IfFileExists "$PLUGINSDIR\fresh.txt" 0 program_install
    StrCpy $1 "--fresh-stage"
  ${EndIf}
  ClearErrors
  ExecWait '"$PLUGINSDIR\GVA.Native.exe" $1 "$PLUGINSDIR"' $Result
  ${If} ${Errors}
    StrCpy $Result 1
  ${EndIf}
  ${If} $Result != 0
    Call ShowFailure
    Abort
  ${EndIf}
  FileOpen $0 "$PLUGINSDIR\stage-path.txt" r
  FileRead $0 $StageRoot
  FileClose $0
  ${If} $StageRoot == ""
    SetErrorLevel 1
    Abort "Não foi possível preparar a pasta privada temporária."
  ${EndIf}
  SetOutPath "$StageRoot\package"
  ${If} $QuarantineMode == "1"
    StrCpy $Arguments '--quarantine-wizard "$StageRoot"'
  ${Else}
    StrCpy $Arguments '--fresh-wizard "$StageRoot" "$INSTDIR"'
  ${EndIf}
!if "${Channel}" == "synthetic"
  ${If} $CIRequest != ""
    StrCpy $Arguments '$Arguments "$CIRequest"'
  ${EndIf}
!endif
  Goto extract_package
  program_install:
  ClearErrors
  ExecWait '"$PLUGINSDIR\GVA.Native.exe" --program-target "$PLUGINSDIR\package.json" "$INSTDIR"' $Result
  ${If} ${Errors}
    StrCpy $Result 1
  ${EndIf}
  ${If} $Result != 0
    Call ShowFailure
    Abort
  ${EndIf}
  FileOpen $0 "$PLUGINSDIR\release-name.txt" r
  FileRead $0 $ReleaseName
  FileClose $0
  StrCmp $ReleaseName "" 0 +3
    SetErrorLevel 1
    Abort "Destino não validado."
  IfFileExists "$INSTDIR\releases\$ReleaseName\*.*" 0 +3
    SetErrorLevel 1
    Abort "Não se substituem versões já instaladas."
  SetOutPath "$INSTDIR\releases\$ReleaseName"
  StrCpy $Arguments '--wizard "$INSTDIR\releases\$ReleaseName"'
!if "${Channel}" == "synthetic"
  ${If} $CIRequest != ""
    StrCpy $Arguments '--ci-wizard "$INSTDIR\releases\$ReleaseName" "$CIRequest"'
  ${EndIf}
!endif
  extract_package:
  ClearErrors
  File /r "${Bundle}\*"
  ${If} ${Errors}
    ${If} $StageRoot != ""
      SetOutPath "$PLUGINSDIR"
      ExecWait '"$PLUGINSDIR\GVA.Native.exe" --discard-fresh-stage "$StageRoot"'
    ${EndIf}
    StrCpy $Result 1
    Call ShowFailure
    Abort
  ${EndIf}
  ClearErrors
  ${If} $StageRoot != ""
    ExecWait '"$PLUGINSDIR\GVA.Native.exe" $Arguments' $Result
    ${If} ${Errors}
      StrCpy $Result 1
    ${EndIf}
    SetOutPath "$PLUGINSDIR"
    ExecWait '"$PLUGINSDIR\GVA.Native.exe" --discard-fresh-stage "$StageRoot"'
  ${Else}
    ExecWait '"$INSTDIR\releases\$ReleaseName\payload\host\GVA.Native.exe" $Arguments' $Result
    ${If} ${Errors}
      StrCpy $Result 1
    ${EndIf}
  ${EndIf}
  ${If} $Result == 21
  ${AndIf} $QuarantineMode == "1"
    Goto installer_done
  ${EndIf}
  ${If} $Result == 20
    ; Assisted recovery is isolated pending approval. Preserve existing
    ; shortcuts, protocol handlers and uninstall registration.
    Goto installer_done
  ${EndIf}
  ${If} $Result != 0
    ${If} $Result >= 10
      Call ShowFailure
      Abort
    ${EndIf}
    SetErrorLevel 1
    Abort "Operação incompleta. Dados conservados; contacte a informática. Não inicie código antigo após migrações."
  ${EndIf}
  SetOutPath "$INSTDIR"
  File "${Bundle}\payload\host\GVA.Native.exe"
  CreateDirectory "$SMPROGRAMS\Gestão Vertente Aveludada (${Channel})"
  CreateShortcut "$DESKTOP\Gestão Vertente Aveludada (${Channel}).lnk" "$INSTDIR\GVA.Native.exe"
  CreateShortcut "$SMPROGRAMS\Gestão Vertente Aveludada (${Channel})\Gestão Vertente Aveludada.lnk" "$INSTDIR\GVA.Native.exe"
  CreateShortcut "$SMPROGRAMS\Gestão Vertente Aveludada (${Channel})\Manutenção.lnk" "$INSTDIR\GVA.Native.exe" "--maintenance"
  ; Fixed commands only: never forward the URL (%1), paths or browser parameters.
  WriteRegStr HKLM "Software\Classes\gva-backup-${Channel}" "" "URL:GVA backup wizard"
  WriteRegStr HKLM "Software\Classes\gva-backup-${Channel}" "URL Protocol" ""
  WriteRegStr HKLM "Software\Classes\gva-backup-${Channel}\shell\open\command" "" '$\"$INSTDIR\GVA.Native.exe$\" --backup-wizard'
  WriteRegStr HKLM "Software\Classes\gva-recover-${Channel}" "" "URL:GVA recovery wizard"
  WriteRegStr HKLM "Software\Classes\gva-recover-${Channel}" "URL Protocol" ""
  WriteRegStr HKLM "Software\Classes\gva-recover-${Channel}\shell\open\command" "" '$\"$INSTDIR\GVA.Native.exe$\" --recovery-wizard'
  WriteUninstaller "$INSTDIR\Uninstall.exe"
  WriteRegStr HKLM "Software\Microsoft\Windows\CurrentVersion\Uninstall\GVA-${Channel}" "DisplayName" "Gestão Vertente Aveludada (${Channel})"
  WriteRegStr HKLM "Software\Microsoft\Windows\CurrentVersion\Uninstall\GVA-${Channel}" "DisplayVersion" "${Version}"
  WriteRegStr HKLM "Software\Microsoft\Windows\CurrentVersion\Uninstall\GVA-${Channel}" "UninstallString" '$\"$INSTDIR\Uninstall.exe$\"'
  WriteRegStr HKLM "Software\Microsoft\Windows\CurrentVersion\Uninstall\GVA-${Channel}" "DisplayIcon" "$INSTDIR\GVA.Native.exe"
  WriteRegStr HKLM "Software\Microsoft\Windows\CurrentVersion\Uninstall\GVA-${Channel}" "InstallLocation" "$INSTDIR"
  installer_done:
SectionEnd
Function un.onInit
  System::Call 'kernel32::CreateMutexW(p 0, i 0, w "Global\GVA.Install.${Channel}") p .r0 ?e'
  Pop $1
  ${If} $0 == 0
    SetErrorLevel 1
    Abort "Não foi possível obter o bloqueio de instalação. Contacte a informática."
  ${EndIf}
  ${If} $1 == 183
    SetErrorLevel 1
    Abort "Há instalação/manutenção em curso."
  ${EndIf}
  SetRegView 64
  ReadRegStr $INSTDIR HKLM "Software\Microsoft\Windows\CurrentVersion\Uninstall\GVA-${Channel}" "InstallLocation"
  ${If} $INSTDIR == ""
    StrCpy $INSTDIR "$PROGRAMFILES64\GestaoVertenteAveludada-${Channel}"
  ${EndIf}
FunctionEnd
Section "Uninstall"
  SetRegView 64
  SetShellVarContext all
  InitPluginsDir
  DetailPrint "A verificar os ficheiros do programa e a parar os serviços GVA…"
  ClearErrors
  ExecWait '"$INSTDIR\GVA.Native.exe" --uninstall "$PLUGINSDIR\cleanup.txt"' $Result
  ${If} ${Errors}
  ${OrIf} $Result != 0
    SetErrorLevel 1
    Abort "Não foi possível parar os serviços; desinstalação interrompida."
  ${EndIf}
  ; Paths come from inventories verified by the elevated Host. Empty directories
  ; only: unrelated files and interrupted extraction remnants stay in place.
  FileOpen $0 "$PLUGINSDIR\cleanup.txt" r
  IfErrors cleanup_done
  cleanup_read:
    ClearErrors
    FileRead $0 $1
    IfErrors cleanup_close
    ${TrimNewLines} $1 $1
    StrCpy $2 $1 1
    StrCpy $1 $1 "" 1
    ${If} $2 == "F"
      Delete "$INSTDIR\$1"
    ${ElseIf} $2 == "D"
      RMDir "$INSTDIR\$1"
    ${EndIf}
    Goto cleanup_read
  cleanup_close:
    FileClose $0
  cleanup_done:
  Delete "$INSTDIR\GVA.Native.exe"
  Delete "$INSTDIR\Uninstall.exe"
  RMDir "$INSTDIR"
  Delete "$DESKTOP\Gestão Vertente Aveludada (${Channel}).lnk"
  Delete "$SMPROGRAMS\Gestão Vertente Aveludada (${Channel})\Gestão Vertente Aveludada.lnk"
  Delete "$SMPROGRAMS\Gestão Vertente Aveludada (${Channel})\Manutenção.lnk"
  RMDir "$SMPROGRAMS\Gestão Vertente Aveludada (${Channel})"
  DeleteRegKey HKLM "Software\Microsoft\Windows\CurrentVersion\Uninstall\GVA-${Channel}"
  DeleteRegKey HKLM "Software\Classes\gva-backup-${Channel}"
  DeleteRegKey HKLM "Software\Classes\gva-recover-${Channel}"
SectionEnd
