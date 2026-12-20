FROM python:3.11-slim-bookworm

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1 \
    YOLO_CONFIG_DIR=/tmp/classmood-yolo \
    MPLCONFIGDIR=/tmp/classmood-matplotlib \
    CLASSMOOD_AUTH_MODE=local \
    CLASSMOOD_VIDEO_ONLY=true \
    CLASSMOOD_REQUIRE_LOCAL_MODELS=true

RUN apt-get update \
    && apt-get install -y --no-install-recommends libgl1 libglib2.0-0 socat \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /app
COPY requirements.txt ./
RUN python -m pip install --no-cache-dir --index-url https://download.pytorch.org/whl/cpu torch==2.5.1 torchvision==0.20.1 \
    && python -m pip install --no-cache-dir -r requirements.txt \
    && python -m pip check \
    && python -c 'import cv2, torch, torchvision; assert torch.version.cuda is None'

ENV CLASSMOOD_BROWSER_CAMERA=true
COPY backend/*.py ./backend/
COPY dashboard/*.html dashboard/*.css dashboard/*.js ./dashboard/
COPY dashboard/asset/Logo.png ./dashboard/asset/
RUN useradd --uid 10001 --create-home classmood \
    && install -d -m 0700 -o classmood -g classmood /app/backend/local_data \
    && install -m 0600 -o classmood -g classmood /dev/null /app/backend/local_data/.volume-ready

USER classmood
EXPOSE 8080
CMD ["python", "backend/docker_serve.py"]
