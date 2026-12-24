; The Windows installer (Inno Setup).
;   iscc /DVersion=1.12.0 packaging\windows\Verity.iss
; expects dist\Verity (from PyInstaller)

[Setup]
AppId={{C1F4A9E2-7B35-4D86-93E0-A26B5D871F4C}
AppName=Verity
AppVersion={#Version}
AppVerName=Verity {#Version}
AppPublisher=William Maitland
AppPublisherURL=https://williammaitland.net/apps.html#verity
AppSupportURL=https://github.com/anotherwildo/verity/issues
SourceDir=..\..
OutputDir=dist
OutputBaseFilename=Verity-{#Version}-Windows-Setup
DefaultDirName={autopf}\Verity
DefaultGroupName=Verity
DisableProgramGroupPage=yes
UninstallDisplayIcon={app}\Verity.exe
SetupIconFile=build\Verity.ico
ArchitecturesAllowed=x64compatible
ArchitecturesInstallIn64BitMode=x64compatible
PrivilegesRequired=admin
MinVersion=10.0.17763
Compression=lzma2
SolidCompression=yes
WizardStyle=modern

[Tasks]
Name: "desktopicon"; Description: "Add a desktop shortcut"; Flags: unchecked

[InstallDelete]
; an update replaces the app's own files, so none are left over from the old version
Type: filesandordirs; Name: "{app}\_internal"

[Files]
Source: "dist\Verity\*"; DestDir: "{app}"; Flags: recursesubdirs ignoreversion
Source: "LICENSE"; DestDir: "{app}"; DestName: "LICENSE.txt"; Flags: ignoreversion

[Icons]
Name: "{autoprograms}\Verity"; Filename: "{app}\Verity.exe"
Name: "{autodesktop}\Verity"; Filename: "{app}\Verity.exe"; Tasks: desktopicon

[Run]
Filename: "{app}\Verity.exe"; Description: "Open Verity"; Flags: nowait postinstall skipifsilent
