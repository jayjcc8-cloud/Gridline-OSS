[Setup]
AppId=Gridline-Desktop-OSS
AppName=Gridline OSS
AppVersion={#Version}
DefaultDirName={localappdata}\Programs\Gridline Desktop OSS
PrivilegesRequired=lowest
ArchitecturesAllowed=x64compatible
DisableDirPage=yes
DisableProgramGroupPage=yes
CloseApplications=no
RestartApplications=no
Compression=lzma2/fast
SolidCompression=yes
OutputBaseFilename=Gridline-Desktop-x64
UninstallDisplayName=Gridline OSS
UninstallDisplayIcon={app}\Gridline.exe

[Files]
Source: "{#Stage}\*"; DestDir: "{app}"; Flags: ignoreversion recursesubdirs createallsubdirs

[Icons]
Name: "{userprograms}\Gridline OSS"; Filename: "{app}\Gridline.exe"; WorkingDir: "{app}"
Name: "{userdesktop}\Gridline OSS"; Filename: "{app}\Gridline.exe"; WorkingDir: "{app}"

[Run]
Filename: "{app}\Gridline.exe"; Description: "Open Gridline"; Flags: postinstall nowait skipifsilent

[Code]
function PrepareToInstall(var NeedsRestart: Boolean): String;
begin
  if FileExists(ExpandConstant('{app}\.local\postgres\postmaster.pid')) then
    Result := 'Open Gridline and exit the workspace from the browser before installing the update.'
  else if DirExists(ExpandConstant('{app}\.git')) or
          FileExists(ExpandConstant('{app}\.local\automation-root')) or
          FileExists(ExpandConstant('{app}\.local\primary-db\active.json')) or
          (DirExists(ExpandConstant('{app}')) and not FileExists(ExpandConstant('{app}\REVISION'))) then
    Result := 'This directory is not a Gridline desktop installation. Please check the install location.';
end;
