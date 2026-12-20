"""Validation for browser camera JPEG frames."""

import cv2
import numpy as np

MAX_FRAME_BYTES = 2 * 1024 * 1024
MAX_DIMENSION = 1280
MAX_PIXELS = 921600


class InvalidFrame(ValueError):
    pass


def decode_frame(data):
    """Reject oversized dimensions before handing untrusted JPEGs to OpenCV."""
    if not isinstance(data, bytes) or len(data) < 4 or data[:2] != b"\xff\xd8":
        raise InvalidFrame("Invalid JPEG")
    if len(data) > MAX_FRAME_BYTES:
        raise InvalidFrame("Frame too large")
    offset = 2
    dimensions = None
    sof = {0xc0, 0xc1, 0xc2, 0xc3, 0xc5, 0xc6, 0xc7,
           0xc9, 0xca, 0xcb, 0xcd, 0xce, 0xcf}
    while offset < len(data):
        if data[offset] != 0xff:
            raise InvalidFrame("Invalid JPEG marker")
        while offset < len(data) and data[offset] == 0xff:
            offset += 1
        if offset >= len(data):
            raise InvalidFrame("Truncated JPEG")
        marker = data[offset]
        offset += 1
        if marker == 0xda:
            break
        if marker in {0x00, 0xd8, 0xd9} or 0xd0 <= marker <= 0xd7:
            raise InvalidFrame("Invalid JPEG marker")
        if offset + 2 > len(data):
            raise InvalidFrame("Truncated JPEG")
        length = int.from_bytes(data[offset:offset + 2], "big")
        if length < 2 or offset + length > len(data):
            raise InvalidFrame("Invalid JPEG segment")
        if marker in sof:
            if dimensions is not None or length < 8:
                raise InvalidFrame("Invalid JPEG dimensions")
            height = int.from_bytes(data[offset + 3:offset + 5], "big")
            width = int.from_bytes(data[offset + 5:offset + 7], "big")
            if not width or not height or max(width, height) > MAX_DIMENSION or width * height > MAX_PIXELS:
                raise InvalidFrame("Invalid JPEG dimensions")
            dimensions = (height, width)
        offset += length
    if dimensions is None or marker != 0xda or not data.endswith(b"\xff\xd9"):
        raise InvalidFrame("Incomplete JPEG")
    frame = cv2.imdecode(np.frombuffer(data, dtype=np.uint8), cv2.IMREAD_COLOR)
    if frame is None or frame.shape[:2] != dimensions:
        raise InvalidFrame("Invalid JPEG")
    return frame
