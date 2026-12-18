// The customer's page: one WebSocket per conversation, a chat (/ws/chat) or a call (/ws/voice).
// See `chat` and `call` in app.py for the messages.
//
// In a call the caller talks hands-free: a voice detector in the page (vad-web, DT-06) finds where
// they stop and sends what they said. It listens only on the caller's turn, and the microphone is
// muted at all other times, so what the receptionist says never goes back as the caller's speech
// (D-12). Holding the talk button (or the space bar) still works, and is all there is when
// hands-free is off or the detector could not load.
//
// Script mode, for the video (RF-22): with ?script in the address, "Play script" makes the call of
// scripts/video/call.yaml with no one at the keyboard. The caller's lines are WAVs made beforehand
// (scripts/video/make_call.py) in a synthetic voice; each is played on the speaker, then sent on the
// same WebSocket as speech the page heard. The microphone stays muted, and the receptionist hears,
// thinks and talks as in any call. The script approves the request that it causes, as staff would on
// /staff, through the same API. With ?script&staff it leaves that to whoever is on /staff and waits
// for the decision (scripts/video/record_call.py clicks Approve there).

const $ = (id) => document.getElementById(id);
const [callerForm, caller, start, callButton, scriptButton, end, callControls, talk, handsFree] =
  ["caller-form", "caller", "start", "call", "script", "end", "call-controls", "talk", "hands-free"].map($);
const [transcript, messageForm, messageFields, message] =
  ["transcript", "message-form", "message-fields", "message"].map($);

const RATE = 16_000; // What the server's speech to text takes: 16 kHz mono WAV.
const SHORTEST = 0.3; // Seconds. A shorter press is taken as a slip, not speech.
// The voice detector's settings, from the spike (DT-06): it waits 1.2 s of silence before it sends.
const DETECTOR = {
  model: "v5", positiveSpeechThreshold: 0.3, negativeSpeechThreshold: 0.25, minSpeechMs: 400, redemptionMs: 1200,
};
const VENDOR = "/static/vendor/vad/";
const SCRIPT = "/static/script/";
const scripted = new URLSearchParams(location.search).has("script");
const staffDecides = new URLSearchParams(location.search).has("staff");

let socket = null;
let answer = null; // The paragraph that the agent is writing.
let busy = false; // From what the caller said or typed until the server is done answering.
let ending = false;
let voice = null; // During a call: the audio context, the microphone and what is being played.

async function loadCallers() {
  const selected = caller.value;
  const response = await fetch("/api/callers");
  if (!response.ok) throw new Error(`/api/callers: ${response.status}`);
  const { customers, new_caller } = await response.json();
  caller.replaceChildren(...customers.map(({ name, phone }) => new Option(`${name} (${phone})`, phone)));
  if (new_caller) caller.add(new Option(`New caller (${new_caller})`, new_caller));
  // After a new caller's conversation, this selects the customer that they became.
  if (customers.some(({ phone }) => phone === selected)) caller.value = selected;
}

function add(kind, text = "") {
  const paragraph = document.createElement("p");
  paragraph.className = kind;
  paragraph.textContent = text;
  transcript.append(paragraph);
  transcript.scrollTop = transcript.scrollHeight;
  return paragraph;
}

// The caller's turn: typing, and in a call talking, once the answer is over and has been heard.
function update() {
  const open = socket?.readyState === WebSocket.OPEN && !ending;
  const free = open && !busy && !(voice && (voice.speaking > 0 || voice.recording));
  if (free && messageFields.disabled && !voice) setTimeout(() => message.focus());
  messageFields.disabled = !free;
  talk.disabled = !(free || voice?.recording);
  if (voice?.detector) listen(free && handsFree.checked);
  talk.textContent = voice?.recording ? "Release to send"
    : voice?.speaking > 0 ? "Listening to the receptionist…"
    : voice?.hearing ? "Hearing you…"
    : voice?.listening ? "Talk now, or hold to talk"
    : "Hold to talk";
}

