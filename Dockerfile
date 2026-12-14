# Bookworm ships libarchive 3.6.2, whose RAR reader fails with "File CRC error" on some CBR files.
FROM python:3.13-slim-bookworm AS libarchive

ARG LIBARCHIVE_VERSION=3.8.11
ARG LIBARCHIVE_SHA256=900fe9fc7237c2b04f090f3c3648de8fe597525771f5035016537ce2d667d12b

RUN apt-get update \
    && apt-get install -y --no-install-recommends build-essential ca-certificates curl pkg-config \
        libbz2-dev liblz4-dev liblzma-dev libzstd-dev zlib1g-dev \
    && rm -rf /var/lib/apt/lists/*

RUN curl -fsSLo /tmp/libarchive.tar.gz \
        "https://github.com/libarchive/libarchive/releases/download/v${LIBARCHIVE_VERSION}/libarchive-${LIBARCHIVE_VERSION}.tar.gz" \
    && echo "${LIBARCHIVE_SHA256}  /tmp/libarchive.tar.gz" | sha256sum -c - \
    && tar -xzf /tmp/libarchive.tar.gz -C /tmp \
    && cd "/tmp/libarchive-${LIBARCHIVE_VERSION}" \
    && ./configure --prefix=/opt/libarchive --disable-static \
        --disable-bsdtar --disable-bsdcat --disable-bsdcpio --disable-bsdunzip --disable-acl --disable-xattr \
        --without-xml2 --without-expat --without-openssl --without-nettle --without-mbedtls --without-libb2 \
        --without-lzo2 \
    && make -j"$(nproc)" \
    && make install

FROM python:3.13-slim-bookworm

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    UV_COMPILE_BYTECODE=1 \
    UV_LINK_MODE=copy \
    UV_PYTHON_DOWNLOADS=never \
    UV_PROJECT_ENVIRONMENT=/opt/venv \
    LIBARCHIVE=/usr/local/lib/libarchive.so.13 \
    PATH="/opt/venv/bin:$PATH"

# libarchive (built above) reads CBR/CB7/CBT, djvulibre renders DjVu and mysqldump creates on-demand backups.
RUN apt-get update \
    && apt-get install -y --no-install-recommends djvulibre-bin default-mysql-client \
        libbz2-1.0 liblz4-1 liblzma5 libzstd1 zlib1g \
    && rm -rf /var/lib/apt/lists/*

COPY --from=libarchive /opt/libarchive/lib/libarchive.so.13 /usr/local/lib/libarchive.so.13

RUN pip install --no-cache-dir uv==0.11.1

WORKDIR /app

COPY pyproject.toml uv.lock ./
RUN uv sync --frozen --no-dev --no-install-project

COPY alembic.ini ./
COPY alembic ./alembic
COPY app ./app

ARG NAITECA_UID=1000
RUN useradd --uid "${NAITECA_UID}" --user-group --no-create-home --shell /usr/sbin/nologin naiteca \
    && mkdir -p /cache /backups \
    && chown naiteca:naiteca /cache /backups
USER naiteca

EXPOSE 8000

CMD ["uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "8000", "--proxy-headers", "--forwarded-allow-ips", "*"]
