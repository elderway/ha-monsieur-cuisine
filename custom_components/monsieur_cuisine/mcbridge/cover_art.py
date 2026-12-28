"""Cover pictures for private recipes, which the manufacturer requires.

``cover_pair`` crops a photo to the two sizes. Without a photo it draws a simple bowl or
baking tray with the ingredients it recognises and the recipe name on a label. Needs
Pillow, which Home Assistant ships.
"""
from __future__ import annotations

import io
import math
import random
import re

W, H = 1560, 945
THUMB = (780, 473)
_CX, _CY, _R = W // 2, 400, 330

# Base colours, first match wins (looked up in name and ingredients).
_BASES = [
    (r"curry|kürbis(?!kern)|pumpkin(?! seed)|süßkartoffel", "#e5a236"), (r"bolognese|chili|passiert|gehackte tomaten|tomatensauce|tomatensoße|ragout|gulasch", "#bb422a"),
    (r"spinat|erbsensuppe|brokkolisuppe|pesto|spinach", "#8fb35c"), (r"beeren|himbeer|erdbeer|berries", "#eab0c2"),
    (r"omelett|frittata|rührei|quiche|egg", "#f3d673"), (r"hummus|linsen|lentil", "#dcb878"),
    (r"quark|joghurt|yoghurt|skyr|porridge|oats|milchreis", "#fbf6ea"), (r"sahne|rahm|cream", "#ecdab4"),
]
_TRAY = re.compile(r"\bofen|\bblech\b|auflauf|\bbacken\b|gratin|frittata|lasagne|\bbaked\b|\boven\b|casserole", re.I)


def _hexagon(x, y, r, turn=0.0):
    return [(x + r * math.cos(turn + i * math.pi / 3), y + r * math.sin(turn + i * math.pi / 3)) for i in range(6)]


