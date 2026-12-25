; Inno Setup script for Shoebox (Windows single-user OR all-users shared-PC installer)
;
; Prerequisites on Windows:
;   1. Build the PyInstaller bundle first:
;        .\.venv\Scripts\python.exe -m PyInstaller collections_db.spec --clean --noconfirm
;   2. Install Inno Setup 6 (https://jrsoftware.org/isinfo.php)
;   3. Compile:
;        & "C:\Program Files (x86)\Inno Setup 6\ISCC.exe" installer.iss
;
; Output:
;   dist\Shoebox-Setup.exe

#define MyAppName "Shoebox"
#ifndef MyAppVersion
  #define MyAppVersion "1.0.0"
#endif
#define MyAppExeName "Shoebox.exe"

[Setup]
AppId={{8F5A4966-92F0-4C3B-9E12-7A4D81B62E01}
AppName={#MyAppName}
AppVersion={#MyAppVersion}
; Automatically resolves to C:\Program Files\Shoebox (all users) or %LOCALAPPDATA%\Programs\Shoebox (current user)
DefaultDirName={autopf}\Shoebox
DefaultGroupName={#MyAppName}
DisableProgramGroupPage=yes
; Lets the user choose "Install for me only" (no admin) OR "Install for all users" (admin, shared PC)
PrivilegesRequired=lowest
PrivilegesRequiredOverridesAllowed=dialog
OutputDir=dist
OutputBaseFilename=Shoebox-Setup
SetupIconFile=app\static\img\shoebox.ico
Compression=lzma2
SolidCompression=yes
WizardStyle=modern
CloseApplications=yes

[Languages]
Name: "english"; MessagesFile: "compiler:Default.isl"

[Dirs]
; Shared database folder for all-users installs so every Windows account shares the same collection
Name: "{commonappdata}\Shoebox"; Permissions: users-modify; Check: IsAdminInstallMode

[Tasks]
Name: "desktopicon"; Description: "Create a &desktop shortcut"; GroupDescription: "Additional shortcuts:"; Flags: checkedonce
Name: "autostart_service"; Description: "Start Shoebox automatically when this computer boots (keeps it online even when logged out)"; GroupDescription: "Shared / Always-On Host:"; Flags: checkedonce; Check: IsAdminInstallMode

[Files]
Source: "dist\Shoebox\*"; DestDir: "{app}"; Flags: ignoreversion recursesubdirs createallsubdirs

[Icons]
Name: "{autoprograms}\{#MyAppName}"; Filename: "{app}\{#MyAppExeName}"
Name: "{autodesktop}\{#MyAppName}"; Filename: "{app}\{#MyAppExeName}"; Tasks: desktopicon

[Run]
; For all-users installs with autostart enabled: register a SYSTEM startup task with no 72-hour stop limit, no battery stop, and restart-on-failure
Filename: "powershell.exe"; Parameters: "-NoProfile -ExecutionPolicy Bypass -Command ""$action = New-ScheduledTaskAction -Execute '{app}\{#MyAppExeName}' -Argument '--no-browser --no-tray'; $trigger = New-ScheduledTaskTrigger -AtStartup; $principal = New-ScheduledTaskPrincipal -UserId 'SYSTEM' -LogonType ServiceAccount -RunLevel Highest; $settings = New-ScheduledTaskSettingsSet -ExecutionTimeLimit (New-TimeSpan -Seconds 0) -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries -MultipleInstances IgnoreNew -RestartCount 3 -RestartInterval (New-TimeSpan -Minutes 1); Register-ScheduledTask -TaskName 'ShoeboxServer' -Action $action -Trigger $trigger -Principal $principal -Settings $settings -Force | Out-Null"""; Flags: runhidden; Tasks: autostart_service
; Allow LAN access on Private and institutional Domain networks (keeps Public coffee-shop Wi-Fi blocked)
Filename: "netsh.exe"; Parameters: "advfirewall firewall delete rule name=""Shoebox Server"""; Flags: runhidden; Tasks: autostart_service
Filename: "netsh.exe"; Parameters: "advfirewall firewall add rule name=""Shoebox Server"" dir=in action=allow program=""{app}\{#MyAppExeName}"" profile=private,domain enable=yes"; Flags: runhidden; Tasks: autostart_service
Filename: "schtasks.exe"; Parameters: "/Run /TN ""ShoeboxServer"""; Flags: runhidden; Tasks: autostart_service
; Launch Shoebox (if the background task is already running, this simply opens the browser to the homepage)
Filename: "{app}\{#MyAppExeName}"; Description: "Open {#MyAppName} now"; Flags: nowait postinstall skipifsilent

[UninstallRun]
Filename: "schtasks.exe"; Parameters: "/End /TN ""ShoeboxServer"""; Flags: runhidden; RunOnceId: "StopShoeboxTask"; Check: IsAdminInstallMode
Filename: "schtasks.exe"; Parameters: "/Delete /F /TN ""ShoeboxServer"""; Flags: runhidden; RunOnceId: "DeleteShoeboxTask"; Check: IsAdminInstallMode
Filename: "netsh.exe"; Parameters: "advfirewall firewall delete rule name=""Shoebox Server"""; Flags: runhidden; RunOnceId: "DeleteShoeboxFirewallRule"; Check: IsAdminInstallMode

[Code]
function PrepareToInstall(var NeedsRestart: Boolean): String;
var
  ResultCode: Integer;
begin
  { Stop the background SYSTEM scheduled task and any running tray instance before replacing files on upgrade }
  if IsAdminInstallMode then
  begin
    Exec(ExpandConstant('{sys}\schtasks.exe'), '/End /TN "ShoeboxServer"', '', SW_HIDE, ewWaitUntilTerminated, ResultCode);
  end;
  Exec(ExpandConstant('{sys}\taskkill.exe'), '/F /IM "{#MyAppExeName}"', '', SW_HIDE, ewWaitUntilTerminated, ResultCode);
  Sleep(500);
  Result := '';
end;
