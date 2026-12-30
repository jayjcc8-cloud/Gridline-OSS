[Setup]
AppId=gridline-CLI-community
AppName=gridline CLI
AppVersion={#Version}
DefaultDirName={localappdata}\Programs\gridline-community
PrivilegesRequired=lowest
ArchitecturesAllowed=x64compatible
DisableDirPage=yes
DisableProgramGroupPage=yes
ChangesEnvironment=yes
CloseApplications=no
RestartApplications=no
Compression=lzma2/fast
SolidCompression=yes
OutputBaseFilename=gridline-windows-x64
UninstallDisplayName=gridline CLI

[Files]
Source: "{#Stage}\*"; DestDir: "{app}"; Flags: ignoreversion recursesubdirs createallsubdirs

[Messages]
FinishedLabel=gridline CLI is installed. Open a new PowerShell terminal and run gridline to choose your market.

[Code]
function PrepareToInstall(var NeedsRestart: Boolean): String;
begin
  if DirExists(ExpandConstant('{localappdata}\Programs\gridline')) then
    Result := 'Another gridline installation exists. Use a separate user profile.'
  else if FileExists(ExpandConstant('{app}\.local\postgres\postmaster.pid')) then
    Result := 'Close active work, run gridline stop and retry.'
  else if DirExists(ExpandConstant('{app}\.git')) or
          FileExists(ExpandConstant('{app}\.local\automation-root')) or
          FileExists(ExpandConstant('{app}\.local\primary-db\active.json')) or
          (DirExists(ExpandConstant('{app}')) and not FileExists(ExpandConstant('{app}\REVISION'))) then
    Result := 'This directory is not a gridline CLI installation. Keep it intact and check the install location.';
end;

procedure CurStepChanged(Step: TSetupStep);
var
  Path, Bin: String;
begin
  if Step <> ssPostInstall then exit;
  Bin := ExpandConstant('{app}\bin');
  RegQueryStringValue(HKCU, 'Environment', 'Path', Path);
  if Pos(';' + Lowercase(Bin) + ';', ';' + Lowercase(Path) + ';') = 0 then begin
    if Path <> '' then Path := Path + ';';
    if not RegWriteExpandStringValue(HKCU, 'Environment', 'Path', Path + Bin) then
      RaiseException('Cannot update user PATH.');
    RegWriteStringValue(HKCU, 'Software\gridline CLI Community', 'AddedBin', Bin);
  end;
end;

procedure CurUninstallStepChanged(Step: TUninstallStep);
var
  Path, Bin: String;
  Start: Integer;
begin
  if (Step <> usPostUninstall) or
     not RegQueryStringValue(HKCU, 'Software\gridline CLI Community', 'AddedBin', Bin) or
     (Bin <> ExpandConstant('{app}\bin')) then exit;
  if RegQueryStringValue(HKCU, 'Environment', 'Path', Path) then begin
    Path := ';' + Path + ';';
    Start := Pos(';' + Bin + ';', Path);
    if Start > 0 then begin
      Delete(Path, Start, Length(Bin) + 1);
      RegWriteExpandStringValue(HKCU, 'Environment', 'Path', Copy(Path, 2, Length(Path) - 2));
    end;
  end;
  RegDeleteValue(HKCU, 'Software\gridline CLI Community', 'AddedBin');
end;
