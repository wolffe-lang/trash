FROM docker.io/library/ubuntu:24.04@sha256:534baea6a22c03a63003dbc8dbe78fe34bc0d7e595d9a9dc9834884ff530eb55
ARG BUILD_CPUS=0
ENV DEBIAN_FRONTEND=noninteractive
# The image fetches nothing: it is built with no network. Every file it installs is one of ci/oracle-inputs.lock's:
# each .deb by its size and SHA512 from Ubuntu's signed Packages indexes for the snapshot ci/apt-snapshot names (the
# live archive's for versions still current), and the four Python files by the SHA-256 the requirement files pin.
# tools/in-container has ci/oracle-inputs fetch them into ci/inputs/debs/ first (the Actions cache, the archive's
# pool, Launchpad's librarian, or the URI the lock names), and pip is told to look nowhere else.
COPY ci/inputs/debs/ /pins/debs/
COPY ci/build-requirements.txt ci/oracle-sdist.txt ci/oracle-requirements.txt ci/oracle-wheel.txt /pins/
RUN taskset -c "$BUILD_CPUS" sh -ec ' \
  apt-get update; \
  apt-get install -y --no-install-recommends /pins/debs/*.deb; \
  dpkg-query -W | tr "\t" "=" | sort > /opt/oracle-packages.txt; \
  python3 -m venv /opt/build; \
  /opt/build/bin/pip install --no-cache-dir --no-index --find-links /pins/debs --require-hashes --only-binary :all: \
    -r /pins/build-requirements.txt; \
  SOURCE_DATE_EPOCH=1700000000 /opt/build/bin/pip wheel --no-cache-dir --no-deps --no-build-isolation --no-binary :all: \
    --no-index --find-links /pins/debs --require-hashes -r /pins/oracle-sdist.txt -w /opt/wheels; \
  python3 -m venv /opt/trash-cli; \
  /opt/trash-cli/bin/pip install --no-cache-dir --no-index --find-links /pins/debs --require-hashes --only-binary :all: \
    -r /pins/oracle-requirements.txt; \
  /opt/trash-cli/bin/pip install --no-cache-dir --no-deps --no-index --find-links /opt/wheels --require-hashes -r /pins/oracle-wheel.txt; \
  rm -rf /opt/build /pins /var/lib/apt/lists/*; \
  { cd /opt/wheels; sha256sum *.whl; printf "version %s\n" "$(/opt/trash-cli/bin/trash-put --version)"; \
    /opt/trash-cli/bin/python3 -m pip freeze --all | sort; } > /opt/oracle-manifest.txt'
WORKDIR /work
