# Flownexus Makefile
#
# "checks" and "system-test" run what the CI workflow ci.yml runs; the other
# targets are their single steps. "release" cuts a SemVer tag locally.

# Runtime for the image builds, e.g. make leshan-image CONTAINER_RUNTIME=docker
CONTAINER_RUNTIME ?= podman
COMPOSE ?= $(if $(filter podman,$(CONTAINER_RUNTIME)),podman-compose,$(CONTAINER_RUNTIME) compose)

# Aggregate test targets run their steps in parallel (GNU Make >= 4.4; JOBS=N
# sets the job count, -j1 runs serially). Each step logs to .test-logs/<target>.log
# and prints one status line; V=1 (default in CI) streams the full output instead.
# Single targets (make test-django) always stream.
JOBS ?= 4
V ?= $(if $(CI),1,)
PARALLEL_GOALS := test-all checks system-test test-unit
ifneq (,$(filter $(PARALLEL_GOALS),$(MAKECMDGOALS)))
ifeq (,$(filter -j%,$(MAKEFLAGS)))
MAKEFLAGS += -j$(JOBS)
endif
ifeq ($(V),)
MAKEFLAGS += -s
ifeq (,$(findstring n,$(firstword -$(MAKEFLAGS))))
$(shell rm -rf .test-logs)
endif
$(PARALLEL_GOALS): SHELL := devtools/run-step
$(PARALLEL_GOALS): .SHELLFLAGS = $(if $(filter $(TWISTER_OUT)/%,$@),twister-$(notdir $(@D)),$@) -c
else
MAKEFLAGS += -Otarget
endif
endif

# Runs west and twister with Zephyr's and MCUboot's Python requirements, resolved
# by uv. CI runs in Zephyr's ci-base image with them installed: ZEPHYR_RUN=
ZEPHYR_REQS := ../zephyr/scripts
ZEPHYR_RUN ?= uv run --no-project \
	--with-requirements $(ZEPHYR_REQS)/requirements-base.txt \
	--with-requirements $(ZEPHYR_REQS)/requirements-build-test.txt \
	--with-requirements $(ZEPHYR_REQS)/requirements-run-test.txt \
	--with-requirements ../bootloader/mcuboot/scripts/requirements.txt

# Twister builds every scenario of devtools/zephyr/client/sample.yaml in
# parallel. zephyr_link points the stable build directory names used by the
# tests and the docs at a scenario's twister build directory.
TWISTER_OUT := devtools/zephyr/twister-out
TWISTER := $(ZEPHYR_RUN) west twister -T devtools/zephyr/client --no-clean --inline-logs
ZEPHYR_CLIENT_SRC := $(shell find devtools/zephyr/client -type f -not -path '*/build*')
zephyr_link = rm -rf devtools/zephyr/client/$(3) && \
	ln -sr "$$(find $(TWISTER_OUT)/$(1) -type d -name $(2) -print -quit)" devtools/zephyr/client/$(3)

# The system tests need Podman or Docker, the Leshan image and a native_sim binary
SYSTEM_TEST := FLOWNEXUS_RUN_E2E=1 PYTHONPATH=.:server/django \
	uv run --extra test pytest -n 0 --override-ini addopts="" --pyargs

# Build the native_sim binary unless FLOWNEXUS_ZEPHYR_BINARY names one (CI)
SIM_BINARY := $(if $(FLOWNEXUS_ZEPHYR_BINARY),,$(TWISTER_OUT)/native/twister.json)

# Build the images the system tests run unless CI built them (FLOWNEXUS_PREBUILT_IMAGES=1)
LESHAN_IMAGE := $(if $(or $(FLOWNEXUS_PREBUILT_IMAGES),$(FLOWNEXUS_LESHAN_JAR)),,leshan-image)
IMAGES := $(if $(FLOWNEXUS_PREBUILT_IMAGES),,leshan-image django-image valkey-image)

.PHONY: test-all checks system-test \
	test-django test-browser translations check-translations test-db-up test-db-down test-leshan test-unit compliance check-deploy docs docs-html docs-generate deploy-test \
	checkpatch build-native_sim test-sim build-renode leshan-image django-image valkey-image \
	test-contract image-smoke-test test-e2e test-fota-renode \
	doc run-mock run-mock-multi-site run-native_sim vendor-frontend server-build server-run \
	deploy release

# --- CI workflows ---

# Run all tests and checks
test-all: checks system-test

# ci.yml (checks job): everything that needs only the source checkout
checks: check-translations test-unit test-browser compliance check-deploy docs-html deploy-test

# ci.yml (zephyr-build + system-test jobs): client checks, images, contract and E2E
system-test: checkpatch test-sim test-contract image-smoke-test test-e2e

