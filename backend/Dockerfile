FROM python:3.12-slim
WORKDIR /srv/backend
COPY backend/ ./
RUN pip install --no-cache-dir .
CMD ["uvicorn","app.main:app","--host","0.0.0.0","--port","8000","--no-access-log"]
