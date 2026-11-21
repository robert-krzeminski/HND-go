// Viewer: jpeg stream -> canvas transform -> snapshot / recording.

import { CameraClient } from "./client.js";
import { AngleSmoother, gravityIsReliable, normalizeDegrees } from "./smoothing.js";
import type { DeviceInfo, Status, Telemetry } from "./types.js";

const ROT_OFFSET = 90; // degrees added to the auto-rotate angle, as calibrated
const SIZE = 432; // native frame size
const NO_SIGNAL_MS = 3000;
const TOAST_MS = 3500;
const PREFS_KEY = "hnd-view";
const RECORD_MIMES = [
  "video/webm;codecs=vp9",
  "video/webm;codecs=vp8",
  "video/webm",
  "video/mp4",
];

function pad(value: number, width = 2): string {
  return value.toString().padStart(width, "0");
}

/** HND-20261118-173045 */
function stamp(date = new Date()): string {
  return (
    `${date.getFullYear()}${pad(date.getMonth() + 1)}${pad(date.getDate())}` +
    `-${pad(date.getHours())}${pad(date.getMinutes())}${pad(date.getSeconds())}`
  );
}

function clock(ms: number): string {
  const total = Math.floor(ms / 1000);
  return `${pad(Math.floor(total / 60))}:${pad(total % 60)}`;
}

interface Prefs {
  flipH: boolean;
  flipV: boolean;
  autoRotate: boolean;
  smooth: boolean;
}

const DEFAULT_PREFS: Prefs = { flipH: false, flipV: false, autoRotate: true, smooth: false };

/** View state survives a reload; anything unreadable falls back to defaults. */
function loadPrefs(): Prefs {
  try {
    const raw = localStorage.getItem(PREFS_KEY);
    if (!raw) return DEFAULT_PREFS;
    const parsed = JSON.parse(raw) as Partial<Prefs>;
    return {
      flipH: typeof parsed.flipH === "boolean" ? parsed.flipH : DEFAULT_PREFS.flipH,
      flipV: typeof parsed.flipV === "boolean" ? parsed.flipV : DEFAULT_PREFS.flipV,
      autoRotate:
        typeof parsed.autoRotate === "boolean" ? parsed.autoRotate : DEFAULT_PREFS.autoRotate,
      smooth: typeof parsed.smooth === "boolean" ? parsed.smooth : DEFAULT_PREFS.smooth,
    };
  } catch {
    return DEFAULT_PREFS;
  }
}

function byId<T extends HTMLElement>(id: string): T {
  const element = document.getElementById(id);
  if (!element) throw new Error(`missing element #${id}`);
  return element as T;
}

function download(blob: Blob, name: string): void {
  const url = URL.createObjectURL(blob);
  const anchor = document.createElement("a");
  anchor.href = url;
  anchor.download = name;
  document.body.appendChild(anchor);
  anchor.click();
  anchor.remove();
  window.setTimeout(() => URL.revokeObjectURL(url), 10_000);
}

function pickMime(): string | null {
  if (typeof MediaRecorder === "undefined") return null;
  for (const mime of RECORD_MIMES) {
    if (MediaRecorder.isTypeSupported(mime)) return mime;
  }
  return null;
}

class App {
  private readonly canvas = byId<HTMLCanvasElement>("video");
  private readonly ctx: CanvasRenderingContext2D;
  private readonly pill = byId<HTMLDivElement>("pill");
  private readonly toastEl = byId<HTMLDivElement>("toast");
  private readonly infoEl = byId<HTMLElement>("info");
  private readonly recBadge = byId<HTMLDivElement>("rec-badge");
  private readonly buttons = Array.from(
    document.querySelectorAll<HTMLButtonElement>("button[data-action]"),
  );

  private readonly client: CameraClient;

  private image: ImageBitmap | null = null;
  private decoderBusy = false;
  private pending: Uint8Array<ArrayBuffer> | null = null;

  private status: Status | null = null;
  private telemetry: Telemetry | null = null;
  private info: DeviceInfo | null = null;

