#!/usr/bin/env bash
set -euo pipefail

if [ "$#" -lt 2 ]; then
  echo "Usage: $0 <Runner.app path> <output .ipa path>" >&2
  exit 1
fi

APP_SRC="$(cd "$(dirname "$1")" && pwd)/$(basename "$1")"
OUT_DIR="$(mkdir -p "$(dirname "$2")" && cd "$(dirname "$2")" && pwd)"
IPA_OUT="$OUT_DIR/$(basename "$2")"

if [ ! -d "$APP_SRC" ]; then
  echo "Runner.app directory not found: $APP_SRC" >&2
  exit 1
fi

STAGE_ROOT="$(mktemp -d -t langbai-ipa-stage.XXXXXX)"
cleanup() {
  rm -rf "$STAGE_ROOT"
}
trap cleanup EXIT

mkdir -p "$STAGE_ROOT/Payload"
cp -R "$APP_SRC" "$STAGE_ROOT/Payload/Runner.app"
APP_DIR="$STAGE_ROOT/Payload/Runner.app"

# 1. Strip unused CPython test/desktop modules and test-only C extension frameworks,
#    then pack pure-Python stdlib and yt_dlp into zipimport archives so TrollStore /
#    iOS signers only unpack ~400 files instead of 4,300+ tiny files.
python3 - "$APP_DIR" <<'PY'
from __future__ import annotations

import shutil
import sys
import zipfile
from pathlib import Path

app_dir = Path(sys.argv[1])
py_lib = app_dir / "python" / "lib" / "python3.14"
frameworks_dir = app_dir / "Frameworks"
app_packages = app_dir / "app_packages"

UNUSED_STDLIB = (
    "test",
    "idlelib",
    "tkinter",
    "turtledemo",
    "venv",
    "ensurepip",
    "pydoc_data",
    "_pyrepl",
    "unittest",
    "lib2to3",
    "curses",
    "dbm",
    "turtle.py",
    "pydoc.py",
    "doctest.py",
    "pdb.py",
)

UNUSED_FRAMEWORKS = (
    "_ctypes_test",
    "_testbuffer",
    "_testcapi",
    "_testclinic",
    "_testclinic_limited",
    "_testimportmultiple",
    "_testinternalcapi",
    "_testlimitedcapi",
    "_testmultiphase",
    "_testsinglephase",
    "_xxtestfuzz",
    "xxlimited",
    "xxlimited_35",
    "xxsubtype",
    "_remote_debugging",
    "_lsprof",
    "_dbm",
    "termios",
)

if py_lib.is_dir():
    for name in UNUSED_STDLIB:
        target = py_lib / name
        if target.is_dir():
            shutil.rmtree(target)
        elif target.is_file():
            target.unlink()
    for cfg in py_lib.glob("config-3.14-*"):
        if cfg.is_dir():
            shutil.rmtree(cfg)
    for bad in py_lib.rglob("__pycache__"):
        if bad.is_dir():
            shutil.rmtree(bad)
    for bat in py_lib.rglob("*.bat"):
        bat.unlink(missing_ok=True)

    # Remove unused CPython test/debug frameworks and matching .fwork stubs.
    dynload = py_lib / "lib-dynload"
    for fw_name in UNUSED_FRAMEWORKS:
        fw_path = frameworks_dir / f"{fw_name}.framework"
        if fw_path.is_dir():
            shutil.rmtree(fw_path)
        if dynload.is_dir():
            for stub in dynload.glob(f"{fw_name}.*.fwork"):
                stub.unlink(missing_ok=True)

    # Pack pure-Python stdlib into python314.zip while keeping os.py, JSON
    # sysconfig metadata, site-packages, and lib-dynload/*.fwork unpacked.
    stdlib_zip = py_lib.parent / "python314.zip"
    packed_files: list[Path] = []
    with zipfile.ZipFile(stdlib_zip, "w", compression=zipfile.ZIP_DEFLATED, compresslevel=6) as zf:
        for file_path in sorted(py_lib.rglob("*")):
            if not file_path.is_file():
                continue
            rel = file_path.relative_to(py_lib)
            top = rel.parts[0]
            if top in {"lib-dynload", "site-packages"}:
                continue
            if rel.as_posix() == "os.py" or file_path.suffix == ".json":
                continue
            if file_path.suffix != ".py":
                continue
            zf.write(file_path, rel.as_posix())
            packed_files.append(file_path)

    for file_path in packed_files:
        file_path.unlink()
    # Prune now-empty directories inside py_lib (keep lib-dynload and site-packages).
    for dir_path in sorted(py_lib.rglob("*"), reverse=True):
        if dir_path.is_dir() and dir_path.name not in {"lib-dynload", "site-packages"}:
            try:
                dir_path.rmdir()
            except OSError:
                pass
    print(f"Packed {len(packed_files)} stdlib .py files into {stdlib_zip.name}")

