FROM python:3.13-slim

WORKDIR /app

RUN apt-get update && apt-get install -y --no-install-recommends gcc libc6-dev && rm -rf /var/lib/apt/lists/*

COPY requirements.txt ./
RUN pip install --no-cache-dir -r requirements.txt

COPY . .
RUN mkdir -p /app/instance /app/cache

ENV ALLOW_MULTI_INSTANCE=1 \
    PYTHONUNBUFFERED=1

EXPOSE 5005

CMD ["gunicorn", "-k", "gevent", "-w", "1", "--worker-connections", "200", "-b", "0.0.0.0:5005", "--timeout", "120", "wsgi:app"]
