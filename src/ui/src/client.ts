// Transport client: one length-prefixed jpeg stream plus one event stream.

import type { DeviceInfo, Status, Telemetry } from "./types.js";

type FrameHandler = (jpeg: Uint8Array<ArrayBuffer>, seq: number) => void;

const HEADER_LEN = 12;
const RETRY_MS = 1000;

function sleep(ms: number): Promise<void> {
  return new Promise((resolve) => window.setTimeout(resolve, ms));
}

/** Parses one json payload from a server-sent event. */
function parse<T>(data: string): T | null {
  try {
    return JSON.parse(data) as T;
  } catch {
    return null;
  }
}

export class CameraClient {
  private readonly onFrame: FrameHandler;
  private buffer = new Uint8Array(0);
  private abort: AbortController | null = null;
  private events: EventSource | null = null;
  private stopped = true;

  statusHandler: (status: Status) => void = () => {};
  telemetryHandler: (telemetry: Telemetry) => void = () => {};
  infoHandler: (info: DeviceInfo) => void = () => {};
  linkHandler: (up: boolean, detail: string) => void = () => {};

  constructor(onFrame: FrameHandler) {
    this.onFrame = onFrame;
  }

  start(): void {
    this.stopped = false;
    this.openEvents();
    void this.openFrames();
  }

  stop(): void {
    this.stopped = true;
    this.abort?.abort();
    this.abort = null;
    this.events?.close();
    this.events = null;
  }

  private openEvents(): void {
    const events = new EventSource("/api/events");
    this.events = events;

    events.addEventListener("status", (event) => {
      const status = parse<Status>((event as MessageEvent<string>).data);
      if (status) this.statusHandler(status);
    });
    events.addEventListener("telemetry", (event) => {
      const telemetry = parse<Telemetry>((event as MessageEvent<string>).data);
      if (telemetry) this.telemetryHandler(telemetry);
    });
    events.addEventListener("info", (event) => {
      const info = parse<DeviceInfo>((event as MessageEvent<string>).data);
      if (info) this.infoHandler(info);
    });
    events.onopen = () => this.linkHandler(true, "events open");
    events.onerror = () => this.linkHandler(false, "events disconnected");
  }

  /** Reconnects forever: the agent may be restarted at any time. */
  private async openFrames(): Promise<void> {
    while (!this.stopped) {
      this.abort = new AbortController();
      try {
        const response = await fetch("/api/stream", {
          signal: this.abort.signal,
          cache: "no-store",
        });
        if (!response.ok || !response.body) {
          throw new Error(`stream http ${response.status}`);
        }
        this.linkHandler(true, "stream open");

        const reader = response.body.getReader();
        for (;;) {
          const { value, done } = await reader.read();
          if (done) break;
          if (value) this.consume(value);
        }
      } catch (error) {
        if (this.stopped) return;
        this.linkHandler(false, String(error));
      }
      if (this.stopped) return;
      this.buffer = new Uint8Array(0);
      await sleep(RETRY_MS);
    }
  }

  /** Splits the byte stream into [u32 length][u64 seq][jpeg] records. */
  private consume(chunk: Uint8Array): void {
    const merged = new Uint8Array(this.buffer.length + chunk.length);
    merged.set(this.buffer, 0);
    merged.set(chunk, this.buffer.length);
    this.buffer = merged;

    for (;;) {
      if (this.buffer.length < HEADER_LEN) return;
      const view = new DataView(this.buffer.buffer, this.buffer.byteOffset, HEADER_LEN);
      const length = view.getUint32(0);
      const seq = Number(view.getBigUint64(4));
      if (this.buffer.length < HEADER_LEN + length) return;

      const jpeg = new Uint8Array(length);
      jpeg.set(this.buffer.subarray(HEADER_LEN, HEADER_LEN + length));
      this.buffer = this.buffer.slice(HEADER_LEN + length);
      this.onFrame(jpeg, seq);
    }
  }
}
