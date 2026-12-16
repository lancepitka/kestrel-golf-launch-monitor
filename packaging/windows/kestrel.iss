; Inno Setup 6 script for the PC app (docs/project-notes.md 10.16). Built by build.py:
;
;     uv run --group package python packaging/windows/build.py --installer
;
; It installs dist\kestrel\ (PyInstaller's output, with the capture unit's bundle in pi\)
; for every user of the PC. Each person's settings, calibration and captures stay in
; their own %LOCALAPPDATA%\kestrel, which the installer and the uninstaller leave alone.
;
; The app updates itself by downloading this installer and running it with /SILENT.
; The app holds a mutex while it runs. Setup waits for that to go, so the app can start
; Setup and then close.
;
; Not signed (decided 2026-12-15): Windows SmartScreen will warn.
; NOT YET COMPILED OR RUN: written from Inno Setup's documentation. See the notes.

#ifndef AppVersion
  #define AppVersion "0.0.0"
#endif
#define Repo "https://github.com/lancepitka/kestrel-golf-launch-monitor"
#define FirewallRule "kestrel (capture unit link)"

[Setup]
AppId={{E3E3300B-8711-42A9-B23E-EA8F6085DE60}
AppName=kestrel
AppVersion={#AppVersion}
AppVerName=kestrel {#AppVersion}
AppPublisher=kestrel
AppPublisherURL={#Repo}
AppSupportURL={#Repo}/issues
AppUpdatesURL={#Repo}/releases
DefaultDirName={autopf}\kestrel
DefaultGroupName=kestrel
DisableProgramGroupPage=yes
DisableDirPage=auto
LicenseFile=..\..\LICENSE
OutputDir=..\..\dist
OutputBaseFilename=kestrel-setup-{#AppVersion}
SetupIconFile=..\..\build\kestrel.ico
UninstallDisplayIcon={app}\kestrel.exe
Compression=lzma2
SolidCompression=yes
ArchitecturesAllowed=x64compatible
ArchitecturesInstallIn64BitMode=x64compatible
PrivilegesRequired=admin
WizardStyle=modern
CloseApplications=no

[Languages]
Name: "english"; MessagesFile: "compiler:Default.isl"

[Tasks]
Name: "startup"; Description: "Start kestrel when someone signs in to Windows"
Name: "firewall"; Description: "Let the capture unit reach kestrel through Windows Firewall (private networks)"

[InstallDelete]
; Nothing of the release before may stay behind to be loaded by this one.
Type: filesandordirs; Name: "{app}\_internal"
Type: filesandordirs; Name: "{app}\pi"

[Files]
Source: "..\..\dist\kestrel\*"; DestDir: "{app}"; Flags: recursesubdirs createallsubdirs ignoreversion

[Icons]
Name: "{group}\kestrel"; Filename: "{app}\kestrel.exe"
Name: "{commonstartup}\kestrel"; Filename: "{app}\kestrel.exe"; Tasks: startup

[Run]
; The capture unit connects to this program (TCP 5378 unless the settings say otherwise).
Filename: "{sys}\netsh.exe"; Parameters: "advfirewall firewall delete rule name=""{#FirewallRule}"""; Flags: runhidden; Tasks: firewall
Filename: "{sys}\netsh.exe"; Parameters: "advfirewall firewall add rule name=""{#FirewallRule}"" dir=in action=allow protocol=TCP program=""{app}\kestrel.exe"" profile=private,domain"; Flags: runhidden; Tasks: firewall
; Also after a silent update, so that the app comes back by itself.
Filename: "{app}\kestrel.exe"; Description: "Start kestrel"; Flags: nowait postinstall runasoriginaluser

[UninstallRun]
Filename: "{sys}\netsh.exe"; Parameters: "advfirewall firewall delete rule name=""{#FirewallRule}"""; Flags: runhidden; RunOnceId: "kestrel-firewall"

[Code]
const
  AppMutexName = 'kestrel-app-running';  { kestrel.analysis.app.MUTEX_NAME }

{ Wait up to Seconds for the running app to end. True if it has. }
function AppGone(Seconds: Integer): Boolean;
var
  Waited: Integer;
begin
  Waited := 0;
  while CheckForMutexes(AppMutexName) and (Waited < Seconds * 4) do
  begin
    Sleep(250);
    Waited := Waited + 1;
  end;
  Result := not CheckForMutexes(AppMutexName);
end;

function AskToClose(Silent: Boolean): Boolean;
begin
  Result := True;
  while not AppGone(30) do
  begin
    if Silent then
    begin
      Result := False;  { an update the app started, and the app did not close }
      Exit;
    end;
    if MsgBox('kestrel is running. Quit it from its icon by the clock, then choose Retry.',
              mbError, MB_RETRYCANCEL) = IDCANCEL then
    begin
      Result := False;
      Exit;
    end;
  end;
end;

function InitializeSetup(): Boolean;
begin
  Result := AskToClose(WizardSilent());
end;

function InitializeUninstall(): Boolean;
begin
  Result := AskToClose(UninstallSilent());
end;
