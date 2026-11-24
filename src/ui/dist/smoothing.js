// Rotation smoothing.
//
// atan2(ay, az) is periodic, so the filter works on the shortest signed error
// rather than on a running sum of steps: an accumulator keeps every lost or
// mis-measured step forever, which shows up as the picture being a few degrees
// off after a couple of turns, and it never recovers.
/** Largest believable error between the filter and the measurement, degrees.
 *  A single sample further away than this is a glitch; if it persists, it is
 *  real motion (or the camera was turned faster than the hold allows). */
const MAX_STEP_DEG = 60;
/** How many consecutive large errors it takes before the filter believes them.
 *  5 samples at 17 Hz is ~0.3 s, long enough to reject a spike, short enough
 *  that a fast turn is followed. */
const HOLD_SAMPLES = 5;
/** accel counts below this mean gravity is nearly parallel to the lens axis:
 *  the angle is not defined there, atan2 returns noise. */
const SINGULAR_COUNTS = 22;
/** Easter egg, unlocked only with mirror + flip + auto-rotate + smooth all on:
 *  when the angle is undefined the image is spun like a record, 33 1/3 rpm to
 *  start with, and that speed is multiplied every second. */
const SPIN_DEG_PER_SEC = 200;
const SPIN_GROWTH_PER_SEC = 1.2;
/** Cap: 1500 deg/s is ~4 rev/s, still readable at 17 fps; beyond that it is a
 *  strobe, and the number would climb without bound (1.2^30 is 237x). */
const SPIN_MAX_DEG_PER_SEC = 1500;
export class AngleSmoother {
    /**
     * @param tauMs low-pass time constant. 0.15 s trails a 200 deg/s pan by
     *              about 25 deg, which is the point where the lag stops being
     *              visible; the 8-bit sensor cannot resolve better than ~1 deg
     *              per count anyway.
     */
    constructor(tauMs = 150) {
        this.tauMs = tauMs;
        this.value = null;
        this.big = 0;
        this.held = 0;
        this.lastMs = 0;
        this.spinNow = false;
        this.spinRate = SPIN_DEG_PER_SEC;
        this.spins = 0;
    }
    /** Current filtered angle in degrees. */
    get current() {
        return this.value ?? 0;
    }
    /** Number of samples rejected as glitches, for debugging. */
    get holds() {
        return this.held;
    }
    /** True only while the easter egg is actually spinning the image. */
    get spinning() {
        return this.spinNow;
    }
    /** Current spin speed in deg/s, for debugging. */
    get rate() {
        return this.spinRate;
    }
    /** Number of separate stretches spent spinning, so the ui can say it once. */
    get spinCount() {
        return this.spins;
    }
    /** Restart from a known angle, e.g. when smoothing is switched on. */
    reset(deg) {
        this.value = deg;
        this.big = 0;
        this.held = 0;
        this.lastMs = 0;
        this.spinNow = false;
        this.spinRate = SPIN_DEG_PER_SEC;
    }
    /**
     * Feeds one sample and returns the filtered angle.
     *
     * @param raw       gravity angle in degrees, +-180
     * @param nowMs     monotonic timestamp
     * @param reliable  false when gravity is too close to the lens axis
     * @param easterEgg true only when mirror, flip, auto-rotate and smooth are
     *                  all on; otherwise an unusable angle is simply held
     */
    push(raw, nowMs, reliable, easterEgg = false) {
        if (this.value === null) {
            this.reset(raw);
            this.lastMs = nowMs;
            return raw;
        }
        const dt = this.lastMs === 0 ? 0 : Math.max(0.001, Math.min((nowMs - this.lastMs) / 1000, 0.5));
        this.lastMs = nowMs;
        if (!reliable) {
            // gravity is parallel to the lens axis, so no angle exists. Hidden
            // behaviour unless the four toggles are on: then spin up instead.
            if (!easterEgg) {
                this.spinNow = false;
                this.spinRate = SPIN_DEG_PER_SEC;
                return this.value;
            }
            if (!this.spinNow) {
                this.spins++;
                this.spinRate = SPIN_DEG_PER_SEC;
                this.spinNow = true;
            }
            this.spinRate = Math.min(SPIN_MAX_DEG_PER_SEC, this.spinRate * Math.pow(SPIN_GROWTH_PER_SEC, dt));
            this.value = normalizeDegrees(this.value + this.spinRate * dt);
            return this.value;
        }
        this.spinNow = false;
        this.spinRate = SPIN_DEG_PER_SEC;
        // shortest way round: this is what makes the filter wrap-proof, and what
        // stops an error from accumulating over repeated turns
        const err = normalizeDegrees(raw - this.value);
        if (Math.abs(err) > MAX_STEP_DEG) {
            this.big++;
            if (this.big < HOLD_SAMPLES) {
                this.held++;
                return this.value;
            }
        }
        else {
            this.big = 0;
        }
        if (dt > 0) {
            this.value = normalizeDegrees(this.value + (1 - Math.exp(-dt / (this.tauMs / 1000))) * err);
        }
        return this.value;
    }
}
/** True when the accelerometer has enough horizontal gravity to define an angle. */
export function gravityIsReliable(ay, az) {
    return Math.hypot(ay, az) >= SINGULAR_COUNTS;
}
/** Maps any unwrapped angle back to -180..180 for display. */
export function normalizeDegrees(deg) {
    let a = deg % 360;
    if (a > 180)
        a -= 360;
    if (a < -180)
        a += 360;
    return a;
}
