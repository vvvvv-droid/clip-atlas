; ClipAtlas Studio - Ultra-Slim Windows 11 Installer Script (Inno Setup 6)
; Per-user non-admin install by default (%LOCALAPPDATA%\Programs\ClipAtlasStudio)
; with optional elevation dialog if the user explicitly wants an all-users install.
; v0.3.0: Maximum solid LZMA2/ultra64 compression for ultra-compact installer footprint.

#ifndef MyAppVersion
  #define MyAppVersion "0.3.0"
#endif

#define MyAppName "ClipAtlas Studio"
#define MyAppPublisher "ClipAtlas Studio"
#define MyAppExeName "ClipAtlasStudio.exe"
#define MyAppId "{{8A7E2D4C-9F31-4B62-A1C5-6E40D7B9F201}"

[Setup]
AppId={#MyAppId}
AppName={#MyAppName}
AppVersion={#MyAppVersion}
AppVerName={#MyAppName} {#MyAppVersion}
AppPublisher={#MyAppPublisher}
AppMutex=Local\ClipAtlasStudioSingleInstance
DefaultDirName={autopf}\ClipAtlasStudio
DefaultGroupName={#MyAppName}
DisableProgramGroupPage=yes
AllowNoIcons=yes
PrivilegesRequired=lowest
PrivilegesRequiredOverridesAllowed=dialog
ArchitecturesAllowed=x64compatible
ArchitecturesInstallIn64BitMode=x64compatible
MinVersion=10.0.19041
OutputDir=..\Output
OutputBaseFilename=ClipAtlasStudio-Setup-Win11-x64
#if FileExists("..\assets\clip_atlas_studio.ico")
SetupIconFile=..\assets\clip_atlas_studio.ico
#endif
Compression=lzma2/ultra64
SolidCompression=yes
LZMAUseSeparateProcess=yes
LZMANumBlockThreads=4
WizardStyle=modern
CloseApplications=yes
CloseApplicationsFilter=*.exe
RestartApplications=no
UninstallDisplayName={#MyAppName}
UninstallDisplayIcon={app}\{#MyAppExeName}
VersionInfoVersion={#MyAppVersion}.0
VersionInfoProductVersion={#MyAppVersion}.0
VersionInfoCompany={#MyAppPublisher}
VersionInfoProductName={#MyAppName}
VersionInfoDescription=ClipAtlas Studio - Ultra-Slim Real-Time EN-to-ZH Subtitle & Interactive Book Desktop App

[Languages]
Name: "english"; MessagesFile: "compiler:Default.isl"
#if FileExists(AddBackslash(CompilerPath) + "Languages\ChineseSimplified.isl")
Name: "chinesesimplified"; MessagesFile: "compiler:Languages\ChineseSimplified.isl"
#elif FileExists(AddBackslash(SourcePath) + "ChineseSimplified.isl")
Name: "chinesesimplified"; MessagesFile: "ChineseSimplified.isl"
#endif

[CustomMessages]
english.DesktopIconDesc=Create a desktop shortcut / 创建桌面快捷方式
english.LaunchAppDesc=Launch {#MyAppName} / 立即启动 {#MyAppName}
english.WelcomeHint=Ultra-slim Windows 11 real-time English video to Chinese floating subtitles & interactive HTML directory books.
#if FileExists(AddBackslash(CompilerPath) + "Languages\ChineseSimplified.isl") || FileExists(AddBackslash(SourcePath) + "ChineseSimplified.isl")
chinesesimplified.DesktopIconDesc=创建桌面快捷方式
chinesesimplified.LaunchAppDesc=立即启动 {#MyAppName}
chinesesimplified.WelcomeHint=轻量级 Windows 11 实时英文视频转中文悬浮字幕与交互目录书桌面端。
#endif

[Tasks]
Name: "desktopicon"; Description: "{cm:DesktopIconDesc}"; GroupDescription: "{cm:AdditionalIcons}"

[Files]
Source: "..\dist\ClipAtlasStudio\*"; DestDir: "{app}"; Flags: ignoreversion recursesubdirs createallsubdirs

[Icons]
Name: "{autoprograms}\{#MyAppName}"; Filename: "{app}\{#MyAppExeName}"; IconFilename: "{app}\{#MyAppExeName}"; WorkingDir: "{app}"
Name: "{autodesktop}\{#MyAppName}"; Filename: "{app}\{#MyAppExeName}"; IconFilename: "{app}\{#MyAppExeName}"; WorkingDir: "{app}"; Tasks: desktopicon

[Run]
Filename: "{app}\{#MyAppExeName}"; Description: "{cm:LaunchAppDesc}"; WorkingDir: "{app}"; Flags: nowait postinstall skipifsilent

[UninstallDelete]
Type: filesandordirs; Name: "{app}\_internal"
Type: filesandordirs; Name: "{app}\assets"
Type: filesandordirs; Name: "{app}\ui"
Type: dirifempty; Name: "{app}"

[Code]
function IsWebView2Installed(): Boolean;
var
  Ver: String;
  SubKey: String;
begin
  SubKey := 'SOFTWARE\Microsoft\EdgeUpdate\Clients\{F3017226-FE2A-4295-8BDF-00C3A9A7E4C5}';
  Result := False;
  if RegQueryStringValue(HKLM32, SubKey, 'pv', Ver) and (Ver <> '') and (Ver <> '0.0.0.0') then
  begin
    Result := True;
    Exit;
  end;
  if RegQueryStringValue(HKLM64, SubKey, 'pv', Ver) and (Ver <> '') and (Ver <> '0.0.0.0') then
  begin
    Result := True;
    Exit;
  end;
  if RegQueryStringValue(HKCU, SubKey, 'pv', Ver) and (Ver <> '') and (Ver <> '0.0.0.0') then
  begin
    Result := True;
    Exit;
  end;
end;

function InitializeSetup(): Boolean;
begin
  Result := True;
  if (not IsWebView2Installed()) and (not WizardSilent()) then
  begin
    if MsgBox(
      '未检测到 Microsoft Edge WebView2 运行时。Windows 11 通常已内置此组件；如启动失败，请从微软官网安装 Edge WebView2 Runtime。' + #13#10 + #13#10 +
      'Microsoft Edge WebView2 Runtime was not detected. Continue installation anyway?',
      mbConfirmation,
      MB_YESNO
    ) <> IDYES then
    begin
      Result := False;
    end;
  end;
end;

procedure CurUninstallStepChanged(CurUninstallStep: TUninstallStep);
var
  DataDir: String;
begin
  if (CurUninstallStep = usPostUninstall) and (not UninstallSilent()) then
  begin
    DataDir := ExpandConstant('{localappdata}\ClipAtlasStudio');
    if DirExists(DataDir) then
    begin
      if MsgBox(
        '是否同时删除 ClipAtlas Studio 的本地设置、术语表、模型缓存与按需 GPU 加速包？' + #13#10 +
        '(' + DataDir + ')' + #13#10 + #13#10 +
        'Also remove local settings, glossary, cached models, and optional CUDA runtime pack? (Exported HTML books in Documents are kept.)',
        mbConfirmation,
        MB_YESNO or MB_DEFBUTTON2
      ) = IDYES then
      begin
        DelTree(DataDir, True, True, True);
      end;
    end;
  end;
end;
