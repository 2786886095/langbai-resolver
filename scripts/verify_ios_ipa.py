from __future__ import annotations

import argparse
import plistlib
import struct
import zipfile
from pathlib import Path


def verify_ipa(ipa_path: Path, *, max_entries: int = 800) -> dict[str, object]:
    if not ipa_path.is_file():
        raise FileNotFoundError(f"IPA not found: {ipa_path}")

    with zipfile.ZipFile(ipa_path) as archive:
        infos = archive.infolist()
        names = set(archive.namelist())
        if len(infos) > max_entries:
            raise ValueError(
                f"IPA contains {len(infos)} entries (limit {max_entries}); "
                "ensure Python stdlib and yt_dlp are packed cleanly."
            )

        streaming_entries = [zi.filename for zi in infos if zi.flag_bits & 0x8]
        if streaming_entries:
            raise ValueError(
                f"IPA contains streaming ZIP data-descriptor entries (flags=0x8), "
                f"e.g. {streaming_entries[0]}; package with standard zip instead of ditto."
            )

        macosx_entries = [n for n in names if "__MACOSX" in n or "/._" in n]
        if macosx_entries:
            raise ValueError(f"IPA contains AppleDouble metadata: {macosx_entries[0]}")

        required = (
            "Payload/Runner.app/Info.plist",
            "Payload/Runner.app/Runner",
            "Payload/Runner.app/app/resolver_bridge.py",
            "Payload/Runner.app/python/lib/python314.zip",
            "Payload/Runner.app/python/lib/python3.14/os.py",
            "Payload/Runner.app/app_packages/yt_dlp.zip",
            "Payload/Runner.app/app_packages/yt_dlp.pth",
            "Payload/Runner.app/app_packages/certifi/cacert.pem",
        )
        missing = [item for item in required if item not in names]
        if missing:
            raise ValueError(f"IPA is missing required entries: {', '.join(missing)}")

        info_plist = plistlib.loads(archive.read("Payload/Runner.app/Info.plist"))
        if info_plist.get("CFBundleExecutable") != "Runner":
            raise ValueError("Invalid CFBundleExecutable in Info.plist")

        fat_binaries: list[str] = []
        unsigned_binaries: list[str] = []
        macho_count = 0

        for zi in infos:
            if zi.is_dir() or zi.file_size < 32:
                continue
            data = archive.read(zi.filename)
            magic = struct.unpack_from("<I", data, 0)[0]
            if magic in (0xBEBAFECA, 0xCAFEBABE):
                fat_binaries.append(zi.filename)
                continue
            if magic != 0xFEEDFACF:
                continue
            macho_count += 1
            ncmds = struct.unpack_from("<I", data, 16)[0]
            offset = 32
            has_code_signature = False
            for _ in range(ncmds):
                if offset + 8 > len(data):
                    break
                cmd, cmdsize = struct.unpack_from("<II", data, offset)
                if cmd == 0x1D:
                    has_code_signature = True
                    break
                if cmdsize <= 0:
                    break
                offset += cmdsize
            if not has_code_signature:
                unsigned_binaries.append(zi.filename)

        if fat_binaries:
            raise ValueError(
                f"IPA still contains FAT Mach-O binaries: {', '.join(fat_binaries[:5])}"
            )
        if unsigned_binaries:
            raise ValueError(
                f"IPA contains Mach-O binaries without LC_CODE_SIGNATURE: "
                f"{', '.join(unsigned_binaries[:5])}"
            )
        if macho_count == 0:
            raise ValueError("IPA contains no arm64 Mach-O binaries")

        return {
            "entries": len(infos),
            "macho_count": macho_count,
            "size_bytes": ipa_path.stat().st_size,
            "version": info_plist.get("CFBundleShortVersionString"),
        }


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--ipa", type=Path, required=True)
    parser.add_argument("--max-entries", type=int, default=800)
    args = parser.parse_args()
    summary = verify_ipa(args.ipa, max_entries=args.max_entries)
    print(
        f"Verified iOS IPA {args.ipa.name}: "
        f"{summary['entries']} entries, {summary['macho_count']} signed thin arm64 binaries, "
        f"{summary['size_bytes']:,} bytes (v{summary['version']})"
    )


if __name__ == "__main__":
    main()
