# =============================================================================
# PixlStash desktop installer customisations (electron-builder NSIS include).
#
# Wired in via electron/package.json -> build.nsis.include = "build/installer.nsh".
# electron-builder !include's this file at the top of the generated installer
# header (NsisTarget.computeCommonInstallerScriptHeader), so the macros defined
# here are picked up by the template's !ifmacrodef / !insertmacro guards:
#
#   customHeader      -> installer.nsi (file scope, before .onInit). Defines our
#                        helper functions + callbacks and flips the details view on.
#   customInit        -> installer.nsi .onInit, AFTER initMultiUser ($INSTDIR known),
#                        BEFORE the install Section. Just seeds $PixlKillResult.
#   customCheckAppRunning -> allowOnlyOneInstallerInstance.nsh, inside the install
#                        Section, AFTER the user is prompted to close a running app
#                        and BEFORE installApplicationFiles. Closes the app, THEN
#                        sweeps the orphaned backend and runs the long-path
#                        preflight. Orphan-kill lives here now.
#   customUnInstallCheck / customUnInstallCheckCurrentUser
#                     -> installUtil.nsh handleUninstallResult, right after
#                        uninstallOldVersion. Replaces the stock hard-quit when
#                        the OLD version's uninstaller fails: we warn and let the
#                        update continue over the existing files instead.
#   customInstall     -> installSection.nsh, AFTER installApplicationFiles
#                        (i.e. after the .7z is extracted into $INSTDIR). Markers + log.
#   customRemoveFiles -> uninstaller.nsh, replaces the stock removal of the whole
#                        install folder. Removes the app's own entries only.
#   customFinishPage  -> assistedInstaller.nsh, replaces the default finish page.
#
# Why this file exists (GitHub issue #486): on an over-the-top UPDATE the old
# version's bundled backend python.exe (running from
# <INSTDIR>\resources\python\python.exe, spawned non-detached on Windows with no
# Job Object) can survive after the app window closes. It holds the native
# .pyd / .dll files open, so when Nsis7z tries to overwrite them the install
# hangs on the "Installing" page with a frozen progress bar and no log.
# electron-builder's built-in app-close (PowerShell branch) does kill processes
# under $INSTDIR, but its taskkill fallback only kills PixlStash.exe by name and
# leaves python.exe orphaned, keeping the lock.
#
# ORDERING BUG (the "PixlStash died unexpectedly" report): the orphan-kill used
# to run in customInit (.onInit), which fires SECONDS BEFORE electron-builder's
# CHECK_APP_RUNNING prompt (that lives in the install Section, after .onInit). On
# an over-the-top update the OLD PixlStash.exe is still running, so killing its
# backend python.exe out from under it made the live app pop its own
# "PixlStash backend stopped / exited unexpectedly" modal (main.ts onExit, which
# fires whenever the backend dies while the app is not quitting) BEFORE the user
# was ever asked to close the app. Fix: do nothing to the backend until the
# standard prompt has CLOSED THE APP, then sweep the orphan. We therefore move
# the kill out of customInit and into customCheckAppRunning, which runs after the
# app is confirmed gone -- so the app's crash dialog can no longer appear.
#
# Fixes here:
#   1. Make the install details view visible (ShowInstDetails show) so progress
#      and any "Can't modify ...'s files" retry lines are visible and copyable.
#   2. Override customCheckAppRunning: reproduce electron-builder's stock prompt +
#      app-close loop verbatim, then (installer build only) sweep the orphaned
#      bundled backend, scoped strictly to python.exe under
#      $INSTDIR\resources\python so we never touch an unrelated Python. Running
#      AFTER the app is gone keeps the file-lock fix while killing the dialog.
#   3. Dump the details log to files (install dir + Desktop + %TEMP%) at the end
#      of install and on user abort, so a failed/cancelled install is reportable.
#   4. A finish-page link (and an abort message) that opens a pre-filled GitHub
#      new-issue URL with the app + Windows version baked in.
#   5. MAX_PATH update failures. When run with --updated, the OLD version's
#      uninstaller (stock uninstaller.nsh) renames EVERY installed file into
#      %TEMP%\ns?????.tmp\old-install\ before deleting, which makes each path
#      ~10+ characters longer. Versions that bundled torch ship its license
#      texts nested ~190 chars deep, so on machines where those paths sit near
#      the Windows 260-char limit the rename overflows, the old uninstaller Aborts (exit
#      code 2), and installSection.nsh's handleUninstallResult quits the whole
#      update -- after a misleading "PixlStash cannot be closed" retry dialog.
#      Every update away from such a version fails forever. Two-part fix:
#      (a) the preflight .ps1 detects over-long paths in the previous install
#      and customCheckAppRunning then clears the old UninstallString so the
#      doomed uninstaller is never launched (files are updated in place);
#      (b) customUnInstallCheck downgrades any remaining old-uninstaller
#      failure from a hard quit to a warning. (New runtimes no longer ship
#      such paths at all -- see flatten_deep_license_trees in
#      scripts/build_desktop_runtime.py.)
#   6. Files that are not ours. The stock uninstaller runs `RMDir /r $INSTDIR`,
#      on an update as well, so a photo library kept in the install folder was
#      deleted with the app. Three-part fix:
#      (a) customRemoveFiles removes the entries in pixlForEachAppEntry, and a
#      folder that holds anything else stays;
#      (b) versions up to 2.1.1 still have the stock uninstaller on disk, and an
#      update runs it. A hidden section (customHeader) puts this build's
#      uninstaller in its place first, or, when it cannot, clears the old
#      UninstallString so the stock one is never started.
#      Uninstalling such an old version directly still deletes the folder;
#      (c) `RMDir /r` and the stock un.atomicRMDir go into a folder link and
#      empty its target. customRemoveFiles takes the links away before both, so
#      a target always stays.
# =============================================================================

