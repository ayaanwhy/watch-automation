# Post-processing `compress` uses sharp/libvips (BSD-2-Clause libimagequant
# 2.4.1). Install the helper's exact lockfile on a glibc Node image and copy
# Node plus the installed modules into the service image.
FROM node:22-bookworm-slim AS png-compress
WORKDIR /png_compress
COPY preprocessing/service/png_compress/package.json preprocessing/service/png_compress/package-lock.json ./
RUN npm ci --omit=dev --no-audit --no-fund \
    && node -e "const v = require('sharp').versions; if (v.imagequant !== '2.4.1') { console.error('unexpected libimagequant ' + v.imagequant); process.exit(1) }"

FROM pytorch/pytorch:2.5.1-cuda12.1-cudnn9-devel

ENV PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    SAM2_BUILD_CUDA=1 \
    SAM2_BUILD_ALLOW_ERRORS=0 \
    WPA_UBG_DIR=/app/preprocessing/UBG \
    WPA_PREPROCESSING_DATA_DIR=/var/lib/wpa-preprocessing/jobs \
    WPA_POSTPROCESSING_DATA_DIR=/var/lib/wpa-postprocessing/jobs \
    WPA_POSTPROCESSING_NODE=/usr/local/bin/node \
    WPA_BIREFNET_MODEL_ROOT=/models/birefnet \
    WPA_SAM_CHECKPOINT=/models/sam2/sam2.1_hiera_tiny.pt \
    WPA_REALESRGAN_MODEL_DIR=/models/realesrgan

RUN apt-get update && apt-get install -y --no-install-recommends \
      build-essential git libglib2.0-0 libgl1 libgomp1 \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /app
COPY preprocessing/runner_base.py /app/preprocessing/runner_base.py
COPY preprocessing/UBG /app/preprocessing/UBG
COPY preprocessing/service /app/preprocessing/service
COPY --from=png-compress /usr/local/bin/node /usr/local/bin/node
COPY --from=png-compress /png_compress/node_modules /app/preprocessing/service/png_compress/node_modules

RUN python -m pip install --upgrade pip==25.0.1 \
    && python -m pip install --no-build-isolation --extra-index-url https://download.pytorch.org/whl/cu121 \
         --constraint /app/preprocessing/service/constraints-cu121.txt \
         -r /app/preprocessing/service/requirements.txt

RUN mkdir -p /var/lib/wpa-preprocessing/jobs /var/lib/wpa-postprocessing/jobs /models/birefnet /models/sam2 /models/realesrgan \
    && useradd --system --uid 10001 --create-home wpa \
    && chown -R wpa:wpa /var/lib/wpa-preprocessing /var/lib/wpa-postprocessing

USER wpa
EXPOSE 8000
HEALTHCHECK --interval=30s --timeout=5s --start-period=60s --retries=3 \
  CMD python -c "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8000/health', timeout=3)"

CMD ["python", "-m", "uvicorn", "preprocessing.service.app:app", "--host", "0.0.0.0", "--port", "8000"]
