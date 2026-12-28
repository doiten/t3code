param([ValidateSet('verified','rolled-back','recovery-pending','retry')][string]$State)
$ErrorActionPreference='Stop'
$notice=@{
 'verified'='新版已经安装，后台、固定转发和远端 Orca 已验证。'
 'rolled-back'='更新验证未通过，已恢复旧版。当前升级包已暂停使用。'
 'recovery-pending'='更新恢复尚未完成。系统将继续检查，请查看本机维护日志。'
 'retry'='连续三次更新检查失败，请检查 GitHub 登录、网络及本机维护日志。'
}
$id=(Get-StartApps | Where-Object Name -Like 'PowerShell 7*'|Select-Object -First 1).AppID
$null=[Windows.Data.Xml.Dom.XmlDocument, Windows.Data.Xml.Dom.XmlDocument, ContentType=WindowsRuntime]
$manager=[Windows.UI.Notifications.ToastNotificationManager, Windows.UI.Notifications, ContentType=WindowsRuntime]
$xml=$manager::GetTemplateContent([Windows.UI.Notifications.ToastTemplateType]::ToastText02)
$text=$xml.GetElementsByTagName('text')
$text.Item(0).InnerText='T3 Code 自动更新'
$text.Item(1).InnerText=$notice[$State]
$toast=[Windows.UI.Notifications.ToastNotification, Windows.UI.Notifications, ContentType=WindowsRuntime]::new($xml)
$manager::CreateToastNotifier($id).Show($toast)