# ---------------------------------------------------------------------------
# customHeader: file-scope. Runs before .onInit. Flips the details view on and
# defines every helper function + the .onInstFailed callback we use. Functions
# are emitted here (single insertion point) so forward references from customInit
# / customInstall / .onInstFailed all resolve at compile time.
# ---------------------------------------------------------------------------
!macro customHeader
  # Show the details ListView during install. The user can watch live progress
  # and right-click -> "Copy Details To Clipboard" when something is stuck. This
  # is the primary copy source for a TRULY hung install (the file dump below
  # cannot run if we never reach the end of the section). Overrides common.nsh's
  # `ShowInstDetails nevershow` because this include is pulled in after it.
  ShowInstDetails show

  # Globals. PixlInstallLogPath is set inside PixlWriteLogs (defined below), so it
  # exists in both the installer and the uninstaller build. PixlKillResult is set
  # in customInit / customCheckAppRunning and read in customInstall; the latter two
  # ARE reachable in the uninstaller build (customCheckAppRunning is inserted there
  # too), but its writes there sit behind `!ifndef BUILD_UNINSTALLER`, so in the
  # uninstaller PixlKillResult would be unset and unreferenced. electron-builder
  # compiles NSIS with warnings-as-errors (warning 6001 "not referenced or never
  # set"), so guard the declaration to the installer build to match.
  Var /GLOBAL PixlInstallLogPath
  !ifndef BUILD_UNINSTALLER
    Var /GLOBAL PixlKillResult
    # Tick count (ms) captured just before the runtime is extracted, so
    # customInstall can report how long the big extraction actually took.
    Var /GLOBAL PixlExtractStartTick
    # Set when the old version's uninstall step was skipped or tolerated
    # (customCheckAppRunning / customUnInstallCheck); printed by customInstall.
    # Installer-pass only: installUtil.nsh (where customUnInstallCheck lands)
    # is not included in the uninstaller build.
    Var /GLOBAL PixlUninstallNote
  !endif

  # Hidden section, so it runs before the "install" section below it and before
  # uninstallOldVersion there (header, fix 6b). Not in customCheckAppRunning: the
  # elevated instance that does an "all users" install skips that hook.
  !ifndef BUILD_UNINSTALLER
    Section "-PixlReplaceOldUninstaller"
      # The same two places uninstallOldVersion looks in. $installMode is not
      # "all" yet when a silent update of an "all users" install gets here.
      !insertmacro pixlReplaceOldUninstaller HKCU
      ${If} ${Silent}
      ${AndIf} $hasPerMachineInstallation == "1"
      ${OrIf} $installMode == "all"
        !insertmacro pixlReplaceOldUninstaller HKLM
      ${EndIf}
    SectionEnd
  !endif

  # Defining customCheckAppRunning (below) makes the `!ifmacrondef
  # customCheckAppRunning` block in electron-builder's allowOnlyOneInstallerInstance.nsh
  # NOT run -- that block is where it would otherwise `!include getProcessInfo.nsh`
  # and declare `Var pid`. Our override reuses ${GetProcessInfo} and the stock
  # KILL_PROCESS macro (which filters on `PID ne $pid`), so we must provide both
  # ourselves or the build fails on the undefined macro / variable.
  !include "getProcessInfo.nsh"
  Var pid

  # LVM constants for DumpLog (read the details ListView item text). Guarded so
  # we never clash with a constant MUI / the template already defined.
  !ifndef LVM_GETITEMCOUNT
    !define LVM_GETITEMCOUNT 0x1004
  !endif
  !ifndef LVM_GETITEMTEXTA
    !define LVM_GETITEMTEXTA 0x102D
  !endif
  !ifndef LVM_GETITEMTEXTW
    !define LVM_GETITEMTEXTW 0x1073
  !endif
  !ifdef NSIS_UNICODE
    !define PIXL_LVM_GETITEMTEXT ${LVM_GETITEMTEXTW}
  !else
    !define PIXL_LVM_GETITEMTEXT ${LVM_GETITEMTEXTA}
  !endif

  # -------------------------------------------------------------------------
  # PixlGetWindowsVersion: push a human-readable Windows version string. Uses
  # WinVer.nsh (already included by common.nsh). For the bug-report body only.
  # -------------------------------------------------------------------------
  Function PixlGetWindowsVersion
    StrCpy $0 "Windows (unknown build)"
    # The electron-builder-bundled NSIS (3.0.4.x) ships a WinVer.nsh that predates
    # Windows 11, so ${IsWin11} is undefined. Referencing it makes the LogicLib
    # ${If} expand with the wrong token count ("macro _If requires 4 parameter(s),
    # passed 2") and aborts the whole build. Windows 11 reports as Windows 10 with
    # build >= 22000, so we detect it from the build number below instead.
    ${If} ${IsWin10}
      StrCpy $0 "Windows 10"
    ${ElseIf} ${IsWin8.1}
      StrCpy $0 "Windows 8.1"
    ${ElseIf} ${IsWin8}
      StrCpy $0 "Windows 8"
    ${ElseIf} ${IsWin7}
      StrCpy $0 "Windows 7"
    ${EndIf}
    ${If} ${AtLeastWin7}
      ReadRegStr $1 HKLM "SOFTWARE\Microsoft\Windows NT\CurrentVersion" "CurrentBuildNumber"
      ${If} $1 != ""
        ${If} $0 == "Windows 10"
        ${AndIf} $1 >= 22000
          StrCpy $0 "Windows 11"
        ${EndIf}
        StrCpy $0 "$0 (build $1)"
      ${EndIf}
    ${EndIf}
    Push $0
  FunctionEnd

  # -------------------------------------------------------------------------
  # PixlDumpLog: write every line in the details ListView to the file path in
  # $0. Standard NSIS "dump log to file" idiom (SysListView32 LVM_GETITEMTEXT).
  # Lets a failed / aborted install leave an attachable text log behind.
  # -------------------------------------------------------------------------
  Function PixlDumpLog
    Exch $5            # $5 = target file path (in)
    Push $0
    Push $1
    Push $2
    Push $3
    Push $4
    Push $6

    FindWindow $0 "#32770" "" $HWNDPARENT
    GetDlgItem $0 $0 1016        # the details ListView control id
    StrCmp $0 0 PixlDumpExit

    FileOpen $5 $5 "w"
    StrCmp $5 "" PixlDumpExit

    SendMessage $0 ${LVM_GETITEMCOUNT} 0 0 $6
    System::Alloc ${NSIS_MAX_STRLEN}
    Pop $3
    StrCpy $2 0
    System::Call "*(i, i, i, i, i, i, i, i, i) i \
      (0, 0, 0, 0, 0, r3, ${NSIS_MAX_STRLEN}) .r1"

    PixlDumpLoop:
      StrCmp $2 $6 PixlDumpDone
      System::Call "User32::SendMessage(i, i, i, i) i \
        ($0, ${PIXL_LVM_GETITEMTEXT}, $2, r1)"
      System::Call "*$3(&t${NSIS_MAX_STRLEN} .r4)"
      FileWrite $5 "$4$\r$\n"
      IntOp $2 $2 + 1
      Goto PixlDumpLoop

    PixlDumpDone:
      FileClose $5
      System::Free $1
      System::Free $3

    PixlDumpExit:
      Pop $6
      Pop $4
      Pop $3
      Pop $2
      Pop $1
      Pop $0
      Pop $5
  FunctionEnd

  # -------------------------------------------------------------------------
  # PixlWriteLogs: dump the details view to $INSTDIR (best effort) plus copies
  # to the Desktop and %TEMP% so the log is always findable even if $INSTDIR is
  # half-written. Sets $PixlInstallLogPath to the primary path.
  # -------------------------------------------------------------------------
  Function PixlWriteLogs
    SetDetailsPrint both
    StrCpy $PixlInstallLogPath "$INSTDIR\install-log.txt"
    Push "$PixlInstallLogPath"
    Call PixlDumpLog
    Push "$DESKTOP\PixlStash-install-log.txt"
    Call PixlDumpLog
    Push "$TEMP\PixlStash-install-log.txt"
    Call PixlDumpLog
    DetailPrint "Install log written to: $PixlInstallLogPath"
    DetailPrint "Copies on Desktop and in %TEMP% (PixlStash-install-log.txt)."
  FunctionEnd

  # -------------------------------------------------------------------------
  # PixlOpenIssue: open the pre-filled GitHub new-issue page. A URL cannot
  # attach a file, so the body tells the user where the log is and to paste the
  # visible details. App version + Windows build are baked into title and body.
  # NSIS '$' inside the URL string are NSIS vars ($INSTDIR); the '%' / encoded
  # bytes are literal. No PowerShell here, so no '$' escaping headaches.
  # -------------------------------------------------------------------------
  Function PixlOpenIssue
    Call PixlGetWindowsVersion
    Pop $1   # Windows version string
    StrCpy $2 "https://github.com/Pikselkroken/pixlstash/issues/new"
    StrCpy $2 "$2?labels=installer"
    StrCpy $2 "$2&title=Windows%20installer%20issue%20(v${VERSION})"
    StrCpy $2 "$2&body=PixlStash%20desktop%20version%3A%20${VERSION}%0A"
    StrCpy $2 "$2Windows%3A%20$1%0A"
    StrCpy $2 "$2Install%20directory%3A%20$INSTDIR%0A%0A"
    StrCpy $2 "$2What%20happened%3A%0A(describe%20the%20problem)%0A%0A"
    StrCpy $2 "$2Please%20paste%20the%20installer%20details%20view%20here%20"
    StrCpy $2 "$2(right-click%20the%20Installing%20log%2C%20Copy%20Details%20"
    StrCpy $2 "$2To%20Clipboard)%20and%20ATTACH%20the%20log%20file%3A%0A"
    StrCpy $2 "$2%20%20$INSTDIR%5Cinstall-log.txt%0A"
    StrCpy $2 "$2%20%20(also%20on%20your%20Desktop%20and%20in%20%25TEMP%25%20"
    StrCpy $2 "$2as%20PixlStash-install-log.txt)%0A"
    ExecShell "open" "$2"
  FunctionEnd

  # -------------------------------------------------------------------------
  # .onInstFailed: NSIS fires this when the install is aborted (Cancel / Quit
  # out of the section). Dump whatever is in the details view so an aborted
  # install still leaves an attachable log, then offer the report link.
  # -------------------------------------------------------------------------
  Function .onInstFailed
    Call PixlWriteLogs
    MessageBox MB_YESNO|MB_ICONQUESTION \
      "PixlStash setup did not finish.$\r$\n$\r$\nA log was saved to:$\r$\n$PixlInstallLogPath$\r$\n(and to your Desktop / %TEMP% as PixlStash-install-log.txt).$\r$\n$\r$\nReport this so we can fix it?" \
      IDNO PixlNoReport
      Call PixlOpenIssue
    PixlNoReport:
  FunctionEnd

  # -------------------------------------------------------------------------
  # un.PixlRemoveFromUserPath: drop our bin directory from HKCU\Environment\Path
  # (GitHub issue #1060). The Settings "Shell command" switch appends
  # $LOCALAPPDATA\PixlStash\bin there so `pixlstash` is a bare word in both cmd
  # and PowerShell; a user who uninstalls with the switch still on would
  # otherwise be left with the element pointing at a shim whose interpreter no
  # longer exists. The app records a PixlStashCliPath ownership value when it
  # appends the directory, so this never removes a pre-existing user entry.
  #
  # Written by hand rather than with WordFunc because this is the USER's PATH:
  # every element that is not exactly ours is copied through byte for byte,
  # empty ones and a trailing ';' included. ReadRegStr returns the stored
  # string unexpanded, and we write back with WriteRegExpandStr, so a Path full
  # of %USERPROFILE% keeps expanding afterwards (REG_SZ -> REG_EXPAND_SZ is safe
  # in the other direction: a string with no '%' expands to itself).
  #
  # No WM_SETTINGCHANGE broadcast: the app that would have sent it is being
  # removed, and the next sign-in picks the change up. Uninstaller build only --
  # NSIS function names must carry the `un.` prefix there and are invalid here.
  # -------------------------------------------------------------------------
  !ifdef BUILD_UNINSTALLER
    Function un.PixlRemoveFromUserPath
      Push $0   # the stored Path
      Push $1   # our directory
      Push $2   # the value being rebuilt
      Push $3   # the unscanned remainder, ';'-terminated
      Push $4   # the element under inspection
      Push $5   # offset of the next ';'
      Push $6   # "1" once something was actually removed
      Push $7   # scratch

      # NOT $LOCALAPPDATA: that follows the shell-var context, and an "anyone who
      # uses this computer" uninstall still has it on `all` here, where it
      # resolves to C:\ProgramData -- matching nothing and silently leaving the
      # element behind. We are editing HKCU, so the directory has to be the same
      # user's. Explorer's own record of it is context-free. Falling back to
      # $LOCALAPPDATA keeps the per-user case working if that value is missing.
      ReadRegStr $7 HKCU \
        "Software\Microsoft\Windows\CurrentVersion\Explorer\Shell Folders" "Local AppData"
      StrCmp $7 "" 0 +2
        StrCpy $7 "$LOCALAPPDATA"
      StrCpy $1 "$7\PixlStash\bin"
      ReadRegStr $7 HKCU "Environment" "PixlStashCliPath"
      StrCmp $7 $1 0 PixlPathDone

      ReadRegStr $0 HKCU "Environment" "Path"
      StrCmp $0 "" PixlPathClearOwnership

      StrCpy $2 ""
      StrCpy $3 "$0;"
      StrCpy $6 "0"
      # $0 has been consumed into $3; reuse it as "an element is already in $2".
      # Testing $2 for emptiness instead would drop a leading ';'.
      StrCpy $0 "0"

      PixlPathNext:
        StrCmp $3 "" PixlPathRewrite
        StrCpy $5 0
        PixlPathFindSemi:
          StrCpy $4 $3 1 $5
          StrCmp $4 ";" PixlPathGotSemi
          # Unreachable while the sentinel above is in place; bail rather than
          # spin if it ever is not.
          StrCmp $4 "" PixlPathRewrite
          IntOp $5 $5 + 1
          Goto PixlPathFindSemi
        PixlPathGotSemi:
        # StrCpy's maxlen is "the whole string" when it is 0, so an empty element
        # (a leading ';' or a ';;') would otherwise copy the entire remainder and
        # duplicate it into the rebuilt value. Empty stays empty.
        StrCmp $5 0 0 PixlPathTakeElement
          StrCpy $4 ""
          Goto PixlPathHaveElement
        PixlPathTakeElement:
        StrCpy $4 $3 $5
        PixlPathHaveElement:
        IntOp $7 $5 + 1
        StrCpy $3 $3 "" $7
        # StrCmp is case-insensitive, which is how Windows compares paths. NSIS
        # has no backslash escape, so "$1\" is our directory plus a trailing
        # separator -- the other spelling of the same element.
        StrCmp $4 $1 PixlPathMaybeDrop
        StrCmp $4 "$1\" PixlPathMaybeDrop
        StrCmp $0 "1" PixlPathAppend
          StrCpy $2 $4
          StrCpy $0 "1"
          Goto PixlPathNext
        PixlPathAppend:
        StrCpy $2 "$2;$4"
        Goto PixlPathNext
        PixlPathMaybeDrop:
        # The ownership marker represents one element we appended. Preserve a
        # duplicate entry a user may have added themselves.
        StrCmp $6 "1" PixlPathAppend
        StrCpy $6 "1"
        Goto PixlPathNext

      PixlPathRewrite:
      StrCmp $6 "1" 0 PixlPathDone
      StrCmp $2 "" 0 PixlPathWrite
        # We were the only element: remove the value rather than store "".
        DeleteRegValue HKCU "Environment" "Path"
        Goto PixlPathClearOwnership
      PixlPathWrite:
      WriteRegExpandStr HKCU "Environment" "Path" $2

      PixlPathClearOwnership:
      DeleteRegValue HKCU "Environment" "PixlStashCliPath"

      PixlPathDone:
      Pop $7
      Pop $6
      Pop $5
      Pop $4
      Pop $3
      Pop $2
      Pop $1
      Pop $0
    FunctionEnd

    # -----------------------------------------------------------------------
    # un.PixlIsLink: takes a path from the stack and pushes 0, or another number
    # when the path is a link to a folder (a junction or a directory symlink).
    # OneDrive marks its real folders as reparse points too, so the reparse tag
    # has to say that the entry stands for another folder.
    # -----------------------------------------------------------------------
    Function un.PixlIsLink
      Exch $0
      Push $1
      Push $2
      System::Call 'kernel32::GetFileAttributesW(w r0) i.r1'
      IntOp $2 $1 & 0x410   # FILE_ATTRIBUTE_REPARSE_POINT | FILE_ATTRIBUTE_DIRECTORY
      ${If} $1 <> -1        # INVALID_FILE_ATTRIBUTES: nothing there
      ${AndIf} $2 = 0x410
        System::Alloc 592   # WIN32_FIND_DATAW; its 10th DWORD is the reparse tag
        Pop $1
        System::Call 'kernel32::FindFirstFileW(w r0, p r1) p.r2'
        System::Call 'kernel32::FindClose(p r2)'
        System::Call '*$1(i, i, i, i, i, i, i, i, i, i.r2)'
        System::Free $1
        IntOp $0 $2 & 0x20000000   # the bit IsReparseTagNameSurrogate tests
      ${Else}
        StrCpy $0 0
      ${EndIf}
      Pop $2
      Pop $1
      Exch $0
    FunctionEnd

    # un.PixlRemoveLinks: pixlRemoveLink for the path on the stack and for
    # everything below it. Pushes nothing.
    Function un.PixlRemoveLinks
      Exch $0
      Push $1
      Push $2
      !insertmacro pixlRemoveLink $0
      ${If} $1 = 0
      ${AndIf} ${FileExists} "$0\*.*"
        FindFirst $1 $2 "$0\*.*"
        ${DoWhile} $2 != ""
          ${If} $2 != "."
          ${AndIf} $2 != ".."
            Push "$0\$2"
            Call un.PixlRemoveLinks
          ${EndIf}
          FindNext $1 $2
        ${Loop}
        FindClose $1
      ${EndIf}
      Pop $2
      Pop $1
      Pop $0
    FunctionEnd
  !endif
