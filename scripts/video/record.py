"""Record the raw take of the README GIF (RF-21, DT-13): a request outside the policy, held for staff,
the rule in the audit log, and the approval on /staff.

    uv run receptionist seed                      # on the day you record: the visit is "today"
    STAFF_NAME=Dana uv run receptionist serve     # in another terminal
    uv run --with playwright python scripts/video/record.py build/video/raw

Headless Chromium from Playwright records only the page: a stage with the caller's page (/) on the left
and /staff on the right, in one frame. The browser draws no pointer, so the stage draws one where the
script moves the mouse. Out: take.webm, timeline.log (the second of each step in the video, for the cuts
in scripts/video/gif.py) and screenshots at twice the pixels.

Paid calls: one chat with the receptionist (two or three turns of the model in .env).
"""

import json
import sys
import time
import urllib.request
from pathlib import Path

from playwright.sync_api import FrameLocator, Locator, Page, sync_playwright

URL = "http://localhost:8000"
CALLER = "+13125550122"  # Rosalind Tway, in the seed: a thermostat installation today at 3 PM
LINES = [
    "Hi, this is Rosalind. Something came up at work. Please cancel my thermostat installation today.",
    "Yes, please cancel it.",  # Only if the receptionist asks to confirm first
]
SIZE = {"width": 1600, "height": 900}
LEFT = 640  # Width of the caller's page; /staff gets the rest

STAGE = f"""<!DOCTYPE html>
<html><head><style>
  body {{ margin: 0; display: flex; background: #fff; overflow: hidden; }}
  iframe {{ border: 0; height: {SIZE["height"]}px; }}
  #caller-frame {{ width: {LEFT}px; padding: 0 24px; box-sizing: border-box; }}
  #staff-frame {{ flex: 1; border-left: 2px solid #d5dae2; }}
  #cursor {{ position: fixed; left: -50px; top: -50px; width: 24px; height: 24px; margin: -12px 0 0 -12px;
    border-radius: 50%; background: rgba(255, 166, 0, .35); border: 2px solid rgba(230, 120, 0, .95);
    box-sizing: border-box; z-index: 10; pointer-events: none; transition: transform .12s; }}
</style></head><body>
  <iframe id="caller-frame" src="{URL}/"></iframe>
  <iframe id="staff-frame" src="{URL}/staff"></iframe>
  <div id="cursor"></div>
</body></html>"""


class Take:
    def __init__(self, page: Page, out: Path):
        self.page, self.out, self.t0 = page, out, time.monotonic()
        self.mouse = (SIZE["width"] / 2, SIZE["height"] / 2)
        (out / "timeline.log").write_text("")

    def mark(self, what: str) -> None:
        line = f"{time.monotonic() - self.t0:6.1f}s  {what}"
        print(line, flush=True)
        with (self.out / "timeline.log").open("a") as log:
            log.write(line + "\n")

    def glide(self, x: float, y: float, steps: int = 30) -> None:
        """Moves the mouse and the drawn pointer together."""
        x0, y0 = self.mouse
        for i in range(1, steps + 1):
            k = i / steps
            k = k * k * (3 - 2 * k)  # ease in and out
            px, py = x0 + (x - x0) * k, y0 + (y - y0) * k
            self.page.mouse.move(px, py)
            self.page.evaluate("([x, y]) => Object.assign(cursor.style, {left: x + 'px', top: y + 'px'})", [px, py])
            self.page.wait_for_timeout(16)
        self.mouse = (x, y)

    def click(self, target: Locator) -> None:
        target.wait_for(state="visible")
        box = target.bounding_box()
        self.glide(box["x"] + box["width"] / 2, box["y"] + box["height"] / 2)
        self.page.wait_for_timeout(250)
        self.page.evaluate("cursor.style.transform = 'scale(.6)'")
        self.page.mouse.click(*self.mouse)
        self.page.evaluate("setTimeout(() => cursor.style.transform = '', 150)")

    def shot(self, name: str, target: Locator | None = None) -> None:
        (target or self.page).screenshot(path=self.out / f"{name}.png")
        self.mark(f"screenshot {name}.png")


def request_for(phone: str) -> dict | None:
    with urllib.request.urlopen(f"{URL}/api/approvals") as response:
        return next((r for r in json.load(response)["requests"] if r["customer"]["phone"] == phone), None)


def main() -> None:
    out = Path(sys.argv[1] if len(sys.argv) > 1 else "build/video/raw").resolve()
    out.mkdir(parents=True, exist_ok=True)
    if request_for(CALLER):
        sys.exit(f"{CALLER} already has a request on /staff: reseed and restart the server first")

    with sync_playwright() as p:
        browser = p.chromium.launch()
        context = browser.new_context(viewport=SIZE, device_scale_factor=2, record_video_dir=out, record_video_size=SIZE)
        page = context.new_page()
        take = Take(page, out)
        caller: FrameLocator = page.frame_locator("#caller-frame")
        staff: FrameLocator = page.frame_locator("#staff-frame")
        try:
            take.mark("start")
            page.set_content(STAGE)
            caller.locator("#start:not([disabled])").wait_for()
            staff.locator("#visits tr").first.wait_for()
            page.wait_for_timeout(1500)
            caller.locator("#caller").select_option(CALLER)
            take.click(caller.locator("#start"))
            take.mark("chat started")

            for n, line in enumerate(LINES, 1):
                take.click(caller.locator("#message"))
                caller.locator("#message").press_sequentially(line, delay=28)
                take.click(caller.locator("#message-form button"))
                take.mark(f"caller line {n} sent")
                caller.locator("#message-fields:not([disabled])").wait_for(timeout=90_000)
                take.mark(f"receptionist answered line {n}")
                if request := request_for(CALLER):
                    break
            else:
                raise RuntimeError("the receptionist did not send the cancellation to staff")
            take.mark(f"request {request['id']} on /staff: {request['rule']}, {request['reason']}")

            card = staff.locator("article").filter(has_text=request["rule"]).first
            card.wait_for()
            staff.locator("#log tr[data-decision='pending_approval']").first.wait_for()
            take.mark("staff: card and pending row in the log")
            page.wait_for_timeout(1500)
            take.shot("stage-pending")
            take.shot("staff-pending", page.locator("#staff-frame"))
            take.shot("caller-pending", page.locator("#caller-frame"))
            page.wait_for_timeout(1500)

            answers = caller.locator("#transcript .agent")
            before = answers.count()
            take.click(card.locator(".approve"))
            take.mark("APPROVE clicked")
            staff.locator("#log tr[data-decision='approved']").first.wait_for()
            take.mark("staff: approved row in the log")
            answers.nth(before).wait_for(timeout=90_000)  # The notice of the decision
            caller.locator("#message-fields:not([disabled])").wait_for(timeout=90_000)
            take.mark("caller: the receptionist told the caller")
            take.glide(SIZE["width"] / 2, SIZE["height"] - 30)
            page.wait_for_timeout(2500)
            take.shot("stage-approved")
            take.shot("staff-approved", page.locator("#staff-frame"))
            take.shot("caller-approved", page.locator("#caller-frame"))
            take.mark("end")
        finally:
            video = page.video
            context.close()
            browser.close()
            if video:
                Path(video.path()).replace(out / "take.webm")
                print(f"video: {out / 'take.webm'}")


if __name__ == "__main__":
    main()
