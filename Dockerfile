FROM python:3.12-slim-bookworm
ENV PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1 PIP_DISABLE_PIP_VERSION_CHECK=1
WORKDIR /app
RUN apt-get update && apt-get install -y --no-install-recommends libgomp1 \
    && rm -rf /var/lib/apt/lists/* \
    && groupadd --gid 10001 travel && useradd --uid 10001 --gid travel --create-home travel \
    && install -d -o travel -g travel -m 0700 /var/lib/travel /opt/travel/models
COPY pyproject.toml ./
COPY backend/src/travel/ backend/src/travel/
RUN python -m pip install --no-cache-dir ".[agent,memory,rag,trace]" && python -m pip check
COPY examples/download_bge.py /app/download_bge.py
USER travel
EXPOSE 8000
CMD ["python", "-m", "uvicorn", "travel.main:from_env", "--factory", "--host", "0.0.0.0", "--port", "8000", "--workers", "1", "--no-proxy-headers"]
