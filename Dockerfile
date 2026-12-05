# Dependabot updates this digest.
FROM python:3.11-slim@sha256:7032841967d07aa3353905945dc186901c89b6b319c61425f4439f677a4a8a34

# Apply security fixes published since the Python base image was built.
RUN apt-get update && apt-get upgrade -y && apt-get install -y --no-install-recommends \
    gcc \
    libpq-dev \
    gfortran \
    libopenblas-dev \
    curl \
    libpango-1.0-0 \
    libpangocairo-1.0-0 \
    libgdk-pixbuf-2.0-0 \
    libffi-dev \
    libseccomp2 \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /app

COPY requirements-bootstrap.txt requirements.txt ./
# pip vendors an old setuptools copy that the image scan flags, and nothing
# runs pip at runtime, so remove it once the dependencies are installed.
RUN python -m pip install --no-cache-dir --require-hashes -r requirements-bootstrap.txt \
    && python -m pip install --no-cache-dir --require-hashes -r requirements.txt \
    && python -m pip uninstall --yes pip

COPY *.py ./
COPY store/ store/
COPY templates/ templates/
COPY docs/openapi/ docs/openapi/
COPY translations/ translations/
COPY static/ static/
COPY scripts/ scripts/
COPY babel.cfg .
RUN python scripts/translations.py compile

RUN test -f /app/app.py \
    && test -f /app/templates/dashboard.html \
    && test -f /app/static/css/openleg.css

# Run the server unprivileged (trivy DS-0002). The application source stays
# owned by root. The service user owns /data for fresh volumes and /app/data,
# where the documented default SWISSELDEX_SDAT_DIR=data/sdat stores scheduled
# SDAT downloads. The home directory gives gunicorn's control server somewhere
# to write.
RUN groupadd --system --gid 10001 openleg \
    && useradd --system --uid 10001 --gid openleg --create-home --home-dir /var/lib/openleg \
       --shell /usr/sbin/nologin openleg \
    && mkdir -p /data /app/data/sdat \
    && chown openleg:openleg /data /app/data /app/data/sdat

USER openleg

EXPOSE 5000

CMD ["gunicorn", "wsgi:app", \
     "--config", "python:gunicorn_config", \
     "--bind", "0.0.0.0:5000", \
     "--workers", "2", \
     "--threads", "4", \
     "--worker-class", "gthread", \
     "--preload", \
     "--access-logfile", "-", \
     "--error-logfile", "-", \
     "--timeout", "120"]
