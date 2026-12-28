FROM python:3.12-slim
RUN apt-get update \
 && apt-get install -y --no-install-recommends git build-essential libffi-dev libssl-dev \
 && rm -rf /var/lib/apt/lists/*
# Pin a commit for reproducible builds: --build-arg TADOLOCAL_REF=<sha>
ARG TADOLOCAL_REF=
RUN git clone https://github.com/AmpScm/TadoLocal.git /opt/tadolocal \
 && cd /opt/tadolocal \
 && if [ -n "$TADOLOCAL_REF" ]; then git checkout "$TADOLOCAL_REF"; fi \
 && pip install --no-cache-dir .
VOLUME /data
EXPOSE 4407
ENTRYPOINT ["tado-local", "--state", "/data/tado-local.db"]
