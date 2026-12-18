@echo off
setlocal
cd /d "%~dp0\..\..\.."
call "C:\BuildTools\2022\VC\Auxiliary\Build\vcvars64.bat" >nul
if errorlevel 1 exit /b 1
set "DST=build\lookup-audit"
if not exist "%DST%" mkdir "%DST%"
set "DIAG=results\compare\lookup-audit"
set "OBJ=build\engine-release\src\duckdb\CMakeFiles\pgm_duckdb_bench.dir"
set "PROBE=seek_probe"
if "%~1"=="build-seek" set "PROBE=build_seek_probe"
call build\duckdb-tools\clang-cl.cmd /nologo -TP /DWIN32 /D_WINDOWS /GR /EHsc /O2 /Ob2 /DNDEBUG -std:c++17 -MD /Isrc /Ithird_party\PGM-index\include /Ithird_party\SOSD\competitors\stx-btree-0.9\include /Fo%DST%\%PROBE%.obj -c -- %DIAG%\%PROBE%.cpp
if errorlevel 1 exit /b 1
link /nologo /subsystem:console /INCREMENTAL:NO /out:%DST%\%PROBE%.exe %DST%\%PROBE%.obj %OBJ%\__\dataset.cpp.obj build\duckdb-tools\pgm-builtins.lib kernel32.lib user32.lib advapi32.lib
exit /b %errorlevel%
