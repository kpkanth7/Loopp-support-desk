class MicProcessor extends AudioWorkletProcessor {
  constructor() {
    super();
    this.samples = new Int16Array(960);
    this.index = 0;
  }
  process(inputs) {
    const input = inputs[0]?.[0];
    if (input) {
      for (const sample of input) {
        this.samples[this.index++] = Math.max(-1, Math.min(1, sample)) * 32767;
        if (this.index === this.samples.length) {
          this.port.postMessage(this.samples.buffer, [this.samples.buffer]);
          this.samples = new Int16Array(960);
          this.index = 0;
        }
      }
    }
    return true;
  }
}
registerProcessor("loopp-mic", MicProcessor);
