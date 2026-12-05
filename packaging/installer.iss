; StarLyrics installer (Inno Setup 6). PROTOCOL A8.
; Built by CI:
;   onefile: ISCC /DAppVersion=1.0.0 /DSourceExe=...\StarLyrics.exe packaging\installer.iss
;   onedir:  ISCC /DAppVersion=1.0.0 /DSourceDir=...\StarLyrics packaging\installer.iss
; Per-user install (no admin): %LOCALAPPDATA%\Programs\StarLyrics, Start menu entry (Windows search),
; optional desktop icon and "Start with Windows", Settings > Apps entry with an uninstaller.

#ifndef AppVersion
  #define AppVersion "0.0.0"
#endif
#ifndef OutputDir
  #define OutputDir "..\dist"
#endif
#ifndef SourceDir
  #ifndef SourceExe
    #define SourceExe "..\dist\StarLyrics.exe"
  #endif
#endif

[Setup]
; AppId must never change: Windows uses it to recognise upgrades and the uninstaller.
AppId={{C0C24073-3ED8-4D09-9884-A8FE5CD4F128}
AppName=StarLyrics
AppVersion={#AppVersion}
AppVerName=StarLyrics {#AppVersion}
AppPublisher=al-nezad
AppPublisherURL=https://github.com/al-nezad/starlyrics
AppSupportURL=https://github.com/al-nezad/starlyrics/issues
AppUpdatesURL=https://github.com/al-nezad/starlyrics/releases
DefaultDirName={autopf}\StarLyrics
DefaultGroupName=StarLyrics
DisableProgramGroupPage=yes
DisableDirPage=auto
PrivilegesRequired=lowest
PrivilegesRequiredOverridesAllowed=dialog
ArchitecturesAllowed=x64compatible
ArchitecturesInstallIn64BitMode=x64compatible
MinVersion=10.0
OutputDir={#OutputDir}
OutputBaseFilename=StarLyrics-Setup
SetupIconFile=..\assets\starlyrics.ico
UninstallDisplayIcon={app}\StarLyrics.exe
UninstallDisplayName=StarLyrics
WizardStyle=modern
Compression=lzma2/max
SolidCompression=yes
; The running app holds this mutex (app/main.py MUTEX_NAME): setup and uninstall ask the user to quit
; it first (it lives in the tray: right-click the star > Exit).
AppMutex=Local\StarLyrics.SingleInstance.v1
CloseApplications=no
VersionInfoVersion={#AppVersion}
VersionInfoProductName=StarLyrics
VersionInfoDescription=StarLyrics installer

[Tasks]
Name: "desktopicon"; Description: "Create a &desktop shortcut"; GroupDescription: "Shortcuts:"; Flags: unchecked
Name: "startup"; Description: "Start StarLyrics when I sign in to Windows"; GroupDescription: "Startup:"; Flags: unchecked

[Files]
#ifdef SourceDir
Source: "{#SourceDir}\*"; DestDir: "{app}"; Flags: ignoreversion recursesubdirs createallsubdirs
#else
Source: "{#SourceExe}"; DestDir: "{app}"; DestName: "StarLyrics.exe"; Flags: ignoreversion
#endif

[Icons]
Name: "{autoprograms}\StarLyrics"; Filename: "{app}\StarLyrics.exe"; WorkingDir: "{app}"; Comment: "Synced lyrics as a star constellation"
Name: "{autodesktop}\StarLyrics"; Filename: "{app}\StarLyrics.exe"; WorkingDir: "{app}"; Tasks: desktopicon
; Same shortcut name as the app's own "Start with Windows" switch (app/startup.py LNK_NAME), so both stay in sync.
Name: "{userstartup}\StarLyrics"; Filename: "{app}\StarLyrics.exe"; WorkingDir: "{app}"; Tasks: startup

[Run]
Filename: "{app}\StarLyrics.exe"; Description: "Start StarLyrics now"; Flags: nowait postinstall skipifsilent

[UninstallDelete]
; The app may have created this itself (tray > Start with Windows).
Type: files; Name: "{userstartup}\StarLyrics.lnk"
; The optional Auto-sync pack (several GB: Python + PyTorch + model) is removed with the app.
Type: filesandordirs; Name: "{localappdata}\StarLyrics\Runtime"
; Settings (%APPDATA%\StarLyrics) and the lyrics cache/log (%LOCALAPPDATA%\StarLyrics) are kept on purpose.

[Code]
const
  WV2_CLIENT = '{F3017226-FE2A-4295-8BDF-00C3A9A7E4C5}';
  WV2_URL = 'https://go.microsoft.com/fwlink/p/?LinkId=2124703';

function WebView2Version(): String;
var
  V: String;
begin
  Result := '';
  if RegQueryStringValue(HKLM, 'SOFTWARE\WOW6432Node\Microsoft\EdgeUpdate\Clients\' + WV2_CLIENT, 'pv', V) and (V <> '') and (V <> '0.0.0.0') then
    Result := V
  else if RegQueryStringValue(HKLM, 'SOFTWARE\Microsoft\EdgeUpdate\Clients\' + WV2_CLIENT, 'pv', V) and (V <> '') and (V <> '0.0.0.0') then
    Result := V
  else if RegQueryStringValue(HKCU, 'SOFTWARE\Microsoft\EdgeUpdate\Clients\' + WV2_CLIENT, 'pv', V) and (V <> '') and (V <> '0.0.0.0') then
    Result := V;
end;

function InitializeSetup(): Boolean;
var
  ErrorCode: Integer;
begin
  Result := True;
  if WebView2Version() = '' then
  begin
    { Friendly message; the install still continues (the runtime can be added afterwards). }
    if SuppressibleMsgBox('StarLyrics needs the Microsoft Edge WebView2 Runtime, which was not found on this PC.' + #13#10#13#10 +
       'It is free and already part of most Windows 10/11 installs. Open the Microsoft download page now?' + #13#10 +
       '(Setup continues either way; StarLyrics starts once the runtime is installed.)',
       mbConfirmation, MB_YESNO, IDNO) = IDYES then
      ShellExec('open', WV2_URL, '', '', SW_SHOWNORMAL, ewNoWait, ErrorCode);
  end;
end;
