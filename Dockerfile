FROM python:3.12-slim
ENV PYTHONUNBUFFERED=1
WORKDIR /app
RUN pip install --no-cache-dir Flask==3.1.2 gunicorn==23.0.0 tzdata openpyxl==3.1.5 defusedxml==0.7.1
COPY app.py .
COPY templates templates
COPY static static
CMD ["gunicorn","--bind","0.0.0.0:8080","--workers","2","app:app"]
