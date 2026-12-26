"""GlossTrace-V4.1 on the GPU, for ocr_page_server.py. Uses the project's own engine."""

import torch
from glosstrace_ocr.engine import GlossTraceOCR

# Its default shrinks pages to 1 megapixel, which skipped text on dense pages; 3 read more in testing.
MAX_PIXELS = 3010560

engine = None


def load():
    global engine
    if not torch.cuda.is_available():
        raise RuntimeError("no GPU in the container")
    engine = GlossTraceOCR("/model", max_edge=MAX_PIXELS)
    engine.ensure_loaded()


def read(image) -> dict:
    try:
        result = engine.recognize(image, return_char_details=False)
    except torch.cuda.OutOfMemoryError:
        torch.cuda.empty_cache()
        raise
    return {"text": "\n".join(result["native_lines"]) or result["text"], "stats": result["stats"]}
