FROM python:3.12.13-slim@sha256:229a2c5bfa27522db7815ea81f9bed70af17ccb9de9fc7ad142b1877b5830d36

ENV PYTHONDONTWRITEBYTECODE=1
WORKDIR /app

COPY backend/requirements-migration.lock backend/requirements.lock /tmp/
RUN python -m pip install --no-cache-dir --requirement /tmp/requirements-migration.lock \
    && python -m pip install --no-cache-dir --constraint /tmp/requirements.lock \
       argon2-cffi fastapi huey pillow pypdfium2 python-multipart uvicorn \
    && python -m pip check

RUN groupadd --gid 10001 invoiceflow \
    && useradd --uid 10001 --gid invoiceflow --no-create-home --shell /usr/sbin/nologin invoiceflow \
    && install -d -m 0700 -o invoiceflow -g invoiceflow /var/lib/invoiceflow/documents

COPY backend/app/ ./app/
COPY backend/migrations/ ./migrations/
COPY backend/tests/fixtures/invoices/ ./tests/fixtures/invoices/
COPY backend/alembic.ini ./
COPY --chmod=0755 deploy/entrypoints/api.sh /usr/local/bin/invoiceflow-api
RUN sed -i 's/\r$//' /usr/local/bin/invoiceflow-api

USER invoiceflow
RUN python -B -c "from app.main import app"
CMD ["/usr/local/bin/invoiceflow-api"]
