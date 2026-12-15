# Flownexus Makefile
#
# "checks" and "system-test" run what the CI workflow ci.yml runs; the other
# targets are their single steps. "release" cuts a SemVer tag locally.

# Runtime for the image builds, e.g. make leshan-image CONTAINER_RUNTIME=docker
CONTAINER_RUNTIME ?= podman

# Zephyr's own Python requirements, resolved by uv from the Zephyr tree
ZEPHYR_REQS := ../zephyr/scripts
ZEPHYR_UV := uv run --no-project --with-requirements $(ZEPHYR_REQS)/requirements-base.txt

# The system tests need Podman or Docker, the Leshan image and a native_sim binary
SYSTEM_TEST := FLOWNEXUS_RUN_E2E=1 PYTHONPATH=.:server/django \
	uv run --extra test pytest -n 0 --override-ini addopts="" --pyargs

# Build the native_sim binary unless FLOWNEXUS_ZEPHYR_BINARY names one (CI)
SIM_BINARY := $(if $(FLOWNEXUS_ZEPHYR_BINARY),,build-native_sim)

.PHONY: test-all checks system-test \
	test-django test-browser translations check-translations test-db-up test-db-down test-leshan test-unit compliance docs docs-html docs-generate deploy-test \
	checkpatch build-native_sim test-sim build-renode leshan-image django-image valkey-image \
	test-contract image-smoke-test test-e2e test-fota-renode \
	doc run-mock run-mock-multi-site run-fleet-sim run-native_sim vendor-frontend server-build server-run \
	deploy release

# --- CI workflows ---

# Run all tests and checks
test-all: checks system-test

# ci.yml (checks job): everything that needs only the source checkout
checks: check-translations test-unit test-browser compliance docs-html deploy-test

# ci.yml (zephyr-build + system-test jobs): client checks, images, contract and E2E
system-test: checkpatch build-native_sim test-sim leshan-image django-image valkey-image \
	test-contract image-smoke-test test-e2e

# --- Checks ---

# Ephemeral tmpfs-backed TimescaleDB container for local Django tests
TEST_DB_PORT ?= 5439
TIMESCALEDB_IMAGE := $(shell sed -n 's/^[[:space:]]*image:[[:space:]]*\(.*timescaledb[^ ]*\)$$/\1/p' server/compose.yml | head -n 1)

test-db-up:
	CONTAINER_RUNTIME="$(CONTAINER_RUNTIME)" TEST_DB_PORT="$(TEST_DB_PORT)" \
		TIMESCALEDB_IMAGE="$(TIMESCALEDB_IMAGE)" devtools/test-db up

test-db-down:
	CONTAINER_RUNTIME="$(CONTAINER_RUNTIME)" devtools/test-db down

DJANGO_TESTS := sensordata/tests/ fleet/ ui/tests/ api/tests.py

# Run Django tests using uv (uses POSTGRES_HOST if set, e.g. CI services, else local tmpfs DB)
test-django:
	@if [ -z "$${POSTGRES_HOST:-}" ]; then \
		CONTAINER_RUNTIME="$(CONTAINER_RUNTIME)" TEST_DB_PORT="$(TEST_DB_PORT)" \
			TIMESCALEDB_IMAGE="$(TIMESCALEDB_IMAGE)" devtools/test-db up && \
		cd server/django && POSTGRES_HOST=127.0.0.1 POSTGRES_PORT="$(TEST_DB_PORT)" \
			POSTGRES_DB=flownexus POSTGRES_USER=flownexus POSTGRES_PASSWORD=flownexus \
			uv run --extra test pytest $(DJANGO_TESTS); \
	else \
		cd server/django && uv run --extra test pytest $(DJANGO_TESTS); \
	fi

# Run the Playwright browser tests against a live server with the system Chrome.
# Without Chrome: uv run --group browser playwright install chromium, then
# make test-browser BROWSER_ARGS=
BROWSER_ARGS ?= --browser-channel chrome
BROWSER_PYTEST := uv run --extra test --group browser pytest -n 0 ui/browser_tests $(BROWSER_ARGS)
test-browser:
	@if [ -z "$${POSTGRES_HOST:-}" ]; then \
		CONTAINER_RUNTIME="$(CONTAINER_RUNTIME)" TEST_DB_PORT="$(TEST_DB_PORT)" \
			TIMESCALEDB_IMAGE="$(TIMESCALEDB_IMAGE)" devtools/test-db up && \
		cd server/django && POSTGRES_HOST=127.0.0.1 POSTGRES_PORT="$(TEST_DB_PORT)" \
			POSTGRES_DB=flownexus POSTGRES_USER=flownexus POSTGRES_PASSWORD=flownexus \
			$(BROWSER_PYTEST); \
	else \
		cd server/django && $(BROWSER_PYTEST); \
	fi

