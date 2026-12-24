FROM python:3.12-slim
WORKDIR /app

# 直接在容器内通过官方源安装所需依赖，彻底避开 requirements.txt 编码问题
# libsql-experimental 为 Turso 云存档驱动（仅 Linux/macOS 有 wheel，容器内为 Linux，可正常安装）
RUN pip install --no-cache-dir fastapi uvicorn openai pydantic python-dotenv libsql-experimental

COPY . .
EXPOSE 7860
CMD ["python", "app.py"]