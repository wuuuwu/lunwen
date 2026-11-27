# ruff: noqa: F821

from PyInstaller.utils.hooks import collect_data_files, collect_submodules

datas = collect_data_files("paper_reviewer")
datas += [
    ("migrations", "migrations"),
    ("alembic.ini", "."),
    (
        "configs/rubrics/course_paper_v1.yaml",
        "paper_reviewer/resources/configs",
    ),
    (
        "configs/rubrics/ai_intro_course_v1.yaml",
        "paper_reviewer/resources/configs",
    ),
    (
        "configs/review_profiles/course_paper_reviewers_v1.yaml",
        "paper_reviewer/resources/configs",
    ),
]
hiddenimports = collect_submodules("keyring.backends")
hiddenimports += collect_submodules(
    "aiosqlite",
    filter=lambda name: not name.startswith("aiosqlite.tests"),
)
hiddenimports += collect_submodules("ddgs")
# The source-reader self-test and the GUI load python-docx lazily. Preserve
# its package submodules in the frozen course build without collecting the
# unrelated lxml dependency tree wholesale.
hiddenimports += collect_submodules("docx")
# keyring selects the Windows backend dynamically, and pywin32-ctypes redirects
# its implementation modules at runtime. Keep these imports explicit so a
# portable build cannot silently fall back to an unavailable backend.
hiddenimports += [
    "sqlalchemy.dialects.sqlite.aiosqlite",
    "win32ctypes.pywin32.pywintypes",
    "win32ctypes.pywin32.win32cred",
]
hiddenimports += collect_submodules("win32ctypes.core.ctypes")
hiddenimports = sorted(set(hiddenimports))

a = Analysis(
    ["src/paper_reviewer/gui/app.py"],
    pathex=["src"],
    binaries=[],
    datas=datas,
    hiddenimports=hiddenimports,
    hookspath=[],
    hooksconfig={},
    runtime_hooks=[],
    excludes=[],
    noarchive=False,
    optimize=0,
)
# Qt 6.11 on Windows links against the operating system's ICU shim.  Some
# development environments put an unrelated Poppler ICU build on PATH, which
# PyInstaller can otherwise mistake for Qt's dependency.  Shipping that DLL
# makes QtCore fail with ERROR_PROC_NOT_FOUND before the application starts.
_foreign_icu_dlls = {"icuuc.dll", "icudt78.dll"}
a.binaries = [
    binary
    for binary in a.binaries
    if binary[0].replace("\\", "/").rsplit("/", 1)[-1].casefold()
    not in _foreign_icu_dlls
]
pyz = PYZ(a.pure)

exe = EXE(
    pyz,
    a.scripts,
    [],
    exclude_binaries=True,
    name="CoursePaperReviewer",
    debug=False,
    bootloader_ignore_signals=False,
    strip=False,
    upx=True,
    console=False,
    disable_windowed_traceback=False,
    argv_emulation=False,
    target_arch=None,
    codesign_identity=None,
    entitlements_file=None,
)

coll = COLLECT(
    exe,
    a.binaries,
    a.datas,
    strip=False,
    upx=True,
    upx_exclude=[],
    name="CoursePaperReviewer",
)
