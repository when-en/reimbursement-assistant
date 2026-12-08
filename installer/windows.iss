[Setup]
AppId={{5371BD48-21A1-484D-9BB3-4A5FC33D4F78}
AppName=报销助手
AppVersion={#AppVersion}
VersionInfoVersion={#AppVersion}
AppPublisher=报销助手
UninstallDisplayName=报销助手
UninstallDisplayIcon={app}\报销助手.exe
DefaultDirName={localappdata}\Programs\报销助手
DefaultGroupName=报销助手
DisableProgramGroupPage=yes
PrivilegesRequired=lowest
ArchitecturesAllowed=x64compatible
ArchitecturesInstallIn64BitMode=x64compatible
MinVersion=10.0.19041
WizardStyle=modern
SetupIconFile={#AppIcon}
OutputDir={#ReleaseDir}
OutputBaseFilename={#OutputBaseName}
Compression=lzma2
SolidCompression=yes

[Languages]
Name: "zh"; MessagesFile: "{#ChineseLanguage}"

[Tasks]
Name: "desktopicon"; Description: "创建桌面快捷方式"

[Files]
Source: "{#BundleDir}\*"; DestDir: "{app}"; Flags: ignoreversion recursesubdirs createallsubdirs

[Icons]
Name: "{group}\报销助手"; Filename: "{app}\报销助手.exe"; AppUserModelID: "ReimbursementAssistant.App"
Name: "{autodesktop}\报销助手"; Filename: "{app}\报销助手.exe"; AppUserModelID: "ReimbursementAssistant.App"; Tasks: desktopicon

[Run]
Filename: "{app}\报销助手.exe"; Description: "打开报销助手"; Flags: nowait postinstall skipifsilent
