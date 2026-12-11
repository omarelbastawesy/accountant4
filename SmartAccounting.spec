# -*- mode: python ; coding: utf-8 -*-
datas = [('templates', 'templates'), ('static', 'static'), ('assets', 'assets')]
hiddenimports = ['flask', 'openpyxl', 'sqlite3']

a = Analysis(['app.py'], pathex=[], binaries=[], datas=datas, hiddenimports=hiddenimports,
             hookspath=[], hooksconfig={}, runtime_hooks=[], excludes=['tkinter'], noarchive=False)
pyz = PYZ(a.pure)
exe = EXE(pyz, a.scripts, a.binaries, a.datas, [], name='SmartAccounting', debug=False,
          bootloader_ignore_signals=False, strip=False, upx=False, runtime_tmpdir=None,
          console=False, disable_windowed_traceback=False, icon='assets/icon.ico')
