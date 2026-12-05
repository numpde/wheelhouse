#!/usr/bin/env bash
# Publish the tested bundle from a frozen commit; failed drafts stay inspectable.
set -euo pipefail
[[ $# == 4 ]] || { printf '%s\n' 'Usage: publish.sh ROOT CAPTURED_SOURCE ARTIFACTS REVISION' >&2; exit 2; }
checkout=$1
source_tree=$2
artifacts=$3
commit=$4
cd -- "$checkout"

fail() { printf '%s\n' "$*" >&2; exit 1; }
checkout_status=$(git status --porcelain=v1 --untracked-files=all --ignore-submodules=none)
[[ -z $checkout_status ]] || fail 'Commit pending changes before publishing.'
command -v gh >/dev/null || fail 'Install and authenticate the GitHub CLI before publishing.'
[[ $(git rev-parse HEAD) == "$commit" ]] || fail 'The checkout moved after qualification source capture.'
repository=numpde/wheelhouse
origin=$(git remote get-url --push origin)
case "$origin" in
    git@github.com:numpde/wheelhouse.git|https://github.com/numpde/wheelhouse.git) ;;
    *) fail 'Origin must identify numpde/wheelhouse before publishing.' ;;
esac
shopt -s nullglob
notes=(notes/*_release_v*.md)
[[ ${#notes[@]} -gt 0 ]] || fail 'Write notes/NNN_release_vX.Y.Z.md before committing.'
declare -A release_notes=()
for note in "${notes[@]}"; do
    [[ $note =~ ^notes/[0-9]+_release_(v(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)\.(0|[1-9][0-9]*))\.md$ ]] \
        || fail "Release note must use notes/NNN_release_vX.Y.Z.md: $note"
    version=${BASH_REMATCH[1]}
    [[ ! -v release_notes[$version] ]] || fail "More than one release note declares $version."
    release_notes[$version]=$note
done
# Numeric version order, independent of note numbering or modification time.
tag=$(printf '%s\n' "${!release_notes[@]}" | LC_ALL=C sort -V | tail -n 1)
note=${release_notes[$tag]}
git show-ref --verify --quiet "refs/tags/$tag" && fail "Tag $tag already exists locally; write a note for the next version."
remote_tags=$(git ls-remote --tags origin "refs/tags/$tag")
[[ -z $remote_tags ]] || fail "Tag $tag already exists remotely; published versions must not be replaced."

# Qualification and resource retirement belong to maintain.sh's shared operation.
# These are the exact retained bytes from its captured source and offline build.
(cd "$artifacts" && sha256sum --check SHA256SUMS)
[[ $(git show "$commit:$note") == "$(cat "$source_tree/$note")" ]] \
    || fail 'Captured release note differs from the selected commit.'

# Push only the named tag. A pre-existing or conflicting tag fails without force.
git tag -a "$tag" "$commit" -m "Release $tag"
git push origin "refs/tags/$tag"
gh release create "$tag" --repo "$repository" --verify-tag --draft \
    --title "Wheelhouse $tag" --notes-file "$source_tree/$note" \
    "$artifacts/wheelhouse.pyz" "$artifacts/SHA256SUMS"
gh release download "$tag" --repo "$repository" --dir "$artifacts/downloaded"
for name in wheelhouse.pyz SHA256SUMS; do
    cmp -- "$artifacts/$name" "$artifacts/downloaded/$name" \
        || fail "Uploaded $name differs from the tested file; draft remains unpublished."
done
gh release edit "$tag" --repo "$repository" --draft=false
printf 'Published https://github.com/%s/releases/tag/%s\n' "$repository" "$tag"
