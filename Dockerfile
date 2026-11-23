FROM python:3.12-slim
WORKDIR /app

# 直接在容器内通过官方源安装所需依赖，彻底避开 requirements.txt 编码问题
RUN pip install --no-cache-dir fastapi uvicorn openai pydantic python-dotenv

COPY . .
EXPOSE 7860
CMD ["python", "app.py"]