# Run the Leshan server unit tests with the Maven image of the Containerfile.
# The sources are copied inside the container; downloads stay in MAVEN_CACHE
# (a volume, or a host directory that CI caches).
MAVEN_CACHE ?= flownexus-maven-cache
MAVEN_IMAGE := $(shell sed -n 's/^FROM \(.*maven[^ ]*\) AS build$$/\1/p' server/leshan/Containerfile)
test-leshan:
	$(CONTAINER_RUNTIME) run --rm \
		-v $(CURDIR)/server/leshan:/src:ro,Z \
		-v $(MAVEN_CACHE):/root/.m2 \
		$(MAVEN_IMAGE) sh -c 'cp -r /src /tmp/leshan && cd /tmp/leshan && mvn -B test'

# Run all tests that need only the source checkout and a container runtime
test-unit: test-django test-leshan
	PYTHONPATH=.:server/django uv run --extra test --group mock pytest \
		--pyargs devtools.zephyr.e2e.test_harness devtools.test_release \
		devtools.fleet_sim.test_fleet_sim -n 0

# Extract marked UI strings into server/django/locale and compile the catalogs
translations:
	devtools/translations update

# Fail on outdated catalogs, untranslated or fuzzy entries, or stale .mo files (needs gettext)
check-translations:
	devtools/translations check

# Run compliance checks (linting, formatting, git history)
compliance:
	uv run --group dev ruff check .
	uv run --group dev ruff format --check .
	uv run --group dev gitlint --commits "origin/HEAD..HEAD"

# Build the documentation as HTML
docs-html: docs-generate
	uv run --group docs sphinx-build -E -W --keep-going -b html doc/source doc/build/html

# Generate documentation artifacts (OpenAPI schema)
docs-generate:
	mkdir -p doc/build/generated
	uv run --group docs python server/django/manage.py generate_openapi -o doc/build/generated/openapi-schema.yaml
	uv run --group docs python server/django/manage.py generate_openapi --api public \
		-o doc/build/generated/openapi-public-schema.yaml

# Lint the deployment and test the rendered nginx, Vector, and stack configs in containers
deploy-test:
	cd deploy/ansible && uv run --only-group deploy ansible-lint
	deploy/ansible/tests/nginx-test
	deploy/ansible/tests/vector-test
	deploy/ansible/tests/stack-test

# --- System tests ---