  private autoRotate = DEFAULT_PREFS.autoRotate;
  private smooth = DEFAULT_PREFS.smooth;
  private rotateDeg = 0;
  private readonly smoother = new AngleSmoother();
  private announcedSpins = 0;
  private flipH = false; // top-bottom, mirrors the python client's flip_h
  private flipV = false; // left-right

  private linkUp = false;
  private linkDetail = "";
  private lastFrameAt = 0;

  private recorder: MediaRecorder | null = null;
  private capture: CanvasCaptureMediaStreamTrack | null = null;
  private recChunks: BlobPart[] = [];
  private recStart = 0;

  private toastTimer: number | null = null;

  constructor() {
    const ctx = this.canvas.getContext("2d", { alpha: false });
    if (!ctx) throw new Error("2d canvas unavailable");
    this.ctx = ctx;
    this.canvas.width = SIZE;
    this.canvas.height = SIZE;

    this.client = new CameraClient((jpeg) => this.deliver(jpeg));
    this.client.statusHandler = (status) => {
      this.status = status;
      this.updatePill();
    };
    this.client.telemetryHandler = (telemetry) => {
      this.telemetry = telemetry;
      if (this.autoRotate) {
        const reliable = gravityIsReliable(telemetry.ay, telemetry.az);
        // the easter egg stays hidden unless every view toggle is engaged
        const easterEgg = this.flipH && this.flipV && this.autoRotate && this.smooth;
        this.rotateDeg = this.smooth
          ? this.smoother.push(telemetry.gravity, performance.now(), reliable, easterEgg)
          : telemetry.gravity;

        if (this.smooth && this.smoother.spinning && this.smoother.spinCount > this.announcedSpins) {
          this.announcedSpins = this.smoother.spinCount;
          this.toast("no gravity - spinning up", true);
        }
      }
      this.updatePill();
    };
    this.client.infoHandler = (info) => {
      this.info = info;
      this.renderInfo();
      this.toast(`camera ${info["model"] ?? "present"} · fw ${info["firmware"] ?? "?"}`, true);
    };
    this.client.linkHandler = (up, detail) => {
      this.linkUp = up;
      this.linkDetail = detail;
      this.updatePill();
    };

    for (const button of this.buttons) {
      button.addEventListener("click", () => this.action(button.dataset["action"] ?? ""));
    }
    window.addEventListener("keydown", (event) => this.onKey(event));
    window.addEventListener("resize", () => this.fit());

    const prefs = loadPrefs();
    this.flipH = prefs.flipH;
    this.flipV = prefs.flipV;
    this.autoRotate = prefs.autoRotate;
    this.smooth = prefs.smooth;
    this.markActive("flip-h", this.flipH);
    this.markActive("flip-v", this.flipV);
    this.markActive("rotate", this.autoRotate);
    this.markActive("smooth", this.smooth);

    this.client.start();
    this.fit();
    this.render();
    window.setInterval(() => this.tick(), 500);
  }

  // ---- media ----------------------------------------------------------

  /** Keeps only the newest jpeg: decoding is asynchronous, streaming is not. */
  private deliver(jpeg: Uint8Array<ArrayBuffer>): void {
    this.lastFrameAt = performance.now();
    this.pending = jpeg;
    void this.pump();
  }

  private async pump(): Promise<void> {
    if (this.decoderBusy || !this.pending) return;
    this.decoderBusy = true;
    const bytes = this.pending;
    this.pending = null;
    try {
      const bitmap = await createImageBitmap(new Blob([bytes], { type: "image/jpeg" }));
      this.image?.close();
      this.image = bitmap;
      this.render();
      this.capture?.requestFrame();
    } catch {
      // truncated frame after a gap, drop it
    } finally {
      this.decoderBusy = false;
      if (this.pending) void this.pump();
    }
  }

  /** Matches the python pipeline: rotate, then flip, then scale. */
  private draw(
    ctx: CanvasRenderingContext2D,
    width: number,
    height: number,
    bitmap: ImageBitmap,
  ): void {
    ctx.save();
    ctx.translate(width / 2, height / 2);
    // canvas rotates clockwise, pil counter-clockwise. Auto-rotate off means
    // no rotation at all, not a frozen angle: 0 degrees is the raw sensor view.
    const degrees = this.autoRotate ? this.rotateDeg - ROT_OFFSET : 0;
    ctx.rotate((degrees * Math.PI) / 180);
    ctx.scale(this.flipV ? -1 : 1, this.flipH ? -1 : 1);
    ctx.drawImage(bitmap, -bitmap.width / 2, -bitmap.height / 2, bitmap.width, bitmap.height);
    ctx.restore();
  }

