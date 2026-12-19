# The sandbox image the agent's analysis code runs in.
#
# Debian-based on purpose: numpy and pandas publish manylinux wheels, and on
# Alpine (musl) pip would fall back to compiling them from source.
#
# The stock python images carry only the standard library, so allowing
# `pandas` or `numpy` in sandbox.allowed_imports without building this image
# means the static check passes and the container then fails with
# ModuleNotFoundError. Either keep allowed_imports to the standard library, or
# build this and point sandbox.image at it:
#
#   docker build -t dossier-sandbox:1 -f deploy/sandbox/Dockerfile .
#   # then in config/settings.yaml:  sandbox.image: dossier-sandbox:1
#   # and add pandas/numpy back to sandbox.allowed_imports
#
# Nothing here needs the project's source: the container never sees it.
FROM python:3.13-slim
RUN pip install --no-cache-dir numpy==2.3.4 pandas==2.3.3 \
 && find /usr/local -name '__pycache__' -prune -exec rm -rf {} + \
 && rm -rf /root/.cache
# The runner supplies the user, read-only root and every other restriction at
# `docker run` time, so this image deliberately configures none of that itself.
