"""Make a timestamp-synchronized 2×2 preview from four SDK frame folders."""
from __future__ import annotations

import argparse
from bisect import bisect_left
from pathlib import Path
import re
import subprocess

from PIL import Image, ImageDraw

CAMERAS = (
    ("endoscope.left", "Endoscope L"),
    ("endoscope.right", "Endoscope R"),
    ("wrist.arm_1", "Wrist Arm 1"),
    ("wrist.arm_3", "Wrist Arm 3"),
)
TIMESTAMP = re.compile(r"_(\d{19})\.png$")
WIDTH, HEIGHT = 1280, 720
FPS = 30


def load_index(folder: Path) -> tuple[list[int], list[Path]]:
    frames = []
    for frame in folder.glob("*.png"):
        match = TIMESTAMP.search(frame.name)
        if match:
            frames.append((int(match[1]), frame))
    if not frames:
        raise ValueError(f"No timestamped PNG frames in {folder}")
    frames.sort()
    return [timestamp for timestamp, _ in frames], [path for _, path in frames]


def nearest(timestamps: list[int], paths: list[Path], timestamp: int) -> Path:
    index = bisect_left(timestamps, timestamp)
    if index > 0 and (
        index == len(timestamps) or timestamp - timestamps[index - 1] <= timestamps[index] - timestamp
    ):
        index -= 1
    return paths[index]


def make_video(session: Path, output: Path, ffmpeg: str) -> None:
    indexes = [load_index(session / name) for name, _ in CAMERAS]
    start = max(timestamps[0] for timestamps, _ in indexes)
    end = min(timestamps[-1] for timestamps, _ in indexes)
    frame_count = (end - start) * FPS // 1_000_000_000
    if frame_count <= 0:
        raise ValueError("The four cameras have no common video interval")
    output.parent.mkdir(parents=True, exist_ok=True)
    command = [
        ffmpeg, "-y", "-f", "rawvideo", "-pix_fmt", "rgb24", "-s",
        f"{2 * WIDTH}x{2 * HEIGHT}", "-r", str(FPS), "-i", "-",
        "-c:v", "libx264", "-preset", "medium", "-crf", "20",
        "-pix_fmt", "yuv420p", "-movflags", "+faststart", str(output),
    ]
    grid = Image.new("RGB", (2 * WIDTH, 2 * HEIGHT))
    cached_frames: dict[Path, Image.Image] = {}
    with subprocess.Popen(command, stdin=subprocess.PIPE) as encoder:
        try:
            for frame_index in range(frame_count):
                timestamp = start + frame_index * 1_000_000_000 // FPS
                current_frames = {}
                for index, ((_, label), (timestamps, paths)) in enumerate(zip(CAMERAS, indexes)):
                    path = nearest(timestamps, paths, timestamp)
                    image = cached_frames.get(path)
                    if image is None:
                        with Image.open(path) as source:
                            image = source.convert("RGB").resize((WIDTH, HEIGHT))
                        draw = ImageDraw.Draw(image)
                        draw.rectangle((0, 0, 240, 34), fill="black")
                        draw.text((8, 8), label, fill="lime")
                    row, column = divmod(index, 2)
                    grid.paste(image, (column * WIDTH, row * HEIGHT))
                    current_frames[path] = image
                cached_frames = current_frames
                encoder.stdin.write(grid.tobytes())
        except BrokenPipeError:
            raise RuntimeError(f"FFmpeg stopped before encoding {output}") from None
        finally:
            encoder.stdin.close()
        if encoder.wait() != 0:
            raise RuntimeError(f"FFmpeg could not create {output}")


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("session", type=Path, help="Session folder containing the four stream directories")
    parser.add_argument("output", type=Path)
    parser.add_argument("--ffmpeg", default="ffmpeg", help="FFmpeg executable")
    args = parser.parse_args()
    try:
        make_video(args.session, args.output, args.ffmpeg)
    except (OSError, ValueError, RuntimeError) as exc:
        parser.exit(1, f"{exc}\n")


if __name__ == "__main__":
    main()
