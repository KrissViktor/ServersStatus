#Requires -Version 5.1
param([string]$ConfigPath = "$env:ProgramData\ServersStatus\config.json")

$ErrorActionPreference = 'Stop'
if (-not [Environment]::UserInteractive -or (Get-Process -Id $PID).SessionId -eq 0) {
    throw 'Run this helper in the interactive desktop session. / Запустите помощник в интерактивном сеансе.'
}
Add-Type -AssemblyName System.Windows.Forms,System.Drawing
[Net.ServicePointManager]::SecurityProtocol = [Net.SecurityProtocolType]::Tls12

function Get-ServerScreenshots {
    $screens = [Windows.Forms.Screen]::AllScreens
    if ($screens.Count -lt 1 -or $screens.Count -gt 16) { throw 'Unsupported screen count' }
    #$notices = [Collections.Generic.List[Windows.Forms.Form]]::new()
    #try {
    #   # Visible notice, shown on every monitor before and during capture.
    #   foreach ($screen in $screens) {
    #       $notice = [Windows.Forms.Form]::new()
    #       $notices.Add($notice)
    #       $notice.Text = 'Server Pulse'
    #       $notice.Size = [Drawing.Size]::new(380,100)
    #       $notice.StartPosition = 'Manual'
    #       $notice.Location = [Drawing.Point]::new(($screen.Bounds.Left+12),($screen.Bounds.Top+12))
    #       $notice.TopMost = $true
    #       $notice.ShowInTaskbar = $false
    #       $label = [Windows.Forms.Label]::new()
    #       $label.Text = 'Администратор запрашивает снимок экрана.' + [Environment]::NewLine + 'Administrator is capturing this screen.'
    #       $label.Dock = 'Fill'
    #       $label.TextAlign = 'MiddleCenter'
    #       $notice.Controls.Add($label)
    #       $notice.Show()
    #       $notice.Refresh()
    #   }
        [Windows.Forms.Application]::DoEvents()
        Start-Sleep -Milliseconds 900
        $images = [Collections.Generic.List[string]]::new()
        foreach ($screen in $screens) {
            $bounds = $screen.Bounds
            $bitmap = [Drawing.Bitmap]::new($bounds.Width,$bounds.Height)
            try {
                $graphics = [Drawing.Graphics]::FromImage($bitmap)
                try {
                    $graphics.CopyFromScreen($bounds.Location,[Drawing.Point]::Empty,$bounds.Size)
                } finally { $graphics.Dispose() }
                $scale = [Math]::Min(1.0,1200.0/[Math]::Max($bitmap.Width,$bitmap.Height))
                $size = [Drawing.Size]::new([Math]::Max(1,[int]($bitmap.Width*$scale)),[Math]::Max(1,[int]($bitmap.Height*$scale)))
                $preview = [Drawing.Bitmap]::new($bitmap,$size)
                try {
                    $buffer = [IO.MemoryStream]::new()
                    try {
                        $preview.Save($buffer,[Drawing.Imaging.ImageFormat]::Jpeg)
                        if ($buffer.Length -gt 512KB) { throw 'Screenshot exceeds upload limit' }
                        $images.Add([Convert]::ToBase64String($buffer.ToArray()))
                    } finally { $buffer.Dispose() }
                } finally { $preview.Dispose() }
            } finally { $bitmap.Dispose() }
        }
        return ,$images.ToArray()
    } finally {
        foreach ($notice in $notices) { $notice.Dispose() }
    }
}

while ($true) {
    try {
        $config = Get-Content -LiteralPath $ConfigPath -Raw -Encoding UTF8 | ConvertFrom-Json
        $origin = [uri]$config.server_url
        if ($origin.Scheme -ne 'https' -or -not $config.token -or -not $config.agent_id) {
            throw 'Screenshot helper requires HTTPS and valid agent credentials'
        }
        $agentId = [uri]::EscapeDataString([string]$config.agent_id)
        $url = $origin.AbsoluteUri.TrimEnd('/') + '/api/screenshots/' + $agentId
        $headers = @{ Authorization = 'Bearer ' + $config.token }
        $claim = Invoke-RestMethod -Uri "$url/claim" -Headers $headers -Method Post -TimeoutSec 10 -MaximumRedirection 0
        if ($claim.job -match '^[0-9a-f]{32}$') {
            try { $images = Get-ServerScreenshots } catch { $images = @() }
            $upload = @{
                Uri = "$url/$($claim.job)/result"
                Headers = $headers
                Method = 'Post'
                TimeoutSec = 25
                MaximumRedirection = 0
                ContentType = 'application/json'
                Body = ConvertTo-Json -InputObject $images -Compress
            }
            Invoke-RestMethod @upload | Out-Null
        }
    } catch {
        Write-Warning 'Screenshot service unavailable. / Служба снимков недоступна.'
    }
    Start-Sleep -Seconds 10
}
