FROM python:3.12.12-slim-bookworm@sha256:593bd06efe90efa80dc4eee3948be7c0fde4134606dd40d8dd8dbcade98e669c

COPY requirements.txt /opt/ci-runner/requirements.txt
RUN python -m pip install --disable-pip-version-check --no-cache-dir -r /opt/ci-runner/requirements.txt
COPY pytest.ini runner.py /opt/ci-runner/

USER 65532:65532
ENTRYPOINT ["/usr/local/bin/python", "-IB", "/opt/ci-runner/runner.py"]
