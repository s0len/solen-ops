FROM docker.io/nousresearch/hermes-agent:v2026.9.24@sha256:fca358f12efd65bfaaca05884166f15c0e2788375ca30d77061ac1ebc96452b7

ENV UV_PYTHON_INSTALL_DIR=/opt/cards/python \
    UV_PROJECT_ENVIRONMENT=/opt/cards/.venv \
    UV_LINK_MODE=copy \
    UV_COMPILE_BYTECODE=1 \
    UV_PYTHON_PREFERENCE=only-managed \
    EASYOCR_MODULE_PATH=/opt/cards/easyocr

RUN apt-get update \
    && apt-get install -y --no-install-recommends mesa-vulkan-drivers \
    && rm -rf /var/lib/apt/lists/*

COPY engine/pyproject.toml engine/uv.lock /opt/cards/engine/
RUN cd /opt/cards/engine && uv sync --frozen --no-install-project && rm -rf /root/.cache/uv

RUN /opt/cards/.venv/bin/python -c "import easyocr; easyocr.Reader(['sv', 'en'], gpu=False, verbose=False); easyocr.Reader(['en'], gpu=False, verbose=False)" \
    && chmod -R a+rX /opt/cards/easyocr

COPY engine/*.py /opt/cards/engine/
COPY engine/sport/*.py /opt/cards/engine/sport/

# Hooks written on the workstation find the engine and fonts under ~/.local/share/cl2k-poster-tools/cards.
RUN set -eu; \
    nas=/mnt/truenas/data/posters/_maker/cards-engine/fonts; \
    mkdir -p /opt/cards/home/.local/share/cl2k-poster-tools; \
    ln -s /opt/cards/engine /opt/cards/home/.local/share/cl2k-poster-tools/cards; \
    ln -s "$nas" /opt/cards/engine/fonts; \
    ln -s "$nas" /opt/cards/home/.local/share/cl2k-poster-tools/fonts; \
    printf '#!/bin/sh\nexec python3 /opt/cards/engine/cardctl.py "$@"\n' > /usr/local/bin/cardctl; \
    chmod 0755 /usr/local/bin/cardctl; \
    chmod -R a+rX /opt/cards; \
    /opt/cards/.venv/bin/python -c "import cv2, easyocr, numpy, PIL, rapidfuzz, yaml, fontTools; print('engine deps ok')"
