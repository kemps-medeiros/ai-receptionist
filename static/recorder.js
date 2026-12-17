// Runs in the audio thread: passes each block of microphone samples to the page, which keeps them
// only while the caller holds the talk button.

class Recorder extends AudioWorkletProcessor {
  process([input]) {
    if (input.length) this.port.postMessage(input[0].slice());
    return true;
  }
}

registerProcessor("recorder", Recorder);
