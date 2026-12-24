FROM python:3.12-slim
WORKDIR /app

# UTF-8 mode: slim images may default to an ASCII locale, which breaks pip
# when parsing requirement files and reading Chinese script data.
ENV PYTHONUTF8=1 \
    PYTHONIOENCODING=utf-8 \
    PIP_DISABLE_PIP_VERSION_CHECK=1

# Install deps before copying code to leverage the build cache.
COPY requirements.txt ./
RUN pip install --no-cache-dir -r requirements.txt

# Optional native Turso driver: x86_64 manylinux / macOS wheels only. A failed
# install must NOT break the build — backend/db.py then uses the zero-dependency
# Turso HTTP API, which is functionally equivalent.
RUN pip install --no-cache-dir libsql-experimental \
    || echo "[build] libsql-experimental unavailable; cloud saves will use the Turso HTTP API"

COPY . .
EXPOSE 7860
CMD ["python", "app.py"]