  private render(): void {
    const ctx = this.ctx;
    const { width, height } = this.canvas;
    ctx.setTransform(1, 0, 0, 1, 0, 0);
    ctx.fillStyle = "#000000";
    ctx.fillRect(0, 0, width, height);

    if (!this.image) {
      ctx.fillStyle = "#54595f";
      ctx.font = "14px ui-monospace, monospace";
      ctx.textAlign = "center";
      ctx.textBaseline = "middle";
      ctx.fillText("no signal", width / 2, height / 2);
      return;
    }
    this.draw(ctx, width, height, this.image);
  }

  // ---- actions --------------------------------------------------------

  private action(name: string): void {
    switch (name) {
      case "fullscreen":
        void this.toggleFullscreen();
        break;
      case "flip-h":
        this.flipH = !this.flipH;
        this.markActive("flip-h", this.flipH);
        this.savePrefs();
        this.render();
        break;
      case "flip-v":
        this.flipV = !this.flipV;
        this.markActive("flip-v", this.flipV);
        this.savePrefs();
        this.render();
        break;
      case "rotate":
        this.autoRotate = !this.autoRotate;
        this.rotateDeg = this.autoRotate && this.telemetry ? this.telemetry.gravity : 0;
        this.smoother.reset(this.rotateDeg);
        this.markActive("rotate", this.autoRotate);
        this.savePrefs();
        this.render();
        this.updatePill();
        break;
      case "smooth":
        this.smooth = !this.smooth;
        // start from where the image is now, so enabling it never jumps
        this.smoother.reset(this.rotateDeg);
        this.markActive("smooth", this.smooth);
        this.savePrefs();
        this.render();
        this.updatePill();
        break;
      case "snapshot":
        this.snapshot();
        break;
      case "record":
        this.toggleRecord();
        break;
      default:
        break;
    }
  }

  private savePrefs(): void {
    const prefs: Prefs = {
      flipH: this.flipH,
      flipV: this.flipV,
      autoRotate: this.autoRotate,
      smooth: this.smooth,
    };
    try {
      localStorage.setItem(PREFS_KEY, JSON.stringify(prefs));
    } catch {
      // private mode or quota: view state simply stops persisting
    }
  }

  private markActive(name: string, active: boolean): void {
    for (const button of this.buttons) {
      if (button.dataset["action"] === name) button.classList.toggle("active", active);
    }
  }

  private async toggleFullscreen(): Promise<void> {
    try {
      if (document.fullscreenElement) await document.exitFullscreen();
      else await document.documentElement.requestFullscreen();
    } catch {
      this.toast("fullscreen refused");
    }
  }

  private snapshot(): void {
    if (!this.image) {
      this.toast("nothing to save");
      return;
    }
    const canvas = document.createElement("canvas");
    canvas.width = SIZE;
    canvas.height = SIZE;
    const ctx = canvas.getContext("2d", { alpha: false });
    if (!ctx) return;
    this.draw(ctx, SIZE, SIZE, this.image);

    const name = `HND-${stamp()}.jpg`;
    canvas.toBlob((blob) => {
      if (!blob) {
        this.toast("snapshot failed");
        return;
      }
      download(blob, name);
      this.toast(`saved ${name}`);
    }, "image/jpeg", 0.92);
  }

