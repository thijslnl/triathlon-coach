# tricoach MCP-server: read-only toegang tot de trainingsdatabase voor Claude
# (custom connector), achter OAuth. Draait als eigen container los van
# de coach-app.
#
# De code (mcp_server/ en tricoach/) wordt read-only ingehangen via
# docker-compose.mcp.yml; in de image zitten alleen de dependencies.
FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1
WORKDIR /app
COPY requirements.txt /tmp/requirements.txt
RUN pip install --no-cache-dir -r /tmp/requirements.txt

# Niet als root: dan kan het proces ook de (root-only) Garmin-tokens in data/
# niet lezen, en niets schrijven buiten zijn eigen auth-map.
USER 1000:1000
EXPOSE 8000
CMD ["python", "-m", "mcp_server.server"]