# --- Checks ---

# Ephemeral tmpfs-backed TimescaleDB container for local Django tests
TEST_DB_PORT ?= 5439
TIMESCALEDB_IMAGE := $(shell sed -n 's/^[[:space:]]*image:[[:space:]]*\(.*timescaledb[^ ]*\)$$/\1/p' server/compose.yml | head -n 1)

test-db-up:
	CONTAINER_RUNTIME="$(CONTAINER_RUNTIME)" TEST_DB_PORT="$(TEST_DB_PORT)" \
		TIMESCALEDB_IMAGE="$(TIMESCALEDB_IMAGE)" devtools/test-db up

test-db-down:
	CONTAINER_RUNTIME="$(CONTAINER_RUNTIME)" devtools/test-db down

DJANGO_TESTS := core/ sensordata/tests/ fleet/ ui/tests/ api/tests.py

# Without POSTGRES_HOST (as CI's service sets it), the Django tests start and
# use the local tmpfs DB. Shared as a prerequisite, it starts once under make -j.
TEST_DB := $(if $(POSTGRES_HOST),,test-db-up)
TEST_DB_ENV := $(if $(POSTGRES_HOST),,POSTGRES_HOST=127.0.0.1 POSTGRES_PORT=$(TEST_DB_PORT) \
	POSTGRES_DB=flownexus POSTGRES_USER=flownexus POSTGRES_PASSWORD=flownexus)

# Run Django tests using uv
test-django: $(TEST_DB)
	cd server/django && $(TEST_DB_ENV) uv run --extra test pytest $(DJANGO_TESTS)

# Run the Playwright browser tests against a live server with the system Chrome.
# Without Chrome: uv run --group browser playwright install chromium, then
# make test-browser BROWSER_ARGS=
BROWSER_ARGS ?= --browser-channel chrome
test-browser: $(TEST_DB)
	cd server/django && $(TEST_DB_ENV) \
		uv run --extra test --group browser pytest -n 0 ui/browser_tests $(BROWSER_ARGS)

# Run the Leshan server unit tests with the Maven image of the Containerfile.
# The sources are copied inside the container; downloads stay in MAVEN_CACHE
# (a volume, or a host directory that CI caches).
MAVEN_CACHE ?= flownexus-maven-cache
MAVEN_IMAGE := $(shell sed -n 's/^FROM \(.*maven[^ ]*\) AS build$$/\1/p' server/leshan/Containerfile)
test-leshan:
	$(CONTAINER_RUNTIME) run --rm \
		-v $(CURDIR)/server/leshan:/src:ro,Z \
		-v $(CURDIR)/contract/lwm2m-models:/contract/lwm2m-models:ro,Z \
		-v $(CURDIR)/devtools/test-pki:/devtools/test-pki:ro,Z \
		-v $(MAVEN_CACHE):/root/.m2 \
		$(MAVEN_IMAGE) sh -c 'cp -r /src /tmp/leshan && cd /tmp/leshan && mvn -B test'

# Run all tests that need only the source checkout and a container runtime
test-unit: test-django test-leshan
	PYTHONPATH=.:server/django uv run --extra test --group mock pytest \
		--pyargs devtools.zephyr.e2e.test_harness devtools.test_release devtools.test_pki -n 0

# Extract marked UI strings into server/django/locale and compile the catalogs
translations:
	devtools/translations update

# Fail on outdated catalogs, untranslated or fuzzy entries, or stale .mo files (needs gettext)
check-translations:
	devtools/translations check

# Run compliance checks (linting, formatting, git history)
# GITLINT_RANGE= skips gitlint (CI on pushes)
GITLINT_RANGE ?= origin/HEAD..HEAD
compliance:
	uv run --group dev ruff check . && \
	uv run --group dev ruff format --check . \
	$(if $(GITLINT_RANGE),&& uv run --group dev gitlint --commits "$(GITLINT_RANGE)")

# Run Django's deployment checks against production settings with dummy secrets
check-deploy:
	cd server/django && DJANGO_DEBUG=False DJANGO_ALLOWED_HOSTS=dashboard.example.org \
		DJANGO_SECRET_KEY=check-deploy-dummy-secret-key-0123456789abcdefghijklmnop \
		FLOWNEXUS_LESHAN_TOKEN=check-deploy POSTGRES_PASSWORD=check-deploy \
		uv run python manage.py check --deploy --fail-level WARNING

# Build the documentation as HTML
docs-html: docs-generate
	uv run --group docs sphinx-build -E -W --keep-going -b html doc/source doc/build/html

