// Transport client: one length-prefixed jpeg stream plus one event stream.
const HEADER_LEN = 12;
const RETRY_MS = 1000;
function sleep(ms) {
    return new Promise((resolve) => window.setTimeout(resolve, ms));
}
/** Parses one json payload from a server-sent event. */
function parse(data) {
    try {
        return JSON.parse(data);
    }
    catch {
        return null;
    }
}
export class CameraClient {
    constructor(onFrame) {
        this.buffer = new Uint8Array(0);
        this.abort = null;
        this.events = null;
        this.stopped = true;
        this.statusHandler = () => { };
        this.telemetryHandler = () => { };
        this.infoHandler = () => { };
        this.linkHandler = () => { };
        this.onFrame = onFrame;
    }
    start() {
        this.stopped = false;
        this.openEvents();
        void this.openFrames();
    }
    stop() {
        this.stopped = true;
        this.abort?.abort();
        this.abort = null;
        this.events?.close();
        this.events = null;
    }
    openEvents() {
        const events = new EventSource("/api/events");
        this.events = events;
        events.addEventListener("status", (event) => {
            const status = parse(event.data);
            if (status)
                this.statusHandler(status);
        });
        events.addEventListener("telemetry", (event) => {
            const telemetry = parse(event.data);
            if (telemetry)
                this.telemetryHandler(telemetry);
        });
        events.addEventListener("info", (event) => {
            const info = parse(event.data);
            if (info)
                this.infoHandler(info);
        });
        events.onopen = () => this.linkHandler(true, "events open");
        events.onerror = () => this.linkHandler(false, "events disconnected");
    }
    /** Reconnects forever: the agent may be restarted at any time. */
    async openFrames() {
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
                    if (done)
                        break;
                    if (value)
                        this.consume(value);
                }
            }
            catch (error) {
                if (this.stopped)
                    return;
                this.linkHandler(false, String(error));
            }
            if (this.stopped)
                return;
            this.buffer = new Uint8Array(0);
            await sleep(RETRY_MS);
        }
    }
    /** Splits the byte stream into [u32 length][u64 seq][jpeg] records. */
    consume(chunk) {
        const merged = new Uint8Array(this.buffer.length + chunk.length);
        merged.set(this.buffer, 0);
        merged.set(chunk, this.buffer.length);
        this.buffer = merged;
        for (;;) {
            if (this.buffer.length < HEADER_LEN)
                return;
            const view = new DataView(this.buffer.buffer, this.buffer.byteOffset, HEADER_LEN);
            const length = view.getUint32(0);
            const seq = Number(view.getBigUint64(4));
            if (this.buffer.length < HEADER_LEN + length)
                return;
            const jpeg = new Uint8Array(length);
            jpeg.set(this.buffer.subarray(HEADER_LEN, HEADER_LEN + length));
            this.buffer = this.buffer.slice(HEADER_LEN + length);
            this.onFrame(jpeg, seq);
        }
    }
}
