/**
 * Zero-Jitter PCM Ring-Buffer AudioWorkletProcessor (V-11).
 *
 * Accepts 24 kHz (or caller-specified) Int16 / Float32 mono PCM frames via
 * `port.postMessage({ type: "push", samples, sampleRate }, [samples.buffer])`,
 * resamples into the AudioContext's native sample rate using linear interpolation,
 * and plays smoothly without per-chunk AudioBufferSourceNode scheduling jitter.
 *
 * Supports instant 0 ms flush (`{ type: "flush" }`) with a 2 ms micro-fade-out
 * on barge-in to eliminate click/pop artifacts, and emits `{ type: "drained" }`
 * when the ring buffer empties after playback.
 */
class IrisPcmPlaybackProcessor extends AudioWorkletProcessor {
  constructor(options) {
    super();
    const opts = (options && options.processorOptions) || {};
    this.defaultInputRate = Number(opts.inputSampleRate) || 24000;
    const bufferSeconds = Math.max(4, Math.min(30, Number(opts.bufferSeconds) || 16));
    this.capacity = Math.max(sampleRate * bufferSeconds, 240000);
    this.ring = new Float32Array(this.capacity);
    this.readPtr = 0;
    this.writePtr = 0;
    this.buffered = 0;
    this.wasPlaying = false;
    this.lastSample = 0;

    // 2 ms micro-fade-out state on instant barge-in flush to prevent clicks/pops
    this.fadeTotal = Math.max(1, Math.round(sampleRate * 0.002));
    this.fadeRemaining = 0;
    this.fadeStartValue = 0;

    this.port.onmessage = (event) => {
      const msg = event && event.data;
      if (!msg || typeof msg !== "object") return;
      if (msg.type === "flush") {
        this._flush();
      } else if (msg.type === "push" && msg.samples) {
        this._push(msg.samples, Number(msg.sampleRate) || this.defaultInputRate);
      }
    };
  }

  _flush() {
    const hadAudio = this.buffered > 0 || this.wasPlaying;
    this.readPtr = 0;
    this.writePtr = 0;
    this.buffered = 0;
    this.wasPlaying = false;
    if (hadAudio && Math.abs(this.lastSample) > 1e-5) {
      this.fadeStartValue = this.lastSample;
      this.fadeRemaining = this.fadeTotal;
    } else {
      this.fadeRemaining = 0;
      this.lastSample = 0;
    }
  }

  _push(rawSamples, inputRate) {
    let src;
    let isInt16 = false;
    if (rawSamples instanceof Int16Array) {
      src = rawSamples;
      isInt16 = true;
    } else if (rawSamples instanceof Float32Array) {
      src = rawSamples;
    } else if (rawSamples instanceof ArrayBuffer) {
      src = new Int16Array(rawSamples);
      isInt16 = true;
    } else {
      return;
    }

    const srcLen = src.length;
    if (srcLen === 0) return;

    // Cancel any residual flush fade when new audio arrives
    this.fadeRemaining = 0;

    const rate = inputRate > 0 ? inputRate : this.defaultInputRate;
    const scale = isInt16 ? 1 / 32768 : 1;

    if (rate === sampleRate) {
      for (let i = 0; i < srcLen; i++) {
        this._writeSample(src[i] * scale);
      }
    } else {
      const ratio = rate / sampleRate;
      const outLen = Math.max(1, Math.round(srcLen / ratio));
      for (let o = 0; o < outLen; o++) {
        const pos = o * ratio;
        const idx0 = Math.floor(pos);
        const idx1 = Math.min(srcLen - 1, idx0 + 1);
        const frac = pos - idx0;
        const s0 = src[idx0] * scale;
        const s1 = src[idx1] * scale;
        this._writeSample(s0 + (s1 - s0) * frac);
      }
    }

    this.wasPlaying = true;
  }

  _writeSample(val) {
    const clamped = val > 1 ? 1 : val < -1 ? -1 : val;
    if (this.buffered >= this.capacity) {
      // Drop oldest sample on overflow to keep latency bounded
      this.readPtr = (this.readPtr + 1) % this.capacity;
      this.buffered--;
    }
    this.ring[this.writePtr] = clamped;
    this.writePtr = (this.writePtr + 1) % this.capacity;
    this.buffered++;
  }

  process(_inputs, outputs) {
    const output = outputs && outputs[0] && outputs[0][0];
    if (!output) return true;

    const len = output.length;
    for (let i = 0; i < len; i++) {
      if (this.buffered > 0) {
        const s = this.ring[this.readPtr];
        this.readPtr = (this.readPtr + 1) % this.capacity;
        this.buffered--;
        output[i] = s;
        this.lastSample = s;
      } else if (this.fadeRemaining > 0) {
        const gain = this.fadeRemaining / this.fadeTotal;
        const s = this.fadeStartValue * gain;
        output[i] = s;
        this.lastSample = s;
        this.fadeRemaining--;
        if (this.fadeRemaining === 0) {
          this.lastSample = 0;
        }
      } else {
        output[i] = 0;
        this.lastSample = 0;
      }
    }

    if (this.wasPlaying && this.buffered === 0) {
      this.wasPlaying = false;
      this.port.postMessage({ type: "drained" });
    }

    return true;
  }
}

registerProcessor("iris-pcm-playback", IrisPcmPlaybackProcessor);
