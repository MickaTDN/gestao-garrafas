!macro GvaCheckWindows
  ${IfNot} ${RunningX64}
    MessageBox MB_ICONSTOP "É necessário Windows x64." /SD IDOK
    SetErrorLevel 1
    Abort
  ${EndIf}
!if "${Channel}" == "synthetic"
  ${IfNot} ${AtLeastWin11}
    ${If} ${AtLeastBuild} 19045
    ${AndIf} ${AtMostBuild} 19045
      ; Windows 10 22H2, exclusively for synthetic manual homologation.
    ${Else}
      MessageBox MB_ICONSTOP "É necessário Windows 11 ou Windows 10 22H2 x64 (build 19045, homologação sintética experimental)." /SD IDOK
      SetErrorLevel 1
      Abort
    ${EndIf}
  ${EndIf}
!else
  ${IfNot} ${AtLeastWin11}
    MessageBox MB_ICONSTOP "É necessário Windows 11 (ou ambiente descartável compatível de CI)." /SD IDOK
    SetErrorLevel 1
    Abort
  ${EndIf}
!endif
!macroend
