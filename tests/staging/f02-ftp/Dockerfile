# Disposable protocol fixture; never deploy this image.
FROM debian:bookworm-slim
RUN apt-get update && apt-get install -y --no-install-recommends python3 python3-pyftpdlib python3-openssl openssl \
    && rm -rf /var/lib/apt/lists/*
COPY presence_arrival.py /opt/presence_arrival.py
ENTRYPOINT ["/usr/bin/python3", "/opt/presence_arrival.py"]
