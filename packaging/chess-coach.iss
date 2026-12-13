; Inno Setup 6 script of the Chess Coach installer (compiled by tools/build_installer.py):
;   ISCC /DAppVersion=<version> /DSourceDir=<dist\Chess Coach> /O<dist> packaging\chess-coach.iss
; It installs for the current user only (no admin rights), keeps the player's data folder
; on uninstall, and starts the app after an interactive install and after a silent update.

#ifndef AppVersion
  #error Pass the version from tools/build_installer.py: /DAppVersion=<version>
#endif
#ifndef SourceDir
  #error Pass the PyInstaller folder from tools/build_installer.py: /DSourceDir=<folder>
#endif

[Setup]
AppId={{FDA7BE67-927D-4378-8837-9F902C0113C4}
AppName=Chess Coach
AppVersion={#AppVersion}
AppVerName=Chess Coach {#AppVersion}
AppPublisher=etobod
AppPublisherURL=https://github.com/etobod/chess-coach
AppSupportURL=https://github.com/etobod/chess-coach
AppUpdatesURL=https://github.com/etobod/chess-coach/releases
PrivilegesRequired=lowest
DefaultDirName={localappdata}\Programs\Chess Coach
DefaultGroupName=Chess Coach
DisableProgramGroupPage=yes
OutputBaseFilename=ChessCoach-Setup-{#AppVersion}
SetupIconFile=..\src\chess_coach\web\static\img\logo.ico
UninstallDisplayIcon={app}\logo.ico
UninstallDisplayName=Chess Coach
LicenseFile=INSTALLER-LICENSE.txt
CloseApplications=force
RestartApplications=no
WizardStyle=modern
ArchitecturesAllowed=x64compatible
ArchitecturesInstallIn64BitMode=x64compatible
Compression=lzma2
SolidCompression=yes

[Languages]
Name: "en"; MessagesFile: "compiler:Default.isl"
Name: "pl"; MessagesFile: "compiler:Languages\Polish.isl"

[CustomMessages]
en.StartApp=Start Chess Coach
pl.StartApp=Uruchom Chess Coach
en.UninstallApp=Uninstall Chess Coach
pl.UninstallApp=Odinstaluj Chess Coach

[InstallDelete]
; The bundled Python of an older version: an update must not keep its stale modules.
Type: filesandordirs; Name: "{app}\_internal"

[Files]
Source: "{#SourceDir}\*"; DestDir: "{app}"; Flags: ignoreversion recursesubdirs createallsubdirs
Source: "..\src\chess_coach\web\static\img\logo.ico"; DestDir: "{app}"; Flags: ignoreversion

[Icons]
Name: "{userdesktop}\Chess Coach"; Filename: "{app}\Chess Coach.exe"; IconFilename: "{app}\logo.ico"
Name: "{userprograms}\Chess Coach"; Filename: "{app}\Chess Coach.exe"; IconFilename: "{app}\logo.ico"
Name: "{group}\{cm:UninstallApp}"; Filename: "{uninstallexe}"; IconFilename: "{app}\logo.ico"

[Registry]
; The start-at-login entry the app writes (Settings > App): removed on uninstall, never created here.
Root: HKCU; Subkey: "Software\Microsoft\Windows\CurrentVersion\Run"; ValueName: "Chess Coach"; ValueType: none; Flags: uninsdeletevalue dontcreatekey

[Run]
; After an interactive install: a ticked "Start Chess Coach" box on the last page.
Filename: "{app}\Chess Coach.exe"; Description: "{cm:StartApp}"; Flags: nowait postinstall skipifsilent
; After a silent install (the in-app update runs the installer with /SILENT): start the new version.
Filename: "{app}\Chess Coach.exe"; Flags: nowait; Check: WizardSilent

; Nothing here deletes the data folder: the player's games, settings and analysis stay (D-04).
