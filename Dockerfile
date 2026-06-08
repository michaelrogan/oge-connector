# OGE 278e Holdings Extractor MCP connector — for public hosting. No API key.
FROM python:3.12-slim
WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY server.py .
ENV MCP_TRANSPORT=http HOST=0.0.0.0
# Free + keyless. Reads text-based 278e PDFs; scanned PDFs are flagged (need OCR).
# Optional: OGE_MAX_PDF_BYTES (default 40MB).
# PORT is injected by the host; the server binds to it automatically.
CMD ["python", "server.py"]
