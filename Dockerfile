FROM python:3.13-slim-bookworm

ENV PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1
RUN mkdir /data && chown 10001:10001 /data
WORKDIR /app
COPY requirements.txt ./
RUN pip install --no-cache-dir -r requirements.txt
COPY discovery/ /app/discovery/
USER 10001:10001
ENTRYPOINT ["python", "-m", "discovery"]
CMD ["schedule"]