  private toggleRecord(): void {
    if (this.recorder) {
      this.recorder.stop();
      return;
    }
    if (!this.image) {
      this.toast("nothing to record");
      return;
    }
    const mime = pickMime();
    if (!mime) {
      this.toast("recording unsupported");
      return;
    }

    const stream = this.canvas.captureStream(0);
    const track = stream.getVideoTracks()[0] as CanvasCaptureMediaStreamTrack | undefined;
    if (!track) {
      this.toast("capture unavailable");
      return;
    }
    const recorder = new MediaRecorder(stream, { mimeType: mime });
    this.recChunks = [];

    recorder.ondataavailable = (event) => {
      if (event.data.size > 0) this.recChunks.push(event.data);
    };
    recorder.onstop = () => {
      const extension = mime.startsWith("video/mp4") ? "mp4" : "webm";
      const blob = new Blob(this.recChunks, { type: mime });
      const name = `HND-${stamp()}.${extension}`;
      this.recChunks = [];

      if (blob.size > 0) {
        download(blob, name);
        this.toast(`saved ${name}`);
      } else {
        this.toast("recording empty");
      }

      this.recBadge.classList.remove("on");
      track.stop();
      this.capture = null;
      this.recorder = null;
      this.markActive("record", false);
    };

    this.recorder = recorder;
    this.capture = track;
    this.recStart = performance.now();
    recorder.start(1000);
    track.requestFrame();
    this.markActive("record", true);
    this.recBadge.classList.add("on");
    this.toast("recording");
  }

  // ---- chrome ---------------------------------------------------------

  private tick(): void {
    if (this.recorder) {
      this.recBadge.textContent = `● ${clock(performance.now() - this.recStart)}`;
    }
    if (!this.image && this.linkUp) this.render();
    this.updatePill();
  }

  private updatePill(): void {
    const age = this.lastFrameAt ? performance.now() - this.lastFrameAt : Infinity;
    let text: string;
    let tone: "live" | "warn" | "down";

    if (!this.linkUp) {
      text = "agent offline";
      tone = "down";
    } else if (!this.status || !this.status.connected) {
      text = "waiting for camera";
      tone = "warn";
    } else if (age > NO_SIGNAL_MS) {
      text = "no signal";
      tone = "warn";
    } else {
      const fps = this.status.fps > 0 ? this.status.fps.toFixed(1) : "?";
      const degrees = this.autoRotate ? Math.round(normalizeDegrees(this.rotateDeg)) : 0;
      const spinning = this.autoRotate && this.smooth && this.smoother.spinning ? " ↻" : "";
      text = `${fps} fps · ${degrees}°${this.smooth ? " ~" : ""}${spinning}`;
      tone = "live";
    }

    this.pill.textContent = text;
    this.pill.dataset["tone"] = tone;
    if (this.linkDetail && !this.linkUp) this.pill.title = this.linkDetail;
  }

  private renderInfo(): void {
    if (!this.info) return;
    const lines = Object.entries(this.info)
      .sort(([a], [b]) => a.localeCompare(b))
      .map(([key, value]) => `${key.padEnd(16)} ${value}`);
    this.infoEl.textContent = lines.join("\n");
  }

  private toast(message: string, quiet = false): void {
    this.toastEl.textContent = message;
    this.toastEl.classList.add("show");
    if (this.toastTimer !== null) window.clearTimeout(this.toastTimer);
    this.toastTimer = window.setTimeout(() => {
      this.toastEl.classList.remove("show");
      this.toastTimer = null;
    }, quiet ? 1200 : TOAST_MS);
  }

  private onKey(event: KeyboardEvent): void {
    switch (event.key) {
      case "f":
      case "F":
        this.action("fullscreen");
        break;
      case "h":
      case "H":
        this.action("flip-h");
        break;
      case "v":
      case "V":
        this.action("flip-v");
        break;
      case "a":
      case "A":
        this.action("rotate");
        break;
      case "s":
      case "S":
        this.action("snapshot");
        break;
      case "r":
      case "R":
        this.action("record");
        break;
      case "m":
      case "M":
        this.action("smooth");
        break;
      case "i":
      case "I":
        this.infoEl.classList.toggle("on");
        break;
      default:
        return;
    }
    event.preventDefault();
  }

  /** Fits the square canvas into whatever space the browser gives us. */
  private fit(): void {
    const style = this.canvas.style;
    const available = Math.max(160, Math.min(window.innerWidth - 24, window.innerHeight - 24));
    style.width = `${available}px`;
    style.height = `${available}px`;
  }
}

new App();
