"""Media detection, image dimension parsing, and token estimation for chat requests."""

from __future__ import annotations

import base64
import binascii
import json
import math
import struct
from collections.abc import Iterable, Iterator
from dataclasses import dataclass
from typing import Any

# Keys cover both `type` values and standalone fields that engines inspect regardless of `type`.
PART_MEDIA = {
    "image_url": "image",
    "input_image": "image",
    "image_pil": "image",
    "video_url": "video",
    "audio_url": "audio",
    "input_audio": "audio",
    "image_embeds": "embedding",
    "audio_embeds": "embedding",
    "video_embeds": "embedding",
    "prompt_embeds": "embedding",
}
# Non-media content-part `type` values that vLLM accepts as text or tool references.
TEXT_PARTS = frozenset(
    {"text", "input_text", "output_text", "refusal", "thinking", "tool_reference"}
)
# Qwen2-VL prior: one token per 28x28 pixel patch plus start and end vision tokens.
PIXELS_PER_TOKEN = 784
IMAGE_TOKENS = 2
# Fallback pixel count for unreadable images when serving.media_max_pixels is 0.
UNKNOWN_PIXELS = 1024 * 1024
# Pillow 12 raises DecompressionBombError above twice Image.MAX_IMAGE_PIXELS (89,478,485 pixels).
DECODED_PIXELS = 178_956_970
MEGAPIXEL = 1_000_000
# Decay factor per observation, giving an effective window of about 20 observations.
FORGETTING = 0.95
# Small nonzero prior weight keeps underdetermined fits stable until varied sizes arrive.
PRIOR_WEIGHT = 0.1
SAMPLE_BAND = 2.0
# Additive slack in STEP_TOKENS lets a zero coefficient grow positive again.
STEP_FACTOR = 1.5
STEP_TOKENS = 1.0
HEADER_CHARS = 1 << 18
_JPEG_FRAMES = frozenset(range(0xC0, 0xD0)) - {0xC4, 0xC8, 0xCC}
# DIB header lengths in bytes for BMP variants with 32-bit dimensions that Pillow decodes.
_BMP_HEADERS = frozenset({40, 52, 56, 64, 108, 124})


def part_media(part: dict[str, Any]) -> set[str]:
    """Media types that an engine can read from a content part."""
    found = {
        PART_MEDIA[name] for name, value in part.items() if name in PART_MEDIA and value is not None
    }
    kind = part.get("type")
    if isinstance(kind, str) and kind in PART_MEDIA:
        found.add(PART_MEDIA[kind])
    return found


def has_media(body: dict[str, Any]) -> bool:
    """Whether any message in a chat body contains a media part."""
    for message in body.get("messages") or []:
        content = message.get("content") if isinstance(message, dict) else None
        if isinstance(content, list) and any(
            isinstance(part, dict) and part_media(part) for part in content
        ):
            return True
    return False


def part_types(media_types: Iterable[str]) -> frozenset[str]:
    """Allowed content-part `type` strings for text and the enabled media categories."""
    tested = set(media_types)
    return TEXT_PARTS | {name for name, media in PART_MEDIA.items() if media in tested}


def _png(data: bytes) -> tuple[int, int] | None:
    if len(data) >= 24 and data[:8] == b"\x89PNG\r\n\x1a\n" and data[12:16] == b"IHDR":
        return struct.unpack(">II", data[16:24])
    return None


def _gif(data: bytes) -> tuple[int, int] | None:
    if len(data) >= 10 and data[:6] in (b"GIF87a", b"GIF89a"):
        return struct.unpack("<HH", data[6:10])
    return None


def _webp(data: bytes) -> tuple[int, int] | None:
    if data[:4] != b"RIFF" or data[8:12] != b"WEBP":
        return None
    kind = data[12:16]
    if kind == b"VP8 " and len(data) >= 30:
        width, height = struct.unpack("<HH", data[26:30])
        return width & 0x3FFF, height & 0x3FFF
    if kind == b"VP8L" and len(data) >= 25:
        bits = int.from_bytes(data[21:25], "little")
        return (bits & 0x3FFF) + 1, (bits >> 14 & 0x3FFF) + 1
    if kind == b"VP8X" and len(data) >= 30:
        return int.from_bytes(data[24:27], "little") + 1, int.from_bytes(data[27:30], "little") + 1
    return None


def _jpeg(data: bytes) -> tuple[int, int] | None:
    if data[:2] != b"\xff\xd8":
        return None
    at = 2
    while at + 4 <= len(data):
        if data[at] != 0xFF:
            return None
        marker = data[at + 1]
        if marker == 0xFF:
            at += 1
            continue
        if marker == 0x01 or 0xD0 <= marker <= 0xD7:
            at += 2
            continue
        (length,) = struct.unpack(">H", data[at + 2 : at + 4])
        if marker in _JPEG_FRAMES and at + 9 <= len(data):
            height, width = struct.unpack(">HH", data[at + 5 : at + 9])
            return width, height
        at += 2 + length
    return None


