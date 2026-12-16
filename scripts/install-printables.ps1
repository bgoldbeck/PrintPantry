# Install the one-shot Printables helper for this Windows user. Requires uv and Edge.
param([switch]$Remove)
$ErrorActionPreference = 'Stop'
$root = Join-Path $env:LOCALAPPDATA 'PrintPantry\Printables'
$protocol = 'HKCU:\Software\Classes\pantryimport'
$python = Join-Path $root 'env\Scripts\pythonw.exe'
$script = Join-Path $root 'printables_helper.py'
$command = '"{0}" -I "{1}" "%1"' -f $python, $script
if (Test-Path -LiteralPath $protocol) {
    $current = (Get-Item -LiteralPath "$protocol\shell\open\command").GetValue('')
    if ($current -ne $command) { throw 'Another application owns the pantryimport protocol.' }
    if ($Remove) { Remove-Item -LiteralPath $protocol -Recurse; return }
}
if ($Remove) { return }
if (!(Test-Path -LiteralPath $python)) {
    uv venv --python 3.14 "$root\env"
    if ($LASTEXITCODE) { throw 'Could not create the helper environment.' }
}
uv pip install --python "$root\env\Scripts\python.exe" 'playwright==1.66.0'
if ($LASTEXITCODE) { throw 'Could not install Playwright.' }
Copy-Item -LiteralPath "$PSScriptRoot\printables_helper.py" -Destination $script
New-Item -Path "$protocol\shell\open\command" -Force | Out-Null
Set-Item -LiteralPath $protocol -Value 'URL:Print Pantry Printables import'
New-ItemProperty -LiteralPath $protocol -Name 'URL Protocol' -Value '' -PropertyType String -Force | Out-Null
Set-Item -LiteralPath "$protocol\shell\open\command" -Value $command
Write-Output 'Installed Print Pantry Printables helper for this user.'
