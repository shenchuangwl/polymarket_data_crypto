# Read-only research image. No secrets are baked in: pass optional keys at run time (--env-file .env).
FROM python:3.11-slim
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 TZ=UTC PMRESEARCH_CONFIG=/app/config/config.yaml PMRESEARCH_ROOT=/app
RUN useradd --create-home --uid 10001 pm
WORKDIR /app
COPY pyproject.toml requirements.txt README.md LICENSE ./
COPY src ./src
COPY config ./config
COPY sql ./sql
RUN pip install --no-cache-dir -r requirements.txt && pip install --no-cache-dir --no-deps .
RUN mkdir -p /app/data /app/logs /app/reports && chown -R pm:pm /app/data /app/logs /app/reports
USER pm
ENTRYPOINT ["python", "-m", "pmresearch"]
CMD ["status"]
