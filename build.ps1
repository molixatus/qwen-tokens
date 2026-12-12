# Builds dist\QwenTokens.exe (a single file, no console window).
$ErrorActionPreference = 'Stop'
Set-Location $PSScriptRoot

python -m pip install --quiet --upgrade pyinstaller -r requirements.txt
python assets\make_icon.py
python -m PyInstaller --noconfirm --clean --onefile --noconsole `
    --name QwenTokens --icon assets\icon.ico qwen_tokens.py

Write-Host "Built $PSScriptRoot\dist\QwenTokens.exe"
