@echo off
title Build markets.db - Historical Market Data
echo.
echo  ============================================
echo   BUILD MARKETS.DB
echo   Downloads up to ~50 years of daily history
echo   for gold, silver and major stocks (Stooq)
echo  ============================================
echo.
cd /d "%~dp0"
python build_markets_db.py %*
echo.
echo  Finished. Restart the Ark server to use the new data.
pause