if app_packages.is_dir():
    for junk in ("share", "bin"):
        target = app_packages / junk
        if target.is_dir():
            shutil.rmtree(target)
    for dist_info in app_packages.glob("*.dist-info"):
        if dist_info.is_dir():
            shutil.rmtree(dist_info)
    for bad in app_packages.rglob("__pycache__"):
        if bad.is_dir():
            shutil.rmtree(bad)

    yt_dlp_dir = app_packages / "yt_dlp"
    if yt_dlp_dir.is_dir():
        yt_zip = app_packages / "yt_dlp.zip"
        count = 0
        with zipfile.ZipFile(yt_zip, "w", compression=zipfile.ZIP_DEFLATED, compresslevel=6) as zf:
            for file_path in sorted(yt_dlp_dir.rglob("*")):
                if not file_path.is_file():
                    continue
                rel = file_path.relative_to(app_packages)
                zf.write(file_path, rel.as_posix())
                count += 1
        shutil.rmtree(yt_dlp_dir)
        (app_packages / "yt_dlp.pth").write_text("yt_dlp.zip\n", encoding="utf-8")
        print(f"Packed {count} yt_dlp files into {yt_zip.name}")
PY

# 2. Clean Finder / AppleDouble metadata and stale signatures.
find "$APP_DIR" -name ".DS_Store" -delete
find "$APP_DIR" -name "._*" -delete
find "$APP_DIR" -type d -name "_CodeSignature" -prune -exec rm -rf {} +

# 3. Thin any FAT/universal Mach-O binaries (including single-slice FAT wrappers)
#    to pure thin arm64 for maximum TrollStore / ldid / CoreTrust compatibility.
python3 - "$APP_DIR" <<'PY'
from __future__ import annotations

import os
import struct
import subprocess
import sys
from pathlib import Path

app_dir = Path(sys.argv[1])
thinned = 0
for path in sorted(app_dir.rglob("*")):
    if not path.is_file() or path.is_symlink():
        continue
    if path.stat().st_size < 32:
        continue
    with path.open("rb") as fh:
        magic = struct.unpack("<I", fh.read(4))[0]
    if magic in (0xBEBAFECA, 0xCAFEBABE):
        tmp = path.with_suffix(path.suffix + ".arm64")
        subprocess.run(
            ["lipo", "-thin", "arm64", str(path), "-output", str(tmp)],
            check=True,
        )
        mode = path.stat().st_mode
        tmp.replace(path)
        os.chmod(path, mode)
        thinned += 1
        print(f"Thinned FAT binary to arm64: {path.relative_to(app_dir)}")
print(f"Total FAT binaries thinned: {thinned}")
PY

# 4. Uniformly ad-hoc sign all nested dylibs & frameworks inside-out, then Runner.app,
#    so every Mach-O binary carries a valid LC_CODE_SIGNATURE + DER entitlements.
if [ -d "$APP_DIR/Frameworks" ]; then
  while IFS= read -r -d '' dylib; do
    codesign --force --sign - --timestamp=none "$dylib"
  done < <(find "$APP_DIR/Frameworks" -maxdepth 1 -type f -name "*.dylib" -print0)

  while IFS= read -r -d '' fw; do
    codesign --force --sign - --timestamp=none "$fw"
  done < <(find "$APP_DIR/Frameworks" -maxdepth 1 -type d -name "*.framework" -print0)
fi

codesign --force --sign - --timestamp=none --generate-entitlement-der "$APP_DIR"
codesign --verify --deep --strict --verbose=2 "$APP_DIR"

# 5. Create a standard ZIP IPA (avoid ditto's flags=0x8 streaming data descriptors).
rm -f "$IPA_OUT"
(
  cd "$STAGE_ROOT"
  zip -r -y -q "$IPA_OUT" Payload
)
echo "Packaged TrollStore-compatible iOS IPA: $IPA_OUT"
