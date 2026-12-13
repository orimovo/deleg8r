#!/bin/sh
set -eu

repo=orimovo/deleg8r
revision_url=${DELEG8R_REVISION_URL:-https://api.github.com/repos/$repo/git/ref/tags/latest}
archive_base=${DELEG8R_ARCHIVE_BASE:-https://codeload.github.com/$repo/tar.gz}

if ! command -v curl >/dev/null 2>&1; then
    echo '  deleg8r: curl is required to download updates.' >&2
    exit 1
fi

compatible_python() {
    "$1" -c 'import sys; sys.exit(sys.version_info < (3, 9))' >/dev/null 2>&1
}

python=${DELEG8R_PYTHON:-}
if [ -z "$python" ]; then
    for candidate in python3 python3.14 python3.13 python3.12 python3.11 python3.10 python3.9; do
        if compatible_python "$candidate"; then
            python=$candidate
            break
        fi
    done
fi
if [ -z "$python" ] || ! compatible_python "$python"; then
    echo '  deleg8r: Python 3.9 or newer is required.' >&2
    echo '  If Python is installed outside PATH, set DELEG8R_PYTHON to the full path when running sh.' >&2
    exit 1
fi

staging=$(mktemp -d "${TMPDIR:-/tmp}/deleg8r.XXXXXXXX")
trap 'rm -rf "$staging"' EXIT
trap 'exit 1' HUP TERM
trap 'exit 130' INT

echo '  Resolving the latest deleg8r revision...' >&2

curl -fsSL "$revision_url" -o "$staging/revision.json"
revision=$("$python" -c '
import json, re, sys
with open(sys.argv[1], encoding="utf-8") as response:
    data = json.load(response)
if not isinstance(data, dict):
    sys.exit("  deleg8r: invalid revision response")
if "ref" in data:
    target = data.get("object")
    if data["ref"] != "refs/tags/latest" or not isinstance(target, dict) or target.get("type") != "commit":
        sys.exit("  deleg8r: expected latest to point directly to a commit")
    revision = target.get("sha")
else:
    # Preserve commit responses from custom DELEG8R_REVISION_URL mirrors.
    revision = data.get("sha")
if not isinstance(revision, str) or not re.fullmatch(r"[0-9a-f]{40}", revision):
    sys.exit("  deleg8r: the source server returned an invalid revision")
print(revision)
' "$staging/revision.json")
# Fetch the pinned file checksums separately, before executing any archive code.
echo '  Downloading deleg8r and checking release files...' >&2
commit_base=${DELEG8R_COMMIT_BASE:-https://api.github.com/repos/$repo/git/commits}
curl -fsSL "$commit_base/$revision" -o "$staging/commit.json"
tree=$("$python" - "$staging/commit.json" "$revision" <<'PYCOMMIT'
import json, re, sys
with open(sys.argv[1], encoding="utf-8") as response:
    commit = json.load(response)
tree = commit["tree"]["sha"]
if commit["sha"] != sys.argv[2] or not re.fullmatch("[0-9a-f]{40}", tree):
    sys.exit("  deleg8r: inconsistent release metadata")
verification = commit["verification"]
if verification["verified"] is True:
    print("  GitHub verified the release commit signature.", file=sys.stderr)
elif verification["reason"] == "unsigned":
    print("  ! The release commit is unsigned.", file=sys.stderr)
else:
    sys.exit("  deleg8r: release commit signature verification failed")
print(tree)
PYCOMMIT
)
tree_base=${DELEG8R_TREE_BASE:-https://api.github.com/repos/$repo/git/trees}
curl -fsSL "$tree_base/$tree" -o "$staging/tree.json"
# The tag is display metadata only. Keep the pinned SHA if no version is available.
tags_url=${DELEG8R_TAGS_URL:-}
if [ -z "$tags_url" ] && [ -z "${DELEG8R_REVISION_URL:-}" ]; then
    tags_url="https://api.github.com/repos/$repo/tags?per_page=100"
fi
if [ -n "$tags_url" ]; then
    curl -fsSL --max-time 10 "$tags_url" -o "$staging/tags.json" || rm -f "$staging/tags.json"
fi
curl -fsSL "$archive_base/$revision" -o "$staging/source.tar.gz"

# Copy only regular release files from the archive. The archive's root name varies.
"$python" - "$staging" "$tree" <<'PY'
import hashlib
import json
import sys
import tarfile
from pathlib import Path, PurePosixPath

folder = Path(sys.argv[1])
names = {"delegate.py", "models.py", "models.json", "store.py", "installer.py", "install.sh", "README.md", "progress.py", "plans.html", "clikit.py", "logos.json"}
tree = json.loads((folder / "tree.json").read_bytes())
if tree.get("sha") != sys.argv[2] or tree.get("truncated"):
    sys.exit("  deleg8r: incomplete or inconsistent release tree")
checksums = {entry["path"]: entry["sha"] for entry in tree["tree"] if entry["type"] == "blob"}
seen = set()
with tarfile.open(folder / "source.tar.gz", "r:gz") as archive:
    for member in archive:
        path = PurePosixPath(member.name)
        if path.is_absolute() or len(path.parts) != 2 or path.name not in names:
            continue
        if not member.isfile() or path.name in seen:
            sys.exit("  deleg8r: invalid release archive entry")
        with archive.extractfile(member) as source, (folder / path.name).open("wb") as target:
            data = source.read()
            digest = hashlib.sha1(f"blob {len(data)}\0".encode() + data).hexdigest()
            if digest != checksums.get(path.name):
                sys.exit(f"  deleg8r: checksum mismatch for {path.name}")
            target.write(data)
        seen.add(path.name)
if seen != names:
    sys.exit("  deleg8r: release archive is missing required files")
print("  Verified Git blob checksums for all release files.", file=sys.stderr)
PY

"$python" "$staging/installer.py" _install --source "$staging" --revision "$revision" "$@"
