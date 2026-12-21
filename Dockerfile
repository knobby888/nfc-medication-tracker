FROM python:3.12-slim
WORKDIR /app
RUN pip install --no-cache-dir Flask==3.1.2 gunicorn==23.0.0
COPY app.py .
CMD ["gunicorn","--bind","0.0.0.0:8080","--workers","2","app:app"]
