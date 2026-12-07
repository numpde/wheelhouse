# The shared builder supplies the checked complete Python environment.
FROM environment
COPY --from=uv /uv /usr/local/bin/uv
COPY --from=uv-current /uv /opt/uv-current/bin/uv
ENV PYTHONPATH=/opt/wheelhouse PYTHONDONTWRITEBYTECODE=1
COPY wheelhouse.py pyproject.toml wheelhouse.lock /opt/wheelhouse/
COPY tools/build_bundle.py /opt/wheelhouse/build_bundle.py
WORKDIR /work
ENTRYPOINT ["python", "/opt/wheelhouse/wheelhouse.py"]
