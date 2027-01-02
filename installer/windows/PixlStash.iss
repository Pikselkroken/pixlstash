#define MyAppName "PixlStash"
#define MyAppPublisher "PixlStash"
#define MyAppExeName "Start-PixlStash-Server.bat"
#define EnvAppVersion GetEnv("PIXLSTASH_VERSION")
#if EnvAppVersion == ""
	#define MyAppVersion "0.0.0"
#else
	#define MyAppVersion EnvAppVersion
#endif

[Setup]
AppId={{F12EBC4A-3D37-4DE2-AED8-9D5F6EE7F884}
AppName={#MyAppName}
AppVersion={#MyAppVersion}
AppPublisher={#MyAppPublisher}
DefaultDirName={autopf}\PixlStash
DefaultGroupName={#MyAppName}
DisableProgramGroupPage=yes
OutputDir=installer-output
OutputBaseFilename=pixlstash-server-{#MyAppVersion}-windows-x64
Compression=lzma
SolidCompression=yes
WizardStyle=modern
SetupIconFile=..\..\frontend\public\favicon.ico
ArchitecturesAllowed=x64compatible
ArchitecturesInstallIn64BitMode=x64compatible
PrivilegesRequired=admin
; We detect and stop a running PixlStash ourselves in PrepareToInstall (with a
; warning prompt), so suppress Inno's built-in Restart Manager dialog, whose
; "PixlStash cannot be closed" message is confusing and can't stop our console
; server / venv processes anyway.
CloseApplications=no

[Languages]
Name: "english"; MessagesFile: "compiler:Default.isl"

[InstallDelete]
; install-pixlstash.bat installs the newest wheel in this folder. A wheel left by
; an earlier setup can be newer than this one, so this setup's must be the only one.
Type: files; Name: "{app}\dist\pixlstash-*.whl"

[Files]
Source: "..\..\dist\pixlstash-*.whl"; DestDir: "{app}\dist"; Flags: ignoreversion
Source: "install-pixlstash.bat"; DestDir: "{app}"; Flags: ignoreversion
Source: "Start-PixlStash-Server.bat"; DestDir: "{app}"; Flags: ignoreversion
Source: "..\..\frontend\public\favicon.ico"; DestDir: "{app}"; DestName: "PixlStash.ico"; Flags: ignoreversion
; Setup runs its own copy from {tmp}; the installed one is for the uninstaller.
Source: "stop-pixlstash.ps1"; DestDir: "{app}"; Flags: ignoreversion

[UninstallDelete]
; install-pixlstash.bat creates the venv, so the uninstaller does not know its
; files. Name the venv only, never {app}: the user picks that folder and may keep
; other files there. The library is in the user's data directory.
Type: filesandordirs; Name: "{app}\venv"

[Icons]
Name: "{autoprograms}\{#MyAppName}\Start Server"; Filename: "{app}\{#MyAppExeName}"; IconFilename: "{app}\PixlStash.ico"
Name: "{autodesktop}\{#MyAppName} Server"; Filename: "{app}\{#MyAppExeName}"; IconFilename: "{app}\PixlStash.ico"; Tasks: desktopicon

[Tasks]
Name: "desktopicon"; Description: "Create a desktop shortcut"; GroupDescription: "Additional icons:"; Flags: unchecked

[Run]
; install-pixlstash.bat runs from CurStepChanged instead of here: a [Run] entry's
; exit code is ignored, so a failed pip install used to finish "successfully".
Filename: "{app}\{#MyAppExeName}"; Description: "Launch PixlStash Server"; Flags: nowait postinstall skipifsilent; Check: PackagesInstalled

[Code]
var
  StopScriptExtracted: Boolean;
  PackageInstallFailed: Boolean;

{ Run stop-pixlstash.ps1 against the install dir. Exit code 1 means a PixlStash
  process is (still, when Kill=True) running; 0 means none. -1 = launch failed. }
function RunStopScript(Kill: Boolean): Integer;
var
  Script: String;
  Params: String;
  ResultCode: Integer;
begin
  if IsUninstaller then
    Script := ExpandConstant('{app}\stop-pixlstash.ps1')
  else
  begin
    if not StopScriptExtracted then
    begin
      ExtractTemporaryFile('stop-pixlstash.ps1');
      StopScriptExtracted := True;
    end;
    Script := ExpandConstant('{tmp}\stop-pixlstash.ps1');
  end;
  Params := '-NoProfile -ExecutionPolicy Bypass -File "' + Script + '" -AppDir "' +
    ExpandConstant('{app}') + '"';
  if Kill then
    Params := Params + ' -Kill';
  if Exec('powershell.exe', Params, '', SW_HIDE, ewWaitUntilTerminated, ResultCode) then
    Result := ResultCode
  else
    Result := -1;
end;

{ Runs after the user clicks Install but before any files are copied or pip runs,
  so stopping the server here frees both the install-dir files Inno copies and the
  venv files the pip upgrade overwrites. A non-empty result aborts the install. }
function PrepareToInstall(var NeedsRestart: Boolean): String;
begin
  Result := '';
  if RunStopScript(False) = 1 then
  begin
    if MsgBox(
         'PixlStash is currently running and must be closed before it can be updated.' + #13#10#13#10 +
         'Click Yes to stop the running PixlStash server/desktop now and continue, ' +
         'or No to cancel the installation.' + #13#10#13#10 +
         'Note: any uploads or processing in progress will be interrupted.',
         mbConfirmation, MB_YESNO) = IDYES then
    begin
      if RunStopScript(True) = 1 then
        Result := 'PixlStash could not be closed automatically. Please close it ' +
                  'manually and run the installer again.';
    end
    else
      Result := 'Installation was cancelled because PixlStash is still running.';
  end;
end;

{ A running server keeps its venv files open, so removing them would leave a
  half-deleted venv behind. A silent uninstall stops the server without asking. }
function InitializeUninstall(): Boolean;
begin
  Result := True;
  if RunStopScript(False) <> 1 then
    Exit;
  if not UninstallSilent then
    Result := MsgBox(
      'PixlStash is currently running and must be closed before it can be removed.' + #13#10#13#10 +
      'Click Yes to stop the running PixlStash server/desktop now and continue, ' +
      'or No to keep PixlStash installed.' + #13#10#13#10 +
      'Note: any uploads or processing in progress will be interrupted.',
      mbConfirmation, MB_YESNO) = IDYES;
  if not Result then
    Exit;
  if RunStopScript(True) = 1 then
  begin
    Result := False;
    if not UninstallSilent then
      MsgBox('PixlStash could not be closed automatically. Please close it ' +
        'manually and uninstall it again.', mbCriticalError, MB_OK);
  end;
end;

{ True when Cmd runs a Python at or above pyproject.toml's requires-python. Keep
  the candidates in step with install-pixlstash.bat, which makes the real pick. }
function PythonMeetsFloor(const Cmd: String): Boolean;
var
  ResultCode: Integer;
begin
  Result := Exec('cmd.exe',
    '/c ' + Cmd + ' -c "import sys; sys.exit(sys.version_info < (3, 11))"',
    '', SW_HIDE, ewWaitUntilTerminated, ResultCode) and (ResultCode = 0);
end;

function IsPythonAvailable(): Boolean;
begin
  Result := PythonMeetsFloor('py -3.12') or PythonMeetsFloor('py -3.11') or
    PythonMeetsFloor('py -3') or PythonMeetsFloor('python');
end;

function PackagesInstalled(): Boolean;
begin
  Result := not PackageInstallFailed;
end;

{ Install the wheel into the venv once the files are in place, and say so when it
  fails instead of reaching the Finished page as if PixlStash were ready. }
procedure CurStepChanged(CurStep: TSetupStep);
var
  ResultCode: Integer;
begin
  if CurStep <> ssPostInstall then
    Exit;
  if not Exec(ExpandConstant('{app}\install-pixlstash.bat'),
      '"' + ExpandConstant('{app}') + '"', ExpandConstant('{app}'),
      SW_SHOW, ewWaitUntilTerminated, ResultCode) then
    ResultCode := -1;
  if ResultCode <> 0 then
  begin
    PackageInstallFailed := True;
    SuppressibleMsgBox(
      'PixlStash could not install its Python packages (exit code ' +
      IntToStr(ResultCode) + '), so it will not start yet.' + #13#10#13#10 +
      'To see what went wrong, run this in a Command Prompt, then run this ' +
      'installer again:' + #13#10#13#10 +
      '"' + ExpandConstant('{app}\install-pixlstash.bat') + '" "' + ExpandConstant('{app}') + '"',
      mbCriticalError, MB_OK, IDOK);
  end;
end;

function InitializeSetup(): Boolean;
begin
  Result := True;
  if not IsPythonAvailable() then
  begin
    MsgBox(
      'Python 3.11 or newer is required to install PixlStash.' + #13#10#13#10 +
      'Please install Python from https://www.python.org/ and run this installer again.' + #13#10 +
      'Make sure to check "Add Python to PATH" during installation.',
      mbCriticalError, MB_OK);
    Result := False;
  end;
end;
