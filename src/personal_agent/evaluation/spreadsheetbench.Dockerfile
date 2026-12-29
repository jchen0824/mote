# Where both agents' code runs, and the benchmark's own scorer, for SpreadsheetBench tasks.
FROM python:3.12-slim
RUN apt-get update \
    && apt-get install -y --no-install-recommends libreoffice-calc-nogui \
    && rm -rf /var/lib/apt/lists/*
# Behind a proxy with its own certificate, build with: --secret id=ca,src=ca.crt
RUN --mount=type=secret,id=ca \
    if [ -f /run/secrets/ca ]; then export PIP_CERT=/run/secrets/ca; fi; \
    pip install --no-cache-dir openpyxl==3.1.5 pandas==2.3.3 numpy==2.3.5 tqdm==4.67.1
RUN useradd --create-home --uid 1000 sheet
USER sheet
WORKDIR /work
