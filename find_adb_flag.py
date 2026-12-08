#!/usr/bin/env python3
"""
find_adb_flag.py — discover the "magic file" that keeps USB debugging enabled
on Bigme e-ink devices (and likely other MediaTek/XRZ-based Android readers).

Background
----------
On some Bigme firmware a vendor system app (e.g. com.xrz.settings) runs on every
USB connect and forces the global setting `adb_enabled` back to 0 -- unless a
specific flag file exists on internal storage. If that file is present, the app
instead forces debugging ON and keeps it on across reboots and replugs.

This script finds that app and the exact flag-file path(s) for *your* device by:
  1. pulling all system APKs,
  2. grepping their dex for the string `adb_enabled`,
  3. decompiling the one that matches (needs `jadx`),
  4. extracting the `new File("...")` paths checked near the adb_enabled logic.

It can then create the flag file (--apply) or remove it (--revert).

No root required. You need a working adb connection first (wired if it stays up,
otherwise Wireless debugging -- see the README).

Requirements: adb and jadx on PATH, Python 3.8+.
"""

import argparse
import re
import shutil
import subprocess
import sys
import tempfile
import zipfile
from pathlib import Path

ADB_KEY = "adb_enabled"


def die(msg: str, code: int = 1) -> "NoReturn":  # type: ignore[name-defined]
    print(f"error: {msg}", file=sys.stderr)
    sys.exit(code)


def need(tool: str) -> str:
    path = shutil.which(tool)
    if not path:
        die(f"{tool!r} not found on PATH. Install it and retry.")
    return path


def adb(args: list[str], serial: str | None, **kw) -> subprocess.CompletedProcess:
    cmd = ["adb"]
    if serial:
        cmd += ["-s", serial]
    cmd += args
    return subprocess.run(cmd, capture_output=True, text=True, **kw)


def pick_device(serial: str | None) -> str:
    out = adb(["devices"], None).stdout.splitlines()
    devices = [ln.split("\t")[0] for ln in out[1:] if "\tdevice" in ln]
    if serial:
        if serial not in devices:
            die(f"device {serial!r} not in adb devices (connected & authorized?): {devices}")
        return serial
    if not devices:
        die("no authorized adb device. Connect one (see README for Wireless debugging).")
    if len(devices) > 1:
        die(f"multiple devices; pass -s <serial>: {devices}")
    return devices[0]


def pull_system_apks(serial: str, dest: Path) -> list[Path]:
    pkgs = adb(["shell", "pm", "list", "packages", "-s"], serial).stdout
    pkgs = [ln.replace("package:", "").strip() for ln in pkgs.splitlines() if ln.strip()]
    print(f"[*] {len(pkgs)} system packages; pulling APKs (this takes a minute)...")
    apks: list[Path] = []
    for pkg in pkgs:
        paths = adb(["shell", "pm", "path", pkg], serial).stdout.splitlines()
        if not paths:
            continue
        apk_path = paths[0].replace("package:", "").strip()
        local = dest / f"{pkg}.apk"
        r = adb(["pull", apk_path, str(local)], serial)
        if r.returncode == 0 and local.exists():
            apks.append(local)
    print(f"[*] pulled {len(apks)} APKs")
    return apks


def dex_mentions_key(apk: Path, tmp: Path) -> bool:
    """True if any classes*.dex in the APK contains the literal 'adb_enabled'."""
    try:
        with zipfile.ZipFile(apk) as z:
            for name in z.namelist():
                if re.fullmatch(r"classes\d*\.dex", name):
                    data = z.read(name)
                    # dex stores strings as length-prefixed MUTF-8; a plain byte
                    # search for the key is sufficient to flag a candidate.
                    if ADB_KEY.encode() in data:
                        return True
    except zipfile.BadZipFile:
        pass
    return False


