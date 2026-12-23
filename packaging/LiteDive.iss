; Inno Setup script for LiteDive Windows Installer (LiteDive-Setup.exe)
[Setup]
AppName=LiteDive
AppVersion=1.0.0
AppPublisher=LiteDive
DefaultDirName={autopf}\LiteDive
DefaultGroupName=LiteDive
UninstallDisplayIcon={app}\LiteDive.exe
SetupIconFile=..\assets\LiteDive.ico
Compression=lzma2/ultra64
SolidCompression=yes
OutputDir=..\dist
OutputBaseFilename=LiteDive-Setup
ArchitecturesAllowed=x64compatible
ArchitecturesInstallIn64BitMode=x64compatible
PrivilegesRequired=lowest

[Languages]
Name: "english"; MessagesFile: "compiler:Default.isl"

[Tasks]
Name: "desktopicon"; Description: "Create a desktop shortcut"; GroupDescription: "Additional icons:"

[Files]
Source: "..\dist\LiteDive\*"; DestDir: "{app}"; Flags: ignoreversion recursesubdirs createallsubdirs

[Icons]
Name: "{group}\LiteDive"; Filename: "{app}\LiteDive.exe"
Name: "{autodesktop}\LiteDive"; Filename: "{app}\LiteDive.exe"; Tasks: desktopicon

[Run]
Filename: "{app}\LiteDive.exe"; Description: "Launch LiteDive"; Flags: nowait postinstall skipifsilent
