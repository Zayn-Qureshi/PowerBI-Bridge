"""Draw the PowerBI-Bridge icon (yellow tile, three rising bars, a bridge arc) into assets/icon.ico."""
from pathlib import Path

from PIL import Image, ImageDraw

ROOT = Path(__file__).resolve().parent
S = 1024   # draw big, then scale down for each icon size


def draw() -> Image.Image:
    im = Image.new("RGBA", (S, S), (0, 0, 0, 0))
    d = ImageDraw.Draw(im)
    d.rounded_rectangle((32, 32, S - 32, S - 32), radius=200, fill=(242, 200, 17, 255))
    ink = (30, 35, 41, 255)
    base = 820
    for i, h in enumerate((200, 320, 440)):
        x = 250 + i * 190
        d.rounded_rectangle((x, base - h, x + 130, base), radius=40, fill=ink)
    # bridge arc over the bars
    d.arc((170, 170, S - 170, 720), start=200, end=340, fill=ink, width=52)
    return im


def main() -> Path:
    out = ROOT / "assets" / "icon.ico"
    out.parent.mkdir(exist_ok=True)
    im = draw()
    im.save(out, sizes=[(16, 16), (24, 24), (32, 32), (48, 48), (64, 64), (128, 128), (256, 256)])
    im.resize((256, 256), Image.LANCZOS).save(out.with_suffix(".png"))
    return out


if __name__ == "__main__":
    print(main())