!macroend

# ---------------------------------------------------------------------------
# customInit: in .onInit, AFTER initMultiUser (so $INSTDIR is the real, possibly
# previously-installed location) and BEFORE the install Section runs. Only seeds
# the default $PixlKillResult so customInstall always has something to print; the
# actual orphan-kill moved to customCheckAppRunning (see the header for why).
# ---------------------------------------------------------------------------
!macro customInit
  StrCpy $PixlKillResult "no previous backend checked (fresh install)"
  StrCpy $PixlUninstallNote ""
  # Seed the extraction timer so customInstall's elapsed print is safe even if
  # customCheckAppRunning was skipped (e.g. an inner elevated UAC instance).
  StrCpy $PixlExtractStartTick ""
!macroend

# ---------------------------------------------------------------------------
# customCheckAppRunning: REPLACES electron-builder's stock _CHECK_APP_RUNNING
# (allowOnlyOneInstallerInstance.nsh), which CHECK_APP_RUNNING inserts inside the
# install Section / uninstaller, i.e. AFTER the user has been prompted to close a
# running PixlStash and BEFORE installApplicationFiles extracts over $INSTDIR.
#
# Everything up to `pixlNotRunning:` is electron-builder's stock body reproduced
# verbatim (prompt -> graceful close -> force-kill -> elevated-app retry), so the
# user-facing close behaviour is unchanged. Only the scoped python orphan-kill
# AFTER it is ours. Because the app is confirmed gone before we touch python, the
# old "backend exited unexpectedly" dialog can no longer fire. The sweep is
# guarded to the installer build; the uninstaller keeps the stock behaviour (it
# also inserts this macro, but had no python-kill before, and PixlKillResult /
# BUILD_RESOURCES_DIR only exist in the installer build).
# ---------------------------------------------------------------------------
!macro customCheckAppRunning
  # electron-builder's stock CHECK_APP_RUNNING runs !insertmacro
  # IS_POWERSHELL_AVAILABLE *before* the body it would otherwise insert, but only
  # in its `!else` (no-customCheckAppRunning) branch. Since we define this macro,
  # that branch is skipped -- so the FIND_PROCESS / KILL_PROCESS macros below, which
  # (as of electron-builder 26) gate on `$IsPowerShellAvailable`, would reference a
  # variable that was never declared (NSIS warning 6000, fatal under
  # warnings-as-errors). Insert it ourselves to declare AND populate the var,
  # exactly as the stock path does. (CmdPath / PowerShellPath are still set by the
  # surrounding CHECK_APP_RUNNING macro, so only this insertion is missing.)
  # Guarded with !ifmacrodef so this stays a no-op on older electron-builder
  # releases that predate IS_POWERSHELL_AVAILABLE (there FIND_PROCESS / KILL_PROCESS
  # do not reference $IsPowerShellAvailable, so nothing is needed).
  !ifmacrodef IS_POWERSHELL_AVAILABLE
    !insertmacro IS_POWERSHELL_AVAILABLE
  !endif

  ${GetProcessInfo} 0 $pid $1 $2 $3 $4
  ${if} $3 != "${APP_EXECUTABLE_FILENAME}"
    ${if} ${isUpdated}
      # allow app to exit without explicit kill
      Sleep 300
    ${endIf}

    !insertmacro FIND_PROCESS "${APP_EXECUTABLE_FILENAME}" $R0
    ${if} $R0 == 0
      ${if} ${isUpdated}
        # allow app to exit without explicit kill
        Sleep 1000
        Goto pixlDoStopProcess
      ${endIf}
      MessageBox MB_OKCANCEL|MB_ICONEXCLAMATION "$(appRunning)" /SD IDOK IDOK pixlDoStopProcess
      Quit

      pixlDoStopProcess:

      DetailPrint "$(appClosing)"

      !insertmacro KILL_PROCESS "${APP_EXECUTABLE_FILENAME}" 0
      # to ensure that files are not "in-use"
      Sleep 300

      # Retry counter
      StrCpy $R1 0

      pixlLoop:
        IntOp $R1 $R1 + 1

        !insertmacro FIND_PROCESS "${APP_EXECUTABLE_FILENAME}" $R0
        ${if} $R0 == 0
          # wait to give a chance to exit gracefully
          Sleep 1000
          !insertmacro KILL_PROCESS "${APP_EXECUTABLE_FILENAME}" 1 # 1 = force kill
          !insertmacro FIND_PROCESS "${APP_EXECUTABLE_FILENAME}" $R0
          ${if} $R0 == 0
            DetailPrint `Waiting for "${PRODUCT_NAME}" to close.`
            Sleep 2000
          ${else}
            Goto pixlNotRunning
          ${endIf}
        ${else}
          Goto pixlNotRunning
        ${endIf}

        # App likely running with elevated permissions.
        # Ask user to close it manually
        ${if} $R1 > 1
          MessageBox MB_RETRYCANCEL|MB_ICONEXCLAMATION "$(appCannotBeClosed)" /SD IDCANCEL IDRETRY pixlLoop
          Quit
        ${else}
          Goto pixlLoop
        ${endIf}
      pixlNotRunning:
    ${endIf}
  ${endIf}

  # --- PixlStash addition: sweep the orphaned bundled backend (GitHub #486). ---
  # The app (if any) is confirmed gone above, so killing python now can no longer
  # trigger its "backend exited unexpectedly" modal (main.ts onExit). This breaks
  # the file lock that hangs an over-the-top update on machines where the stock
  # check leaves python.exe orphaned (its taskkill fallback only kills the app exe
  # by name). Installer build only -- the uninstaller keeps the stock behaviour.
  !ifndef BUILD_UNINSTALLER
    # Only meaningful on an update: when the target dir already holds a bundled
    # runtime. On a fresh install this path does not exist and the kill is skipped.
    ${If} ${FileExists} "$INSTDIR\resources\python\python.exe"
      # Guard against a single quote in the (user-chooseable) install path. A "'"
      # would terminate the single-quoted nsExec literal below early and splice the
      # rest of the path into raw command tokens. There is no -iex / Invoke-
      # Expression sink (the .ps1 only uses -Root / -InstallRoot for string prefix
      # and length compares), and the installer runs as the same user who chose the
      # path, so this is robustness rather than a privilege boundary. We skip the
      # auto-kill and tell the user to close PixlStash manually instead of
      # emitting a malformed command.
      ${StrContains} $9 "'" "$INSTDIR"
      ${If} $9 != ""
        StrCpy $PixlKillResult "skipped auto-kill: install path contains a quote; close PixlStash manually before updating"
      ${Else}
        # Embed and run our preflight helper (orphan kill + long-path check). The
        # .ps1 is embedded verbatim (File) so its many PowerShell '$' are NOT
        # subject to NSIS escaping. Extract into $PLUGINSDIR (a freshly-created,
        # randomised, auto-wiped per-install temp dir, not a predictable $TEMP
        # name, which closes the swap-the-script window), and pass the bundled
        # runtime dir as -Root so it only stops python.exe under it.
        # InitPluginsDir is idempotent.
        InitPluginsDir
        File "/oname=$PLUGINSDIR\pixlstash-preflight.ps1" "${BUILD_RESOURCES_DIR}\installer-preflight.ps1"
        nsExec::ExecToLog 'powershell -NoProfile -NonInteractive -ExecutionPolicy Bypass -File "$PLUGINSDIR\pixlstash-preflight.ps1" -Root "$INSTDIR\resources\python" -InstallRoot "$INSTDIR"'
        Pop $0   # 0 = ok, 3 = over-long paths found; anything else => powershell missing
        StrCpy $PixlKillResult "backend preflight ran for $INSTDIR\resources\python (exit $0)"

        ${If} $0 == "3"
          # The previous install contains paths that overflow MAX_PATH once the
          # OLD uninstaller renames them into its %TEMP% staging dir, so that
          # uninstaller is guaranteed to Abort (exit 2) and installSection.nsh
          # would quit the whole update (see header, fix 5). Clear the old
          # UninstallString values so uninstallOldVersion finds nothing and
          # returns immediately; the update then extracts over the existing
          # files, and registryAddInstallInfo rewrites the full uninstall entry
          # (including a fresh UninstallString) at the end of this install.
          DeleteRegValue SHELL_CONTEXT "${UNINSTALL_REGISTRY_KEY}" "UninstallString"
          !ifdef UNINSTALL_REGISTRY_KEY_2
            DeleteRegValue SHELL_CONTEXT "${UNINSTALL_REGISTRY_KEY_2}" "UninstallString"
          !endif
          ClearErrors
          StrCpy $PixlUninstallNote "skipped the old version's uninstaller: its files are nested too deeply for the Windows path-length limit and it would abort the update; updated over the existing files instead"
        ${ElseIf} $0 != "0"
          # Fallback only when PowerShell is unavailable / constrained. Narrow:
          # python.exe whose window title starts with PixlStash. Title-only, so it
          # can in principle hit an unrelated PixlStash-titled python the same user
          # runs; accepted as a best-effort last resort (CSO sign-off). Non-fatal.
          # (No long-path check possible here; if the old uninstaller does fail,
          # customUnInstallCheck below still keeps the update alive.)
          nsExec::ExecToLog 'taskkill /F /FI "IMAGENAME eq python.exe" /FI "WINDOWTITLE eq PixlStash*"'
          Pop $1
          StrCpy $PixlKillResult "$PixlKillResult; powershell unavailable, used taskkill title fallback"
        ${EndIf}

        Delete "$PLUGINSDIR\pixlstash-preflight.ps1"
      ${EndIf}
    ${EndIf}
  !endif

  # --- PixlStash addition: set honest expectations for the long extraction. ---
  # The bundled ~0.9 GB / ~16k-file AI runtime is extracted next. For our (non-web)
  # target electron-builder does NOT use NSIS `File /r`: it embeds an app-*.7z and
  # extracts it with `Nsis7z::Extract` into a temp dir, then `CopyFiles /SILENT`
  # every file into place (see extractAppPackage.nsh / extractUsing7za). Nsis7z
  # drives its own progress bar but prints no per-file detail; the CopyFiles pass
  # is /SILENT, so it shows nothing at all and the bar can sit still for minutes
  # while ~16k files are copied and antivirus scans them twice (once per pass).
  # That silent window is what gets reported as a hang (GitHub #520). We can't add
  # live motion without overriding electron-builder's extract macro, so we set
  # accurate expectations instead: tell the user the bar may stop and NOT to
  # cancel. (electron-builder set `SetDetailsPrint none` at the top of the section,
  # which suppresses DetailPrint, so flip it to `both` to make the notice visible,
  # then restore `none` for the extraction.)
  !ifndef BUILD_UNINSTALLER
    SetDetailsPrint both
    DetailPrint "----------------------------------------------------------------"
    DetailPrint "Installing the PixlStash AI runtime (~0.9 GB, thousands of files)."
    DetailPrint "This can take several minutes -- 10-30 min on a slow disk or with"
    DetailPrint "antivirus active. The progress bar may appear to STOP for a while;"
    DetailPrint "this is normal. Please wait and do NOT cancel."
    DetailPrint "----------------------------------------------------------------"
    # Non-modal, always-visible notice: overwrite the install page's header
    # subtitle (the descriptive line under the "Installing" title at the top of
    # the page -- control 1038 on $HWNDPARENT) so the warning stays on screen for
    # the whole extraction without a popup and without being buried in the details
    # list. The INSTFILES page is already displayed by the time this section code
    # runs, and MUI does not rewrite the header until the page changes, so the text
    # sticks. If the control can't be found we still have the detail lines above.
    !ifndef WM_SETTEXT
      !define WM_SETTEXT 0x000C
    !endif
    GetDlgItem $0 $HWNDPARENT 1038
    ${If} $0 != 0
      SendMessage $0 ${WM_SETTEXT} 0 "STR:Installing a large AI runtime (~0.9 GB) -- this can take several minutes. The progress bar may pause; please wait and do not cancel."
    ${EndIf}
    System::Call 'kernel32::GetTickCount()i .r0'
    StrCpy $PixlExtractStartTick $0
    SetDetailsPrint none
  !endif
