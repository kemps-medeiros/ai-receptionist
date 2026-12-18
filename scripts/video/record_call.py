"""Record the raw take of the demo video (RF-22, DT-13): the scripted call of call.yaml, with its sound.

    uv run receptionist seed                       # on the day you record: {day} in call.yaml depends on it
    uv run python scripts/video/make_call.py       # the caller's lines, as WAVs
    STAFF_NAME=Dana uv run receptionist serve      # in another terminal, with GOOGLE_CALENDAR_ID set
    uv run --with playwright python scripts/video/record_call.py build/video/call

The stage of record.py (the caller's page on the left, /staff on the right), with the caller's page in
script mode. Headless Chromium records the picture only, so the sound is taken inside the page: every
sound the page plays goes to its speaker and also to a MediaRecorder, which keeps exactly what was
played (the caller's WAVs and the receptionist's answers), with no microphone and nothing else from
the computer. The page waits for staff (?script&staff), and this script clicks Approve on /staff once
the receptionist has finished speaking.

Out: take.webm (picture), take-audio.webm (sound), timeline.log, and timeline.json with the second of
each step and each sound in the picture's time, for scripts/video/video.py.

Paid calls: one call with the receptionist (about four turns of the model the server runs).
"""

import base64
import json
import sys
import time
import wave
from pathlib import Path

from playwright.sync_api import FrameLocator, sync_playwright

from record import SIZE, STAGE, URL, Take, request_for

CALL = Path(__file__).with_name("call.yaml")
SCRIPT_JSON = Path(__file__).resolve().parents[2] / "static" / "script" / "script.json"
QUIET = 1.5  # Seconds of quiet after the receptionist before staff clicks Approve

# Runs in every frame before its own scripts. In the caller's page, each AudioContext also sends what
# reaches its speaker to a recorder, and each sound played is logged with the time it started.
TAP = """
(() => {
  if (location.pathname !== "/") return;
  window.__sounds = [];
  window.__playing = 0;
  window.__quietSince = performance.timeOrigin + performance.now();
  const taps = new Map();
  const connect = AudioNode.prototype.connect;
  function tap(context) {
    if (!taps.has(context)) {
      const node = context.createMediaStreamDestination();
      // A constant zero keeps the stream going between sounds, or the recorder drops the quiet.
      const zero = context.createConstantSource();
      zero.offset.value = 0;
      connect.call(zero, node);
      zero.start();
      const recorder = new MediaRecorder(node.stream, { mimeType: "audio/webm;codecs=opus" });
      const take = { recorder, chunks: [], started: null };
      recorder.ondataavailable = (e) => e.data.size && take.chunks.push(e.data);
      recorder.onstart = () => { take.started = performance.timeOrigin + performance.now(); };
      recorder.start(1000);
      taps.set(context, { node, take });
      (window.__takes ??= []).push(take);
    }
    return taps.get(context).node;
  }
  // The recording starts with the context, so its start is the time of its first sample.
  const Native = window.AudioContext;
  window.AudioContext = class extends Native {
    constructor(...args) {
      super(...args);
      tap(this);
    }
  };
  AudioNode.prototype.connect = function (target, ...rest) {
    const out = connect.call(this, target, ...rest);
    if (target instanceof AudioDestinationNode) connect.call(this, tap(target.context), ...rest);
    return out;
  };
  const start = AudioBufferSourceNode.prototype.start;
  AudioBufferSourceNode.prototype.start = function (when = 0, ...rest) {
    const context = this.context;
    const delay = Math.max(0, when - context.currentTime);
    const at = performance.timeOrigin + performance.now() + delay * 1000;
    window.__sounds.push({ at, seconds: this.buffer ? this.buffer.duration : null });
    window.__playing += 1;
    this.addEventListener("ended", () => {
      window.__playing -= 1;
      window.__quietSince = performance.timeOrigin + performance.now();
    });
    return start.call(this, when, ...rest);
  };
})();
"""

SAVE = """
async () => {
  const out = [];
  for (const take of window.__takes ?? []) {
    if (take.recorder.state !== "inactive") {
      await new Promise((resolve) => { take.recorder.onstop = resolve; take.recorder.stop(); });
    }
    const bytes = new Uint8Array(await new Blob(take.chunks).arrayBuffer());
    let text = "";
    for (let i = 0; i < bytes.length; i += 0x8000) text += String.fromCharCode(...bytes.subarray(i, i + 0x8000));
    out.push({ started: take.started, data: btoa(text) });
  }
  return out;
}
"""


def silent_wav(path: Path) -> Path:
    """The fake microphone hears this, not Chromium's beep. The page keeps it muted anyway."""
    with wave.open(str(path), "wb") as file:
        file.setnchannels(1)
        file.setsampwidth(2)
        file.setframerate(16_000)
        file.writeframes(b"\0\0" * 16_000)
    return path