def _bmp(data: bytes) -> tuple[int, int] | None:
    if data[:2] != b"BM" or len(data) < 26:
        return None
    (length,) = struct.unpack("<I", data[14:18])
    if length == 12:
        return struct.unpack("<HH", data[18:22])
    if length not in _BMP_HEADERS:
        return None
    width, height = struct.unpack("<Ii", data[18:26])
    # BMP headers store a negative height for top-down row order.
    return width, abs(height)


def _boxes(data: bytes) -> Iterator[tuple[bytes, bytes]]:
    """Four-byte type and payload for each complete ISO base-media box in `data`."""
    at = 0
    while at + 8 <= len(data):
        size, kind = struct.unpack(">I4s", data[at : at + 8])
        # Box size 0 marks the final box, which extends to the end of the buffer.
        size = size or len(data) - at
        if size < 8 or at + size > len(data):
            return
        yield kind, data[at + 8 : at + size]
        at += size


def _primary_properties(pitm: bytes, ipma: bytes) -> list[int]:
    """One-based `ipco` property indices linked to the primary item."""
    if len(pitm) <= 4:
        return []
    primary = int.from_bytes(pitm[4:], "big")
    # Box version selects the item-ID width, and flag bit 0 selects the property-index width.
    item_bytes = 4 if ipma[:1] > b"\0" else 2
    number_bytes = 2 if int.from_bytes(ipma[1:4], "big") & 1 else 1
    at = 8
    while at + item_bytes < len(ipma):
        item = int.from_bytes(ipma[at : at + item_bytes], "big")
        start = at + item_bytes + 1
        at = start + ipma[start - 1] * number_bytes
        if item == primary and at <= len(ipma):
            numbers = (ipma[n : n + number_bytes] for n in range(start, at, number_bytes))
            # Clear the top bit, which marks an essential property in `ipma`.
            return [int.from_bytes(n, "big") & (1 << 8 * number_bytes - 1) - 1 for n in numbers]
    return []


def _avif(data: bytes) -> tuple[int, int] | None:
    if data[4:8] != b"ftyp":
        return None
    boxes = dict(_boxes(data))
    brands = boxes.get(b"ftyp", b"")
    if not {b"avif", b"avis"} & {brands[at : at + 4] for at in range(0, len(brands), 4)}:
        return None
    # Child boxes of `meta` start after its 4-byte version and flags header.
    items = dict(_boxes(boxes.get(b"meta", b"")[4:]))
    links = dict(_boxes(items.get(b"iprp", b"")))
    properties = dict(enumerate(_boxes(links.get(b"ipco", b"")), 1))
    # Inspect only the primary item so tiles, thumbnails, and gain maps do not override image size.
    for number in _primary_properties(items.get(b"pitm", b""), links.get(b"ipma", b"")):
        kind, payload = properties.get(number, (b"", b""))
        if kind == b"ispe" and len(payload) >= 12:
            return struct.unpack(">II", payload[4:12])
    return None


