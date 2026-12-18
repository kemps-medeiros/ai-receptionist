"""Edit the demo video from the raw take of record_call.py, with ffmpeg (RF-22, DT-13).

    uv run python scripts/video/video.py [--source build/video/call] [--out assets/demo.mp4]

The scenes are in video.json, next to this file. Each scene is a span of the take, picture and sound
cut together, cropped and scaled, with a caption bar under it. Only the silence between scenes is cut,
and the scene after a cut says how many seconds went, so the video never hides the receptionist's wait.
"""

import argparse
import json
import subprocess
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
CONFIG = Path(__file__).with_name("video.json")
FONT = "/usr/share/fonts/truetype/noto/NotoSans-Bold.ttf"
TAKE_SIZE = (1600, 900)
RATE = 48_000


def escape(text: str) -> str:
    """For a drawtext value inside a filter graph."""
    return text.replace("\\", "\\\\").replace("'", "\u2019").replace(":", "\\:").replace(",", "\\,").replace("%", "\\%")


def ffmpeg(*args: str) -> None:
    subprocess.run(["ffmpeg", "-v", "error", "-y", *args], check=True)


def seconds(path: Path) -> float:
    out = subprocess.run(["ffprobe", "-v", "error", "-show_entries", "format=duration", "-of", "csv=p=0", str(path)],
                         check=True, capture_output=True, text=True)
    return float(out.stdout)


def aligned_sound(source: Path, folder: Path) -> Path:
    """The page's sound as a WAV on the picture's clock: silence until the recording started."""
    delay = json.loads((source / "timeline.json").read_text())["audio_starts_at"]
    out = folder / "sound.wav"
    ffmpeg("-i", str(source / "take-audio.webm"), "-af", f"adelay={round(delay * 1000)}:all=1,apad",
           "-t", f"{seconds(source / 'take.webm')}", "-ac", "2", "-ar", str(RATE), str(out))
    return out


def scene(config: dict, item: dict, cut: float, picture: Path, sound: Path, out: Path) -> float:
    """One scene as an MP4 with picture and sound. Returns its length."""
    start, end = item["src"]
    length = end - start
    (width, height), (pw, ph) = config["size"], config["picture"]
    x, y, w, h = item.get("crop", [0, 0, *TAKE_SIZE])
    bar = height - ph
    steps = [
        f"[0:v]fps={config['fps']},crop={w}:{h}:{x}:{y},scale={pw}:{ph}:flags=lanczos[pic]",
    ]
    inputs = ["-ss", f"{start}", "-t", f"{length}", "-i", str(picture),
              "-ss", f"{start}", "-t", f"{length}", "-i", str(sound)]
    last = "pic"
    overlay = item.get("overlay")
    if overlay and (ROOT / overlay["image"]).exists():
        ox, oy, ow, oh = overlay["box"]
        k = pw / w  # The box is in pixels of the take; the picture was scaled by k.
        inputs += ["-loop", "1", "-t", f"{length}", "-i", str(ROOT / overlay["image"])]
        steps.append(
            f"[2:v]scale={round(ow * k)}:{round(oh * k)}:force_original_aspect_ratio=decrease,"
            f"pad=iw+8:ih+8:4:4:color=0x1f2937[img]"
        )
        steps.append(
            f"[pic][img]overlay={round((ox - x) * k)}:{round((oy - y) * k)}"
            f":enable='gte(t,{overlay['from'] - start:.2f})'[pic2]"
        )
        last = "pic2"
    margin = (width - pw) // 2
    graph = [
        f"[{last}]pad={width}:{height}:{margin}:0:color=0x1f2937",
        f"drawtext=fontfile={FONT}:text='{escape(item['caption'])}':fontcolor=white:fontsize=40"
        f":x=(w-text_w)/2:y={ph}+({bar}-text_h)/2",
    ]
    if cut >= config["shown_cut_from"]:
        graph.append(
            f"drawtext=fontfile={FONT}:text='{escape(f'{cut:.1f} s of silence cut')}':fontcolor=white:fontsize=30"
            f":box=1:boxcolor=0x1f2937@0.85:boxborderw=14:x={margin}+{pw}-text_w-30:y=30:enable='lt(t,2.5)'"
        )
    steps.append(",".join(graph) + "[v]")
    steps.append(f"[1:a]afade=t=in:d=0.03,afade=t=out:st={length - 0.03:.3f}:d=0.03[a]")
    ffmpeg(*inputs, "-filter_complex", ";".join(steps), "-map", "[v]", "-map", "[a]",
           "-c:v", "libx264", "-preset", "slow", "-crf", "20", "-pix_fmt", "yuv420p", "-r", str(config["fps"]),
           "-c:a", "aac", "-b:a", "160k", "-ar", str(RATE), "-t", f"{length}", str(out))
    return length


def main() -> None:
    config = json.loads(CONFIG.read_text())
    parser = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    parser.add_argument("--source", type=Path, default=ROOT / config["source"])
    parser.add_argument("--out", type=Path, default=ROOT / config["out"])
    args = parser.parse_args()
    args.source, args.out = args.source.resolve(), args.out.resolve()
    picture = args.source / "take.webm"
    if not picture.exists():
        raise SystemExit(f"{picture}: no take; record one with scripts/video/record_call.py")

    with tempfile.TemporaryDirectory() as tmp:
        folder = Path(tmp)
        sound = aligned_sound(args.source, folder)
        parts, previous_end, total = [], None, 0.0
        for n, item in enumerate(config["scenes"]):
            cut = 0.0 if previous_end is None else item["src"][0] - previous_end
            part = folder / f"{n:02}.mp4"
            total += scene(config, item, cut, picture, sound, part)
            parts.append(part)
            previous_end = item["src"][1]
            if cut >= config["shown_cut_from"]:
                print(f"scene {n + 1}: {cut:.1f} s of silence cut before it")
        overlays = [s["overlay"]["image"] for s in config["scenes"] if "overlay" in s]
        for image in overlays:
            if not (ROOT / image).exists():
                print(f"WARNING: {image} is missing, so the scene has no overlay")
        listing = folder / "parts.txt"
        listing.write_text("".join(f"file '{p}'\n" for p in parts))
        args.out.parent.mkdir(parents=True, exist_ok=True)
        ffmpeg("-f", "concat", "-safe", "0", "-i", str(listing), "-c", "copy", "-movflags", "+faststart", str(args.out))
    print(f"{args.out.relative_to(ROOT)}: {seconds(args.out):.1f} s (scenes {total:.1f} s), "
          f"{args.out.stat().st_size / 1e6:.1f} MB")


if __name__ == "__main__":
    main()
