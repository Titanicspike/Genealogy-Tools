import base64
import math
import mimetypes
import re
from io import BytesIO

from openai import OpenAI, BadRequestError
from PIL import Image

import ocr_engines
from ocr_cleanup import collapse_repetitions

client = OpenAI(
    api_key="EMPTY",
    base_url="http://127.0.0.1:9000/v1"
)

MAX_RESIZE_ATTEMPTS = 5
RESIZE_MARGIN = 0.95

# Chosen by testing, then confirmed on 440 other library pages (2026-12-25). A long prompt with a 1.3
# penalty and unscaled images found 63% of the characters; these find 81%. Small
# scans came back almost empty at their own size, and a high penalty makes the
# model skip characters that a genealogy really does repeat.
PROMPT = "提取图中的文字。"
LONGEST_SIDE = 2000
MAX_TOKENS = 8192
REPETITION_PENALTY = 1.0
# Without a penalty some pages loop until they hit MAX_TOKENS. Those are read again with this.
RETRY_REPETITION_PENALTY = 1.05


def encode_image(path, scale=1.0):
    mime_type, _ = mimetypes.guess_type(path)

    if mime_type is None or not mime_type.startswith("image/"):
        mime_type = "image/jpeg"

    with Image.open(path) as image:
        image.load()

        if scale != 1.0:
            new_size = (
                max(1, int(image.width * scale)),
                max(1, int(image.height * scale)),
            )

            print(f"Resizing {image.size} -> {new_size}")

            image = image.resize(
                new_size,
                Image.Resampling.LANCZOS
            )

        if image.mode != "RGB":
            image = image.convert("RGB")

        buffer = BytesIO()

        image.save(
            buffer,
            format="JPEG",
            quality=95
        )

        b64_data = base64.b64encode(
            buffer.getvalue()
        ).decode("utf-8")

    return f"data:image/jpeg;base64,{b64_data}"


def extract_mm_token_error(error):
    message = str(error)

    match = re.search(
        r"image item with (\d+) embedding tokens, "
        r"which exceeds the pre-allocated encoder cache size (\d+)",
        message
    )

    if not match:
        return None

    return int(match.group(1)), int(match.group(2))


def extractText(image_path):
    """OCR one page, starting the HunyuanOCR container first if it is stopped."""
    return extract(image_path)[0]


def extract(image_path):
    """Like extractText, but returns (text, stuck).

    stuck is True if the model was still writing at the output limit both times
    it read the page, so the text is probably incomplete.
    """
    with ocr_engines.in_use("hunyuan"):
        return _extract_text(image_path)


def _request(data_uri, repetition_penalty):
    """Ask the model for the page's text. Returns (text, whether it hit the output limit)."""
    response = client.chat.completions.create(
        model="tencent/HunyuanOCR",
        max_tokens=MAX_TOKENS,
        temperature=0,
        messages=[{
            "role": "user",
            "content": [
                {"type": "image_url", "image_url": {"url": data_uri}},
                {"type": "text", "text": PROMPT},
            ]
        }],
        extra_body={"repetition_penalty": repetition_penalty}
    )

    choice = response.choices[0]

    return collapse_repetitions(choice.message.content), choice.finish_reason == "length"


def _read_page(data_uri):
    """Returns (text, stuck)."""
    result, hit_limit = _request(data_uri, REPETITION_PENALTY)

    if hit_limit:
        print(f"Hit the output limit, retrying with penalty {RETRY_REPETITION_PENALTY}")
        retry, retry_hit_limit = _request(data_uri, RETRY_REPETITION_PENALTY)

        # If both looped, keep the first: in testing the retry was mostly invented text.
        if not retry_hit_limit:
            return retry, False

    return result, hit_limit


def _extract_text(image_path):
    print("Starting OCR for image:", image_path)

    with Image.open(image_path) as image:
        scale = LONGEST_SIDE / max(image.size)

    for attempt in range(MAX_RESIZE_ATTEMPTS):
        data_uri = encode_image(image_path, scale)

        try:
            result, stuck = _read_page(data_uri)

            print("OCR Result:", result)

            return result, stuck

        except BadRequestError as error:
            token_error = extract_mm_token_error(error)

            if token_error is None:
                raise

            actual_tokens, cache_size = token_error

            print(
                f"Image too large: {actual_tokens} tokens "
                f"(cache limit: {cache_size})"
            )

            resize_factor = math.sqrt(
                cache_size / actual_tokens
            ) * RESIZE_MARGIN

            scale *= resize_factor

            print(
                f"Retrying with scale {scale:.4f} "
                f"(attempt {attempt + 2}/{MAX_RESIZE_ATTEMPTS})"
            )

    raise RuntimeError(
        f"Failed to resize image within "
        f"{MAX_RESIZE_ATTEMPTS} attempts"
    )