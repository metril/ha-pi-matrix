#!/usr/bin/env python3
"""Generate HA brand PNGs (icon, logo) for the pi_matrix integration. Needs ImageMagick (`magick`)."""

import subprocess
import tempfile
from pathlib import Path

TEAL = "#00897B"
# Static bold face (Debian/Ubuntu fonts-noto-core); variable fonts render at their default weight in ImageMagick.
FONT = "/usr/share/fonts/truetype/noto/NotoSans-Bold.ttf"
OUT = Path(__file__).resolve().parents[2] / "custom_components/pi_matrix/brand"
LIT = {
    (0, 0),
    (1, 0),
    (2, 0),
    (0, 1),
    (2, 1),
    (0, 2),
    (1, 2),
    (2, 2),
    (0, 3),
    (0, 4),
    (4, 0),
    (4, 2),
    (4, 3),
    (4, 4),
}


def icon_svg() -> str:
    parts = [
        '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 256 256" width="256" height="256">',
        f'<rect width="256" height="256" rx="56" fill="{TEAL}"/>',
        '<rect x="34" y="58" width="188" height="140" rx="20" fill="#fff"/>',
        f'<rect x="44" y="68" width="168" height="120" rx="12" fill="{TEAL}"/>',
    ]
    for r in range(5):
        for cc in range(-1, 6):
            x, y = 88 + 20 * cc, 88 + 20 * r
            op = 1 if (cc, r) in LIT else 0.25
            parts.append(
                f'<rect x="{x - 7.5}" y="{y - 7.5}" width="15" height="15" rx="3" fill="#fff" opacity="{op}"/>'
            )
    parts.append("</svg>")
    return "\n".join(parts)


def run(*args):
    subprocess.run([str(a) for a in args], check=True)


def raster(svg: Path, w: int, h: int, out: Path):
    run(
        "magick",
        "-background",
        "none",
        "-density",
        1200,
        svg,
        "-resize",
        f"{w}x{h}",
        f"PNG32:{out}",
    )


def logo(icon_png: Path, scale: int, out: Path):
    s = scale
    run(
        "magick",
        "-size",
        f"{470 * s}x{160 * s}",
        "xc:none",
        "(",
        icon_png,
        "-resize",
        f"{120 * s}x{120 * s}",
        ")",
        "-geometry",
        f"+{20 * s}+{20 * s}",
        "-composite",
        "-font",
        FONT,
        "-fill",
        TEAL,
        "-pointsize",
        14 * s,
        "-kerning",
        2.5 * s,
        "-annotate",
        f"+{160 * s}+{52 * s}",
        "INTEGRATION",
        "-fill",
        "#1F2328",
        "-pointsize",
        56 * s,
        "-kerning",
        -1 * s,
        "-annotate",
        f"+{158 * s}+{112 * s}",
        "pi-matrix",
        f"PNG32:{out}",
    )


def main():
    OUT.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory() as t:
        t = Path(t)
        (t / "icon.svg").write_text(icon_svg())
        for name, n in (("icon.png", 256), ("icon@2x.png", 512)):
            raster(t / "icon.svg", n, n, OUT / name)
        for name, s in (("logo.png", 1), ("logo@2x.png", 2)):
            logo(OUT / ("icon.png" if s == 1 else "icon@2x.png"), s, OUT / name)


if __name__ == "__main__":
    main()
