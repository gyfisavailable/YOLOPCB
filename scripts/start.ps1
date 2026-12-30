$ErrorActionPreference = 'Stop'
$projectRoot = Split-Path -Parent $PSScriptRoot
$pythonPath = Join-Path $projectRoot 'runtime\kicad\bin\pythonw.exe'
if (!(Test-Path -LiteralPath $pythonPath)) { throw 'Project KiCad runtime is missing: runtime\kicad\bin\pythonw.exe' }
if (!(Test-Path -LiteralPath (Join-Path $projectRoot 'dist\index.html'))) { throw 'Build the interface first: npm install; npm run build' }
$env:PYTHONPATH = Join-Path $projectRoot 'runtime\python-deps'
$env:PYTHONIOENCODING = 'utf-8'
$nodeDir = Join-Path $projectRoot 'runtime\node'
if (Test-Path -LiteralPath (Join-Path $nodeDir 'node.exe')) {
    $env:Path = "$nodeDir;$(Join-Path $projectRoot 'runtime\cli');$env:Path"
    $webview = Join-Path $projectRoot 'runtime\webview2'
    if (!(Test-Path -LiteralPath (Join-Path $webview 'msedgewebview2.exe'))) { throw 'The portable WebView2 runtime is missing. Extract the complete ZIP.' }
    $env:WEBVIEW2_BROWSER_EXECUTABLE_FOLDER = $webview
    $env:WEBVIEW2_USER_DATA_FOLDER = Join-Path $projectRoot 'workspace\webview'
    # Fixed Version renderer AppContainers need inherited read/execute access.
    foreach ($sid in @('S-1-15-2-1','S-1-15-2-2')) {
        $entry = (Get-Acl -LiteralPath $webview).GetAccessRules($true,$true,[System.Security.Principal.SecurityIdentifier]) |
            Where-Object { $_.IdentityReference.Value -eq $sid -and $_.AccessControlType -eq 'Allow' -and
                ($_.FileSystemRights -band 131241) -eq 131241 -and ($_.InheritanceFlags -band 3) -eq 3 }
        if (!$entry) {
            & icacls.exe $webview /grant ("*" + $sid + ':(OI)(CI)(RX)') | Out-Null
            if ($LASTEXITCODE -ne 0) { throw 'Extract YOLOPCB to a writable local NTFS folder and launch again.' }
        }
    }
}
Start-Process -FilePath $pythonPath -ArgumentList ('"' + (Join-Path $projectRoot 'desktop\app.py') + '"') -WorkingDirectory $projectRoot