!macroend

# ---------------------------------------------------------------------------
# customUnInstallCheck / customUnInstallCheckCurrentUser: inserted by
# installUtil.nsh's handleUninstallResult, right after uninstallOldVersion ran
# the OLD version's uninstaller. The stock body hard-quits the installer
# (SetErrorLevel 2 + Quit) when that uninstaller exits non-zero -- which bricks
# every update away from a version whose uninstaller is broken (the MAX_PATH
# abort, header fix 5, being the known case). Downgrade both failure modes to a
# visible warning and let the update continue: the extraction that follows
# overwrites the files anyway, and the old uninstaller restores everything it
# touched before aborting, so the directory is consistent. Stale files the old
# uninstaller would have removed stay behind -- exactly what the abort left us
# with anyway. On success these macros do nothing, matching stock behaviour.
# (Note: uninstallOldVersion still shows its own "cannot be closed" retry box
# after 5 failed attempts; Cancel there now continues the update instead of
# killing it. The preflight skip in customCheckAppRunning avoids that box
# entirely on the known MAX_PATH case.)
# ---------------------------------------------------------------------------
!macro pixlTolerantUninstallResult
  ${If} ${Errors}
    ClearErrors
    SetDetailsPrint both
    DetailPrint "Could not launch the old version's uninstaller; updating over the existing files."
    SetDetailsPrint none
    StrCpy $PixlUninstallNote "old uninstaller could not be launched; updated over existing files"
  ${ElseIf} $R0 != 0
    SetDetailsPrint both
    DetailPrint "The old version's uninstaller failed (exit code $R0); updating over the existing files."
    SetDetailsPrint none
    StrCpy $PixlUninstallNote "old uninstaller failed (exit $R0); updated over existing files"
  ${EndIf}
