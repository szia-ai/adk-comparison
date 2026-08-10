// AudioWorklet: Float32 mic frames -> Int16 PCM @16kHz posted to the main thread.
// If the AudioContext refused 16 kHz (Safari), we decimate linearly here.
class PcmCaptureProcessor extends AudioWorkletProcessor {
  constructor() {
    super();
    this.targetRate = 16000;
    this.buffer = [];
    this.samplesPerChunk = Math.round(this.targetRate * 0.04); // 40 ms
  }

  process(inputs) {
    const channel = inputs[0] && inputs[0][0];
    if (!channel) return true;

    let samples = channel;
    if (sampleRate !== this.targetRate) {
      const ratio = sampleRate / this.targetRate;
      const outLength = Math.floor(channel.length / ratio);
      const out = new Float32Array(outLength);
      for (let i = 0; i < outLength; i++) {
        const pos = i * ratio;
        const left = Math.floor(pos);
        const right = Math.min(left + 1, channel.length - 1);
        const frac = pos - left;
        out[i] = channel[left] * (1 - frac) + channel[right] * frac;
      }
      samples = out;
    }

    for (let i = 0; i < samples.length; i++) this.buffer.push(samples[i]);
    while (this.buffer.length >= this.samplesPerChunk) {
      const chunk = this.buffer.splice(0, this.samplesPerChunk);
      const pcm = new Int16Array(chunk.length);
      for (let i = 0; i < chunk.length; i++) {
        const s = Math.max(-1, Math.min(1, chunk[i]));
        pcm[i] = s < 0 ? s * 0x8000 : s * 0x7fff;
      }
      this.port.postMessage(pcm.buffer, [pcm.buffer]);
    }
    return true;
  }
}

registerProcessor("pcm-capture", PcmCaptureProcessor);