# Generate documentation artifacts (OpenAPI schema)
docs-generate:
	mkdir -p doc/build/generated && \
	uv run --group docs python server/django/manage.py generate_openapi \
		-o doc/build/generated/openapi-schema.yaml && \
	uv run --group docs python server/django/manage.py generate_openapi --api public \
		-o doc/build/generated/openapi-public-schema.yaml

# Lint the deployment and test the rendered nginx, Vector, and stack configs in containers
deploy-test:
	(cd deploy/ansible && uv run --only-group deploy ansible-lint) && \
	deploy/ansible/tests/nginx-test && \
	deploy/ansible/tests/vector-test && \
	deploy/ansible/tests/stack-test

# --- System tests ---

# Run Zephyr checkpatch on the native_sim client
checkpatch:
	perl ../zephyr/scripts/checkpatch.pl --no-tree -f \
		devtools/zephyr/client/src/*.c devtools/zephyr/client/src/*.h

# Build all native_sim scenarios and run the shell test. build/, build-queue/ and
# build-dtls/ hold the online (U), Queue Mode (UQ) and DTLS/X.509 binaries.
$(TWISTER_OUT)/native/twister.json: $(ZEPHYR_CLIENT_SRC) $(wildcard devtools/test-pki/devices/*/*)
	$(TWISTER) -p native_sim/native/64 -O $(TWISTER_OUT)/native && \
	$(call zephyr_link,native,flownexus.client.default,build) && \
	$(call zephyr_link,native,flownexus.client.queue,build-queue) && \
	$(call zephyr_link,native,flownexus.client.dtls,build-dtls)

build-native_sim test-sim: $(TWISTER_OUT)/native/twister.json

# Build and run a native_sim client that registers at boot against
# coap://127.0.0.1:5683 (make server-run). Usage: make run-native_sim [ENDPOINT=name]
ENDPOINT ?= native-sim-demo
run-native_sim:
	$(ZEPHYR_RUN) west build -c \
		-b native_sim/native/64 \
		devtools/zephyr/client \
		-d devtools/zephyr/client/build-autostart -- \
		-DCONFIG_LWM2M_APP_AUTOSTART=y \
		-DCONFIG_LWM2M_APP_ID=\"$(ENDPOINT)\"
	devtools/zephyr/client/build-autostart/zephyr/zephyr.exe --uart_stdinout

# Build the Leshan server image used by E2E, compose and deploy
leshan-image:
	$(CONTAINER_RUNTIME) build --build-arg REVISION=$$(git rev-parse HEAD) \
		-t localhost/flownexus-leshan:latest \
		-f server/leshan/Containerfile .

# Build the Django image (application and Celery worker)
django-image:
	$(CONTAINER_RUNTIME) build --build-arg APP_VERSION=$$(git describe --always --dirty --tags) \
		--build-arg REVISION=$$(git rev-parse HEAD) \
		-t localhost/flownexus-django:latest \
		-f server/django/Dockerfile.django .

# Build the Valkey image
valkey-image:
	$(CONTAINER_RUNTIME) build --build-arg REVISION=$$(git rev-parse HEAD) \
		-t localhost/flownexus-valkey:latest \
		-f server/valkey/Dockerfile.valkey server/valkey

# Check the Leshan server against the golden files in contract/leshan
test-contract: $(SIM_BINARY) $(LESHAN_IMAGE)
	$(SYSTEM_TEST) devtools.zephyr.e2e.test_contract

# Run the Valkey, Leshan and Django images together and check basic function
image-smoke-test: $(IMAGES)
	devtools/image-smoke-test

# Run the full-stack End-to-End scenarios
test-e2e: $(SIM_BINARY) $(LESHAN_IMAGE)
	$(SYSTEM_TEST) devtools.zephyr.e2e.test_scenarios devtools.zephyr.e2e.test_dtls

# Build signed nucleo_h753zi MCUboot images (v1, v2, v2-unconfirmed and the
# Observe-only v1, v2) for Tier-2 Renode E2E
build-renode:
	$(TWISTER) -p nucleo_h753zi -O $(TWISTER_OUT)/renode && \
	$(call zephyr_link,renode,flownexus.client.renode.v1,build-renode-v1) && \
	$(call zephyr_link,renode,flownexus.client.renode.v2,build-renode-v2) && \
	$(call zephyr_link,renode,flownexus.client.renode.v1_observe,build-renode-v1-observe) && \
	$(call zephyr_link,renode,flownexus.client.renode.v2_observe,build-renode-v2-observe) && \
	$(call zephyr_link,renode,flownexus.client.renode.v2_unconfirmed,build-renode-v2-unconfirmed)