!macroend

!macro customUnInstallCheck
  !insertmacro pixlTolerantUninstallResult
!macroend

!macro customUnInstallCheckCurrentUser
  !insertmacro pixlTolerantUninstallResult
!macroend

# ---------------------------------------------------------------------------
# customInstall: in installSection.nsh, AFTER installApplicationFiles (the .7z
# has been extracted into $INSTDIR). The details view is live here, so this is
# where we print the human-readable markers and write the persistent log. If the
# install HUNG during extraction we never reach this point, which is exactly why
# the visible ShowInstDetails view (set in customHeader) is the primary copy
# source for a hang, and this file dump covers the completed / aborted cases.
# ---------------------------------------------------------------------------
!macro customInstall
  SetDetailsPrint both
  Call PixlGetWindowsVersion
  Pop $3
  DetailPrint "----------------------------------------------------------------"
  DetailPrint "PixlStash desktop ${VERSION}"
  DetailPrint "Install directory: $INSTDIR"
  DetailPrint "OS: $3"
  DetailPrint "Backend check: $PixlKillResult"
  ${If} $PixlUninstallNote != ""
    DetailPrint "Old-version uninstall: $PixlUninstallNote"
  ${EndIf}
  DetailPrint "Bundled backend: $INSTDIR\resources\python\python.exe"
  DetailPrint "Application files extracted."
  # Report how long the extraction took (start captured in customCheckAppRunning).
  # Guarded: the timer is unset if customCheckAppRunning was skipped.
  ${If} $PixlExtractStartTick != ""
    System::Call 'kernel32::GetTickCount()i .r0'
    IntOp $4 $0 - $PixlExtractStartTick
    IntOp $4 $4 / 1000
    DetailPrint "Runtime extraction took approximately $4 seconds."
  ${EndIf}
  DetailPrint "----------------------------------------------------------------"

  # Persist the log for completed installs (the abort path is covered by
  # .onInstFailed, defined in customHeader).
  Call PixlWriteLogs
