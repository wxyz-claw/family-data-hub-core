FROM python:3.12.14-slim-bookworm@sha256:392307d22300de8b5986851a12d9176dfc0fc073e65bf6523ebd7dcbeb23564e AS runtime
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 HUB_CONTAINER=1
WORKDIR /app
COPY --chmod=444 service/requirements.txt /app/requirements.txt
RUN python -m pip install --disable-pip-version-check --no-cache-dir --only-binary=:all: --require-hashes -r requirements.txt && python -m pip check
COPY --chmod=444 packages/dataset-pointer-core/src/dataset_pointer_core/__init__.py /app/dataset_pointer_core/__init__.py
COPY --chmod=444 packages/dataset-hub-preview/src/dataset_hub_preview/__init__.py /app/dataset_hub_preview/__init__.py
COPY --chmod=444 reference/__init__.py reference/sqlite_store.py /app/reference/
COPY --chmod=444 service/__init__.py service/__main__.py service/app.py service/cloud.py service/domain.py service/oauth.py /app/service/
COPY --chmod=444 LICENSE /app/LICENSE
USER 10001:10001
CMD ["python","-m","service"]
