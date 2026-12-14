; Inno Setup script for Collections Database (Windows per-user installer)
;
; Prerequisites on Windows:
;   1. Build the PyInstaller bundle first:
;        .\.venv\Scripts\python.exe -m PyInstaller collections_db.spec --clean --noconfirm
;   2. Install Inno Setup 6 (https://jrsoftware.org/isinfo.php)
;   3. Open this file in Inno Setup Compiler and click Build -> Compile
;      (or run: iscc installer.iss)
;
; Output:
;   dist\CollectionsDatabase-Setup.exe

#define MyAppName "Collections Database"
#define MyAppVersion "1.0.0"
#define MyAppExeName "CollectionsDatabase.exe"

[Setup]
AppId={{8F5A4966-92F0-4C3B-9E12-7A4D81B62E01}
AppName={#MyAppName}
AppVersion={#MyAppVersion}
DefaultDirName={localappdata}\Programs\CollectionsDatabase
DefaultGroupName={#MyAppName}
DisableProgramGroupPage=yes
; Per-user install — no Windows Administrator password required
PrivilegesRequired=lowest
OutputDir=dist
OutputBaseFilename=CollectionsDatabase-Setup
Compression=lzma2
SolidCompression=yes
WizardStyle=modern

[Languages]
Name: "english"; MessagesFile: "compiler:Default.isl"

[Tasks]
Name: "desktopicon"; Description: "Create a &desktop shortcut"; GroupDescription: "Additional shortcuts:"; Flags: checkedonce

[Files]
Source: "dist\CollectionsDatabase\*"; DestDir: "{app}"; Flags: ignoreversion recursesubdirs createallsubdirs

[Icons]
Name: "{autoprograms}\{#MyAppName}"; Filename: "{app}\{#MyAppExeName}"
Name: "{autodesktop}\{#MyAppName}"; Filename: "{app}\{#MyAppExeName}"; Tasks: desktopicon

[Run]
Filename: "{app}\{#MyAppExeName}"; Description: "Launch {#MyAppName} now"; Flags: nowait postinstall skipifsilent
