"""Writes assets/icon.ico from the app's own icon drawing. Needs Pillow."""

import os
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.dirname(HERE))

from qwen_tokens import draw_icon  # noqa: E402

out = os.path.join(HERE, "icon.ico")
draw_icon(256).save(out, sizes=[(16, 16), (24, 24), (32, 32), (48, 48), (64, 64), (128, 128), (256, 256)])
print("wrote", out)
