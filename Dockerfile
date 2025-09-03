# Dockerfile
FROM python:3.11-slim

ENV PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1

WORKDIR /app
COPY requirements.txt ./
RUN pip install --no-cache-dir -r requirements.txt

COPY pagamentos_zenin.py ./

# Se você quiser usar webhook/healthcheck, deixe o app ouvindo nesta porta:
# Koyeb costuma expor $PORT=8080; vamos padronizar 8080 no .env do Koyeb.
EXPOSE 8080

CMD ["python", "pagamentos_zenin.py"]