"""Regenerate the brand icon.

    uv run --no-project --python 3.13 --with pillow \
        python scripts/make_brand_icon.py

Writes `icon.png` (256) and `icon@2x.png` (512) into the working directory;
they belong in `custom_components/samsung_frame_art_v2/brand/`. HACS's
`brands` check looks for `brand/icon.png` there and only falls back to the
home-assistant/brands repository if it is missing.

The design is a framed picture with a visible mat — the mat is the nod to
what this integration is actually about. Deliberately generic: no
manufacturer marks, no wordmark, and nothing that imitates any real product's
branding.
"""
from PIL import Image, ImageDraw

S = 2048          # render oversampled, downsample for antialiasing
FRAME = "#6B4F3A"  # walnut bezel
MAT = "#F5F0E8"    # warm off-white mat
SKY = "#F2C078"    # low warm sky
SUN = "#E2683F"
HILL_FAR = "#4E7F6E"
HILL_NEAR = "#2C4A45"


def r(*v):
    """Scale 512-space coordinates up to the render canvas."""
    k = S / 512
    return [x * k for x in v]


img = Image.new("RGBA", (S, S), (0, 0, 0, 0))
d = ImageDraw.Draw(img)

# Bezel
d.rounded_rectangle(r(24, 24, 488, 488), radius=r(30)[0], fill=FRAME)
# Mat
d.rounded_rectangle(r(68, 68, 444, 444), radius=r(10)[0], fill=MAT)

# Artwork, built separately so the hills can overflow and be clipped.
ax0, ay0, ax1, ay1 = r(90, 90, 422, 422)
aw, ah = int(ax1 - ax0), int(ay1 - ay0)
art = Image.new("RGBA", (aw, ah), SKY)
ad = ImageDraw.Draw(art)
ad.ellipse([aw * 0.60, ah * 0.13, aw * 0.87, ah * 0.40], fill=SUN)
# Two overlapping ridges, both running off the bottom corners, so the ground
# reads as continuous terrain rather than a hill sitting on a band.
ad.polygon(
    [(-aw * 0.3, ah * 1.1), (aw * 0.42, ah * 0.38), (aw * 1.3, ah * 1.1)],
    fill=HILL_FAR,
)
ad.polygon(
    [(-aw * 0.3, ah * 1.1), (aw * 0.13, ah * 0.63), (aw * 0.82, ah * 1.1)],
    fill=HILL_NEAR,
)

mask = Image.new("L", (aw, ah), 0)
ImageDraw.Draw(mask).rounded_rectangle(
    [0, 0, aw - 1, ah - 1], radius=int(r(4)[0]), fill=255
)
img.paste(art, (int(ax0), int(ay0)), mask)

for size, name in ((512, "icon@2x.png"), (256, "icon.png")):
    img.resize((size, size), Image.LANCZOS).save(name)
    print("wrote", name, size)