def find_candidates(apks: list[Path], tmp: Path) -> list[Path]:
    hits = [a for a in apks if dex_mentions_key(a, tmp)]
    # framework/services live as .jar, not pulled here; vendor apps are what we want.
    return hits


# A flag file is one whose .exists() result gates the adb_enabled write. In the
# decompiled source that's a boolean built from one or more `File("...").exists()`
# checks joined by `||`, e.g.:
#     boolean z = new File("/mnt/sdcard/a").exists() || new File("/mnt/sdcard/b").exists();
# We match ONLY File("...") paths that appear inside such a `.exists()`-guarded
# OR-chain. This deliberately excludes bare `new File("...")` statements that do
# something else (e.g. a config.bin that triggers a reboot), which a naive
# whole-file scan would wrongly report and --apply could then trigger.
EXISTS_FILE_RE = re.compile(r'new\s+File\(\s*"([^"]+)"\s*\)\s*\.exists\(\)')
# A line is a candidate flag-check only if it assigns a boolean from exists() calls.
FLAG_LINE_RE = re.compile(r'=\s*(?:!?\s*new\s+File\([^;]*\.exists\(\)\s*(?:\|\|\s*)?)+;')


def decompile_and_extract(apk: Path, tmp: Path) -> tuple[list[str], Path | None]:
    out = tmp / ("jadx_" + apk.stem)
    print(f"[*] decompiling {apk.name} ...")
    r = subprocess.run(
        ["jadx", "-q", "--no-res", "-d", str(out), str(apk)],
        capture_output=True, text=True,
    )
    src = out / "sources"
    if not src.exists():
        print(f"    jadx produced no sources ({r.returncode}); skipping")
        return [], None

    flag_paths: list[str] = []
    hit_file: Path | None = None
    for java in src.rglob("*.java"):
        text = java.read_text(errors="ignore")
        if ADB_KEY not in text:
            continue
        # Only consider assignment lines that build a boolean purely from
        # File(...).exists() checks -- the flag-file guard. Collect the paths
        # from those lines only.
        found_here = False
        for line in text.splitlines():
            if not FLAG_LINE_RE.search(line):
                continue
            for m in EXISTS_FILE_RE.finditer(line):
                p = m.group(1)
                if "sdcard" in p or "/storage/" in p:
                    flag_paths.append(p)
                    found_here = True
        if found_here:
            hit_file = hit_file or java
    # de-dup, preserve order
    seen, uniq = set(), []
    for p in flag_paths:
        if p not in seen:
            seen.add(p)
            uniq.append(p)
    return uniq, hit_file


def normalize(path: str) -> str:
    return path.replace("/mnt/sdcard", "/sdcard")


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("-s", "--serial", help="adb serial or IP:port (if more than one device)")
    ap.add_argument("--apply", action="store_true",
                    help="create the first discovered flag file to keep USB debugging enabled")
    ap.add_argument("--revert", action="store_true",
                    help="delete the discovered flag file(s) to restore stock behavior")
    args = ap.parse_args()

    need("adb")
    need("jadx")
    serial = pick_device(args.serial)
    print(f"[*] using device {serial}")

    with tempfile.TemporaryDirectory(prefix="bigme_adb_") as td:
        tmp = Path(td)
        apks_dir = tmp / "apks"
        apks_dir.mkdir()
        apks = pull_system_apks(serial, apks_dir)
        candidates = find_candidates(apks, tmp)
        if not candidates:
            die("no system APK references 'adb_enabled'. This device may gate adb "
                "in the Android framework instead; this trick likely won't apply.")
        print(f"[*] candidate app(s): {', '.join(c.stem for c in candidates)}")

        all_flags: list[str] = []
        for apk in candidates:
            flags, hit = decompile_and_extract(apk, tmp)
            if flags:
                rel = hit.name if hit else "?"
                print(f"\n=== {apk.stem} (in {rel}) ===")
                for f in flags:
                    print(f"    flag file: {normalize(f)}")
                all_flags += [normalize(f) for f in flags]

        all_flags = list(dict.fromkeys(all_flags))
        if not all_flags:
            die("found the controlling app but no sdcard flag-file path in it. "
                "Open the decompiled source manually and inspect the adb_enabled logic.")

        target = all_flags[0]
        print("\n--- Summary ---")
        print(f"Flag file(s) that force USB debugging ON: {', '.join(all_flags)}")
        print("Enable persistence:")
        print(f'    adb -s {serial} shell "echo 1 > {target}"')
        print("Then plug in USB-C and accept the RSA prompt if shown.")
        print("Revert:")
        print(f'    adb -s {serial} shell "rm {target}"')

        if args.apply:
            apply_flag(serial, target)
        if args.revert:
            for f in all_flags:
                print(f"[*] --revert: removing {f}")
                adb(["shell", f"rm -f {f}"], serial)
            print("    done.")


