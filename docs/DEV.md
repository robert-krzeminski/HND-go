# Developer notes — Go agent + TypeScript UI

The user-facing README is one level up. This file keeps the layout, the API, the
smoothing internals and the protocol notes.

Two pieces, one binary:

- **agent** (Go, stdlib only) speaks the recovered UDP protocol, reassembles the
  jpeg stream and republishes it over HTTP.
- **UI** (TypeScript, no runtime deps) is served by the agent, rendered on a
  canvas, and records/snapshots locally in the browser.

## Layout

```
HND-go/
  README.md      user-facing
  docs/DEV.md    this file
  release.sh      ui build + cross builds -> release/  (all, or named targets)
  release/        binaries (versioned ones from release.sh)
  src/            the go module
    go.mod
    main.go       flags, http server, embedded ui
    camera.go     udp sockets, handshake, video + telemetry loops
    state.go      shared model, frame and event fan-out
    proto.go      protocol constants
    web.go        /api/* and the static file server
    sock_unix.go  SO_REUSEADDR / SO_BROADCAST / SO_RCVBUF  (!windows)
    sock_windows.go  the same, where the fd is a syscall.Handle
    ui/
      assets/     index.html, style.css (copied into dist at build time)
      src/        types.ts, client.ts, app.ts, smoothing.ts
      tsconfig.json, package.json
      dist/       build output, embedded into the binary
```

`src/` is the module root because `//go:embed` cannot reach outside its own
directory, and the ui has to be embedded. The two shell scripts stay at the top
as the entry points.

## Build

```sh
cd HND-go
./release.sh linux-arm64     # ui build (tsc) + one target, the one this pi runs
./release.sh                 # all five targets
./release.sh --list          # the target names
```

Two toolchains, but only for *building*:

| need | for | size on this pi |
|---|---|---|
| go 1.24 | everything | 109 MB (`/usr/lib/go-1.24`) |
| node 22 + typescript | rebuilding the UI only | 1.1 GB node, 23 MB `src/ui/node_modules` |

`src/ui/build.sh` needs a local `tsc`; it is already installed in `src/ui/node_modules`
(typescript 5.9.3, installed offline from the npm cache):

```sh
cd HND-go/src/ui && npm install --offline    # only if node_modules is missing
```

Go itself needs no modules: the agent is stdlib only.

### Cross builds

`src/ui/dist` is compiled into the binary, so producing a Windows or macOS build
from this raspberry pi needs **only go** — no node, no npm, no cgo:

```sh
cd HND-go
CGO_ENABLED=0 GOOS=windows GOARCH=amd64 go build -C src -trimpath -ldflags "-s -w" -o ../release/hndcam.exe .
CGO_ENABLED=0 GOOS=darwin  GOARCH=arm64 go build -C src -trimpath -ldflags "-s -w" -o ../release/hndcam-mac .
CGO_ENABLED=0 GOOS=darwin  GOARCH=amd64 go build -C src -trimpath -ldflags "-s -w" -o ../release/hndcam-mac-intel .
CGO_ENABLED=0 GOOS=linux   GOARCH=amd64 go build -C src -trimpath -ldflags "-s -w" -o ../release/hndcam-linux .
```

Verified from this host: windows/amd64 6.0 MB (PE32+), darwin/arm64 5.6 MB,
darwin/amd64 6.0 MB, linux/amd64 5.9 MB, linux/arm64 5.6 MB. The target machine
installs nothing: the binary contains the UI and uses only the OS networking
stack.

Only node is needed if the UI source is edited; otherwise a build is a single
`go build`.

### Release artifacts

```sh
cd HND-go
./release.sh                     # all five, version defaults to today's date
VERSION=1.0 ./release.sh          # or pin it
./release.sh --darwin-arm64      # a single target
./release.sh linux-arm64 windows-amd64    # or several
```

Writes into `release/`:

```
hndcam-<version>-linux-arm64
hndcam-<version>-linux-amd64
hndcam-<version>-windows-amd64.exe
hndcam-<version>-darwin-arm64
hndcam-<version>-darwin-amd64
SHA256SUMS
```

Each is ~6 MB, contains the UI, needs no runtime, and is chmod 755 here. The
executable bit is a POSIX attribute, so whether it survives depends on the
channel:

| channel | linux / macOS binaries |
|---|---|
| git clone, `tar.gz` | keeps `+x` |
| zip, browser download, e-mail, FAT/exFAT stick | bit is lost, needs `chmod +x` |
| Windows | no bit involved, the `.exe` extension is enough |

If you hand a build to someone else, prefer a tarball — it keeps the bit:

```sh
tar czf release/hndcam-<version>-unix.tar.gz -C release \
    hndcam-<version>-linux-arm64 hndcam-<version>-linux-amd64 \
    hndcam-<version>-darwin-arm64 hndcam-<version>-darwin-amd64
```

Two download-time warnings, unrelated to permissions:

- **macOS**: Gatekeeper blocks an unsigned binary that arrived via a browser
  ("cannot be verified"). Right-click → Open, or
  `xattr -d com.apple.quarantine ./hndcam-mac`. Go does ad-hoc sign darwin/arm64
  (arm64 will not run an unsigned binary at all), but there is no notarisation.
