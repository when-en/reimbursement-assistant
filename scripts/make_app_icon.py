from pathlib import Path

from PIL import Image, ImageDraw


def draw_icon(size, scale=4):
    image = Image.new("RGBA", (size * scale, size * scale))
    draw = ImageDraw.Draw(image)

    def xy(*coords):
        return tuple(round(value * size * scale / 256) for value in coords)

    draw.rounded_rectangle(xy(7, 7, 249, 249), radius=xy(54)[0], fill="#D9EDFF")
    draw.rounded_rectangle(xy(7, 7, 249, 249), radius=xy(54)[0], outline="#9BC4EA", width=xy(3)[0])
    page = [(58, 40), (152, 40), (190, 79), (190, 214), (58, 214)]
    draw.polygon([xy(*point) for point in page], fill="#FFFFFF")
    draw.line([xy(*point) for point in [*page, page[0]]], fill="#3C74AC", width=xy(8)[0], joint="curve")
    draw.polygon([xy(153, 46), xy(183, 78), xy(153, 78)], fill="#AFD4F4")
    draw.line([xy(151, 43), xy(151, 81), xy(185, 81)], fill="#3C74AC", width=xy(7)[0], joint="curve")
    for y, right in ((101, 118), (127, 149), (154, 126)):
        draw.rounded_rectangle(xy(77, y, right, y+7), radius=xy(4)[0], fill="#7DA8CD")
    draw.ellipse(xy(126, 133, 224, 231), fill="#D9EDFF")
    draw.ellipse(xy(133, 140, 217, 224), fill="#27669B")
    points = [xy(151, 181), xy(167, 197), xy(198, 163)]
    width = max(xy(13)[0], 1)
    draw.line(points, fill="white", width=width, joint="curve")
    for x, y in (points[0], points[-1]):
        radius = width // 2
        draw.ellipse((x-radius, y-radius, x+radius, y+radius), fill="white")
    return image.resize((size, size), Image.Resampling.LANCZOS)


if __name__ == "__main__":
    assets = Path(__file__).resolve().parents[1] / "assets"
    assets.mkdir(exist_ok=True)
    sizes = (16, 24, 32, 48, 64, 128, 256)
    icon = draw_icon(256)
    icon.save(assets / "reimbursement.ico", sizes=[(size, size) for size in sizes],
              append_images=[draw_icon(size) for size in sizes[:-1]])
