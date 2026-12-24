#!/usr/bin/env bash
# Run .github/workflows/ci.yml locally in Docker: lint, tests on Python 3.10-3.13,
# wheel package smoke test, and the generated-service container probe.
# Only files git would commit are copied in. Dependencies are installed with network;
# lint, unit tests, CLI checks and generated-service tests then run with --network none.
# Usage: scripts/ci-docker.sh [repo-dir]   (CI_PORT=18080 sets the host port for the container probe)
set -euo pipefail
src="$(cd "${1:-.}" && pwd)"
port="${CI_PORT:-18080}"
work="$(mktemp -d)"
name="datapi-ci-$$"
trap 'docker rm -f "$name" >/dev/null 2>&1 || true; rm -rf "$work"' EXIT
mkdir "$work/src"
git -C "$src" ls-files -z -co --exclude-standard \
  | (cd "$src" && while IFS= read -r -d '' f; do if [ -e "$f" ]; then printf '%s\0' "$f"; fi; done | tar --null -T - -cf -) \
  | tar -xf - -C "$work/src"
# USER/LOGNAME let getpass.getuser() work when the UID has no passwd entry in the image.
as_me=(-e HOME=/tmp -e USER=ci -e LOGNAME=ci -e PIP_DISABLE_PIP_VERSION_CHECK=1)
# Rootless Docker already maps container root to you; elsewhere run as your UID so files stay yours.
if ! docker info -f '{{.SecurityOptions}}' 2>/dev/null | grep -q rootless; then
  as_me+=(--user "$(id -u):$(id -g)")
fi
status=0
fail() { echo "FAIL ($1)"; status=1; }

echo "== lint"
mkdir "$work/lint"
docker run --rm "${as_me[@]}" -v "$work/lint":/deps python:3.12-slim \
  bash -eo pipefail -c 'python -m venv /deps && /deps/bin/pip install -q ruff'
docker run --rm --network none "${as_me[@]}" -v "$work/src":/src:ro -v "$work/lint":/deps:ro python:3.12-slim \
  bash -eo pipefail -c 'cd /src && /deps/bin/ruff check --no-cache --select E9,F datapi datapi.py apigen.py tests' || fail lint

for v in 3.10 3.11 3.12 3.13; do
  echo "== test (python $v)"
  mkdir "$work/deps-$v"
  # The generated services' requirements-dev.txt is installed into the same venv, so the
  # offline step can run their suites without reaching PyPI.
  docker run --rm "${as_me[@]}" -v "$work/src":/src:ro -v "$work/deps-$v":/deps "python:$v-slim" bash -eo pipefail -c '
      cp -a /src /tmp/w && cd /tmp/w
      python -m venv /deps && . /deps/bin/activate
      pip install -q ".[test]"
      python datapi.py generate -d examples/customers.csv -o /tmp/g --auth --mock 10 >/dev/null
      pip install -q -r /tmp/g/requirements-dev.txt' || { fail "deps $v"; continue; }
  docker run --rm --network none "${as_me[@]}" -e PATH=/deps/bin:/usr/local/bin:/usr/bin:/bin \
    -v "$work/src":/src:ro -v "$work/deps-$v":/deps:ro "python:$v-slim" bash -eo pipefail -c '
      cp -a /src /tmp/w && cd /tmp/w
      if ! python -m unittest discover -s tests >/tmp/ut.log 2>&1; then tail -n 60 /tmp/ut.log; exit 1; fi
      grep -E "^(Ran|OK|FAILED)" /tmp/ut.log
      python datapi.py inspect -d examples/customers.csv >/dev/null
      python datapi.py generate -d examples/customers.csv -o ./test_api --auth --mock 10 >/dev/null
      for f in openapi.json app/main.py tests/test_api.py terraform/main.tf sdk/client.ts sdk/client.py; do test -f "test_api/$f"; done
      python datapi.py deploy -d examples/customers.csv -o ./test_deploy --target all --auth >/dev/null
      for f in fly.toml terraform/main.tf terraform/aws_apprunner.tf; do test -f "test_deploy/$f"; done
      if grep -q REPLACE_WITH_SECRET test_deploy/terraform/aws_apprunner.tf; then
        echo "Generated App Runner configuration contains a secret placeholder"; exit 1
      fi
      python datapi.py diff -a examples/customers.csv -b examples/customers_v2.csv --pr pr_test.md >/dev/null
      test -f pr_test.md
      python datapi.py generate -d examples/inventory.json -o ./test_api_json --mock 30 >/dev/null
      for d in test_api test_api_json; do (cd "$d" && python -m pytest tests -q -p no:cacheprovider | tail -n 1); done
    ' || fail "python $v"
done

echo "== package"
docker run --rm "${as_me[@]}" -v "$work/src":/src:ro python:3.12-slim bash -eo pipefail -c '
    cp -a /src /tmp/w && cd /tmp/w
    python -m venv /tmp/b && /tmp/b/bin/pip install -q build && /tmp/b/bin/python -m build --wheel >/tmp/build.log 2>&1 || { tail -n 40 /tmp/build.log; exit 1; }
    python -m venv /tmp/wv && /tmp/wv/bin/pip install -q dist/*.whl
    cd /tmp && /tmp/wv/bin/datapi generate -d /tmp/w/examples/customers.csv -o /tmp/wheel_api --auth --mock 10 >/dev/null
    test -f /tmp/wheel_api/app/main.py
    /tmp/wv/bin/python -c "import datapi, pathlib; assert (pathlib.Path(datapi.__file__).parent / \"studio\" / \"index.html\").is_file()"
    echo "wheel OK"' || fail package

echo "== docker"
mkdir "$work/svc"
if docker run --rm --network none "${as_me[@]}" -v "$work/src":/src:ro -v "$work/svc":/out python:3.12-slim \
     bash -eo pipefail -c 'cd /src && python datapi.py generate -d examples/customers.csv -o /out/docker_api --auth --mock 10 >/dev/null' \
   && docker build -q -t datapi-ci "$work/svc/docker_api" >/dev/null \
   && docker run -d --name "$name" -p "127.0.0.1:$port:8080" -e API_KEY=ci-key datapi-ci >/dev/null; then
  for _ in $(seq 1 30); do curl -sf "http://127.0.0.1:$port/healthz" >/dev/null && break; sleep 1; done
  code() { curl -s -o /dev/null -w '%{http_code}' "$@" "http://127.0.0.1:$port/customers"; }
  if [ "$(code -H 'X-API-Key: ci-key')" = 200 ] && [ "$(code)" = 401 ] && [ "$(docker exec "$name" id -u)" != 0 ]; then
    echo "container OK"
  else
    docker logs "$name" 2>&1 | tail -n 20; fail docker
  fi
else
  fail docker
fi
exit $status
