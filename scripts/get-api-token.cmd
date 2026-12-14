@echo off
rem Save Print Pantry's API token to %USERPROFILE%\.print-pantry-token, where
rem tools\pantry_mcp.py (the Claude connection) and other scripts read it.
rem The token lives on the NAS (src/.pp_api_token) and works only from the home
rem network. It is never printed here.
rem   scripts\get-api-token.cmd        fetch the current token
rem   scripts\get-api-token.cmd new    make a new one (the old one stops working)
setlocal
call "%~dp0_config.cmd" nodocker || exit /b 1
set "OUT=%USERPROFILE%\.print-pantry-token"
scp -q "%~dp0..\deploy\truenas.sh" %PP_SSH_HOST%:printpantry-truenas.sh || exit /b 1
ssh %PP_SSH_HOST% "sed -i 's/\r$//' ~/printpantry-truenas.sh && PP_NAS_ROOT=%PP_NAS_ROOT% bash ~/printpantry-truenas.sh apitoken %1" > "%OUT%.tmp" || (del "%OUT%.tmp" & exit /b 1)
move /y "%OUT%.tmp" "%OUT%" >nul
icacls "%OUT%" /inheritance:r /grant:r "%USERNAME%:F" >nul
echo Saved the API token to %OUT%