# Run the Tier-2 Renode + MCUboot FOTA E2E scenarios
test-fota-renode: $(LESHAN_IMAGE)
	FLOWNEXUS_RUN_RENODE=1 $(SYSTEM_TEST) devtools.zephyr.e2e.test_fota_renode

# --- Development ---

# Serve documentation with live reload
docs: docs-generate
	uv run --group docs sphinx-autobuild doc/source doc/build/html --port 8001 --host 0.0.0.0

# Start a mock simulation session for frontend development (default scenario).
# CUSTOMER_APPS installs customer app checkouts in editable mode with reload.
CUSTOMER_APPS ?=
MOCK_APP_ARGS = $(foreach app,$(CUSTOMER_APPS),--customer-app $(app))
run-mock:
	uv run --group mock python devtools/mock/run_full_stack.py --fresh $(MOCK_APP_ARGS)

# Start mock environment with multi-site scenario for RBAC testing
run-mock-multi-site:
	uv run --group mock python devtools/mock/run_full_stack.py --scenario multi-site --fresh $(MOCK_APP_ARGS)

# Download the pinned browser libraries into server/django/staticfiles/vendor
vendor-frontend:
	python3 devtools/vendor_frontend.py

# Build the server containers with the current git version
server-build:
	@APP_VERSION=$$(git describe --always --dirty --tags) $(COMPOSE) -f server/compose.yml build

# Run server stack in foreground with persistent data (Ctrl+C to stop), built
# from the current source. CUSTOMER_APPS lists customer app checkouts to
# install, e.g. CUSTOMER_APPS=../waterlevel_monitor; DJANGO_BIND=0.0.0.0
# publishes Django on all interfaces; FW_MTLS=1 adds the local nginx mTLS
# firmware host on https://localhost:8443.
DJANGO_BIND ?= 127.0.0.1
FW_MTLS ?=
FW_MTLS_ENABLED := $(filter 1 true yes,$(FW_MTLS))
SERVER_COMPOSE_FILES := -f server/compose.yml $(if $(FW_MTLS_ENABLED),-f server/compose.fw-mtls.yml)
APPS_IMAGE := localhost/flownexus-django-apps:dev
SERVER_ENV := DJANGO_BIND=$(DJANGO_BIND) \
	$(if $(and $(FW_MTLS_ENABLED),$(FW_MTLS_PORT)),FW_MTLS_PORT=$(FW_MTLS_PORT) FIRMWARE_BASE_URL=$(or $(FIRMWARE_BASE_URL),https://localhost:$(FW_MTLS_PORT))) \
	APP_VERSION=$$(git describe --always --dirty --tags 2>/dev/null || echo "dev") \
	$(if $(CUSTOMER_APPS),FLOWNEXUS_DJANGO_IMAGE=$(APPS_IMAGE) \
		LWM2M_MODELS_HOST_PATH=$(CURDIR)/server/.customer-apps/lwm2m-models)
server-run: server-build
	$(if $(CUSTOMER_APPS),@CONTAINER_RUNTIME="$(CONTAINER_RUNTIME)" devtools/customer-apps localhost/flownexus-django:latest $(APPS_IMAGE) $(CUSTOMER_APPS))
	@$(COMPOSE) $(SERVER_COMPOSE_FILES) down --remove-orphans 2>/dev/null || true
	@trap 'echo "Shutting down containers..."; $(COMPOSE) $(SERVER_COMPOSE_FILES) down --remove-orphans; exit 0' INT TERM; \
	$(SERVER_ENV) $(COMPOSE) $(SERVER_COMPOSE_FILES) up; \
	echo "Shutting down containers..."; \
	$(COMPOSE) $(SERVER_COMPOSE_FILES) down --remove-orphans

# --- Deployment & Releases ---

# Deploy published images with Ansible (normally done by .github/workflows/release.yml)
# Usage: make deploy IMAGE_TAG=vX.Y.Z, with deploy/ansible/inventory.yml
deploy:
	@test -f deploy/ansible/inventory.yml || \
		{ echo "Create deploy/ansible/inventory.yml from inventory.example.yml"; exit 1; }
	@test -n "$(IMAGE_TAG)" || { echo "Usage: make deploy IMAGE_TAG=vX.Y.Z"; exit 1; }
	cd deploy/ansible && uv run --only-group deploy ansible-playbook -i inventory.yml \
		-e flownexus_image_tag=$(IMAGE_TAG) --diff site.yml

# Verify the repository, run all tests (including Renode FOTA), and push a v* tag
# Usage: make release [RELEASE_ARGS="--dry-run --skip-checks"]
release:
	python3 devtools/release.py $(RELEASE_ARGS)
