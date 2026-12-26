FROM python:3.12-slim

WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY app ./app
COPY run.py .

ENV HOST=0.0.0.0
ENV PORT=8000
ENV DB_PATH=/app/data/triage_pay.db

VOLUME ["/app/data"]
EXPOSE 8000

CMD ["python", "run.py"]
