"""Minimal dependency-free QR Code (Model 2, byte mode, ECC level L) SVG renderer.

Used to render the Quark App login QR locally without third-party services or extra packages.
"""

from __future__ import annotations

# (ec_bytes_per_block, [(block_count, data_bytes_per_block), ...]) for ECC level L, versions 1..15.
_BLOCKS: list[tuple[int, list[tuple[int, int]]] | None] = [
    None,
    (7, [(1, 19)]),
    (10, [(1, 34)]),
    (15, [(1, 55)]),
    (20, [(1, 80)]),
    (26, [(1, 108)]),
    (18, [(2, 68)]),
    (20, [(2, 78)]),
    (24, [(2, 97)]),
    (30, [(2, 116)]),
    (18, [(2, 68), (2, 69)]),
    (20, [(4, 81)]),
    (24, [(2, 92), (2, 93)]),
    (26, [(4, 107)]),
    (30, [(3, 115), (1, 116)]),
    (22, [(5, 87), (1, 88)]),
]

_ALIGNMENT: list[list[int]] = [
    [],
    [],
    [6, 18],
    [6, 22],
    [6, 26],
    [6, 30],
    [6, 34],
    [6, 22, 38],
    [6, 24, 42],
    [6, 26, 46],
    [6, 28, 50],
    [6, 30, 54],
    [6, 32, 58],
    [6, 34, 62],
    [6, 26, 46, 66],
    [6, 26, 48, 70],
]

_ECC_L_BITS = 1
_FORMAT_MASK = 0x5412

_EXP = [0] * 512
_LOG = [0] * 256
_x = 1
for _i in range(255):
    _EXP[_i] = _x
    _LOG[_x] = _i
    _x <<= 1
    if _x & 0x100:
        _x ^= 0x11D
for _i in range(255, 512):
    _EXP[_i] = _EXP[_i - 255]


def _gf_mul(a: int, b: int) -> int:
    if a == 0 or b == 0:
        return 0
    return _EXP[_LOG[a] + _LOG[b]]


def _rs_generator(degree: int) -> list[int]:
    poly = [1]
    for i in range(degree):
        factor = _EXP[i]
        nxt = [0] * (len(poly) + 1)
        for j, coeff in enumerate(poly):
            nxt[j] ^= coeff
            nxt[j + 1] ^= _gf_mul(coeff, factor)
        poly = nxt
    return poly


def _rs_remainder(data: list[int], degree: int) -> list[int]:
    gen = _rs_generator(degree)
    rem = [0] * degree
    for byte in data:
        factor = byte ^ rem[0]
        rem = rem[1:] + [0]
        for i in range(degree):
            rem[i] ^= _gf_mul(gen[i + 1], factor)
    return rem


def _choose_version(byte_len: int) -> int:
    for version in range(1, len(_BLOCKS)):
        groups = _BLOCKS[version][1]
        capacity = sum(count * size for count, size in groups)
        header_bits = 4 + (8 if version <= 9 else 16)
        if header_bits + byte_len * 8 <= capacity * 8:
            return version
    raise ValueError("QR payload too large")


def _build_codewords(text: str, version: int) -> list[int]:
    payload = text.encode("utf-8")
    ec_len, groups = _BLOCKS[version]  # type: ignore[misc]
    total_data = sum(count * size for count, size in groups)
    bits: list[int] = []

    def append(value: int, width: int) -> None:
        for shift in range(width - 1, -1, -1):
            bits.append((value >> shift) & 1)

    append(0b0100, 4)
    append(len(payload), 8 if version <= 9 else 16)
    for byte in payload:
        append(byte, 8)
    cap_bits = total_data * 8
    for _ in range(min(4, cap_bits - len(bits))):
        bits.append(0)
    while len(bits) % 8:
        bits.append(0)
    codewords = []
    for i in range(0, len(bits), 8):
        value = 0
        for bit in bits[i : i + 8]:
            value = (value << 1) | bit
        codewords.append(value)
    pad = (0xEC, 0x11)
    pad_idx = 0
    while len(codewords) < total_data:
        codewords.append(pad[pad_idx % 2])
        pad_idx += 1

    blocks: list[list[int]] = []
    pos = 0
    for count, size in groups:
        for _ in range(count):
            blocks.append(codewords[pos : pos + size])
            pos += size
    ec_blocks = [_rs_remainder(block, ec_len) for block in blocks]

    result: list[int] = []
    max_data = max(len(block) for block in blocks)
    for i in range(max_data):
        for block in blocks:
            if i < len(block):
                result.append(block[i])
    for i in range(ec_len):
        for block in ec_blocks:
            result.append(block[i])
    return result


