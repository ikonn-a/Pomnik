FROM python:3.12-slim-bookworm AS backend
WORKDIR /app
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 PYTHONPATH=/app/src
COPY pyproject.toml .
RUN python -c "import tomllib; print(*tomllib.load(open('pyproject.toml','rb'))['project']['dependencies'], sep='\n')" \
    | pip install --no-cache-dir --only-binary=:all: -r /dev/stdin

FROM python:3.12-slim-bookworm AS toolchain
RUN apt-get update && apt-get install -y --no-install-recommends \
    make gcc libc6-dev perl tcl curl xz-utils emscripten
WORKDIR /build
RUN curl -fsSL --retry 4 https://codeload.github.com/sqlcipher/sqlcipher/tar.gz/refs/tags/v4.22.0 -o cipher.tar.gz \
 && echo 'da37fa00352b7f95fbea49edbe564bceb6279ba780fe011caf6c3bf4d9807089  cipher.tar.gz' | sha256sum -c - \
 && tar -xzf cipher.tar.gz && mv sqlcipher-4.22.0 cipher \
 && cd cipher && ./configure --disable-shared && make sqlite3.c
RUN curl -fsSL --retry 4 https://codeload.github.com/openssl/openssl/tar.gz/refs/tags/openssl-3.5.10 -o crypto.tar.gz \
 && echo 'e828336126e9435ae3a2e066efc0b1c9126a3bfe253454d34d2571d998cac8c1  crypto.tar.gz' | sha256sum -c - \
 && tar -xzf crypto.tar.gz && mv openssl-openssl-3.5.10 crypto
RUN cd crypto && CC=emcc AR=emar RANLIB=emranlib ./Configure linux-generic32 \
    no-shared no-asm no-threads no-dso no-sock no-tests no-ui-console no-secure-memory \
    no-engine no-afalgeng no-async -Os \
 && make -j4 build_generated && make -j4 libcrypto.a

FROM toolchain AS wasm
COPY miniapp/wasm/ .
RUN sh compile.sh

FROM node:24.13.0-slim AS node
FROM backend AS test-deps
COPY --from=node /usr/local/bin/node /usr/local/bin/
RUN apt-get update && apt-get install -y --no-install-recommends chromium fonts-liberation \
 && python -c "import tomllib; print(*tomllib.load(open('pyproject.toml','rb'))['dependency-groups']['browser'], sep='\n')" \
    | pip install --no-cache-dir -r /dev/stdin

FROM test-deps AS test
COPY --from=wasm /build/out/ miniapp/wasm/
COPY contracts/ contracts/
COPY miniapp/ miniapp/
COPY src/ src/
COPY tests/ tests/
COPY scripts/ scripts/
CMD ["sh", "tests/check.sh"]

FROM backend AS app
COPY --from=wasm /build/out/ miniapp/wasm/
COPY miniapp/index.html miniapp/
COPY miniapp/src/ miniapp/src/
COPY miniapp/sql/001.sql miniapp/sql/
COPY contracts/openapi.json contracts/
COPY tests/fixtures/dialogs.json tests/fixtures/
COPY src/ src/
USER 10001:10001
EXPOSE 8443

FROM app AS demo
COPY scripts/demo.py scripts/demo.py
COPY tests/fixtures/forwards.json tests/fixtures/
ENTRYPOINT ["python", "scripts/demo.py"]

FROM app AS bot
ENTRYPOINT ["python", "-m", "pomnik.bot"]
