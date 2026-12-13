@echo off


python -m nuitka gui.py ^
  --onefile ^
  --include-data-dir=static=static ^
  --include-package=uvicorn ^
  --include-package=anyio ^
  --include-package=h11 ^
  --include-package=h2 ^
  --include-package=hpack ^
  --include-package=clr_loader ^
  --include-package=pythonnet ^
  --include-package-data=webview ^
  --include-package-data=certifi ^
  --nofollow-import-to=webview.platforms.android,webview.platforms.cocoa,webview.platforms.gtk,webview.platforms.qt ^
  --windows-console-mode=force ^
  --output-dir=dist ^
  --output-filename=CatAI.exe ^
  --company-name=".le_cat. (Discord)" ^
  --product-name=CatAI ^
  --file-version=1.0.0.0 ^
  --windows-icon-from-ico=catai.ico

if errorlevel 1 (
  echo Build failed.
) else (
  echo Build finished: dist\CatAI.exe
)
pause