class _Matrix:
    def __init__(self, size: int):
        self.size = size
        self.dark = [[False] * size for _ in range(size)]
        self.fixed = [[False] * size for _ in range(size)]

    def set(self, x: int, y: int, dark: bool) -> None:
        if 0 <= x < self.size and 0 <= y < self.size:
            self.dark[y][x] = bool(dark)
            self.fixed[y][x] = True

    def draw_format_bits(self, mask: int) -> None:
        data = (_ECC_L_BITS << 3) | mask
        rem = data
        for _ in range(10):
            rem = (rem << 1) ^ ((rem >> 9) * 0x537)
        bits = ((data << 10) | (rem & 0x3FF)) ^ _FORMAT_MASK
        size = self.size

        def get(i: int) -> bool:
            return bool((bits >> i) & 1)

        for i in range(6):
            self.set(8, i, get(i))
        self.set(8, 7, get(6))
        self.set(8, 8, get(7))
        self.set(7, 8, get(8))
        for i in range(9, 15):
            self.set(14 - i, 8, get(i))
        for i in range(8):
            self.set(size - 1 - i, 8, get(i))
        for i in range(8, 15):
            self.set(8, size - 15 + i, get(i))
        self.set(8, size - 8, True)

    def draw_function_patterns(self, version: int) -> None:
        size = self.size

        def finder(x0: int, y0: int) -> None:
            for dy in range(-1, 8):
                for dx in range(-1, 8):
                    inside = 0 <= dx <= 6 and 0 <= dy <= 6
                    dark = inside and (
                        dx in (0, 6) or dy in (0, 6) or (2 <= dx <= 4 and 2 <= dy <= 4)
                    )
                    self.set(x0 + dx, y0 + dy, dark)

        finder(0, 0)
        finder(size - 7, 0)
        finder(0, size - 7)

        for i in range(8, size - 8):
            dark = i % 2 == 0
            self.set(i, 6, dark)
            self.set(6, i, dark)

        centers = _ALIGNMENT[version]
        for cy in centers:
            for cx in centers:
                if (cx == 6 and cy == 6) or (cx == 6 and cy == size - 7) or (cx == size - 7 and cy == 6):
                    continue
                for dy in range(-2, 3):
                    for dx in range(-2, 3):
                        dark = max(abs(dx), abs(dy)) != 1
                        self.set(cx + dx, cy + dy, dark)

        self.draw_format_bits(0)

        if version >= 7:
            rem = version
            for _ in range(12):
                rem = (rem << 1) ^ ((rem >> 11) * 0x1F25)
            bits = (version << 12) | rem
            for i in range(18):
                bit = bool((bits >> i) & 1)
                a = size - 11 + i % 3
                b = i // 3
                self.set(a, b, bit)
                self.set(b, a, bit)

    def draw_codewords(self, codewords: list[int]) -> None:
        size = self.size
        bits: list[int] = []
        for cw in codewords:
            for shift in range(7, -1, -1):
                bits.append((cw >> shift) & 1)
        idx = 0
        right = size - 1
        while right >= 1:
            if right == 6:
                right = 5
            for vert in range(size):
                for j in range(2):
                    x = right - j
                    upward = ((right + 1) & 2) == 0
                    y = size - 1 - vert if upward else vert
                    if not self.fixed[y][x] and idx < len(bits):
                        self.dark[y][x] = bool(bits[idx])
                        idx += 1
            right -= 2


