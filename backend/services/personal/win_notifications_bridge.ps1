param(
    [Parameter(Mandatory = $true)]
    [ValidateSet('status', 'request_access', 'list', 'dismiss', 'send_test')]
    [string]$Action,
    [uint32]$NotificationId = 0,
    [string]$Title = '',
    [string]$Body = ''
)

$ErrorActionPreference = 'Stop'
[Console]::OutputEncoding = [System.Text.UTF8Encoding]::new($false)

function Emit-Json($obj) {
    $obj | ConvertTo-Json -Depth 6 -Compress
}

function Get-AsTaskMethod {
    param([string]$InterfaceName = 'IAsyncOperation`1')
    $methods = [System.WindowsRuntimeSystemExtensions].GetMethods() | Where-Object {
        $_.Name -eq 'AsTask' -and $_.GetParameters().Count -eq 1 -and $_.GetParameters()[0].ParameterType.Name -eq $InterfaceName
    }
    return $methods[0]
}

try {
    Add-Type -AssemblyName System.Runtime.WindowsRuntime
    [Windows.UI.Notifications.Management.UserNotificationListener, Windows.UI.Notifications, ContentType = WindowsRuntime] | Out-Null
    [Windows.UI.Notifications.Management.UserNotificationListenerAccessStatus, Windows.UI.Notifications, ContentType = WindowsRuntime] | Out-Null
    [Windows.UI.Notifications.NotificationKinds, Windows.UI.Notifications, ContentType = WindowsRuntime] | Out-Null
    [Windows.UI.Notifications.KnownNotificationBindings, Windows.UI.Notifications, ContentType = WindowsRuntime] | Out-Null
}
catch {
    Emit-Json @{
        supported = $false
        access_status = 'unsupported'
        os_version = [Environment]::OSVersion.VersionString
        error = "WinRT UserNotificationListener API is unavailable: $($_.Exception.Message)"
        notifications = @()
    }
    exit 0
}

try {
    $listener = [Windows.UI.Notifications.Management.UserNotificationListener]::Current
    $osVersion = [Environment]::OSVersion.VersionString

    if ($Action -eq 'status') {
        $st = $listener.GetAccessStatus().ToString()
        Emit-Json @{
            supported = $true
            access_status = $st
            os_version = $osVersion
            error = ''
        }
        exit 0
    }

    if ($Action -eq 'request_access') {
        $asTask = Get-AsTaskMethod
        $op = $listener.RequestAccessAsync()
        $task = $asTask.MakeGenericMethod([Windows.UI.Notifications.Management.UserNotificationListenerAccessStatus]).Invoke($null, @($op))
        $res = $task.GetAwaiter().GetResult().ToString()
        Emit-Json @{
            supported = $true
            access_status = $res
            os_version = $osVersion
            error = ''
        }
        exit 0
    }

    if ($Action -eq 'dismiss') {
        $st = $listener.GetAccessStatus().ToString()
        if ($st -ne 'Allowed') {
            Emit-Json @{
                ok = $false
                supported = $true
                access_status = $st
                dismissed_id = $NotificationId
                error = "Notification access is $st."
            }
            exit 0
        }
        $listener.RemoveNotification($NotificationId)
        Emit-Json @{
            ok = $true
            supported = $true
            access_status = $st
            dismissed_id = $NotificationId
            error = ''
        }
        exit 0
    }

    if ($Action -eq 'send_test') {
        [Windows.UI.Notifications.ToastNotificationManager, Windows.UI.Notifications, ContentType = WindowsRuntime] | Out-Null
        [Windows.Data.Xml.Dom.XmlDocument, Windows.Data.Xml.Dom.XmlDocument, ContentType = WindowsRuntime] | Out-Null
        $safeTitle = [System.Security.SecurityElement]::Escape($(if ($Title) { $Title } else { 'MARDA Live Test Alert' }))
        $safeBody = [System.Security.SecurityElement]::Escape($(if ($Body) { $Body } else { 'Windows notification bridge test message.' }))
        $xml = New-Object Windows.Data.Xml.Dom.XmlDocument
        $xml.LoadXml("<toast><visual><binding template='ToastGeneric'><text>$safeTitle</text><text>$safeBody</text></binding></visual></toast>")
        $toast = [Windows.UI.Notifications.ToastNotification]::new($xml)
        $appId = '{1AC14E77-02E7-4E5D-B744-2EB1AE5198B7}\WindowsPowerShell\v1.0\powershell.exe'
        [Windows.UI.Notifications.ToastNotificationManager]::CreateToastNotifier($appId).Show($toast)
        Emit-Json @{
            ok = $true
            supported = $true
            app_id = $appId
            title = $safeTitle
            error = ''
        }
        exit 0
    }

    # Default: list notifications via WinRT GetNotificationsAsync(Toast)
    $st = $listener.GetAccessStatus().ToString()
    if ($st -ne 'Allowed') {
        Emit-Json @{
            supported = $true
            access_status = $st
            os_version = $osVersion
            notifications = @()
            error = "Notification access status is '$st'."
        }
        exit 0
    }

    $asTask = Get-AsTaskMethod
    $op = $listener.GetNotificationsAsync([Windows.UI.Notifications.NotificationKinds]::Toast)
    $task = $asTask.MakeGenericMethod([System.Collections.Generic.IReadOnlyList[Windows.UI.Notifications.UserNotification]]).Invoke($null, @($op))
    $rawList = @($task.GetAwaiter().GetResult())
    $items = @()
    foreach ($n in $rawList) {
        $appName = ''
        $appId = ''
        try {
            if ($n.AppInfo -ne $null) {
                $appId = [string]$n.AppInfo.AppUserModelId
                if ($n.AppInfo.DisplayInfo -ne $null) {
                    $appName = [string]$n.AppInfo.DisplayInfo.DisplayName
                }
            }
        } catch {}

        $titleText = ''
        $bodyText = ''
        try {
            $binding = $n.Notification.Visual.GetBinding([Windows.UI.Notifications.KnownNotificationBindings]::ToastGeneric)
            if ($binding -ne $null) {
                $elems = @($binding.GetTextElements() | ForEach-Object { [string]$_.Text })
                if ($elems.Count -ge 1) { $titleText = $elems[0] }
                if ($elems.Count -ge 2) { $bodyText = ($elems[1..($elems.Count - 1)] -join "`n").Trim() }
            }
        } catch {}

        if (-not $titleText -and -not $bodyText) { continue }
        $items += @{
            native_id = [string]$n.Id
            app_id = $appId
            app_name = $(if ($appName) { $appName } elseif ($appId) { $appId } else { 'Windows' })
            received_at = $n.CreationTime.ToUniversalTime().ToString('o')
            title = $titleText
            body = $bodyText
            metadata = @{
                native_id = [string]$n.Id
                aumid = $appId
            }
        }
    }

    Emit-Json @{
        supported = $true
        access_status = $st
        os_version = $osVersion
        notifications = $items
        error = ''
    }
}
catch {
    Emit-Json @{
        supported = $true
        access_status = 'error'
        os_version = [Environment]::OSVersion.VersionString
        notifications = @()
        error = $_.Exception.Message
    }
}
