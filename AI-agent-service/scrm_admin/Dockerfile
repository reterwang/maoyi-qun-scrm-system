ARG PYTHON_BASE_IMAGE=docker.m.daocloud.io/library/python:3.12-slim
FROM ${PYTHON_BASE_IMAGE}

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1

WORKDIR /app

COPY requirements.txt requirements.lock ./
COPY wheelhouse ./wheelhouse
RUN pip install --no-cache-dir --no-index --find-links=/app/wheelhouse -r requirements.lock \
    && rm -rf /app/wheelhouse \
    && useradd --system --uid 10001 --create-home scrm

COPY app.py ./app.py
COPY badcases.py ./badcases.py
COPY badcase_feishu.py ./badcase_feishu.py
COPY handoff_cards.py ./handoff_cards.py
COPY static ./static

RUN mkdir -p /app/data \
    && chown -R scrm:scrm /app

USER scrm

EXPOSE 8000

CMD ["uvicorn", "app:create_app", "--factory", "--host", "0.0.0.0", "--port", "8000"]
