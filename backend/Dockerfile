FROM python:3.12-slim
WORKDIR /srv/backend
COPY backend/ ./
COPY deploy/approval-forms.json /deploy/approval-forms.json
ENV MFG_APPROVAL_FORMS_FILE=/deploy/approval-forms.json
RUN pip install --no-cache-dir .
CMD ["uvicorn","app.main:app","--host","0.0.0.0","--port","8000","--no-access-log"]
