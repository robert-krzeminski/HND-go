# HND Cam

A small single binary that shows your Wi-Fi ear camera in a browser.
Download, start, open a URL — no app, no account, nothing to configure.

![platforms](https://img.shields.io/badge/platform-linux%20%7C%20macOS%20%7C%20windows-blue)
![go](https://img.shields.io/badge/go-1.24+-00ADD8?logo=go&logoColor=white)

> Unofficial, independent project. Not affiliated with or endorsed by HND or
> C-Chip Technology.

![hndcam showing a live view](docs/screenshot.jpg)

## Features

- **Live view** in the browser, no plugin.
- **Auto-rotate** from the camera's own gravity sensor.
- **Flip, mirror, smooth** — for a picture that sits still.
- **Snapshot and record** straight from the page.
- **Reconnects** by itself, also after the camera is power-cycled.

## Before you start

1. Camera charged and switched on.
2. This computer joined to the camera's Wi-Fi, SSID `HNDEC_XX-XXXXXX`
   (open network, no password).
3. Nothing else connected to it — **the camera serves one client per power
   cycle.** If the phone app was used, switch the camera off and on again.

## Install

Download the binary for your system from
[Releases](https://github.com/robert-krzeminski/HND-go/releases) — the name is
`hndcam-<version>-<os>-<arch>` — then run it:

```sh
chmod +x hndcam-*                       # Linux / macOS, if needed
./hndcam-<version>-linux-arm64
```

```dos
hndcam-<version>-windows-amd64.exe
```

- **macOS** may say *"cannot be verified"*: right-click the file → **Open**.
- **Windows** may show SmartScreen: **More info** → **Run anyway**.
- `SHA256SUMS` is next to the binaries if you want to verify the download.

Nothing else to install: the web UI is inside the binary.

## Run

```sh
./hndcam-<version>-linux-arm64
```

Open **http://127.0.0.1:8123**. `Ctrl+C` stops it.

- Camera at another address: `-cam 192.168.1.100`
- Port already in use: `-http :8124`
- By default the page listens on **all** interfaces. On a shared network start
  it with `-http 127.0.0.1:8123`.

## Controls

![the seven overlay buttons](docs/buttons.png)

| # | Button | Key |
|---|--------|-----|
| 1 | Fullscreen | `F` |
| 2 | Flip top-bottom | `H` |
| 3 | Mirror left-right | `V` |
| 4 | Auto-rotate (on by default) | `A` |
| 5 | Smooth rotation | `M` |
| 6 | Snapshot | `S` |
| 7 | Record | `R` |
| — | Camera info: model, fps, angle | `I` |

Flip, mirror, rotate and smooth are remembered, also after a reload.
Frame rate and angle sit in the top right corner, messages at the bottom.

## Your files

Snapshots and recordings are saved by the browser into its **Downloads**
folder, named `HND-YYYYMMDD-HHMMSS.jpg` and `.webm`.

## If it doesn't work

| What you see | What to do |
|---|---|
| *waiting for camera* | not on the camera's Wi-Fi, or the camera fell asleep — switch it off and on |
| *port already in use* | something else is using 8123 — start with `-http :8124` |
| picture freezes for a moment | one dropped frame, the view continues |
| black page, no buttons | reload with `Ctrl+Shift+R` |

## No binaries?

`camview.py` is the same client in one Python file, no build step:

```sh
pip install pillow          # PyAV only if you also want recording
./camview.py
```

## Build from source

Needs [Go 1.24+](https://go.dev/dl/). The web UI is prebuilt and embedded, so
Node is only needed if you change the TypeScript in `src/ui/`.

```sh
git clone https://github.com/robert-krzeminski/HND-go && cd HND-go
./release.sh linux-arm64        # this machine, or one of --list
```

Developer notes, protocol and API: [docs/DEV.md](docs/DEV.md).

## Tested with

HND-NE3 / EAR_CAMERA, hardware 1.0.1, firmware 1.0.0 — 432×432, about 17 frames
per second. Other revisions are untested.

## License

MIT, see [LICENSE](LICENSE). No vendor code, firmware or assets are included.
