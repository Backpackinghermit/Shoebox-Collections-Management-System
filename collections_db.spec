# -*- mode: python ; coding: utf-8 -*-
"""PyInstaller spec for building CollectionsDatabase (--onedir) on Linux, Windows, or macOS.

Build command (from repository root):
    pyinstaller collections_db.spec --clean --noconfirm
Output folder:
    dist/CollectionsDatabase/
"""

from PyInstaller.utils.hooks import collect_submodules

hidden_imports = [
    "uvicorn.logging",
    "uvicorn.loops",
    "uvicorn.loops.auto",
    "uvicorn.protocols",
    "uvicorn.protocols.http",
    "uvicorn.protocols.http.auto",
    "uvicorn.protocols.websockets",
    "uvicorn.protocols.websockets.auto",
    "uvicorn.lifespan",
    "uvicorn.lifespan.on",
    "sqlalchemy.dialects.sqlite",
    "argon2",
    "multipart",
    "openpyxl",
    "PIL",
    "cryptography",
] + collect_submodules("app") + collect_submodules("pystray")

datas = [
    ("app/templates", "app/templates"),
    ("app/static", "app/static"),
    ("migrations", "migrations"),
    ("alembic.ini", "."),
]

a = Analysis(
    ["run.py"],
    pathex=["."],
    binaries=[],
    datas=datas,
    hiddenimports=hidden_imports,
    hookspath=[],
    hooksconfig={},
    runtime_hooks=[],
    excludes=["pytest", "httpx"],
    noarchive=False,
)

pyz = PYZ(a.pure)

exe = EXE(
    pyz,
    a.scripts,
    [],
    exclude_binaries=True,
    name="Shoebox",
    icon="app/static/img/shoebox.ico",
    debug=False,
    bootloader_ignore_signals=False,
    strip=False,
    upx=False,
    console=False,
)

coll = COLLECT(
    exe,
    a.binaries,
    a.datas,
    strip=False,
    upx=False,
    name="Shoebox",
)
