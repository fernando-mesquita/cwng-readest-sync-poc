FROM docker.io/library/python:3.12-slim
WORKDIR /app
COPY bridge.py api.py wire.py reading_sync.py epub_identity.py desired.py /app/
ENTRYPOINT ["python", "/app/bridge.py"]