def main() -> None:
    out = Path(sys.argv[1] if len(sys.argv) > 1 else "build/video/call").resolve()
    out.mkdir(parents=True, exist_ok=True)
    if not SCRIPT_JSON.exists():
        sys.exit("no script: run scripts/video/make_call.py first")
    phone = json.loads(SCRIPT_JSON.read_text())["caller"]
    if request_for(phone):
        sys.exit(f"{phone} already has a request on /staff: reseed and restart the server first")

    stage = STAGE.replace(
        f'<iframe id="caller-frame" src="{URL}/"></iframe>',
        f'<iframe id="caller-frame" src="{URL}/?script&staff" allow="microphone; autoplay"></iframe>',
    )
    assert stage != STAGE
    with sync_playwright() as p:
        browser = p.chromium.launch(args=[
            "--use-fake-ui-for-media-stream",
            "--use-fake-device-for-media-stream",
            f"--use-file-for-fake-audio-capture={silent_wav(out / 'silence.wav')}",
            "--autoplay-policy=no-user-gesture-required",
        ])
        context = browser.new_context(viewport=SIZE, device_scale_factor=2, record_video_dir=out, record_video_size=SIZE)
        context.grant_permissions(["microphone"], origin=URL)
        context.add_init_script(TAP)
        page = context.new_page()
        # The caller's lines sent and the turns the receptionist finished, on the call's WebSocket.
        turns = {"sent": 0, "done": 0}

        def watch(ws) -> None:
            if "/ws/voice" not in ws.url:
                return
            ws.on("framesent", lambda payload: isinstance(payload, bytes) and turns.update(sent=turns["sent"] + 1))
            ws.on("framereceived", lambda payload: isinstance(payload, str) and '"done"' in payload
                  and json.loads(payload).get("type") == "done" and turns.update(done=turns["done"] + 1))

        page.on("websocket", watch)
        epoch0 = time.time()  # The picture starts about here.
        take = Take(page, out)
        caller: FrameLocator = page.frame_locator("#caller-frame")
        staff: FrameLocator = page.frame_locator("#staff-frame")
        frame = None
        try:
            take.mark("start")
            # From the server's origin, so the page may use the (fake) microphone inside its frame.
            page.route(f"{URL}/__stage", lambda route: route.fulfill(body=stage, content_type="text/html"))
            page.goto(f"{URL}/__stage")
            caller.locator("#script:not([hidden])").wait_for()
            staff.locator("#visits tr").first.wait_for()
            frame = next(f for f in page.frames if f.url.startswith(f"{URL}/?script"))
            page.wait_for_timeout(1500)
            take.click(caller.locator("#script"))
            take.mark("Play script clicked")

            deadline = time.monotonic() + 240
            while not (request := request_for(phone)):
                if time.monotonic() > deadline:
                    raise RuntimeError("the receptionist did not send a request to staff")
                page.wait_for_timeout(500)
            take.mark(f"request {request['id']} on /staff: {request['rule']}, {request['reason']}")
            card = staff.locator("article").filter(has_text=request["rule"]).first
            card.wait_for()
            staff.locator("#log tr[data-decision='pending_approval']").first.wait_for()
            take.mark("staff: card and pending row in the log")
            # Staff reads the card while the receptionist tells the caller; Approve comes after she has
            # answered every line so far and gone quiet.
            while not (turns["done"] >= turns["sent"] > 0
                       and frame.evaluate(f"__playing === 0 && Date.now() - __quietSince > {QUIET * 1000}")):
                page.wait_for_timeout(200)
            take.mark("receptionist quiet")
            take.shot("stage-pending")
            take.click(card.locator(".approve"))
            take.mark("APPROVE clicked")
            staff.locator("#log tr[data-decision='approved']").first.wait_for()
            take.mark("staff: approved row in the log")

            # The script goes on by itself: the notice, the caller's last line, the goodbye, End.
            caller.locator("#start:not([disabled])").wait_for(timeout=240_000)
            take.mark("call ended")
            take.glide(SIZE["width"] / 2, SIZE["height"] - 30)
            page.wait_for_timeout(2500)
            take.shot("stage-end")
            take.mark("end")
        finally:
            takes = frame.evaluate(SAVE) if frame else []
            sounds = frame.evaluate("window.__sounds ?? []") if frame else []
            video = page.video
            context.close()
            browser.close()
            if video:
                Path(video.path()).replace(out / "take.webm")
                print(f"video: {out / 'take.webm'}")

    heard = [t for t in takes if t["data"]]
    if len(heard) != 1:
        sys.exit(f"expected the sound of one audio context, got {len(heard)}")
    (out / "take-audio.webm").write_bytes(base64.b64decode(heard[0]["data"]))
    timeline = {
        "audio_starts_at": round(heard[0]["started"] / 1000 - epoch0, 3),
        "sounds": [{"at": round(s["at"] / 1000 - epoch0, 3), "seconds": round(s["seconds"], 3)} for s in sounds],
        "marks": (out / "timeline.log").read_text().splitlines(),
    }
    (out / "timeline.json").write_text(json.dumps(timeline, indent=2) + "\n")
    print(f"sound: {out / 'take-audio.webm'}, {len(sounds)} sounds, starts at {timeline['audio_starts_at']} s")


if __name__ == "__main__":
    main()
