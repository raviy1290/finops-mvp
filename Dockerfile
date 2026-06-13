FROM python:3.12-slim
WORKDIR /app

RUN pip3 install fastapi "uvicorn[standard]" boto3 pyarrow pyyaml duckdb psycopg2-binary pydantic httpx --no-cache-dir

COPY app/ ./app/
COPY rules/ ./rules/

CMD ["python3", "-m", "uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "8000"]
