FROM docker.io/nousresearch/hermes-agent:v2026.9.24@sha256:fca358f12efd65bfaaca05884166f15c0e2788375ca30d77061ac1ebc96452b7

ENV UV_PYTHON_INSTALL_DIR=/opt/cards/python \
    UV_PROJECT_ENVIRONMENT=/opt/cards/.venv \
    UV_LINK_MODE=copy \
    UV_COMPILE_BYTECODE=1 \
    UV_PYTHON_PREFERENCE=only-managed \
    EASYOCR_MODULE_PATH=/opt/cards/easyocr

ADD --checksum=sha256:1df84d04c4322902dba81c290508cdf3d89524d210b9fe03154bea6c4e3bfbb6 \
    https://github.com/jellyfin/jellyfin-ffmpeg/releases/download/v8.1.3-2/jellyfin-ffmpeg_8.1.3-2_portable_linux64-gpl.tar.xz \
    /tmp/jellyfin-ffmpeg.tar.xz
RUN mkdir -p /opt/jellyfin-ffmpeg \
    && tar -xJf /tmp/jellyfin-ffmpeg.tar.xz -C /opt/jellyfin-ffmpeg \
    && rm /tmp/jellyfin-ffmpeg.tar.xz \
    && /opt/jellyfin-ffmpeg/ffmpeg -hide_banner -h filter=tonemapx | grep -q apply_dovi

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
