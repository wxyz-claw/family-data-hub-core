FROM hub-runtime:local
COPY --chmod=444 deploy/rain.csv deploy/registry.json /app/deploy/
COPY --chmod=444 packages/dataset-pointer-core/tests/test_contract.py /app/packages/dataset-pointer-core/tests/
COPY --chmod=444 service/test_service.py service/test_cloud.py service/test_oauth.py service/setup.py service/demo.py /app/service/
