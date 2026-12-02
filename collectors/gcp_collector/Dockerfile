FROM python:3.12-slim

WORKDIR /app

RUN apt-get update && apt-get install -y --no-install-recommends \
    libpq-dev gcc && \
    rm -rf /var/lib/apt/lists/*

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY main.py .

ENV GCP_PROJECT=seoai-479305
ENV GCP_PROJECTS=glideproduction,seoai-479305

CMD ["python", "main.py"]
