# ccusage (Node CLI) for the comparison tab; only the node binary and the package are kept.
FROM node:24-slim AS ccusage
RUN npm install -g --omit=dev ccusage@20.1.1

FROM python:3.13-slim
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1
COPY --from=ccusage /usr/local/bin/node /usr/local/bin/node
COPY --from=ccusage /usr/local/lib/node_modules/ccusage /opt/ccusage
WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY app/ .
RUN useradd --uid 10001 --no-create-home stats
USER stats
EXPOSE 8000
HEALTHCHECK --interval=30s --timeout=5s CMD python -c "import urllib.request;urllib.request.urlopen('http://127.0.0.1:8000/api/health')"
CMD ["uvicorn", "main:app", "--host", "0.0.0.0", "--port", "8000"]