!macroend

# ---------------------------------------------------------------------------
# customUnInstall: in uninstaller.nsi's un.install section. Takes back the one
# thing this app writes outside its own storage — the PATH element the optional
# shell command adds (GitHub issue #1060). The shim script itself is left where
# it is, under %LOCALAPPDATA%\PixlStash\bin: it is one small file, it is
# marker-identified as ours, and once the element above is gone nothing can
# reach it. (The hub and vault are elsewhere again, under $APPDATA — the
# app-data sweep further down uninstaller.nsh owns those.)
# ---------------------------------------------------------------------------
!macro customUnInstall
  # Not on an over-the-top update: the old version's uninstaller runs there too,
  # and stripping the element would leave the user without the command until the
  # new build's first launch puts it back (applyShellCommand in main.ts runs at
  # every startup). ${isUpdated} is electron-builder's own `--updated` flag.
  ${ifNot} ${isUpdated}
    Call un.PixlRemoveFromUserPath
  ${endIf}
!macroend

# ---------------------------------------------------------------------------
# pixlForEachAppEntry: everything PixlStash puts into the install folder, and the
# only things customRemoveFiles removes from it. Paths are relative to $INSTDIR.
#
# It covers every release, not only this one, because this uninstaller also cleans
# up the version before it: Electron 42 to 45 with electron-builder's renames,
# `extraResources` in package.json, and OVERLAY_ACCELS in BackendManager.ts. An entry
# missing here is left behind on disk; an entry that is not ours would be deleted.
# So keep old names, and never list a folder a user could keep files in.
# ---------------------------------------------------------------------------
!macro pixlForEachAppEntry DIR_MACRO FILE_MACRO
  !insertmacro ${DIR_MACRO} "\locales"
  !insertmacro ${DIR_MACRO} "\resources\python"
  !insertmacro ${DIR_MACRO} "\resources\ffmpeg"
  !insertmacro ${DIR_MACRO} "\backends\cu132"
  !insertmacro ${DIR_MACRO} "\backends\migraphx"
  !insertmacro ${DIR_MACRO} "\backends\cu128"
  !insertmacro ${DIR_MACRO} "\backends\rocm"

  !insertmacro ${FILE_MACRO} "\resources\app.asar"
  !insertmacro ${FILE_MACRO} "\resources\app-update.yml"
  !insertmacro ${FILE_MACRO} "\resources\elevate.exe"
  !insertmacro ${FILE_MACRO} "\resources\runtime.json"
  !insertmacro ${FILE_MACRO} "\${APP_EXECUTABLE_FILENAME}"
  !insertmacro ${FILE_MACRO} "\${PRODUCT_FILENAME}_wer.dll"
  !insertmacro ${FILE_MACRO} "\electron_wer.dll"
  !insertmacro ${FILE_MACRO} "\chrome_100_percent.pak"
  !insertmacro ${FILE_MACRO} "\chrome_200_percent.pak"
  !insertmacro ${FILE_MACRO} "\d3dcompiler_47.dll"
  !insertmacro ${FILE_MACRO} "\dxcompiler.dll"
  !insertmacro ${FILE_MACRO} "\dxil.dll"
  !insertmacro ${FILE_MACRO} "\ffmpeg.dll"
  !insertmacro ${FILE_MACRO} "\icudtl.dat"
  !insertmacro ${FILE_MACRO} "\libEGL.dll"
  !insertmacro ${FILE_MACRO} "\libGLESv2.dll"
  !insertmacro ${FILE_MACRO} "\LICENSE.electron.txt"
  !insertmacro ${FILE_MACRO} "\LICENSES.chromium.html"
  !insertmacro ${FILE_MACRO} "\resources.pak"
  !insertmacro ${FILE_MACRO} "\snapshot_blob.bin"
  !insertmacro ${FILE_MACRO} "\v8_context_snapshot.bin"
  !insertmacro ${FILE_MACRO} "\vk_swiftshader.dll"
  !insertmacro ${FILE_MACRO} "\vk_swiftshader_icd.json"
  !insertmacro ${FILE_MACRO} "\vulkan-1.dll"