def apply_flag(serial: str, target: str) -> None:
    """Create the flag file, then verify the write and whether adb_enabled flips.
    Prints actionable diagnostics on every failure path instead of a bare 'done'."""
    print(f"\n[*] --apply: creating {target}")

    # 1. Write the file. `echo >` can fail silently if the parent dir isn't
    #    writable, so capture stderr and re-check existence afterward.
    r = adb(["shell", f'echo 1 > "{target}" 2>&1; echo RC=$?'], serial)
    combined = (r.stdout + r.stderr).strip()
    if r.returncode != 0 or "RC=0" not in combined:
        extra = combined.replace("RC=0", "").strip()
        parent = target.rsplit("/", 1)[0] or "/"
        die("could not write the flag file.\n"
            f"    device said: {extra or '(no output)'}\n"
            f"    check that {parent} exists and is writable:\n"
            f'        adb -s {serial} shell "ls -ld {parent}"\n'
            "    if it is a permission error, the shell user may lack sdcard "
            "access on this firmware.")

    # 2. Confirm the file is actually there.
    chk = adb(["shell", f'[ -f "{target}" ] && echo PRESENT || echo MISSING'], serial)
    if "PRESENT" not in chk.stdout:
        die(f"wrote {target} but it is not present afterward "
            f"({chk.stdout.strip() or 'no output'}). The path may be redirected "
            "or storage may be read-only. Inspect:\n"
            f'        adb -s {serial} shell "ls -l {target}"')
    print(f"    flag file present: {target}")

    # 3. Nudge adb_enabled on now (the receiver normally does this on a USB
    #    connect; a wireless-only session won't get that event).
    before = adb(["shell", "settings get global adb_enabled"], serial).stdout.strip()
    adb(["shell", "settings put global adb_enabled 1"], serial)
    after = adb(["shell", "settings get global adb_enabled"], serial).stdout.strip()

    if after == "1":
        print(f"    adb_enabled is now 1 (was {before or 'unknown'}).")
        print("\n[ok] Flag file in place and USB debugging is ON.")
        print("     Plug in the USB-C cable (or replug) and accept the RSA")
        print("     prompt on the device if it appears. USB debugging should")
        print("     now survive leaving Settings and rebooting.")
    else:
        # Write succeeded but the setting won't hold -- most useful failure to
        # report clearly, since it means the flag name is wrong for this build.
        print(f"    WARNING: adb_enabled reads {after or 'unknown'} after setting it to 1.",
              file=sys.stderr)
        print("    The flag file was created, but USB debugging did not turn on. Likely causes:\n"
              f"      - This firmware uses a different flag filename than {target!r}\n"
              "        (re-run without --apply and check the full list of paths).\n"
              "      - A system app immediately overrode the setting.\n"
              "    Try physically replugging USB now; the controlling app re-checks\n"
              "    the flag on each USB connect. Then verify:\n"
              f'        adb -s {serial} shell "settings get global adb_enabled"',
              file=sys.stderr)
        sys.exit(2)


if __name__ == "__main__":
    main()