def image_size(url: Any) -> tuple[int, int] | None:
    """Width and height of a base64 `data:` PNG, JPEG, GIF, WebP, BMP, or AVIF image, or None."""
    if not isinstance(url, str) or url[:5].lower() != "data:":
        return None
    header, _, text = url.partition(",")
    if not header.lower().endswith(";base64"):
        return None
    head = text[:HEADER_CHARS]
    try:
        data = base64.b64decode(head[: len(head) // 4 * 4])
    except (binascii.Error, ValueError):
        return None
    for read in (_png, _jpeg, _webp, _gif, _bmp, _avif):
        if (size := read(data)) is not None:
            return size if min(size) > 0 else None
    return None


def _part_pixels(part: dict[str, Any]) -> int | None:
    for name in ("image_url", "input_image"):
        value = part.get(name)
        size = image_size(value.get("url") if isinstance(value, dict) else value)
        if size is not None:
            return size[0] * size[1]
    return None


@dataclass(frozen=True)
class PromptParts:
    """Concatenated message and tool text plus per-part pixel counts from a chat body."""

    text: str
    pixels: tuple[int | None, ...]


def prompt_parts(body: dict[str, Any]) -> PromptParts:
    """Extracted text and per-media-part pixel counts (or None when unreadable) for a chat body."""
    text: list[str] = []
    pixels: list[int | None] = []
    for message in body.get("messages") or []:
        content = message.get("content", "") if isinstance(message, dict) else ""
        for part in content if isinstance(content, list) else [content]:
            if isinstance(part, dict) and part_media(part):
                pixels.append(_part_pixels(part))
            elif isinstance(part, dict) and isinstance(part.get("text"), str):
                text.append(part["text"])
            elif part is not None:
                text.append(part if isinstance(part, str) else str(part))
    tools = body.get("tools")
    if tools:
        text.append(json.dumps(tools, separators=(",", ":"), default=str))
    return PromptParts("".join(text), tuple(pixels))


def _solve(matrix: list[list[float]], vector: list[float]) -> list[float] | None:
    """Gaussian-elimination solution for a linear system, or None when the matrix is singular."""
    size = len(vector)
    rows = [[*matrix[i], vector[i]] for i in range(size)]
    for col in range(size):
        pivot = max(range(col, size), key=lambda r: abs(rows[r][col]))
        if abs(rows[pivot][col]) < 1e-12:
            return None
        rows[col], rows[pivot] = rows[pivot], rows[col]
        for r in range(size):
            if r != col:
                factor = rows[r][col] / rows[col][col]
                rows[r] = [a - factor * b for a, b in zip(rows[r], rows[col], strict=True)]
    return [rows[i][size] / rows[i][i] for i in range(size)]


def _dot(a: Iterable[float], b: Iterable[float]) -> float:
    return sum(x * y for x, y in zip(a, b, strict=True))


PRIOR = (0.0, float(IMAGE_TOKENS), MEGAPIXEL / PIXELS_PER_TOKEN)


class MediaTokens:
    """Non-negative least-squares estimator of media tokens from engine tokenize responses."""

    def __init__(self, min_pixels: int = 0, max_pixels: int = 0) -> None:
        self.min_pixels = min_pixels
        self.max_pixels = max_pixels
        self.coef = list(PRIOR)
        self._gram = [[0.0] * 3 for _ in range(3)]
        self._moment = [0.0] * 3
        floor = min_pixels / MEGAPIXEL
        # Any valid feature vector (1, n, P) is a non-negative combination of these three corners.
        # Bounding the relative update at each corner bounds the update for every valid request.
        self._corners = ((1.0, 1.0, floor), (0.0, 1.0, floor), (0.0, 0.0, 1.0))
        # Synthetic prior samples for 1 or 2 images at 0.25 MP and 1 MP after pixel clamping.
        sizes = [self._clamp(n) / MEGAPIXEL for n in (MEGAPIXEL // 4, MEGAPIXEL)]
        self._prior_points = [(1.0, n, n * size) for n in (1.0, 2.0) for size in sizes]

    def _clamp(self, pixels: int | None) -> int:
        if pixels is None:
            return self.max_pixels or UNKNOWN_PIXELS
        pixels = max(pixels, self.min_pixels)
        return min(pixels, self.max_pixels) if self.max_pixels else pixels

    def _features(self, pixels: Iterable[int | None]) -> tuple[float, float, float]:
        clamped = [self._clamp(p) for p in pixels]
        return 1.0, float(len(clamped)), sum(clamped) / MEGAPIXEL

    def estimate(self, parts: PromptParts) -> float:
        """Estimated media token count for `parts`, including per-request media overhead."""
        return _dot(self.coef, self._features(parts.pixels)) if parts.pixels else 0.0

    def learn(self, parts: PromptParts, tokens: float) -> None:
        """Update fitted weights from tokens that an engine counted above the text estimate."""
        if not parts.pixels or None in parts.pixels or not math.isfinite(tokens):
            return
        features = self._features(parts.pixels)
        estimate = _dot(self.coef, features)
        tokens = min(max(tokens, estimate / SAMPLE_BAND), estimate * SAMPLE_BAND)
        for i in range(3):
            self._moment[i] = FORGETTING * self._moment[i] + features[i] * tokens
            for j in range(3):
                self._gram[i][j] = FORGETTING * self._gram[i][j] + features[i] * features[j]
        self.coef = self._bounded(self._fit())

    def _fit(self) -> list[float]:
        """Non-negative coefficients from weighted least squares combined with the prior."""
        weight = PRIOR_WEIGHT / len(self._prior_points)
        points = self._prior_points
        matrix = [
            [self._gram[i][j] + weight * sum(x[i] * x[j] for x in points) for j in range(3)]
            for i in range(3)
        ]
        vector = [
            self._moment[i] + weight * sum(x[i] * _dot(PRIOR, x) for x in points) for i in range(3)
        ]
        best, lowest = [0.0] * 3, 0.0
        # For a convex quadratic objective, checking every active subset finds the global optimum.
        for mask in range(1, 8):
            free = [i for i in range(3) if mask >> i & 1]
            found = _solve([[matrix[i][j] for j in free] for i in free], [vector[i] for i in free])
            if found is None or min(found) < 0:
                continue
            coef = [0.0] * 3
            for i, value in zip(free, found, strict=True):
                coef[i] = value
            cost = _dot(coef, [_dot(row, coef) for row in matrix]) - 2 * _dot(coef, vector)
            if cost < lowest:
                best, lowest = coef, cost
        return best

    def _bounded(self, fit: list[float]) -> list[float]:
        """Coefficients interpolated toward `fit` within the per-corner step bounds."""
        share = 1.0
        for corner in self._corners:
            old, new = _dot(self.coef, corner), _dot(fit, corner)
            high, low = old * STEP_FACTOR + STEP_TOKENS, old / STEP_FACTOR - STEP_TOKENS
            if new > high:
                share = min(share, (high - old) / (new - old))
            elif new < low:
                share = min(share, (old - low) / (old - new))
        return [a + share * (b - a) for a, b in zip(self.coef, fit, strict=True)]
