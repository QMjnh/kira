; Kira's installer. desktop/build.py compiles it and passes Version, Files (the folder to install) and Output.
; It installs for the current user, so Windows never asks for an administrator.

[Setup]
AppId={{7B0E3B52-6C0B-4C39-9C5F-2D1C8A1F0E47}
AppName=Kira
AppVersion={#Version}
AppPublisher=QMjnh
AppPublisherURL=https://github.com/QMjnh/kira
VersionInfoVersion={#Version}
OutputDir={#Output}
OutputBaseFilename=Kira-Setup
SetupIconFile=kira.ico
UninstallDisplayName=Kira
UninstallDisplayIcon={app}\Kira.exe

PrivilegesRequired=lowest
DefaultDirName={autopf}\Kira
; The first Windows 10 that always has .NET Framework 4.8
MinVersion=10.0.18362
ArchitecturesAllowed=x64compatible
ArchitecturesInstallIn64BitMode=x64compatible

Compression=lzma2/ultra64
SolidCompression=yes
WizardStyle=modern
WizardImageFile=setup.png
WizardSmallImageFile=..\media\kira_k_light.png
DisableProgramGroupPage=yes
DisableReadyPage=yes
; Kira is asked to quit below, which also stops its engine properly.
CloseApplications=no
; Kira would inherit this when it is opened again after an update, and then could not follow links to folders on
; another drive. It protects installers that run as administrator, which this one never does.
RedirectionGuard=no

[Messages]
SelectDirLabel3=This is only for the program itself. Kira asks where to keep your photos when you first open it.
SelectDirBrowseLabel=The suggested folder is fine for most people. To use another one, choose Browse.
FinishedHeadingLabel=Kira is installed
FinishedLabel=You find it in the Start menu.
ClickFinish=

[InstallDelete]
; Files a newer version no longer has must not stay behind.
Type: filesandordirs; Name: "{app}\app"; Check: ReplacesKira
Type: filesandordirs; Name: "{app}\python"; Check: ReplacesKira
Type: filesandordirs; Name: "{app}\site-packages"; Check: ReplacesKira

[Files]
Source: "{#Files}\*"; DestDir: "{app}"; Flags: recursesubdirs ignoreversion sortfilesbyextension

[Icons]
Name: "{autoprograms}\Kira"; Filename: "{app}\Kira.exe"

[Run]
; Windows' own compression halves the size on disk. Programs read the files as usual.
Filename: "{sys}\compact.exe"; Parameters: "/c /s:""{app}"" /a /i /f /q /exe:lzx"; Flags: runhidden; StatusMsg: "Saving disk space..."
Filename: "{app}\Kira.exe"; Description: "Open Kira"; Flags: nowait postinstall skipifsilent
Filename: "{app}\Kira.exe"; Flags: nowait; Check: UpdatedFromKira

[UninstallDelete]
Type: filesandordirs; Name: "{app}\app"
Type: filesandordirs; Name: "{app}\python"
Type: filesandordirs; Name: "{app}\site-packages"

[Code]
const
  StillWorking = 'Kira is still working. Let it finish or quit it, then try again.';

function QuitKira: Boolean;
var
  Code: Integer;
begin
  Result := not FileExists(ExpandConstant('{app}\Kira.exe'))
    or (Exec(ExpandConstant('{app}\Kira.exe'), '--quit', '', SW_SHOWNORMAL, ewWaitUntilTerminated, Code) and (Code = 0));
end;

{ -- Installing ------------------------------------------------------------------------------ }

function ReplacesKira: Boolean;
begin
  { The chosen folder may be someone's own, with an "app" folder of its own. }
  Result := FileExists(ExpandConstant('{app}\Kira.exe'));
end;

function UpdatedFromKira: Boolean;
var
  I: Integer;
begin
  Result := False;
  for I := 1 to ParamCount do
    if CompareText(ParamStr(I), '/RELAUNCH') = 0 then
      Result := True;
end;

procedure CurPageChanged(Page: Integer);
begin
  if Page = wpSelectDir then
    WizardForm.NextButton.Caption := SetupMessage(msgButtonInstall);
end;

function PrepareToInstall(var NeedsRestart: Boolean): String;
begin
  if not QuitKira then
    Result := StillWorking;
end;

{ -- Removing -------------------------------------------------------------------------------- }

function InitializeUninstall: Boolean;
begin
  Result := QuitKira;
  if not Result then
    SuppressibleMsgBox(StillWorking, mbError, MB_OK, IDOK);
end;

function Profile: String;
begin
  { Read like the app reads it, so both always mean the same folder. }
  Result := GetEnv('LOCALAPPDATA');
  if Result = '' then
    Result := ExpandConstant('{localappdata}');
  Result := Result + '\Kira';
end;

procedure DeleteBrowserCache;
var
  I: Integer;
begin
  { Something may still be using a file in it, such as a browser that is slow to close. }
  for I := 1 to 40 do
  begin
    DelTree(Profile + '\webview', True, True, True);
    if not DirExists(Profile + '\webview') then
      exit;
    Sleep(250);
  end;
end;

procedure DeleteSettings;
begin
  { Only what Kira itself keeps there. }
  DelTree(Profile + '\data', True, True, True);
  DelTree(Profile + '\logs', True, True, True);
  DelTree(Profile + '\updates', True, True, True);
  DeleteFile(Profile + '\window.json');
  DeleteFile(Profile + '\data-folder.json');
end;

procedure CurUninstallStepChanged(Step: TUninstallStep);
begin
  if Step <> usPostUninstall then
    exit;
  DeleteBrowserCache;
  if DirExists(Profile) and (SuppressibleMsgBox(
      'Also remove Kira''s settings, thumbnails and Google sign-in from this PC?' + #13#10#13#10
      + 'Your photo library is not touched either way.', mbConfirmation, MB_YESNO or MB_DEFBUTTON2, IDNO) = IDYES) then
    DeleteSettings;
  { The folder can be a link to another drive. Removing that would lose the way to what was kept. }
  if not DirExists(Profile + '\data') and not FileExists(Profile + '\data-folder.json') then
    RemoveDir(Profile);
end;