# Run Zephyr checkpatch on the native_sim client
checkpatch:
	perl ../zephyr/scripts/checkpatch.pl --no-tree -f \
		devtools/zephyr/client/src/*.c devtools/zephyr/client/src/*.h

# Build the native_sim binaries (online U and Queue Mode UQ). -c reconfigures
# CMake on each build, because each uv run creates a new Python and a cached
# interpreter path goes stale.
build-native_sim:
	$(ZEPHYR_UV) west build -c \
		-b native_sim/native/64 \
		devtools/zephyr/client \
		-d devtools/zephyr/client/build
	$(ZEPHYR_UV) west build -c \
		-b native_sim/native/64 \
		devtools/zephyr/client \
		-d devtools/zephyr/client/build-queue -- \
		-DEXTRA_CONF_FILE=overlay-queue.conf

# Build and run a native_sim client that registers at boot against
# coap://127.0.0.1:5683 (make server-run). Usage: make run-native_sim [ENDPOINT=name]
ENDPOINT ?= native-sim-demo
run-native_sim:
	$(ZEPHYR_UV) west build -c \
		-b native_sim/native/64 \
		devtools/zephyr/client \
		-d devtools/zephyr/client/build-autostart -- \
		-DCONFIG_LWM2M_APP_AUTOSTART=y \
		-DCONFIG_LWM2M_APP_ID=\"$(ENDPOINT)\"
	devtools/zephyr/client/build-autostart/zephyr/zephyr.exe --uart_stdinout

# Run the native_sim twister tests
test-sim:
	$(ZEPHYR_UV) \
		--with-requirements $(ZEPHYR_REQS)/requirements-build-test.txt \
		--with-requirements $(ZEPHYR_REQS)/requirements-run-test.txt \
		west twister -T devtools/zephyr/client -p native_sim/native/64 \
		-O devtools/zephyr/twister-out

# Build the Leshan server image used by E2E, compose and deploy
leshan-image:
	$(CONTAINER_RUNTIME) build --build-arg REVISION=$$(git rev-parse HEAD) \
		-t localhost/flownexus-leshan:latest \
		-f server/leshan/Containerfile server/leshan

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
test-contract: $(SIM_BINARY)
	$(SYSTEM_TEST) devtools.zephyr.e2e.test_contract

# Run the Valkey, Leshan and Django images together and check basic function
image-smoke-test:
	devtools/image-smoke-test

# Run the full-stack End-to-End scenarios
test-e2e: $(SIM_BINARY)
	$(SYSTEM_TEST) devtools.zephyr.e2e.test_scenarios

# Build signed nucleo_h753zi MCUboot images (v1, v2, v2-unconfirmed) for Tier-2 Renode E2E
RENODE_UV := $(ZEPHYR_UV) --with-requirements ../bootloader/mcuboot/scripts/requirements.txt
RENODE_SYSBUILD := -DSB_CONF_FILE=$(CURDIR)/devtools/zephyr/client/boards/nucleo_h753zi_sysbuild.conf \
	-Dmcuboot_DTC_OVERLAY_FILE=$(CURDIR)/devtools/zephyr/client/boards/nucleo_h753zi_mcuboot.overlay
build-renode:
	$(RENODE_UV) west build --sysbuild -b nucleo_h753zi devtools/zephyr/client \
		-d devtools/zephyr/client/build-renode-v1 -- $(RENODE_SYSBUILD) \
		-DCONFIG_LWM2M_APP_FIRMWARE_VERSION=\"v1.0.0\" \
		-DCONFIG_MCUBOOT_IMGTOOL_SIGN_VERSION=\"1.0.0\"
	$(RENODE_UV) west build --sysbuild -b nucleo_h753zi devtools/zephyr/client \
		-d devtools/zephyr/client/build-renode-v2 -- $(RENODE_SYSBUILD) \
		-DCONFIG_LWM2M_APP_FIRMWARE_VERSION=\"v2.0.0\" \
		-DCONFIG_MCUBOOT_IMGTOOL_SIGN_VERSION=\"2.0.0\"
	$(RENODE_UV) west build --sysbuild -b nucleo_h753zi devtools/zephyr/client \
		-d devtools/zephyr/client/build-renode-v2-unconfirmed -- $(RENODE_SYSBUILD) \
		-DCONFIG_LWM2M_APP_FIRMWARE_VERSION=\"v2.0.0\" \
		-DCONFIG_MCUBOOT_IMGTOOL_SIGN_VERSION=\"2.0.0\" \
		-DCONFIG_LWM2M_APP_FOTA_CONFIRM_IMAGE=n

# Run the Tier-2 Renode + MCUboot FOTA E2E scenarios
test-fota-renode:
	FLOWNEXUS_RUN_RENODE=1 $(SYSTEM_TEST) devtools.zephyr.e2e.test_fota_renode

# --- Development ---

# Serve documentation with live reload
docs: docs-generate
	uv run --group docs sphinx-autobuild doc/source doc/build/html --port 8001 --host 0.0.0.0

# Start a mock simulation session for frontend development (default scenario)
run-mock:
	uv run --group mock python devtools/mock/run_full_stack.py --fresh

# Start mock environment with multi-site scenario for RBAC testing
run-mock-multi-site:
	uv run --group mock python devtools/mock/run_full_stack.py --scenario multi-site --fresh

# Run a long-lived simulated LwM2M fleet (native_sim + Renode MCUboot)
SIM_CONFIG ?= devtools/fleet_sim/demo.yaml
SIM_TARGET ?=
run-fleet-sim:
	PYTHONPATH=. uv run --group mock python -m devtools.fleet_sim --config $(SIM_CONFIG) \
		$(if $(SIM_TARGET),--target $(SIM_TARGET),)

# Download the pinned browser libraries into server/django/staticfiles/vendor
vendor-frontend:
	python3 devtools/vendor_frontend.py

# Build the server containers with the current git version
server-build:
	@APP_VERSION=$$(git describe --always --dirty --tags) podman-compose -f server/compose.yml build

# Run server stack in foreground with persistent data (Ctrl+C to stop)
# Uses --build to rebuild images from the current source.
server-run:
	@echo "Starting flownexus server stack..."
	@mkdir -p server/data/timescaledb server/firmware
	@podman-compose -f server/compose.yml down 2>/dev/null || true
	@trap 'echo "Shutting down containers..."; podman-compose -f server/compose.yml down; exit 0' INT TERM; \
	APP_VERSION=$$(git describe --always --dirty --tags 2>/dev/null || echo "dev") \
		TIMESCALEDB_DATA_HOST_PATH=$$(pwd)/server/data/timescaledb \
		FIRMWARE_STORAGE_HOST_PATH=$$(pwd)/server/firmware \
		podman-compose -f server/compose.yml up --build; \
	echo "Shutting down containers..."; \
	podman-compose -f server/compose.yml down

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
