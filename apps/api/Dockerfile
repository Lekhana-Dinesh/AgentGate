FROM python:3.12-slim@sha256:5b5fe805d367f8f5a359ded6ab2652b7f9a206453ee6ee789c0045ba6ec15016

WORKDIR /app

ENV PYTHONDONTWRITEBYTECODE=1
ENV PYTHONUNBUFFERED=1

COPY constraints/python-install-tools.txt /tmp/python-install-tools.txt
RUN python -m pip --isolated install --disable-pip-version-check --no-cache-dir \
      --only-binary=:all: --no-deps --require-hashes -r /tmp/python-install-tools.txt

COPY . .
RUN python -m pip --isolated install --disable-pip-version-check --no-cache-dir -e . \
    && python -m pip check

EXPOSE 8000

CMD ["sh", "-c", "python -m alembic upgrade head && python -m uvicorn app.main:app --host 0.0.0.0 --port 8000"]
