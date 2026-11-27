#!/usr/bin/env python3
"""Generate custom macOS (.icns) and Windows (.ico) app icons for Antigravity Sync.

Requires Pillow (`pip install pillow`). On macOS, uses `iconutil` to package `.icns`.
"""

from __future__ import annotations

import math
import shutil
import subprocess
import tempfile
from pathlib import Path

from PIL import Image, ImageDraw


def draw_icon(size: int = 1024) -> Image.Image:
    """Draw a high-resolution rounded-square blue-indigo sync emblem."""
    img = Image.new("RGBA", (size, size), (0, 0, 0, 0))
    px = img.load()

    # Smooth diagonal gradient rounded squircle
    pad = int(size * 0.055)
    inner = size - 2 * pad
    radius = int(inner * 0.23)

    mask = Image.new("L", (size, size), 0)
    mdraw = ImageDraw.Draw(mask)
    mdraw.rounded_rectangle(
        [pad, pad, size - pad - 1, size - pad - 1],
        radius=radius,
        fill=255,
    )

    grad = Image.new("RGBA", (size, size), (0, 0, 0, 0))
    gpx = grad.load()
    c1 = (37, 99, 235)   # #2563EB royal blue
    c2 = (99, 102, 241)  # #6366F1 indigo
    c3 = (14, 165, 233)  # #0EA5E9 sky highlight
    for y in range(pad, size - pad):
        ty = (y - pad) / max(1, inner - 1)
        for x in range(pad, size - pad):
            tx = (x - pad) / max(1, inner - 1)
            t = 0.55 * ty + 0.45 * tx
            r = int(c1[0] * (1 - t) + c2[0] * t)
            g = int(c1[1] * (1 - t) + c2[1] * t)
            b = int(c1[2] * (1 - t) + c2[2] * t)
            # Subtle top-left glow
            d = math.hypot(tx - 0.22, ty - 0.18)
            glow = max(0.0, 1.0 - d * 1.45) * 0.26
            r = min(255, int(r * (1 - glow) + c3[0] * glow))
            g = min(255, int(g * (1 - glow) + c3[1] * glow))
            b = min(255, int(b * (1 - glow) + c3[2] * glow))
            gpx[x, y] = (r, g, b, 255)

    img.paste(grad, (0, 0), mask)
    draw = ImageDraw.Draw(img)

    # Outer crisp border
    draw.rounded_rectangle(
        [pad + 2, pad + 2, size - pad - 3, size - pad - 3],
        radius=radius - 2,
        outline=(255, 255, 255, 48),
        width=max(2, size // 128),
    )

    cx, cy = size / 2.0, size / 2.0
    ring_r = size * 0.28
    stroke = max(12, int(size * 0.068))

    def draw_arc_arrow(start_deg: float, end_deg: float, color: tuple[int, int, int, int]) -> None:
        steps = 90
        pts = []
        for i in range(steps + 1):
            deg = start_deg + (end_deg - start_deg) * (i / steps)
            rad = math.radians(deg)
            pts.append((cx + ring_r * math.cos(rad), cy + ring_r * math.sin(rad)))
        draw.line(pts, fill=color, width=stroke, joint="curve")
        # Rounded start cap
        cap_r = stroke / 2.0
        sx, sy = pts[0]
        draw.ellipse([sx - cap_r, sy - cap_r, sx + cap_r, sy + cap_r], fill=color)
        # Arrowhead at end
        ex, ey = pts[-1]
        end_rad = math.radians(end_deg)
        # Tangent direction along increasing angle
        tx, ty = -math.sin(end_rad), math.cos(end_rad)
        nx, ny = math.cos(end_rad), math.sin(end_rad)
        head_len = stroke * 1.65
        head_half_w = stroke * 1.12
        tip = (ex + tx * head_len * 0.58, ey + ty * head_len * 0.58)
        base_cx = ex - tx * head_len * 0.42
        base_cy = ey - ty * head_len * 0.42
        p1 = (base_cx + nx * head_half_w, base_cy + ny * head_half_w)
        p2 = (base_cx - nx * head_half_w, base_cy - ny * head_half_w)
        draw.polygon([tip, p1, p2], fill=color)

    draw_arc_arrow(212, 340, (255, 255, 255, 248))
    draw_arc_arrow(32, 160, (219, 234, 254, 242))

    # Central glowing node representing Antigravity core
    core_r = size * 0.088
    draw.ellipse(
        [cx - core_r, cy - core_r, cx + core_r, cy + core_r],
        fill=(255, 255, 255, 245),
    )
    inner_r = size * 0.042
    draw.ellipse(
        [cx - inner_r, cy - inner_r, cx + inner_r, cy + inner_r],
        fill=(59, 130, 246, 255),
    )
    return img


def main() -> None:
    repo_root = Path(__file__).resolve().parent.parent
    assets_dir = repo_root / "assets"
    assets_dir.mkdir(parents=True, exist_ok=True)

    master = draw_icon(1024)

    # 1. Windows .ico
    ico_path = assets_dir / "agy-sync.ico"
    master.save(
        ico_path,
        format="ICO",
        sizes=[(16, 16), (24, 24), (32, 32), (48, 48), (64, 64), (128, 128), (256, 256)],
    )
    print(f"[OK] Wrote {ico_path}")

    # 2. macOS .icns (via iconutil if available)
    if shutil.which("iconutil"):
        with tempfile.TemporaryDirectory() as td:
            iconset = Path(td) / "AppIcon.iconset"
            iconset.mkdir()
            for sz in (16, 32, 128, 256, 512):
                master.resize((sz, sz), Image.LANCZOS).save(iconset / f"icon_{sz}x{sz}.png")
                master.resize((sz * 2, sz * 2), Image.LANCZOS).save(iconset / f"icon_{sz}x{sz}@2x.png")
            icns_path = assets_dir / "AppIcon.icns"
            subprocess.run(
                ["iconutil", "-c", "icns", str(iconset), "-o", str(icns_path)],
                check=True,
            )
            print(f"[OK] Wrote {icns_path}")
    else:
        print("[SKIP] iconutil not found (non-macOS); skipped AppIcon.icns generation.")


if __name__ == "__main__":
    main()
