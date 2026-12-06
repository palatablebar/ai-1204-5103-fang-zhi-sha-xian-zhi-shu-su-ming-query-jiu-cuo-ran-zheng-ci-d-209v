FROM python:3.11-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PYTHONPATH=/app/src \
    YARN_SPEC_HOST=0.0.0.0 \
    YARN_SPEC_PORT=8000 \
    YARN_SPEC_DB_PATH=/app/data/yarn_spec_wal.db \
    YARN_SPEC_POLICY_PATH=/app/configs/yarn_dye_policy.json

WORKDIR /app

COPY pyproject.toml requirements.txt ./
COPY configs ./configs
COPY sample_data ./sample_data
COPY src ./src
COPY tests ./tests

RUN mkdir -p /app/data /app/reports

EXPOSE 8000

CMD ["python3", "-m", "yarn_spec_query.server", "--host", "0.0.0.0", "--port", "8000"]
