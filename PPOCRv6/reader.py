"""PP-OCRv6 medium on the CPU, for ocr_page_server.py."""

import os

import numpy as np

pipeline = None


def load():
    global pipeline
    from paddlex import create_pipeline
    from paddlex.inference import PaddlePredictorOption, load_pipeline_config

    config = load_pipeline_config("OCR")
    config["use_doc_preprocessor"] = config["use_textline_orientation"] = False
    config["SubModules"]["TextDetection"]["model_name"] = "PP-OCRv6_medium_det"
    config["SubModules"]["TextRecognition"]["model_name"] = "PP-OCRv6_medium_rec"
    pipeline = create_pipeline(config=config, device="cpu",
                               pp_option=PaddlePredictorOption(cpu_threads=int(os.environ.get("THREADS", "4"))))


def reading_order(lines: list[dict]) -> list[dict]:
    """Columns right to left, top to bottom within one. PaddleX's own order is for horizontal text."""
    columns = []
    for line in sorted(lines, key=lambda line: -(line["bbox"][0] + line["bbox"][2])):
        left, _, right, _ = line["bbox"]
        for column in columns:
            a, b = column[0]["bbox"][0], column[0]["bbox"][2]
            if min(b, right) - max(a, left) > 0.5 * min(b - a, right - left):
                column.append(line)
                break
        else:
            columns.append([line])
    return [line for column in columns for line in sorted(column, key=lambda line: line["bbox"][1])]


def read(image) -> dict:
    result = next(iter(pipeline.predict(np.asarray(image)[:, :, ::-1].copy())))  # RGB to BGR
    lines = []
    for corners, text, confidence in zip(result["rec_polys"], result["rec_texts"], result["rec_scores"]):
        xs, ys = [int(x) for x, _ in corners], [int(y) for _, y in corners]
        lines.append({"bbox": [min(xs), min(ys), max(xs), max(ys)], "text": text, "conf": round(float(confidence), 3)})
    lines = reading_order(lines)
    return {"text": "\n".join(line["text"] for line in lines), "image_size": list(image.size), "lines": lines}