class _Picture:
    def __init__(self, seed: str, tray: bool, base: str) -> None:
        from PIL import Image, ImageDraw, ImageFilter
        self.random, self.tray = random.Random(seed), tray
        image = Image.new("RGB", (W, H), "#e9dcc6")
        d = ImageDraw.Draw(image)
        for y in range(0, H, 105):
            c = self.random.randint(-7, 7)
            d.rectangle([0, y, W, y + 103], fill=(214 + c, 188 + c, 152 + c))
            d.line([0, y + 104, W, y + 104], fill=(176, 148, 112), width=2)
        self.box = [_CX - 520, _CY - 290, _CX + 520, _CY + 290] if tray else [_CX - _R, _CY - _R, _CX + _R, _CY + _R]
        shadow = Image.new("RGBA", (W, H), (0, 0, 0, 0))
        x1, y1, x2, y2 = self.box
        self._shape(ImageDraw.Draw(shadow), [x1 + 14, y1 + 26, x2 + 14, y2 + 26], (60, 40, 20, 120))
        self.image = Image.alpha_composite(image.convert("RGBA"), shadow.filter(ImageFilter.GaussianBlur(18))).convert("RGB")
        self.d = ImageDraw.Draw(self.image)
        rim = ("#8d9aa0", "#b9c3c7") if tray else ("#fbfaf6", "#eeebe2")
        for inset, colour in ((0, rim[0]), (14, rim[1]), (38, base)):
            self._shape(self.d, [x1 + inset, y1 + inset, x2 - inset, y2 - inset], colour)

    def _shape(self, d, box, colour) -> None:
        if self.tray:
            d.rounded_rectangle(box, 60, fill=colour)
        else:
            d.ellipse(box, fill=colour)

    def places(self, count: int):
        """Spread positions: each new one is the best of several random tries."""
        used = []
        for _ in range(count):
            best, gap = None, -1.0
            for _ in range(14):
                x = self.random.uniform(self.box[0] + 95, self.box[2] - 95)
                y = self.random.uniform(self.box[1] + 90, self.box[3] - 90)
                if not self.tray and math.hypot(x - _CX, y - _CY) > _R - 95:
                    continue
                distance = min((math.hypot(x - a, y - b) for a, b in used), default=999.0)
                if distance > gap:
                    best, gap = (x, y), distance
            if best:
                used.append(best)
        return used

    # Ingredients. Each draws one piece around x, y.
    def dot(self, x, y, r, fill, line=None, width=3):
        self.d.ellipse([x - r, y - r, x + r, y + r], fill=fill, outline=line, width=width)

    def tomato(self, x, y):
        self.dot(x, y, 31, "#d23b27", "#a52a1a")
        self.dot(x, y, 22, "#ea7360")
        for i in range(3):
            self.dot(x + 11 * math.cos(i * 2.1), y + 11 * math.sin(i * 2.1), 5, "#f6cf8a")

    def broccoli(self, x, y, crown="#3f8a3a", line="#2f6b2c"):
        self.d.rounded_rectangle([x - 9, y + 4, x + 9, y + 38], 6, fill="#b5cf94")
        for dx, dy in ((-22, 0), (22, 0), (0, -20), (-12, -12), (12, -12), (0, 4)):
            self.dot(x + dx, y + dy, 18, crown, line, 2)

    def cauliflower(self, x, y):
        self.broccoli(x, y, "#fffaf0", "#dfd2b4")

    def berry(self, x, y):
        if self.random.random() < .5:
            self.dot(x, y, 23, "#3d3f86", "#2a2b60")
            self.dot(x - 7, y - 7, 5, "#8f92cf")
        else:
            for dx, dy in ((0, 0), (-11, -6), (11, -6), (-7, 9), (8, 9), (0, -14)):
                self.dot(x + dx, y + dy, 10, "#c92f52", "#a02040", 2)

    def bean(self, x, y):
        fill, line = self.random.choice((("#8c2f24", "#6b2119"), ("#f1e4c8", "#c9b68e")))
        self.d.rounded_rectangle([x - 25, y - 14, x + 25, y + 14], 14, fill=fill, outline=line, width=3)

    def chickpea(self, x, y):
        self.dot(x, y, 19, "#e6c27c", "#bf9650")
        self.d.arc([x - 9, y - 9, x + 9, y + 9], 40, 200, fill="#bf9650", width=3)

    def leaf(self, x, y, s=24):
        self.d.ellipse([x - s, y - s / 2, x + s, y + s / 2], fill="#3f7d36", outline="#2c5a26", width=2)
        self.d.line([x - s + 4, y, x + s - 4, y], fill="#7fb573", width=2)

    def pepper(self, x, y):
        colour = self.random.choice(("#c8331f", "#c8331f", "#e2952b"))
        self.d.arc([x - 38, y - 26, x + 38, y + 26], 200, 340, fill=colour, width=15)

    def ball(self, x, y):
        self.dot(x, y, 40, "#8a5430", "#663a1e", 4)
        self.d.arc([x - 26, y - 26, x + 26, y + 26], 190, 290, fill="#b57b4e", width=7)

    def cube(self, x, y, fill="#fdfbf3", line="#d9d2bd"):
        self.d.rounded_rectangle([x - 17, y - 17, x + 17, y + 17], 5, fill=fill, outline=line, width=3)

    def strip(self, x, y):
        self.d.rounded_rectangle([x - 46, y - 16, x + 46, y + 16], 13, fill="#e0b277", outline="#a8733a", width=4)

    def noodle(self, x, y):
        w, start = self.random.randint(50, 105), self.random.randint(0, 180)
        self.d.arc([x - w, y - w / 2, x + w, y + w / 2], start, start + 170, fill="#e3bf80", width=9)

    def flake(self, x, y):
        self.d.ellipse([x - 15, y - 9, x + 15, y + 9], fill="#dcb980", outline="#b48c50", width=2)

    def nut(self, x, y):
        self.d.ellipse([x - 24, y - 17, x + 24, y + 17], fill="#b0713a", outline="#7d4a20", width=3)
        self.d.line([x - 16, y, x + 16, y], fill="#d9a870", width=3)

    def cucumber(self, x, y):
        self.dot(x, y, 36, "#3c7f3a")
        self.dot(x, y, 30, "#d5e8b0")
        for i in range(6):
            self.dot(x + 14 * math.cos(i * 1.05), y + 14 * math.sin(i * 1.05), 4, "#f3f7dc")

    def mushroom(self, x, y):
        self.d.pieslice([x - 36, y - 32, x + 36, y + 32], 180, 360, fill="#c9a37a", outline="#8f6b45", width=3)
        self.d.rounded_rectangle([x - 11, y - 2, x + 11, y + 28], 6, fill="#f0e2cb", outline="#8f6b45", width=3)

    def fish(self, x, y):
        self.d.rounded_rectangle([x - 100, y - 46, x + 100, y + 46], 38, fill="#f08a5d", outline="#f9c3a4", width=5)
        for i in range(-2, 3):
            self.d.arc([x + i * 34 - 26, y - 34, x + i * 34 + 26, y + 34], 290, 70, fill="#f9c3a4", width=5)

    def egg(self, x, y):
        self.d.ellipse([x - 62, y - 47, x + 62, y + 47], fill="#fffdf7", outline="#ddd5c0", width=4)
        self.dot(x + 6, y, 27, "#f3b02c", "#d9951a", 4)

    def carrot(self, x, y):
        self.dot(x, y, 25, "#ee8a34", "#c96a1c")
        self.d.polygon(_hexagon(x, y, 10), fill="#f6b070")

    def onion(self, x, y):
        for r in (30, 20):
            self.d.arc([x - r, y - r, x + r, y + r], 20, 330, fill="#b887b5", width=6)

    def potato(self, x, y):
        self.d.rounded_rectangle([x - 34, y - 25, x + 34, y + 25], 18, fill="#ecc873", outline="#c49c42", width=4)

    def lemon(self, x, y):
        self.dot(x, y, 38, "#f0c62e")
        self.dot(x, y, 31, "#fff3b0")
        for i in range(8):
            a = i * math.pi / 4
            self.d.line([x, y, x + 28 * math.cos(a), y + 28 * math.sin(a)], fill="#f0c62e", width=5)

    def apple(self, x, y):
        self.cube(x, y, "#f4ecc0", "#c23b2c")

    def dollop(self, x, y):
        for i in range(7):
            self.dot(x + 32 * math.cos(i * .9), y + 25 * math.sin(i * .9), 44, "#fffdf8")
        self.d.arc([x - 42, y - 28, x + 42, y + 28], 20, 200, fill="#d8d3c4", width=5)

    def grain(self, x, y):
        for _ in range(4):
            self.dot(x + self.random.randint(-22, 22), y + self.random.randint(-16, 16), 7, "#f2dfae", "#cdae66", 2)

    def label(self, name: str) -> None:
        """Main title and, after "mit", "aus", "with", … a smaller second line."""
        parts = re.split(r"\s+(?=(?:mit|aus|auf|ohne|in|with|from|and)\s)", name.strip(), maxsplit=1)
        self.d.rounded_rectangle([250, 762, W - 250, 912], 28, fill="#fbf7ee")
        lines = [(774, parts[0], 60, "#4a3420", "Bold"), (850, parts[1], 36, "#7a5c3c", "Regular")] if len(parts) > 1 \
            else [(804, parts[0], 60, "#4a3420", "Bold")]
        for y, text, size, colour, style in lines:
            font = _font(style, size)
            while size > 24 and font.getlength(text) > W - 570:
                size -= 2
                y += 1
                font = _font(style, size)
            while font.getlength(text) > W - 570:
                text = text[:-2].rstrip(" …") + "…"
            self.d.text(((W - font.getlength(text)) / 2, y), text, font=font, fill=colour)


