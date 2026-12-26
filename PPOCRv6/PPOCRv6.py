"""Client for the PP-OCRv6 container (see docker-compose.yml). It runs on the CPU."""

import json

import ocr_engines


def recognize(image_path: str) -> tuple[str, str]:
    """OCR one page: (text, layout JSON).

    The layout holds every line found, in reading order:
    {"image_size": [w, h], "lines": [{"bbox": [x1, y1, x2, y2], "text": ..., "conf": 0-1}]}.
    """
    result = ocr_engines.read_page("ppocr", image_path)
    return result.pop("text"), json.dumps(result, ensure_ascii=False)