- **Windows**: SmartScreen warns about an unknown publisher → More info → Run
  anyway.

## Run

```sh
cd HND-go
./release/hndcam-dev              # camera 192.168.1.1, ui on http://127.0.0.1:8123
./release/hndcam-dev -v           # log handshake / request / stall events
./release/hndcam-dev -http :9000 -cam 192.168.1.1
./release/hndcam-dev -ui src/ui/dist   # serve from disk, no rebuild, refresh
```

The agent does **not** join the camera's Wi-Fi. Put the spare adapter on the
camera's open AP first (NetworkManager), SSID `HNDEC_XX-XXXXXX` — `XX` and the
suffix are per-unit, the radio MAC ends with the same six hex digits — wait for
`192.168.1.10x`, then start the agent. Readiness is judged only by the 503-byte JSON reply, so a
camera that is powered off simply shows "waiting for camera".

Note: one client per camera power cycle. If a previous client (the phone app or
`camview.py`) still holds the camera, power cycle it.

## API

| endpoint | content |
|---|---|
| `GET /` | the UI |
| `GET /api/stream` | binary, repeating `[u32 be len][u64 seq][jpeg]` |
| `GET /api/events` | SSE: `telemetry` (~17 Hz), `status` (1 Hz), `info` (on reply) |
| `GET /api/status` | current `Status` json |
| `GET /api/info` | device info fields + raw 503-byte reply |
| `GET /api/snapshot.jpg` | latest frame |

Frame transport is a raw byte stream rather than a websocket on purpose: no
handshake code, no framing library, and it drops frames instead of queueing
them, so a slow tab cannot lag behind the camera.

## UI

- Overlay buttons top-left: fullscreen, flip top-bottom, mirror left-right,
  auto-rotate, smooth rotation, snapshot, record.
- Keys: `f` fullscreen, `h` flip top-bottom, `v` mirror, `a` auto-rotate,
  `m` smooth rotation, `s` snapshot, `r` record, `i` device info.
- Snapshot → `HND-YYYYMMDD-HHMMSS.jpg` at native 432×432.
- Record → `HND-YYYYMMDD-HHMMSS.webm` (vp9/vp8, falls back to mp4 if the
  browser has no webm recorder). Recording captures the canvas, so it includes
  rotation and flips but not the overlay.
- Rotation matches `camview.py`: rotate by `angle - 90°` clockwise, then flip,
  where `angle = atan2(ay, az)` computed on the agent. Turning auto-rotate off
  means *no* rotation at all (the raw sensor orientation, pill reads `0°`), not
  a frozen angle.
- Mirror, flip, auto-rotate and smooth are remembered in `localStorage`
  (`hnd-view`), so they survive a reload. Fullscreen cannot be restored without
  a user gesture.
- The pill appends `~` while smoothing is on.

### Rotation smoothing (`m`)

`atan2(ay, az)` is periodic, so the filter works on the shortest signed error
instead of on a running sum of steps, in [src/ui/src/smoothing.ts](src/ui/src/smoothing.ts):

```
err    = wrap180(raw - value)                    # always the short way round
value += (1 - exp(-dt / 150 ms)) * err
```

A sum of steps would keep every lost or mis-measured step forever: after a
couple of turns the picture is a few degrees off and never comes back. Filtering
the absolute angle cannot drift, because the error is re-measured every sample.

Two guards, both because the sensor is 8-bit and quantised:

- **glitch rejection**: an error above 60 deg on one sample is not motion, so it
  is ignored — unless it persists for 5 samples (~0.3 s), in which case it is
  real (a fast turn, or the camera was simply moved) and is followed.
- **singularity, the easter egg**: when `hypot(ay, az) < ~22 counts` gravity
  points down the lens axis and the angle does not exist — `atan2` returns
  noise. With only some of the view toggles on, the last good angle is held.
  With mirror *and* flip *and* auto-rotate *and* smooth all engaged, the image
  is spun like a record instead: 200 deg/s (33 1/3 rpm), multiplied by 1.2 every
  second, capped at 1500 deg/s (~4 rev/s, ~12 s to reach it). The pill appends
  `↻` and a toast says "no gravity - spinning up". When the angle becomes
  measurable again the filter simply converges back to it.

Smoothing is a toggle rather than a default because it costs lag on fast pans:
150 ms trails a 200 deg/s movement by 25 deg measured. The filtered angle is the
true angle once the camera stops — measured residual under 0.5 deg one second
after a two-revolution turn at 300 deg/s, at any speed up to 1200 deg/s.

## Differences from camview.py

- The agent recomputes the gravity angle server-side; the browser never sees raw
  datagrams (impossible in a browser: no UDP, no source-port binding, no
  broadcast).
- Flip naming is inverted relative to `camview.py`: `flipH` there is a
  top-bottom flip (`FLIP_TOP_BOTTOM`), which is what the `h` key does here.
- Recording is WebM from the canvas, not H.264 via PyAV, so frames are counted
  by the browser rather than encoded at a fixed 17 fps.