# (pattern, piece, how many). Large pieces first, they are drawn below the small ones.
_PIECES = [
    (r"lachs|fisch|forelle|kabeljau|salmon|\bfish|\bcod\b", "fish", 4), (r"spaghetti|nudel|pasta|penne|tagliatelle|noodle", "noodle", 34),
    (r"quinoa|\breis\b|couscous|bulgur|hirse|\brice\b", "grain", 16), (r"kartoffel|potato", "potato", 12),
    (r"hackbäll|meatball|frikadelle", "ball", 10), (r"hähnchen|pute|huhn|schwein|geschnetzel|tofu|chicken|turkey|pork", "strip", 13),
    (r"\bhack|rinderhack|\bmince", "nut", 14), (r"blumenkohl|cauliflower", "cauliflower", 9), (r"brokkoli|broccoli", "broccoli", 9),
    (r"champignon|pilz|mushroom", "mushroom", 10), (r"\bei(?:er)?\b|\beggs?\b", "egg", 4), (r"zucchini|gurke|courgette|cucumber", "cucumber", 8),
    (r"möhre|karotte|carrot", "carrot", 10), (r"kirschtomat|\btomaten?\b(?!mark)|tomato", "tomato", 8),
    (r"paprika(?!pulver)|\bpeppers?\b", "pepper", 12), (r"zwiebel|onion|leek|lauch", "onion", 6),
    (r"kichererbse|chickpea", "chickpea", 18), (r"bohne|\bbeans?\b", "bean", 16), (r"linse|lentil|hafer|\boats?\b|müsli", "flake", 34),
    (r"\w*nüsse|nuss|mandel|\bnuts?\b|almond|walnuss", "nut", 12), (r"apfel|äpfel|apple|birne", "apple", 12),
    (r"beere|berry|berries|kirsche", "berry", 16), (r"feta|mozzarella|hüttenkäse|cheese", "cube", 14),
    (r"spinat|basilikum|petersilie|schnittlauch|koriander|kräuter|dill|salat|spinach|parsley|basil|herb", "leaf", 14),
    (r"zitrone|limette|lemon|lime", "lemon", 2), (r"joghurt|quark|schmand|crème|yoghurt|yogurt|tahin", "dollop", 1),
]
_MAX_KINDS = 5


