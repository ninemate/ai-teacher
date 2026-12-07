FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    HF_HUB_DISABLE_TELEMETRY=1

RUN apt-get update \
    && apt-get install -y --no-install-recommends curl tesseract-ocr tesseract-ocr-hun tesseract-ocr-eng \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /app

COPY services/ingestion/requirements.txt /tmp/requirements.txt
ARG TORCH_CPU=false
RUN if [ "$TORCH_CPU" = "true" ]; then pip install --index-url https://download.pytorch.org/whl/cpu torch; fi
RUN pip install -r /tmp/requirements.txt
# MOBI/AZW/AZW3 are unpacked by the pure-Python `mobi` package (no Calibre). It imports `imghdr`, which Python 3.13
# removed; requirements.txt pulls the `standard-imghdr` backport on 3.13+. Fail the build here rather than at the
# first Kindle book if the base image or package moves on.
RUN python -c "import mobi.kindleunpack"

ARG EMBEDDING_MODEL=intfloat/multilingual-e5-base
RUN python -c "from sentence_transformers import SentenceTransformer; SentenceTransformer('${EMBEDDING_MODEL}')"

ENV HF_HUB_OFFLINE=1

COPY services/common/teacher_common /app/teacher_common
COPY config /app/config
COPY services/ingestion/app /app

CMD ["uvicorn", "main:app", "--host", "0.0.0.0", "--port", "8081"]

