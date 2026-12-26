# Reuses the vLLM image HunyuanOCR runs on, for its PyTorch and Transformers.
FROM vllm/vllm-openai:latest
ADD https://github.com/qikasnowman/GlossTrace-OCR.git#8d55bf6e596021337445c3b4706827b8c9402e34 /opt/glosstrace
ENV PYTHONPATH=/opt/glosstrace HF_HUB_OFFLINE=1
WORKDIR /app
ENTRYPOINT []
CMD ["python3", "-u", "ocr_page_server.py"]
