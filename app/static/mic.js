// Resamples the microphone signal to 16 kHz and packs it as 16-bit samples, 80 ms at a time, the size Deepgram asks for.
// The filter (a windowed sinc) removes everything above 8 kHz first; a plain average folds hiss back into the speech.
const STEP = sampleRate / 16000, WIDE = Math.max(1, STEP), HALF = Math.ceil(16 * WIDE), FINE = 640;
const KERNEL = Float32Array.from({length: HALF * FINE + 1}, (_, i) => {
  const x = i / FINE / WIDE, angle = Math.PI * 0.92 * x;
  return x >= 16 ? 0 : (0.92 / WIDE) * (x ? Math.sin(angle) / angle : 1) * (0.5 + 0.5 * Math.cos(Math.PI * x / 16));
});

registerProcessor('mic', class extends AudioWorkletProcessor {
  past = new Float32Array(2 * HALF); seen = 2 * HALF; next = HALF; out = new Int16Array(1280); at = 0;

  process([input]) {
    const {past, out} = this;
    for (const sample of input[0] || []) {
      past[this.seen++ % past.length] = sample;
      for (; this.next + HALF <= this.seen; this.next += STEP) {
        let sum = 0;
        for (let i = this.seen - past.length; i < this.seen; i++) sum += past[i % past.length] * KERNEL[Math.round(Math.abs(i - this.next) * FINE)];
        out[this.at++] = Math.max(-1, Math.min(1, sum)) * 32767;
        if (this.at === out.length) { this.port.postMessage(out.slice().buffer); this.at = 0; }
      }
    }
    return true;
  }
});