!macroend

# When PATH is a link to a folder, remove the link and leave its target alone. $1
# is 0 when it is no link. $R0 stays 0 until a link cannot be removed.
!macro pixlRemoveLink PATH
  Push "${PATH}"
  Call un.PixlIsLink
  Pop $1
  ${If} $1 <> 0
    ClearErrors
    RMDir "${PATH}"
    ${If} ${Errors}
      StrCpy $R0 "${PATH}"
    ${EndIf}
  ${EndIf}
!macroend

!macro pixlRemoveLinks ENTRY
  Push "$INSTDIR${ENTRY}"
  Call un.PixlRemoveLinks
!macroend

!macro pixlSkipFile ENTRY
!macroend

# Stage one entry for an update. $R0 stays 0 until a file turns out to be busy.
!macro pixlStageDir ENTRY
  ${If} $R0 == 0
  ${AndIf} ${FileExists} "$INSTDIR${ENTRY}\*.*"
    CreateDirectory "$PLUGINSDIR\old-install${ENTRY}"
    Push "${ENTRY}"
    Call un.atomicRMDir
    Pop $R0
  ${EndIf}
!macroend

!macro pixlStageFile ENTRY
  ${If} $R0 == 0
  ${AndIf} ${FileExists} "$INSTDIR${ENTRY}"
    ClearErrors
    Rename "$INSTDIR${ENTRY}" "$PLUGINSDIR\old-install${ENTRY}"
    ${If} ${Errors}
      StrCpy $R0 "$INSTDIR${ENTRY}"
    ${EndIf}
  ${EndIf}
