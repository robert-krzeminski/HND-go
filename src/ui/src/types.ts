// Wire types shared with the go agent.

export interface Telemetry {
  /** accelerometer x, signed int8, 1 g = 64 counts */
  ax: number;
  /** accelerometer y */
  ay: number;
  /** accelerometer z */
  az: number;
  /** the device's own rotation field, raw signed int16 */
  angle: number;
  /** angle scaled by 360/256 */
  degrees: number;
  /** pi-side gravity angle atan2(ay, az), degrees, +-180 */
  gravity: number;
  seq: number;
}

export interface Status {
  connected: boolean;
  stalled: boolean;
  fps: number;
  frames: number;
  videoAge: number;
  uptime: number;
  viewers: number;
}

export type DeviceInfo = Record<string, string>;
