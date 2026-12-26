"""Client for the GlossTrace container (see docker-compose.yml)."""

import ocr_engines


def recognize(image_path: str) -> str:
    """OCR one page and return its text ("" if the page has none)."""
    return ocr_engines.read_page("glosstrace", image_path)["text"]
