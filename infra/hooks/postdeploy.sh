#!/usr/bin/env sh
# azd postdeploy hook (POSIX): run the db-init Container Apps Job (MI contained user +
# db/migrations + db/seed inside the VNet; SQL is private) and wait for it. See db_init.py.
# azd injects its environment values (outputs of infra/main.bicep) into this process.
set -eu

script_dir=$(CDPATH= cd -- "$(dirname -- "$0")" && pwd)
repo_root=$(CDPATH= cd -- "$script_dir/../.." && pwd)
venv="$repo_root/.venv"
python="$venv/bin/python"

if [ ! -x "$python" ]; then
    echo "Creating $venv (Python 3.12) with pinned dependencies..."
    if command -v python3.12 >/dev/null 2>&1; then
        python3.12 -m venv "$venv"
    else
        echo "Python 3.12 is required (python3.12 on PATH)." >&2
        exit 1
    fi
    "$python" -m pip install --quiet --disable-pip-version-check -e "$repo_root"
fi

exec "$python" "$script_dir/db_init.py"
