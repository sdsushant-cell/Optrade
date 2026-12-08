FROM python:3.12-slim
ENV PYTHONUNBUFFERED=1 HOST=0.0.0.0 PORT=8000 DATA_DIR=/data TZ=Asia/Kolkata NUMBA_CACHE_DIR=/data/numba-cache MPLCONFIGDIR=/tmp/mpl
WORKDIR /app
COPY live/requirements.txt live/requirements.txt
RUN pip install --no-cache-dir -r live/requirements.txt
COPY index.html swing.html us.html ./
COPY live/*.py live/entrypoint.sh live/
RUN useradd -r -u 10001 app && mkdir -p /data && chown app /data && chmod +x live/entrypoint.sh
EXPOSE 8000
HEALTHCHECK CMD python -c "import urllib.request,os;urllib.request.urlopen(f'http://127.0.0.1:{os.environ[\"PORT\"]}/healthz',timeout=5)"
CMD ["/app/live/entrypoint.sh"]
