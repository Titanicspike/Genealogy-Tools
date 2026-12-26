# Paddle 3.3.0's oneDNN speed-up crashes on PP-OCRv6; 3.2.2's works.
FROM python:3.12-slim
RUN apt-get update && apt-get install -y --no-install-recommends libgl1 libglib2.0-0 libgomp1 && rm -rf /var/lib/apt/lists/*
RUN pip install --no-cache-dir "paddlex[ocr-core]==3.8.0" "paddlepaddle==3.2.2"
ENV PADDLE_PDX_DISABLE_MODEL_SOURCE_CHECK=True
WORKDIR /app
CMD ["python", "-u", "ocr_page_server.py"]
