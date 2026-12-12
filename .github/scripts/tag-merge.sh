#!/usr/bin/env bash
set -euo pipefail

target=$1
if [[ ! $target =~ ^[a-f0-9]{40}$ ]] || ! git merge-base --is-ancestor "$target" origin/main; then
    echo "Expected a commit on main" >&2
    exit 1
fi

# Check the pushed tip, not just whether some PR contains the commit.
case $2 in
    push)
        for attempt in 1 2 3; do
            merges=$(gh api --paginate "repos/$GITHUB_REPOSITORY/commits/$target/pulls" |
                jq -r '.[] | select(.merged_at != null and .base.ref == "main") | .merge_commit_sha')
            if grep -Fxq "$target" <<< "$merges"; then
                break
            fi
            if [[ $attempt == 3 ]]; then
                echo "No merged PR into main for $target. Skipping."
                exit 0
            fi
            sleep 3
        done
        ;;
    workflow_dispatch) ;; # Explicit bootstrap or recovery on main.
    *) echo "Unsupported tagging event" >&2; exit 1 ;;
esac

latest=$(git rev-parse --verify --quiet refs/tags/latest || true)
if [[ -n $latest && $latest != "$target" ]]; then
    if git merge-base --is-ancestor "$target" "$latest"; then
        echo "A newer merge has already been published."
        exit 0
    fi
    git merge-base --is-ancestor "$latest" "$target" || {
        echo "Refusing to move latest across divergent histories." >&2
        exit 1
    }
fi

# Ignore prereleases and unrelated tags. Sort numerically, including double-digit patches.
stable_versions() {
    git tag --list 'v*' "$@" |
        awk '/^v(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)$/' |
        sort -V | tail -n 1
}

refs=("$target:refs/tags/latest")
version=$(stable_versions --points-at "$target")
if [[ -z $version ]]; then
    previous=$(stable_versions)
    if [[ -z $previous ]]; then
        version=v0.1.0
    else
        version="${previous%.*}.$((${previous##*.} + 1))"
    fi
    refs+=("$target:refs/tags/$version")
elif [[ $latest == "$target" ]]; then
    echo "$version is already latest."
    exit 0
fi
# A concurrent tag change must fail the whole push. Never force a version tag.
git push --atomic --force-with-lease="refs/tags/latest:$latest" origin "${refs[@]}"
echo "Published $version at $target"
