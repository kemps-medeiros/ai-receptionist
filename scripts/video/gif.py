"""Edit the README GIF from the raw take of record.py, with ffmpeg and gifski (DT-13).

    uv run python scripts/video/gif.py [--source build/video/raw/take.webm] [--out assets/demo.gif]

The cuts, crops and captions are in gif.json, next to this file. Each scene is cut, cropped, scaled,
sped up or held to its length, and given a caption bar; gifski joins the frames. The screenshots named
in gif.json are copied from the folder of the take to assets/.
"""

import argparse
import json
import shutil
import subprocess
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
CONFIG = Path(__file__).with_name("gif.json")
FONT = "/usr/share/fonts/truetype/noto/NotoSans-Bold.ttf"


def escape(text: str) -> str:
    """For a drawtext value inside a filter graph."""
    return text.replace("\\", "\\\\").replace("'", "\u2019").replace(":", "\\:").replace(",", "\\,").replace("%", "\\%")


def scene_frames(source: Path, scene: dict, config: dict, folder: Path, first: int) -> int:
    """Writes the frames of one scene as PNGs numbered from `first`. Returns how many."""
    start, end = scene["src"]
    length, dur, fps = end - start, scene["dur"], config["fps"]
    frames = round(dur * fps)
    x, y, w, h = scene["crop"]
    width, bar = config["width"], config["bar"]
    height = round(width * h / w / 2) * 2
    graph = ",".join([
        f"setpts=(PTS-STARTPTS)*{min(1.0, dur / length):.4f}",
        f"fps={fps}",
        f"tpad=stop_mode=clone:stop_duration={max(0.0, dur - length) + 1:.2f}",
        f"crop={w}:{h}:{x}:{y}",
        f"scale={width}:{height}:flags=lanczos",
        f"pad={width}:{height + bar}:0:0:color=0x1f2937",
        f"drawtext=fontfile={FONT}:text='{escape(scene['caption'])}':fontcolor=white:fontsize=19"
        f":x=(w-text_w)/2:y={height}+({bar}-text_h)/2",
    ])
    subprocess.run(
        ["ffmpeg", "-v", "error", "-y", "-ss", f"{start}", "-t", f"{length}", "-i", str(source),
         "-vf", graph, "-frames:v", str(frames), "-start_number", str(first), str(folder / "%05d.png")],
        check=True,
    )
    return frames


def main() -> None:
    config = json.loads(CONFIG.read_text())
    parser = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    parser.add_argument("--source", type=Path, default=ROOT / config["source"])
    parser.add_argument("--out", type=Path, default=ROOT / config["out"])
    args = parser.parse_args()
    if not args.source.exists():
        raise SystemExit(f"{args.source}: no take; record one with scripts/video/record.py")

    with tempfile.TemporaryDirectory() as tmp:
        folder, count = Path(tmp), 0
        for scene in config["scenes"]:
            count += scene_frames(args.source, scene, config, folder, count)
        args.out.parent.mkdir(parents=True, exist_ok=True)
        subprocess.run(
            ["gifski", "--quiet", "--fps", str(config["fps"]), "--quality", "90", "-o", str(args.out),
             *sorted(str(f) for f in folder.glob("*.png"))],
            check=True,
        )
    print(f"{args.out.relative_to(ROOT)}: {count} frames, {count / config['fps']:.1f} s, "
          f"{args.out.stat().st_size / 1e6:.2f} MB")

    for name, raw in config.get("screenshots", {}).items():
        shutil.copyfile(args.source.parent / raw, args.out.parent / name)
        print(f"{(args.out.parent / name).relative_to(ROOT)} <- {raw}")


if __name__ == "__main__":
    main()
