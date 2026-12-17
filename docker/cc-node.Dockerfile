FROM python:3.12-slim

ENV PYTHONPATH=/app \
    PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    HOME=/data

RUN python -m pip install --no-cache-dir --no-compile --only-binary=:all: \
      'cryptography>=43.0' 'aioquic>=1.0' \
    && install -d -m 0750 -o 10001 -g 10001 /data

COPY LICENSE NOTICE /app/
COPY src/mycellm/__init__.py /app/mycellm/
COPY src/mycellm/cluster/peer_helper.py src/mycellm/cluster/peer_identity.py \
     src/mycellm/cluster/peer_wire.py src/mycellm/cluster/pool_exchange.py \
     src/mycellm/cluster/pool_node.py /app/mycellm/cluster/

WORKDIR /data
USER 10001:10001
EXPOSE 47681/udp
ENTRYPOINT ["python", "-m", "mycellm.cluster.pool_node"]
CMD []