// Hands-free: starts or pauses the voice detector, one change at a time, as the caller's turn
// comes and goes. Pausing drops what it had heard so far.
function listen(on) {
  const state = voice;
  if (state.listening === on) return;
  state.listening = on;
  state.hearing = false;
  state.microphone.enabled = on || state.recording;
  state.switching = state.switching.then(async () => {
    const { detector } = state;
    if (state.closed) return;
    if (state.listening && !detector.listening) await detector.start();
    else if (!state.listening && detector.listening) await detector.pause();
  }).catch((error) => console.error("voice detector:", error));
}

// What the detector heard, as 16 kHz samples, once the caller stopped talking.
function heard(state, samples) {
  state.hearing = false;
  if (voice !== state) return;
  if (state.listening) send([samples], RATE);
  else update();
}

function showOpen(open, kind) {
  caller.disabled = open;
  start.hidden = callButton.hidden = open;
  scriptButton.hidden = open || !scripted;
  end.hidden = !open;
  end.disabled = false;
  end.textContent = kind === "call" ? "End call" : "End chat";
  callControls.hidden = !(open && kind === "call");
  if (open && kind === "call") {
    handsFree.disabled = !voice.detector;
    handsFree.checked = Boolean(voice.detector); // On at the start of each call, if it loaded.
  }
}

// Answers, as JSON. In a call each {"type": "audio"} is followed by its WAV, as a binary message.
function receive(data) {
  const { type, text } = data;
  if (type === "transcript") {
    const said = transcript.querySelector(".customer.pending");
    if (text) {
      said.textContent = text;
      said.classList.remove("pending");
      answer = add("agent");
    } else {
      said.remove();
      add("note", voice?.listening || (voice?.detector && handsFree.checked)
        ? "I did not catch that. Please say it again."
        : "I did not hear anything. Hold the button while you talk.");
    }
    return;
  }
  if (type === "text") {
    answer.textContent += text;
    transcript.scrollTop = transcript.scrollHeight;
    return;
  }
  if (type === "audio") {
    if (voice.recording) {
      // A notice from staff, spoken between turns: the receptionist must not be recorded as the caller.
      voice.recording = false;
      voice.microphone.enabled = false;
      voice.blocks = [];
      add("note", "The receptionist started talking. Hold the button again when they are done.");
    } else if (voice.hearing) {
      add("note", "The receptionist started talking. Say that again when they are done.");
    }
    voice.speaking += 1;
    if (data.kind === "notice") voice.notices += 1;
    update();
    return;
  }
  if (type === "timings") {
    console.debug("voice turn, in seconds:", data);
    return;
  }
  if (type === "notice") {
    // What staff decided. If a message was sent meanwhile, the notice still came before it.
    const notice = add("agent", text);
    const asked = transcript.querySelector(".customer.pending") ?? answer?.previousElementSibling;
    if (busy && asked) asked.before(notice);
    return;
  }
  if (type === "error") add("note", "Something went wrong. Please say or send that again.");
  if (type === "done") {
    transcript.querySelector(".customer.pending")?.remove();
    if (answer && !answer.textContent) answer.remove();
    answer = null;
    busy = false;
    update();
  }
}

// One sentence of speech, played after the ones before it, in the order the server sent them.
function play(wav) {
  voice.playing = voice.playing.then(async () => {
    try {
      const buffer = await voice.context.decodeAudioData(wav);
      const source = voice.context.createBufferSource();
      source.buffer = buffer;
      source.connect(voice.context.destination);
      const at = Math.max(voice.context.currentTime, voice.until);
      voice.until = at + buffer.duration;
      await new Promise((resolve) => {
        source.addEventListener("ended", resolve);
        source.start(at);
      });
    } catch (error) {
      console.error("could not play a sentence:", error);
    } finally {
      voice.speaking -= 1;
      update();
    }
  });
}

