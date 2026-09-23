# Build from the repo root:  docker build -f container/Dockerfile -t <tag> .
FROM python:3.12-slim

WORKDIR /app

COPY container/requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

# same pipeline module the Lambda uses — copied in, made a package
COPY shared/ ./shared/
RUN touch shared/__init__.py

COPY container/app.py .
COPY container/gunicorn.conf.py .

ENV PYTHONUNBUFFERED=1
EXPOSE 8080

CMD ["gunicorn", "-c", "gunicorn.conf.py", "app:app"]