!macroend

!macro pixlRemoveDir ENTRY
  RMDir /r "$INSTDIR${ENTRY}"
!macroend

!macro pixlRemoveFile ENTRY
  Delete "$INSTDIR${ENTRY}"
!macroend

# ---------------------------------------------------------------------------
# customRemoveFiles: in uninstaller.nsh, REPLACES the stock removal. Same two
# steps as the stock body (on an update, move everything aside first so a busy
# file can be undone; then delete), but over our own entries instead of all of
# $INSTDIR. RMDir without /r removes a folder only when it is empty. Folder links
# go first, because both steps would go into them (header, fix 6c).
# ---------------------------------------------------------------------------
!macro customRemoveFiles
  StrCpy $R0 0
  !insertmacro pixlRemoveLink "$INSTDIR\resources"
  !insertmacro pixlRemoveLink "$INSTDIR\backends"
  ${If} $R0 == 0
    !insertmacro pixlForEachAppEntry pixlRemoveLinks pixlSkipFile
  ${EndIf}
  ${If} $R0 != 0
    Abort `Can't remove the folder link "$R0". Remove it by hand and try again.`
  ${EndIf}

  ${If} ${isUpdated}
    CreateDirectory "$PLUGINSDIR\old-install\resources"
    !insertmacro pixlForEachAppEntry pixlStageDir pixlStageFile

    ${If} $R0 != 0
      DetailPrint "File is busy, aborting: $R0"
      Push ""
      Call un.restoreFiles
      Pop $R0
      Abort `Can't move the files of "$INSTDIR" to "$PLUGINSDIR\old-install".`
    ${EndIf}
  ${EndIf}

  # Move out of $INSTDIR so it can be removed.
  SetOutPath $TEMP
  !insertmacro pixlForEachAppEntry pixlRemoveDir pixlRemoveFile
  Delete "$INSTDIR\install-log.txt"
  Delete "$INSTDIR\${UNINSTALL_FILENAME}"
  RMDir "$INSTDIR\resources"
  RMDir "$INSTDIR\backends"
  # An install folder that is itself a link stays: RMDir would remove the link
  # although the folder behind it may still hold files.
  Push $INSTDIR
  Call un.PixlIsLink
  Pop $1
  ${If} $1 = 0
    RMDir "$INSTDIR"
  ${EndIf}
!macroend

# ---------------------------------------------------------------------------
# pixlReplaceOldUninstaller: overwrite the uninstaller that is registered under
# ROOT with this build's (header, fix 6b). uninstallOldVersion then runs ours,
# which removes the old version's files and nothing else. When it cannot be
# overwritten (folder gone, read-only, locked, a path we cannot parse), drop the
# registration: uninstallOldVersion finds nothing to run, the new files go over
# the old ones, and registryAddInstallInfo registers the uninstaller again.
# An elevated installer takes the HKCU path from the user as well, like the stock
# uninstallOldVersion, which runs the uninstaller it finds there.
# ---------------------------------------------------------------------------
!macro pixlReplaceOldUninstaller ROOT
  ReadRegStr $0 ${ROOT} "${UNINSTALL_REGISTRY_KEY}" "UninstallString"
  !ifdef UNINSTALL_REGISTRY_KEY_2
    ${If} $0 == ""
      ReadRegStr $0 ${ROOT} "${UNINSTALL_REGISTRY_KEY_2}" "UninstallString"
    ${EndIf}
  !endif
  ${If} $0 != ""
    Push $0
    Call GetInQuotes
    Pop $0
    ClearErrors
    ${If} $0 == ""
      SetErrors
    ${Else}
      SetOverwrite try
      File "/oname=$0" "${UNINSTALLER_OUT_FILE}"
      SetOverwrite lastused
    ${EndIf}
    ${If} ${Errors}
      DeleteRegValue ${ROOT} "${UNINSTALL_REGISTRY_KEY}" "UninstallString"
      !ifdef UNINSTALL_REGISTRY_KEY_2
        DeleteRegValue ${ROOT} "${UNINSTALL_REGISTRY_KEY_2}" "UninstallString"
      !endif
      ClearErrors
      StrCpy $PixlUninstallNote "skipped the old version's uninstaller: it could not be replaced and could delete files that are not PixlStash's; updated over the existing files instead"
    ${EndIf}
  ${EndIf}
!macroend

# ---------------------------------------------------------------------------
# customFinishPage: replace the default assisted finish page so we can add a
# "report an issue" link alongside the normal "run app" checkbox. The link opens
# the pre-filled GitHub new-issue URL. (Defining customFinishPage skips the
# template's default finish page, so we reproduce the run-after-finish option.)
# ---------------------------------------------------------------------------
!macro customFinishPage
  !ifndef HIDE_RUN_AFTER_FINISH
    Function StartApp
      ${if} ${isUpdated}
        StrCpy $1 "--updated"
      ${else}
        StrCpy $1 ""
      ${endif}
      ${StdUtils.ExecShellAsUser} $0 "$launchLink" "open" "$1"
    FunctionEnd

    !define MUI_FINISHPAGE_RUN
    !define MUI_FINISHPAGE_RUN_FUNCTION "StartApp"
  !endif

  # Clickable link on the finish page; opens the pre-filled GitHub issue.
  !define MUI_FINISHPAGE_LINK "If the installation didn't complete, report it here"
  !define MUI_FINISHPAGE_LINK_LOCATION "https://github.com/Pikselkroken/pixlstash/issues/new?labels=installer"
  !insertmacro MUI_PAGE_FINISH
!macroend