_MASKS = (
    lambda x, y: (x + y) % 2 == 0,
    lambda x, y: y % 2 == 0,
    lambda x, y: x % 3 == 0,
    lambda x, y: (x + y) % 3 == 0,
    lambda x, y: (x // 3 + y // 2) % 2 == 0,
    lambda x, y: (x * y) % 2 + (x * y) % 3 == 0,
    lambda x, y: ((x * y) % 2 + (x * y) % 3) % 2 == 0,
    lambda x, y: ((x + y) % 2 + (x * y) % 3) % 2 == 0,
)


def _run_penalty(line: list[bool]) -> int:
    score = 0
    run = 1
    for i in range(1, len(line)):
        if line[i] == line[i - 1]:
            run += 1
        else:
            if run >= 5:
                score += 3 + (run - 5)
            run = 1
    if run >= 5:
        score += 3 + (run - 5)
    return score


def _penalty(dark: list[list[bool]]) -> int:
    size = len(dark)
    score = 0
    for row in dark:
        score += _run_penalty(row)
    for x in range(size):
        score += _run_penalty([dark[y][x] for y in range(size)])
    for y in range(size - 1):
        for x in range(size - 1):
            color = dark[y][x]
            if color == dark[y][x + 1] == dark[y + 1][x] == dark[y + 1][x + 1]:
                score += 3
    pat1 = [True, False, True, True, True, False, True, False, False, False, False]
    pat2 = [False, False, False, False, True, False, True, True, True, False, True]
    for y in range(size):
        row = dark[y]
        for x in range(size - 10):
            seg = row[x : x + 11]
            if seg == pat1 or seg == pat2:
                score += 40
    for x in range(size):
        col = [dark[y][x] for y in range(size)]
        for y in range(size - 10):
            seg = col[y : y + 11]
            if seg == pat1 or seg == pat2:
                score += 40
    total = size * size
    dark_count = sum(1 for row in dark for cell in row if cell)
    score += (abs(dark_count * 20 - total * 10) // total) * 10
    return score


def encode_qr(text: str, mask: int | None = None) -> list[list[bool]]:
    """Return the QR module matrix (True = dark) for UTF-8 byte-mode text, ECC level L."""
    version = _choose_version(len(text.encode("utf-8")))
    codewords = _build_codewords(text, version)
    base = _Matrix(4 * version + 17)
    base.draw_function_patterns(version)
    base.draw_codewords(codewords)

    masks = [mask] if mask is not None else list(range(8))
    best: list[list[bool]] | None = None
    best_score = 1 << 60
    for mask_idx in masks:
        candidate = [row[:] for row in base.dark]
        fn = _MASKS[mask_idx]
        for y in range(base.size):
            for x in range(base.size):
                if not base.fixed[y][x] and fn(x, y):
                    candidate[y][x] = not candidate[y][x]
        m = _Matrix(base.size)
        m.dark = candidate
        m.fixed = [row[:] for row in base.fixed]
        m.draw_format_bits(mask_idx)
        score = _penalty(m.dark)
        if score < best_score:
            best_score = score
            best = m.dark
    assert best is not None
    return best


def qr_svg(text: str, module_size: int = 6, border: int = 4, mask: int | None = None) -> str:
    """Render a self-contained SVG QR code (white quiet zone included)."""
    dark = encode_qr(text, mask=mask)
    size = len(dark)
    total = size + 2 * border
    parts: list[str] = []
    for y, row in enumerate(dark):
        x = 0
        while x < size:
            if row[x]:
                start = x
                while x < size and row[x]:
                    x += 1
                width = x - start
                parts.append(f"M{start + border} {y + border}h{width}v1h-{width}z")
            else:
                x += 1
    path = "".join(parts)
    px = total * module_size
    return (
        f'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 {total} {total}" '
        f'width="{px}" height="{px}" shape-rendering="crispEdges" role="img" aria-label="QR code">'
        f'<rect width="{total}" height="{total}" fill="#ffffff"/>'
        f'<path d="{path}" fill="#000000"/></svg>'
    )
