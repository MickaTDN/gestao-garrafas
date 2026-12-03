; Standalone probe only. No payload, elevation, install actions or OS overrides
; in the product. Supply the architecture and build as fixture arguments.
Unicode true
!include "LogicLib.nsh"
!include "FileFunc.nsh"
!define RunningX64 `$0 == 1`
!define AtLeastWin11 `$1 >= 22000`
!define AtLeastBuild `$1 >=`
!define AtMostBuild `$1 <=`
!include "${Gate}"
Name "GVA Windows gate probe (${Channel})"
OutFile "${Output}"
RequestExecutionLevel user
SilentInstall silent

Function .onInit
  ${GetParameters} $2
  ${GetOptions} $2 "/X64=" $0
  ${GetOptions} $2 "/Build=" $1
  !insertmacro GvaCheckWindows
FunctionEnd

Section
SectionEnd
