# bigme usb debugging persists

Keep **USB debugging** enabled on Bigme e-ink devices so `adb` works over USB-C.
No root required.

## Why it's needed

On some Bigme firmware, enabling USB debugging doesn't stick: the moment you
leave the Developer options screen it switches itself back off, so plugging into
a PC gives you MTP only and `adb` never sees the device.

The cause is a Bigme system app (on the B751C, `com.xrz.settings`) that runs on
every USB connect and forces the global setting `adb_enabled` back to `0` —
**unless a specific flag file exists on internal storage**. If that file is
present, the app does the opposite: it forces USB debugging on and keeps it on,
re-enabling it on each USB connect and across reboots. It appears to be a
factory/service hook.

So the fix is just to create the right flag file. The catch is that the exact
filename is baked into the firmware and varies by model. This tool finds it.

## What it does

`find_adb_flag.py`:

1. Pulls all system APKs from the connected device.
2. Greps their bytecode for the string `adb_enabled` to find the app that
   controls the setting.
3. Decompiles that app with `jadx`.
4. Extracts the flag-file path(s) whose `File(...).exists()` check gates the
   `adb_enabled` write — and *only* those, so unrelated file paths in the same
   code (e.g. ones that trigger a reboot) are never reported.
5. Prints the filename(s) and the exact commands to enable or revert.

Optional flags create or delete the flag file for you.

## Requirements

- A PC with `adb` and [`jadx`](https://github.com/skylot/jadx) on `PATH`
- Python 3.8+
- A **first** adb connection to the device. If USB debugging won't stay on,
  use **Wireless debugging** (Developer options), which uses a different path
  and stays up long enough:

  ```sh
  adb pair 192.168.x.x:PAIR_PORT      # code + port from the pairing dialog
  adb connect 192.168.x.x:CONNECT_PORT
  adb devices
  ```

  (On Bigme, Developer options is often hidden — reach the stock Settings
  through the device's app-manager app, open **About**, and tap the build
  number 7 times.)

## Install

```sh
git clone https://github.com/schiltz3/bigme-usb-adb-persist.git
cd bigme-usb-adb-persist
chmod +x find_adb_flag.py
```

No dependencies beyond the standard library.

## Run

Discover the flag file(s) for your device:

```sh
./find_adb_flag.py
```

Pass `-s <serial-or-ip:port>` if more than one device is connected.

It prints the flag file(s) and the commands to use. To have the script apply or
revert the change directly:

```sh
./find_adb_flag.py --apply     # create the flag file, then replug USB
./find_adb_flag.py --revert    # delete the flag file(s), restoring stock behavior
```

After `--apply`, plug in the USB-C cable and accept the RSA prompt on the device
if it appears. It should then enumerate with an ADB interface alongside MTP, and
`adb devices` lists it over USB.

If the script reports that `adb_enabled` only appears in the Android framework
rather than a vendor app, that model probably gates USB debugging a different way
and this method won't apply.

## Known devices

| Model  | Build                                   | Controlling app    | Flag files |
|--------|-----------------------------------------|--------------------|------------|
| B751C  | `XY001-XY6765CA-C.6432.R0.66.T1.1-user` | `com.xrz.settings` | `/sdcard/b7cm05cconnectadb`, `/sdcard/xrzadbtest123456` |

Tested another model? Open a PR or issue with your row. The filename
`b7cm05cconnectadb` hints at the B7 / CM05 hardware family, so siblings may
share it.

## License

MIT — see [LICENSE](LICENSE).
