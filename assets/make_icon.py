"""Draws assets/icon.ico (a dark rounded square with a green meter bar). Needs Pillow."""

import os

from PIL import Image, ImageDraw

HERE = os.path.dirname(os.path.abspath(__file__))
S = 256

img = Image.new("RGBA", (S, S), (0, 0, 0, 0))
d = ImageDraw.Draw(img)
d.rounded_rectangle((8, 8, S - 8, S - 8), radius=48, fill="#111214")
# three rising bars, like a speed meter
for i, h in enumerate((70, 110, 150)):
    x0 = 52 + i * 56
    d.rounded_rectangle((x0, 190 - h, x0 + 40, 190), radius=8, fill="#3ddc97" if i < 2 else "#e6e6e6")
# context bar
d.rounded_rectangle((52, 206, S - 52, 220), radius=7, fill="#2a2c31")
d.rounded_rectangle((52, 206, 150, 220), radius=7, fill="#3ddc97")

img.save(os.path.join(HERE, "icon.ico"), sizes=[(16, 16), (24, 24), (32, 32), (48, 48), (64, 64), (128, 128), (256, 256)])
print("wrote", os.path.join(HERE, "icon.ico"))