// 16-bit mono WAV at 16 kHz, from blocks of samples at the audio context's rate.
function wav(blocks, rate) {
  const samples = new Float32Array(blocks.reduce((sum, block) => sum + block.length, 0));
  let offset = 0;
  for (const block of blocks) {
    samples.set(block, offset);
    offset += block.length;
  }
  const step = rate / RATE;
  const length = Math.floor(samples.length / step);
  const view = new DataView(new ArrayBuffer(44 + length * 2));
  const text = (at, value) => [...value].forEach((char, i) => view.setUint8(at + i, char.charCodeAt(0)));
  text(0, "RIFF");
  view.setUint32(4, 36 + length * 2, true);
  text(8, "WAVEfmt ");
  view.setUint32(16, 16, true); // The size of the format chunk
  view.setUint16(20, 1, true); // PCM
  view.setUint16(22, 1, true); // Mono
  view.setUint32(24, RATE, true);
  view.setUint32(28, RATE * 2, true); // Bytes per second
  view.setUint16(32, 2, true); // Bytes per frame
  view.setUint16(34, 16, true); // Bits per sample
  text(36, "data");
  view.setUint32(40, length * 2, true);
  for (let i = 0; i < length; i++) {
    // The mean of the samples that make up each output sample, which also filters out what 16 kHz cannot hold.
    const from = Math.floor(i * step);
    const to = Math.max(from + 1, Math.floor((i + 1) * step));
    let sum = 0;
    for (let j = from; j < to; j++) sum += samples[j];
    const value = Math.max(-1, Math.min(1, sum / (to - from)));
    view.setInt16(44 + i * 2, value * 0x7fff, true);
  }
  return view.buffer;
}

function startTalking() {
  if (!voice || talk.disabled || voice.recording) return;
  voice.blocks = [];
  voice.recording = true;
  voice.microphone.enabled = true;
  update();
}

function stopTalking() {
  if (!voice?.recording) return;
  voice.recording = false;
  voice.microphone.enabled = false;
  const blocks = voice.blocks;
  voice.blocks = [];
  update();
  const seconds = blocks.reduce((sum, block) => sum + block.length, 0) / voice.context.sampleRate;
  if (seconds < SHORTEST) {
    add("note", "Hold the button while you talk, and let go when you are done.");
    return;
  }
  send(blocks, voice.context.sampleRate);
}

function send(blocks, rate) {
  sendWav(wav(blocks, rate));
}

function sendWav(data) {
  add("customer pending"); // Filled in when the transcript comes.
  socket.send(data);
  busy = true;
  update();
}

async function openVoice(context) {
  await context.audioWorklet.addModule("/static/recorder.js");
  const stream = await navigator.mediaDevices.getUserMedia({
    audio: { channelCount: 1, echoCancellation: true, noiseSuppression: true, autoGainControl: true },
  });
  const [microphone] = stream.getAudioTracks();
  microphone.enabled = false; // Muted until it is the caller's turn.
  const recorder = new AudioWorkletNode(context, "recorder");
  const state = {
    context, stream, microphone, blocks: [], recording: false,
    speaking: 0, playing: Promise.resolve(), until: 0, notices: 0,
    detector: null, listening: false, hearing: false, switching: Promise.resolve(), closed: false,
  };
  recorder.port.addEventListener("message", ({ data }) => {
    if (state.recording) state.blocks.push(data);
  });
  recorder.port.start();
  context.createMediaStreamSource(stream).connect(recorder);
  recorder.connect(context.destination); // Silent; it only keeps the recorder running.
  try {
    // It shares the page's microphone and audio context; pausing it must not stop the microphone.
    state.detector = await vad.MicVAD.new({
      ...DETECTOR, baseAssetPath: VENDOR, onnxWASMBasePath: VENDOR, startOnLoad: false,
      audioContext: context, getStream: async () => stream, pauseStream: async () => {}, resumeStream: async () => stream,
      onSpeechStart: () => {
        state.hearing = state.listening;
        if (voice === state) update();
      },
      onVADMisfire: () => {
        state.hearing = false;
        if (voice === state) update();
      },
      onSpeechEnd: (samples) => heard(state, samples),
    });
  } catch (error) {
    console.error("hands-free is not available:", error);
  }
  return state;
}

function closeVoice() {
  if (!voice) return;
  const state = voice;
  voice = null;
  state.closed = true;
  state.stream.getTracks().forEach((track) => track.stop());
  state.switching.then(() => state.detector?.destroy()).catch(() => {}).finally(() => state.context.close());
}

