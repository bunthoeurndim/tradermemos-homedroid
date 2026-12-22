# Fallback single-service image (e.g. Railway) if Homedroid cannot exec
# the arm64 binary. main.py fetches the payload matching the host arch
# (arm64/amd64). Attach a volume at /data.
FROM python:3.12-slim
WORKDIR /app
COPY main.py ./
ENV TM_DATA_DIR=/data PORT=3003
VOLUME ["/data"]
EXPOSE 3003
CMD ["python3", "main.py"]