def _font(style: str, size: int):
    from PIL import ImageFont
    try:
        from pathlib import Path
        import hass_frontend
        path = Path(hass_frontend.where()) / "static" / "fonts" / "roboto" / f"Roboto-{style}.woff2"
        return ImageFont.truetype(str(path), size)
    except (ImportError, OSError):
        return ImageFont.load_default(size)


def _jpeg(image) -> bytes:
    out = io.BytesIO()
    image.save(out, "JPEG", quality=85)
    return out.getvalue()


def draw(name: str, ingredients: list[str]):
    """Draw a cover. The same recipe always gives the same picture."""
    text = " \n ".join([name, *ingredients]).casefold()
    # The title names what matters, so its ingredients come first.
    chosen = sorted((entry for entry in _PIECES if re.search(entry[0], text)),
                    key=lambda entry: not re.search(entry[0], name.casefold()))[:_MAX_KINDS]
    tray = bool(_TRAY.search(name))
    base = next((colour for pattern, colour in _BASES if re.search(pattern, name.casefold())), None) or next(
        (colour for pattern, colour in _BASES if not tray and re.search(pattern, text)), "#efe6d2")
    picture = _Picture(name, tray, base)
    for entry in [e for e in _PIECES if e in chosen]:
        _, piece, count = entry
        amount = max(1, round(count * (1.35 if tray else 1) * (1 if len(chosen) < 4 else .75)))
        for x, y in picture.places(amount):
            getattr(picture, piece)(x, y)
    picture.label(name)
    return picture.image


def cover_pair(name: str, ingredients: list[str], photo: bytes | None = None) -> dict:
    """{"details", "thumbnail", "ai_generated"} for the account."""
    from PIL import Image, ImageOps
    if photo:
        try:
            with Image.open(io.BytesIO(photo)) as source:
                image = ImageOps.fit(ImageOps.exif_transpose(source).convert("RGB"), (W, H), Image.Resampling.LANCZOS)
        except OSError as err:
            raise ValueError("The recipe picture cannot be read") from err
    else:
        image = draw(name, ingredients)
    return {"details": _jpeg(image), "thumbnail": _jpeg(image.resize(THUMB, Image.Resampling.LANCZOS)),
            "ai_generated": photo is None}
