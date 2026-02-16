param(
    [string]$BaseUrl = "http://127.0.0.1:5000",
    [string]$Pin = "123456",
    [string]$DeviceUdn = ""
)

$session = New-Object Microsoft.PowerShell.Commands.WebRequestSession

Write-Host "== Login =="
try {
    Invoke-WebRequest `
        -Uri "$BaseUrl/login" `
        -Method Post `
        -Body @{ pin = $Pin } `
        -WebSession $session `
        -MaximumRedirection 0 `
        -ErrorAction Stop | Out-Null
} catch {
    # Flask usually returns redirect response, which can be raised here.
}

Write-Host "== Devices =="
$devices = Invoke-RestMethod -Uri "$BaseUrl/api/devices" -Method Get -WebSession $session
$devices | ConvertTo-Json -Depth 6

Write-Host "== Manual Discover =="
$discover = Invoke-RestMethod -Uri "$BaseUrl/api/discover" -Method Post -WebSession $session
$discover | ConvertTo-Json -Depth 6

if ($DeviceUdn) {
    Write-Host "== Stop Playback =="
    $body = @{ device_udn = $DeviceUdn } | ConvertTo-Json
    $stopResp = Invoke-RestMethod `
        -Uri "$BaseUrl/api/control/stop" `
        -Method Post `
        -WebSession $session `
        -ContentType "application/json" `
        -Body $body
    $stopResp | ConvertTo-Json -Depth 6
}

Write-Host "Smoke test finished."
