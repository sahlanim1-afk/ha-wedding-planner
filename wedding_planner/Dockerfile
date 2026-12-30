FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1

WORKDIR /app

COPY requirements.txt /app/
RUN pip install --no-cache-dir -r requirements.txt

COPY app.py /app/
COPY static /app/static
COPY run.sh /app/
RUN chmod +x /app/run.sh

EXPOSE 8131

CMD ["/app/run.sh"]
