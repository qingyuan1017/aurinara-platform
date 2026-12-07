#!/usr/bin/env bash
set -euo pipefail
umask 077

product=${1:?product is required}
image=${2:?image is required}
mode=${3:?mode is required}
case "$product" in
  platform)
    repository=aurinara-platform/application
    database=aurinara_platform
    health=http://127.0.0.1:18000/health/live
    workers=(platform-outbox platform-registration platform-repository)
    migration=(python scripts/aws_entrypoint.py sh -ec 'alembic upgrade head && python scripts/bootstrap_default_access.py')
    ;;
  aurinara)
    repository=aurinara/application
    database=aurinara
    health=http://127.0.0.1:18001/health/ready
    workers=(aurinara-build aurinara-projection)
    migration=(sh -ec 'alembic upgrade head && python -m app.catalog_seed && python -m app.cdisc_registry publish-assets --verify-existing && python -m app.platform.sync_access')
    ;;
  edc)
    repository=aurinara-edc/application
    database=aurinara_edc
    health=http://127.0.0.1:18002/api/v1/health/ready
    workers=(edc-export edc-projection)
    migration=(python scripts/aws_entrypoint.py sh -ec 'alembic upgrade head && python -m scripts.seed_builtin_roles')
    ;;
  *) echo 'Unsupported demo product' >&2; exit 2 ;;
esac
registry=730335504220.dkr.ecr.us-east-1.amazonaws.com
prefix="$registry/$repository@sha256:"
[[ "$image" == "$prefix"* && "${image#"$prefix"}" =~ ^[0-9a-f]{64}$ ]]
[[ "$mode" == Check || "$mode" == Deploy ]]
[[ "$(uname -m)" == x86_64 ]]

cd /opt/aurinara
exec 9>/run/lock/aurinara-demo-deployment.lock
flock -w 900 9
compose() {
  local release=$1
  shift
  docker compose --profile workers --env-file "$release" -f compose.yaml -f compose.workers.json "$@"
}
active=config/images.env
image_key="${product^^}_IMAGE"
current=$(awk -F= -v key="$image_key" '$1 == key { print $2 }' "$active")
[[ "$current" == "$prefix"* && "${current#"$prefix"}" =~ ^[0-9a-f]{64}$ ]]
services=("$product" "${workers[@]}")
check_images() {
  local release=$1 expected=$2
  compose "$release" config --format json | python3 -c '
import json, sys
config = json.load(sys.stdin)["services"]
if any(config[name]["image"] != sys.argv[1] for name in sys.argv[2:]):
    raise SystemExit("API or worker image does not match the release digest")
' "$expected" "${services[@]}"
}

# Check runs through the same document and target as a release without pulling,
# migrating, restarting containers, or changing the release state.
if [[ "$mode" == Check ]]; then
  [[ "$image" == "$current" ]]
  check_images "$active" "$image"
  for service in "${services[@]}"; do
    container=$(compose "$active" ps -q "$service")
    [[ -n "$container" && "$(docker inspect -f '{{.Config.Image}} {{.State.Running}}' "$container")" == "$image true" ]]
  done
  curl --fail --silent --show-error --max-time 10 --output /dev/null "$health"
  echo "$product release and live EC2 containers verified"
  exit 0
fi

candidate=$(mktemp config/images.XXXXXX)
docker_config=''
cleanup() {
  rm -f -- "$candidate"
  if [[ -n "$docker_config" ]]; then
    docker --config "$docker_config" logout "$registry" >/dev/null 2>&1 || true
    rm -f -- "$docker_config/config.json"
    rmdir -- "$docker_config" 2>/dev/null || true
  fi
}
trap cleanup EXIT
awk -F= -v key="$image_key" -v image="$image" '$1 == key { print key "=" image; next } {print}' "$active" > "$candidate"
check_images "$candidate" "$image"
docker_config=$(mktemp -d /run/aurinara-demo-ecr.XXXXXX)
export DOCKER_CONFIG="$docker_config"
aws ecr get-login-password --region us-east-1 | docker login --username AWS --password-stdin "$registry" >/dev/null 2>&1
compose "$candidate" pull --quiet "${services[@]}"
[[ "$(docker image inspect --format '{{.Os}}/{{.Architecture}}' "$image")" == linux/amd64 ]]

install -d -m 0700 "backups/deploy/$product"
backup=$(mktemp "backups/deploy/$product/$(date -u +%Y%m%dT%H%M%SZ)-XXXXXX.dump")
if ! docker exec aurinara-demo-postgres pg_dump -U postgres -Fc -d "$database" > "$backup" 2>"$backup.log"; then
  rm -f -- "$backup"
  echo "Local PostgreSQL backup failed for $product" >&2
  exit 1
fi
if ! compose "$candidate" run --rm --no-deps "$product" "${migration[@]}" >"$backup.log" 2>&1; then
  echo "Local PostgreSQL migration failed for $product. The current containers were left in service." >&2
  exit 1
fi
compose "$candidate" up --detach --wait --wait-timeout 180 "${services[@]}"
curl --fail --silent --show-error --max-time 10 --output /dev/null "$health"
mv -f -- "$candidate" "$active"
echo "$product is running the verified x86 image"
