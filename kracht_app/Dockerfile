# Kracht-app — snelle mobiele logger voor krachttraining en core.
#
# Net als de Streamlit-image bevat deze image alléén de dependencies: de code
# (kracht_app/, tricoach/) en de database komen via bind-mounts binnen, zie
# docker-compose.kracht.yml. Alleen bij een wijziging in requirements.txt
# opnieuw bouwen:  docker build -t kracht:latest kracht_app/
FROM python:3.12-slim

WORKDIR /app
COPY requirements.txt /tmp/requirements.txt
RUN pip install --no-cache-dir -r /tmp/requirements.txt

ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1
EXPOSE 8000
HEALTHCHECK --interval=60s --timeout=5s --start-period=20s \
  CMD python -c "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8000/healthz', timeout=4)"
CMD ["uvicorn", "kracht_app.server:app", "--host", "0.0.0.0", "--port", "8000", \
     "--no-access-log"]
