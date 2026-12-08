class MonoPcmProcessor extends AudioWorkletProcessor {
  process(inputs) {
    const firstInput = inputs && inputs[0];
    if (firstInput && firstInput[0] && firstInput[0].length > 0) {
      const copy = new Float32Array(firstInput[0]);
      this.port.postMessage(copy, [copy.buffer]);
    }
    return true;
  }
}

registerProcessor("mono-pcm-processor", MonoPcmProcessor);
