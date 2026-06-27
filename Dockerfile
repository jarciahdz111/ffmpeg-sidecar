FROM python:3.12-slim
RUN apt-get update && apt-get install -y --no-install-recommends ffmpeg fonts-dejavu-core \
    && rm -rf /var/lib/apt/lists/*
RUN pip install --no-cache-dir flask gunicorn
WORKDIR /app
COPY server.py /app/server.py
RUN mkdir -p /data/videos
EXPOSE 8080
CMD ["gunicorn","-b","0.0.0.0:8080","-w","1","--threads","4","-t","600","server:app"]
