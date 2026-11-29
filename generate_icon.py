from __future__ import annotations

from pathlib import Path

from PIL import Image, ImageDraw, ImageFilter

BASE_DIR = Path(__file__).resolve().parent
ASSETS_DIR = BASE_DIR / "assets"

ICO_SIZES = [(16, 16), (32, 32), (48, 48), (64, 64), (128, 128), (256, 256)]


def _lerp_color(c1: tuple[int, int, int], c2: tuple[int, int, int], t: float) -> tuple[int, int, int]:
    return tuple(int(c1[i] + (c2[i] - c1[i]) * t) for i in range(3))


def build_icon(size: int = 512) -> Image.Image:
    # Supersample 2x for crisp anti-aliased curves and bars
    s = size * 2
    img = Image.new("RGBA", (s, s), (0, 0, 0, 0))

    # Rounded dark background card (#0f0f13)
    margin = int(s * 0.04)
    radius = int(s * 0.22)
    mask = Image.new("L", (s, s), 0)
    mask_draw = ImageDraw.Draw(mask)
    mask_draw.rounded_rectangle([margin, margin, s - margin, s - margin], radius=radius, fill=255)

    bg = Image.new("RGBA", (s, s), (15, 15, 19, 255))

    # Subtle ambient violet -> cyan -> emerald glow inside the card
    glow_layer = Image.new("RGBA", (s, s), (0, 0, 0, 0))
    glow_draw = ImageDraw.Draw(glow_layer)
    glow_draw.ellipse(
        [int(s * 0.1), int(s * 0.08), int(s * 0.72), int(s * 0.70)],
        fill=(139, 92, 246, 95),
    )
    glow_draw.ellipse(
        [int(s * 0.30), int(s * 0.32), int(s * 0.92), int(s * 0.94)],
        fill=(29, 185, 84, 95),
    )
    glow_layer = glow_layer.filter(ImageFilter.GaussianBlur(radius=int(s * 0.14)))
    bg = Image.alpha_composite(bg, glow_layer)

    # Clip card to rounded mask
    card = Image.new("RGBA", (s, s), (0, 0, 0, 0))
    card.paste(bg, (0, 0), mask)

    # Thin luminous border
    border_layer = Image.new("RGBA", (s, s), (0, 0, 0, 0))
    border_draw = ImageDraw.Draw(border_layer)
    border_draw.rounded_rectangle(
        [margin, margin, s - margin, s - margin],
        radius=radius,
        outline=(255, 255, 255, 34),
        width=max(2, int(s * 0.008)),
    )
    card = Image.alpha_composite(card, border_layer)

    # Diagonal neon gradient layer (violet -> cyan -> emerald) for center emblem
    grad = Image.new("RGBA", (s, s), (0, 0, 0, 0))
    grad_draw = ImageDraw.Draw(grad)
    c_start = (139, 92, 246)   # #8b5cf6
    c_mid = (34, 211, 238)     # #22d3ee
    c_end = (29, 185, 84)      # #1db954
    for y in range(s):
        t = y / max(1, s - 1)
        if t < 0.5:
            col = _lerp_color(c_start, c_mid, t * 2.0)
        else:
            col = _lerp_color(c_mid, c_end, (t - 0.5) * 2.0)
        grad_draw.line([(0, y), (s, y)], fill=(*col, 255))

    # Emblem mask: outer subtle ring + 5 equalizer/soundwave bars + play triangle accent
    emblem_mask = Image.new("L", (s, s), 0)
    em_draw = ImageDraw.Draw(emblem_mask)

    cx, cy = s // 2, s // 2
    ring_r = int(s * 0.30)
    ring_w = max(4, int(s * 0.022))
    em_draw.ellipse(
        [cx - ring_r, cy - ring_r, cx + ring_r, cy + ring_r],
        outline=220,
        width=ring_w,
    )

    # Soundwave bars + crisp Play triangle inside the ring
    bar_heights = [0.16, 0.28, 0.20]
    bar_w = int(s * 0.045)
    bar_gap = int(s * 0.032)
    bars_start_x = cx - int(s * 0.165)

    for idx, h_frac in enumerate(bar_heights):
        bx = bars_start_x + idx * (bar_w + bar_gap)
        bh = int(s * h_frac)
        by0 = cy - bh // 2
        by1 = cy + bh // 2
        em_draw.rounded_rectangle([bx, by0, bx + bar_w, by1], radius=bar_w // 2, fill=255)

    # Crisp Play triangle on the right half of the emblem
    tri_left = cx + int(s * 0.035)
    tri_right = cx + int(s * 0.185)
    tri_half_h = int(s * 0.125)
    em_draw.polygon(
        [(tri_left, cy - tri_half_h), (tri_left, cy + tri_half_h), (tri_right, cy)],
        fill=255,
    )

    # Soft neon glow behind emblem
    emblem_glow = Image.new("RGBA", (s, s), (0, 0, 0, 0))
    emblem_glow.paste(grad, (0, 0), emblem_mask)
    emblem_glow = emblem_glow.filter(ImageFilter.GaussianBlur(radius=int(s * 0.025)))
    card = Image.alpha_composite(card, emblem_glow)

    # Sharp foreground emblem
    emblem_fg = Image.new("RGBA", (s, s), (0, 0, 0, 0))
    emblem_fg.paste(grad, (0, 0), emblem_mask)
    card = Image.alpha_composite(card, emblem_fg)

    return card.resize((size, size), Image.Resampling.LANCZOS)


def main() -> None:
    ASSETS_DIR.mkdir(parents=True, exist_ok=True)
    png_path = ASSETS_DIR / "icon.png"
    ico_path = ASSETS_DIR / "icon.ico"

    icon_img = build_icon(512)
    icon_img.save(png_path, format="PNG")
    icon_img.save(ico_path, format="ICO", sizes=ICO_SIZES)

    print(f"Generated {png_path} and {ico_path}")


if __name__ == "__main__":
    main()