function connect(kind) {
  ending = false;
  answer = null;
  busy = false;
  showOpen(true, kind);
  socket = new WebSocket(`/ws/${kind === "call" ? "voice" : "chat"}?${new URLSearchParams({ phone: caller.value })}`);
  socket.binaryType = "arraybuffer";
  socket.addEventListener("open", () => {
    const who = caller.selectedOptions[0].text;
    add("note", kind !== "call" ? `Chat started as ${who}.`
      : voice.detector ? `Call started as ${who}. Just talk; the receptionist answers when you pause. You can also hold the button, or the space bar.`
      : `Call started as ${who}. Hands-free could not load, so hold the button, or the space bar, while you talk.`);
    update();
  });
  socket.addEventListener("message", ({ data }) => (typeof data === "string" ? receive(JSON.parse(data)) : play(data)));
  socket.addEventListener("close", () => closed(kind));
}

async function closed(kind) {
  transcript.querySelector(".customer.pending")?.remove();
  if (answer && !answer.textContent) answer.remove();
  answer = null;
  busy = false;
  closeVoice();
  update();
  add("note", ending ? `The ${kind} has ended.` : "The connection was lost.");
  try {
    await loadCallers();
  } catch {
    // The server is gone. The list already on the page still works when it comes back.
  }
  showOpen(false);
}

callerForm.addEventListener("submit", (event) => {
  event.preventDefault();
  transcript.replaceChildren();
  connect("chat");
});

// Whether the call started. Run it from a click: the user's gesture lets the page play sound
// (the autoplay policy), and the audio context is made before anything is awaited.
async function startCall() {
  const context = new AudioContext();
  transcript.replaceChildren();
  callButton.disabled = start.disabled = scriptButton.disabled = true;
  try {
    voice = await openVoice(context);
  } catch (error) {
    context.close();
    add("note", error.name === "NotAllowedError"
      ? "The microphone is blocked. Allow it for this page to make a call."
      : "Could not use the microphone. Check that one is connected.");
    return false;
  } finally {
    callButton.disabled = start.disabled = scriptButton.disabled = false;
  }
  connect("call");
  return true;
}

callButton.addEventListener("click", startCall);

const sleep = (ms) => new Promise((resolve) => setTimeout(resolve, ms));

// Waits until test() is true, checking every 100 ms. Throws if the call ends or it takes too long.
async function until(test, what, seconds = 120) {
  const state = voice;
  for (const deadline = Date.now() + seconds * 1000; !test();) {
    if (voice !== state || socket.readyState > WebSocket.OPEN) throw new Error("the call ended");
    if (Date.now() > deadline) throw new Error(`waited ${seconds} s for ${what}`);
    await sleep(100);
  }
}

// The caller's turn, once it has lasted `pause` seconds: the answer, or the notice, has been heard.
async function callerTurn(pause) {
  let since = null;
  await until(() => {
    const free = socket.readyState === WebSocket.OPEN && !busy && voice.speaking === 0 && !voice.recording;
    since = free ? since ?? Date.now() : null;
    return free && Date.now() - since >= pause * 1000;
  }, "the caller's turn");
}

// A line of the caller: heard on the speaker, then sent as what the page heard.
async function sayLine(data) {
  busy = true; // No typing or talking while the line plays.
  update();
  const source = voice.context.createBufferSource();
  source.buffer = await voice.context.decodeAudioData(data.slice(0)); // decodeAudioData takes the bytes.
  source.connect(voice.context.destination);
  await new Promise((resolve) => {
    source.addEventListener("ended", resolve);
    source.start();
  });
  sendWav(data);
}

// This caller's pending request on /staff, or undefined.
async function pendingRequest(phone) {
  const response = await fetch("/api/approvals");
  if (!response.ok) throw new Error(`/api/approvals: ${response.status}`);
  return (await response.json()).requests.find(({ customer }) => customer.phone === phone);
}

