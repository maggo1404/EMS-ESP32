#!/usr/bin/env python3
"""
Assembles the files for the web flasher (GitHub Pages, see webflasher/ and .github/workflows/webflasher.yml).

For each board it reads the partition table that PlatformIO built, so the offsets always match
partitions/esp32_partition_16M.csv, and writes:

  <board>/bootloader.bin   at 0x0 (ESP32-S3) or 0x1000 (ESP32)
  <board>/partitions.bin   at 0x8000
  <board>/otadata.bin      in the otadata partition, makes the bootloader start ota_0 (app0)
  <board>/recovery.bin     in the factory partition (boot), the EMS-ESP Recovery
  <board>/firmware.bin     in ota_0 (app0), EMS-ESP itself
  <board>/manifest.json    for ESP Web Tools
  <board>/EMS-ESP-<version>-<board>-factory.bin   all of the above merged into one image from 0x0

Usage:
  python3 scripts/webflasher_build.py --out _site --version 3.10.0-dev.30 \
      --board s3_16M_P:ESP32-S3:.pio/build/s3_16M_P:.pio/build/recovery_s3_16M_P
"""

import argparse
import binascii
import json
import shutil
import struct
import sys
from pathlib import Path

PARTITION_TABLE_OFFSET = 0x8000
PARTITION_ENTRY_MAGIC = 0x50AA  # bytes AA 50, little endian
BOOTLOADER_OFFSET = {"ESP32": 0x1000, "ESP32-S2": 0x1000, "ESP32-S3": 0x0, "ESP32-C3": 0x0, "ESP32-C6": 0x0}

APP_TYPE = 0x00
DATA_TYPE = 0x01
SUBTYPE_FACTORY = 0x00
SUBTYPE_OTA_0 = 0x10
SUBTYPE_OTADATA = 0x00


def read_partitions(path):
    data = Path(path).read_bytes()
    parts = []
    for i in range(0, len(data), 32):
        entry = data[i : i + 32]
        if len(entry) < 32:
            break
        magic, ptype, subtype, offset, size, label, flags = struct.unpack("<HBBII16sI", entry)
        if magic != PARTITION_ENTRY_MAGIC:
            break  # 0xEBEB is the MD5 entry, 0xFFFF the end of the table
        parts.append(
            {
                "type": ptype,
                "subtype": subtype,
                "offset": offset,
                "size": size,
                "label": label.rstrip(b"\x00").decode(),
            }
        )
    return parts


def find(parts, ptype, subtype):
    for p in parts:
        if p["type"] == ptype and p["subtype"] == subtype:
            return p
    sys.exit(f"Partition type {ptype} subtype {subtype:#x} not found in the partition table")


def make_otadata(size, seq=1):
    # esp_ota_select_entry_t: ota_seq, seq_label[20], ota_state, crc. seq 1 selects ota_0.
    # The second copy stays blank, the bootloader then takes the first one.
    crc = binascii.crc32(struct.pack("<I", seq), 0xFFFFFFFF) & 0xFFFFFFFF
    entry = struct.pack("<I20sII", seq, b"\xff" * 20, 0xFFFFFFFF, crc)
    data = bytearray(b"\xff" * size)
    data[0 : len(entry)] = entry
    return bytes(data)


def check_fits(name, path, part):
    size = Path(path).stat().st_size
    if size > part["size"]:
        sys.exit(f"{name} ({size} bytes) doesn't fit into partition {part['label']} ({part['size']} bytes)")


def merge(layout, out_path):
    # same as esptool merge-bin, but without the dependency: fill the gaps with 0xFF
    end = max(offset + Path(path).stat().st_size for offset, path in layout)
    image = bytearray(b"\xff" * end)
    for offset, path in layout:
        data = Path(path).read_bytes()
        image[offset : offset + len(data)] = data
    Path(out_path).write_bytes(image)


def build_board(out_dir, version, board, chip, fw_build, rec_build):
    fw_build = Path(fw_build)
    rec_build = Path(rec_build)
    board_dir = out_dir / board
    board_dir.mkdir(parents=True, exist_ok=True)

    parts = read_partitions(fw_build / "partitions.bin")
    factory = find(parts, APP_TYPE, SUBTYPE_FACTORY)
    ota_0 = find(parts, APP_TYPE, SUBTYPE_OTA_0)
    otadata = find(parts, DATA_TYPE, SUBTYPE_OTADATA)

    check_fits("Recovery", rec_build / "firmware.bin", factory)
    check_fits("EMS-ESP", fw_build / "firmware.bin", ota_0)

    files = {
        "bootloader.bin": fw_build / "bootloader.bin",
        "partitions.bin": fw_build / "partitions.bin",
        "recovery.bin": rec_build / "firmware.bin",
        "firmware.bin": fw_build / "firmware.bin",
    }
    for name, src in files.items():
        shutil.copyfile(src, board_dir / name)
    (board_dir / "otadata.bin").write_bytes(make_otadata(otadata["size"]))

    layout = [
        (BOOTLOADER_OFFSET[chip], board_dir / "bootloader.bin"),
        (PARTITION_TABLE_OFFSET, board_dir / "partitions.bin"),
        (otadata["offset"], board_dir / "otadata.bin"),
        (factory["offset"], board_dir / "recovery.bin"),
        (ota_0["offset"], board_dir / "firmware.bin"),
    ]

    manifest = {
        "name": f"EMS-ESP {version} ({board})",
        "version": version,
        "new_install_prompt_erase": True,
        "builds": [
            {
                "chipFamily": chip,
                "parts": [{"path": Path(path).name, "offset": offset} for offset, path in layout],
            }
        ],
    }
    (board_dir / "manifest.json").write_text(json.dumps(manifest, indent=2) + "\n")

    factory_name = f"EMS-ESP-{version.replace('.', '_')}-{board}-factory.bin"
    merge(layout, board_dir / factory_name)

    print(f"{board} ({chip}):")
    for offset, path in layout:
        print(f"  {offset:#09x}  {Path(path).name}  ({Path(path).stat().st_size} bytes)")
    print(f"  merged: {factory_name}")

    return {
        "board": board,
        "chip": chip,
        "manifest": f"{board}/manifest.json",
        "factory": f"{board}/{factory_name}",
        "parts": [{"file": f"{board}/{Path(path).name}", "offset": f"{offset:#x}"} for offset, path in layout],
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--out", required=True, help="output folder, e.g. _site")
    parser.add_argument("--version", required=True, help="EMS-ESP version")
    parser.add_argument("--recovery-version", default="", help="EMS-ESP Recovery version")
    parser.add_argument("--commit", default="", help="git commit of the build")
    parser.add_argument(
        "--board",
        action="append",
        required=True,
        help="board:chipFamily:firmware build dir:recovery build dir",
    )
    args = parser.parse_args()

    out_dir = Path(args.out)
    out_dir.mkdir(parents=True, exist_ok=True)

    boards = []
    for spec in args.board:
        board, chip, fw_build, rec_build = spec.split(":", 3)
        if chip not in BOOTLOADER_OFFSET:
            sys.exit(f"Unknown chip family {chip}")
        boards.append(build_board(out_dir, args.version, board, chip, fw_build, rec_build))

    info = {"version": args.version, "recovery": args.recovery_version, "commit": args.commit, "boards": boards}
    (out_dir / "firmware.json").write_text(json.dumps(info, indent=2) + "\n")


if __name__ == "__main__":
    main()
