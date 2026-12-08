FROM python:3.12-alpine
WORKDIR /app
COPY app.py /app/app.py
RUN chmod 644 /app/app.py
ENV DATA_DIR=/data LOG_DIR=/logs PORT=8080
EXPOSE 8080
VOLUME ["/data", "/logs"]
# NOTE: Synology の ACL 付き共有フォルダをマウントすると nobody では
# ファイルを開けないため、LAN 専用ツールとして root で実行する
CMD ["python3", "/app/app.py"]
