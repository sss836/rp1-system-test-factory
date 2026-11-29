FROM postgres:16-alpine
RUN apk add --no-cache rsync python3
COPY deploy/backup/crontab /opt/backup/crontabs/root
COPY deploy/backup/snapshot.py /opt/backup/snapshot.py
ENTRYPOINT ["python3", "/opt/backup/snapshot.py"]
