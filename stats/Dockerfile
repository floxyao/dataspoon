FROM python:3.12-slim
WORKDIR /app
ENV PYTHONUNBUFFERED=1
RUN pip install httpx "psycopg[binary]" redis
COPY worker.py .
CMD ["python", "worker.py"]
