#!/usr/bin/env bash
set -euo pipefail
umask 077

source_dir=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)
cd /opt/aurinara
exec 9>/run/lock/aurinara-demo-deployment.lock
flock -w 30 9

bash -n "$source_dir/deploy-image.sh"
python3 -c 'import ast, sys; ast.parse(open(sys.argv[1]).read())' "$source_dir/configure-apps.py"
python3 - <<'PY'
import json
from pathlib import Path

manifest = json.loads(Path("config/app-release.json").read_text())
release = Path("compose.workers.json")
workers = json.loads(release.read_text())
expected = {
    service: product.upper() + "_IMAGE"
    for product, definitions in manifest.items()
    for service in definitions["workloads"]
    if service != "api"
}
if set(workers["services"]) != set(expected):
    raise SystemExit("Installed worker set does not match the release manifest")
for service, variable in expected.items():
    workers["services"][service]["image"] = "${" + variable + ":?Set the digest-pinned x86 image}"
staged = release.with_suffix(".new")
staged.write_text(json.dumps(workers, indent=2) + "\n")
staged.replace(release)
PY

install -m 0755 "$source_dir/deploy-image.sh" deploy-image.sh.new
mv -f deploy-image.sh.new deploy-image.sh
install -m 0700 "$source_dir/configure-apps.py" configure-apps.py.new
mv -f configure-apps.py.new configure-apps.py
