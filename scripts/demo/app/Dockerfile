FROM python:3.13-alpine
RUN pip install --no-cache-dir "psycopg[binary]" redis
ENV PYTHONUNBUFFERED=1
WORKDIR /app
COPY *.py ./
