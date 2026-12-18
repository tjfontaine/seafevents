#!/bin/bash
# Run the file id tests (and the upstream change_file_path tests) inside the pinned
# seafileltd/seafile-mc image, which carries seaserv, seafobj and every Python dependency.
# Usage (from the host): ci/file-id-tests.sh [pytest args]
#   SEAFILE_IMAGE   image to use (default: the pinned 13.0.32 digest)
#   FILE_ID_TEST_MYSQL_URL  optional, also run the DB tests on MySQL/MariaDB
#   DOCKER          docker command (default: docker)
#   DOCKER_NETWORK  network for reaching the database (optional)
set -euo pipefail
here=$(cd "$(dirname "$0")/.." && pwd)
img=${SEAFILE_IMAGE:-seafileltd/seafile-mc@sha256:8d9c9a2c74baefff86ca77a48f639130c14ebd07a4f3ef2f278caf0650084672}
docker=${DOCKER:-docker}
net=()
[ -n "${DOCKER_NETWORK:-}" ] && net=(--network "$DOCKER_NETWORK")
exec $docker run --rm "${net[@]}" \
  -e FILE_ID_TEST_MYSQL_URL="${FILE_ID_TEST_MYSQL_URL:-}" \
  -v "$here":/work/seafevents:ro \
  -v seafevents-test-pydeps:/pydeps \
  --entrypoint bash "$img" -c '
    set -e
    v=/opt/seafile/seafile-server-13.0.32
    [ -f /pydeps/.ok-1 ] || { pip3 install -q --disable-pip-version-check --target /pydeps "pytest==8.4.*" "mock==5.*" && touch /pydeps/.ok-1; }
    export PYTHONPATH=/pydeps:/work:$v/seafile/lib/python3/site-packages:$v/seahub/thirdpart:$v/seahub
    mkdir -p /tmp/conf /tmp/logs
    export SEAHUB_DIR=$v/seahub PYTHONDONTWRITEBYTECODE=1 SEAFILE_CONF_DIR=/tmp/conf \
      SEAFILE_CENTRAL_CONF_DIR=/tmp/conf CCNET_CONF_DIR=/tmp/conf SEAHUB_LOG_DIR=/tmp/logs
    cd /work/seafevents
    exec python3 -m pytest -p no:cacheprovider -q "$@"
  ' bash "${@:-tests/file_id}"
