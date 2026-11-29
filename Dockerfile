# 演练用镜像：纯标准库 + FastAPI，SQLite 数据落在 /data 卷
FROM python:3.11-slim

ENV PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    DRILL_DB=/data/drill.db

WORKDIR /srv

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY app ./app

RUN mkdir -p /data
VOLUME ["/data"]

EXPOSE 8000

# 容器内单进程即可；SQLite 写事务用 BEGIN IMMEDIATE 串行化
CMD ["uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "8000"]
