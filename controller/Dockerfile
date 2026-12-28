FROM python:3.12-slim
RUN apt-get update \
 && apt-get install -y --no-install-recommends iputils-ping iproute2 \
 && rm -rf /var/lib/apt/lists/*
RUN pip install --no-cache-dir requests pyyaml
WORKDIR /app
COPY controller.py .
CMD ["python", "-u", "controller.py", "/app/state/config.yaml"]
