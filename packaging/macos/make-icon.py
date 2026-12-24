"""Draw Verity's app icon (a disc with a check mark) as an .iconset for iconutil, or as an
.ico for Windows if the name ends in that."""
import os
import sys

from PIL import Image, ImageDraw

out = sys.argv[1] if len(sys.argv) > 1 else "Verity.iconset"
os.makedirs(out if not out.endswith(".ico") else os.path.dirname(out) or ".", exist_ok=True)


def draw(size: int) -> Image.Image:
    s = size * 4
    img = Image.new("RGBA", (s, s), (0, 0, 0, 0))
    d = ImageDraw.Draw(img)
    pad = s * 0.06
    d.ellipse([pad, pad, s - pad, s - pad], fill=(205, 212, 222, 255), outline=(120, 128, 140, 255),
              width=max(2, s // 90))
    for r, a in ((0.40, 60), (0.33, 40), (0.26, 30)):          # grooves / sheen
        d.ellipse([s / 2 - s * r, s / 2 - s * r, s / 2 + s * r, s / 2 + s * r],
                  outline=(255, 255, 255, a), width=max(1, s // 160))
    sheen = Image.new("RGBA", (s, s), (0, 0, 0, 0))
    ImageDraw.Draw(sheen).pieslice([pad, pad, s - pad, s - pad], 200, 250, fill=(255, 255, 255, 70))
    img.alpha_composite(sheen)
    d = ImageDraw.Draw(img)
    hole = s * 0.09
    d.ellipse([s / 2 - hole * 1.8, s / 2 - hole * 1.8, s / 2 + hole * 1.8, s / 2 + hole * 1.8],
              fill=(160, 168, 180, 255))
    d.ellipse([s / 2 - hole, s / 2 - hole, s / 2 + hole, s / 2 + hole], fill=(0, 0, 0, 0))
    w = s * 0.075                                                # green check: verified
    pts = [(s * 0.30, s * 0.55), (s * 0.45, s * 0.70), (s * 0.74, s * 0.36)]
    d.line(pts, fill=(42, 157, 75, 255), width=int(w), joint="curve")
    for p in (pts[0], pts[-1]):
        d.ellipse([p[0] - w / 2, p[1] - w / 2, p[0] + w / 2, p[1] + w / 2], fill=(42, 157, 75, 255))
    return img.resize((size, size), Image.LANCZOS)


if out.endswith(".ico"):
    sizes = (16, 24, 32, 48, 64, 128, 256)
    draw(256).save(out, sizes=[(s, s) for s in sizes], append_images=[draw(s) for s in sizes[:-1]])
    print("wrote", out)
    sys.exit()
for base in (16, 32, 128, 256, 512):
    draw(base).save(os.path.join(out, f"icon_{base}x{base}.png"))
    draw(base * 2).save(os.path.join(out, f"icon_{base}x{base}@2x.png"))
print("wrote", out)