// What staff would do on /staff: approve this caller's request, `wait` seconds after it shows up,
// then wait for the receptionist to start telling the caller. With ?script&staff, someone on /staff
// decides instead, and this waits for it.
async function approveRequest(phone, wait) {
  const notices = voice.notices;
  let request = null;
  for (const deadline = Date.now() + 30_000; !request; await sleep(500)) {
    request = await pendingRequest(phone);
    if (!request && Date.now() > deadline) throw new Error("no request on /staff for this caller");
  }
  if (staffDecides) {
    for (const deadline = Date.now() + 120_000; await pendingRequest(phone); await sleep(500)) {
      if (Date.now() > deadline) throw new Error("no one decided on /staff");
    }
    await until(() => voice.notices > notices, "the receptionist to tell the caller");
    return;
  }
  await sleep(wait * 1000);
  const response = await fetch(`/api/approvals/${request.id}/approve`, { method: "POST" });
  if (!response.ok) throw new Error(`approving request ${request.id}: ${response.status}`);
  await until(() => voice.notices > notices, "the receptionist to tell the caller");
}

async function playScript() {
  let script, lines;
  try {
    const response = await fetch(`${SCRIPT}script.json`, { cache: "no-store" });
    if (!response.ok) throw new Error(`script.json: ${response.status}`);
    script = await response.json();
    lines = await Promise.all(script.steps.map(async ({ wav }) => {
      if (!wav) return null;
      const response = await fetch(SCRIPT + wav, { cache: "no-store" });
      if (!response.ok) throw new Error(`${wav}: ${response.status}`);
      return response.arrayBuffer();
    }));
  } catch (error) {
    console.error("script:", error);
    add("note", "There is no script to play. Make it with: uv run python scripts/video/make_call.py");
    return;
  }
  caller.value = script.caller;
  if (caller.value !== script.caller) {
    add("note", `The script's caller, ${script.caller}, is not in the list. Reseed the database.`);
    return;
  }
  if (!(await startCall())) return;
  handsFree.checked = false; // The detector stays paused and the microphone muted.
  handsFree.disabled = true;
  update();
  try {
    for (const [i, step] of script.steps.entries()) {
      if (step.approve !== undefined) {
        await approveRequest(script.caller, step.approve);
        continue;
      }
      await callerTurn(script.pause);
      if (step.end) end.click();
      else await sayLine(lines[i]);
    }
  } catch (error) {
    console.error("script:", error);
    if (voice) add("note", `The script stopped: ${error.message}.`);
  }
}

scriptButton.addEventListener("click", playScript);

messageForm.addEventListener("submit", (event) => {
  event.preventDefault();
  const text = message.value.trim();
  if (!text) return;
  add("customer", text);
  answer = add("agent");
  socket.send(JSON.stringify({ type: "text", text }));
  message.value = "";
  busy = true;
  update();
});

handsFree.addEventListener("change", update);

end.addEventListener("click", () => {
  if (socket.readyState !== WebSocket.OPEN) {
    socket.close();
    return;
  }
  if (voice?.recording) {
    voice.recording = false;
    voice.microphone.enabled = false;
  }
  ending = true;
  end.disabled = true;
  update();
  add("note", "Ending…"); // The server closes the connection after saving the summary.
  socket.send(JSON.stringify({ type: "end" }));
});

talk.addEventListener("pointerdown", (event) => {
  talk.setPointerCapture(event.pointerId);
  startTalking();
});
talk.addEventListener("pointerup", stopTalking);
talk.addEventListener("pointercancel", stopTalking);
talk.addEventListener("contextmenu", (event) => event.preventDefault()); // A long touch is not a menu.

// The space bar, held anywhere but in the message box.
document.addEventListener("keydown", (event) => {
  if (event.code !== "Space" || !voice || event.target === message) return;
  event.preventDefault();
  if (!event.repeat) startTalking();
});
document.addEventListener("keyup", (event) => {
  if (event.code !== "Space" || !voice || event.target === message) return;
  event.preventDefault();
  stopTalking();
});

try {
  await loadCallers();
  start.disabled = callButton.disabled = scriptButton.disabled = false;
  scriptButton.hidden = !scripted;
} catch {
  add("note", "Could not load the callers. Reload the page to try again.");
}
