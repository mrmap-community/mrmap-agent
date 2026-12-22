#!/bin/bash
set -euo pipefail
root=$1
image=$2
dir=$(dirname "$0")
mkdir -p "$root/refs" "$root/standards"
(cd "$root/mrmap"; sha256sum backend/.requirements/base.txt frontend/package-lock.json)
sha256sum .github/workflows/grounded-docs-eval.yml "$dir"/{snapshot.sh,packages.txt,tools.txt,standards.txt,hardened.json,license_policy.py}
printf '%s\n' "$image"
while IFS='|' read -r name kind package repo rest; do
  if [[ "$kind" == backend ]]; then
    version=$(awk -F '==' -v p="$package" '$1 == p {print $2}' "$root/mrmap/backend/.requirements/base.txt")
  else
    version=$(jq -er --arg key "node_modules/$package" '.packages[$key].version' "$root/mrmap/frontend/package-lock.json")
  fi
  test -n "$version"
  if [[ "$package" == drf-spectacular-jsonapi ]]; then
    curl -fsSL --retry 2 "https://pypi.org/pypi/$package/$version/json" |
      jq -er 'first(.urls[] | select(.packagetype == "sdist")).digests.sha256' > "$root/refs/$name"
  else
    refs=$(git ls-remote --tags "https://github.com/$repo.git" "refs/tags/$version" "refs/tags/$version^{}" "refs/tags/v$version" "refs/tags/v$version^{}" "refs/tags/$package@$version" "refs/tags/$package@$version^{}")
    for tag in "$version" "v$version" "$package@$version"; do
      commit=$(awk -v ref="refs/tags/$tag" '$2 == ref {plain=$1} $2 == ref "^{}" {peeled=$1} END {print peeled ? peeled : plain}' <<< "$refs")
      if [[ -n "$commit" ]]; then break; fi
    done
    [[ "$commit" =~ ^[a-f0-9]{40}$ ]]
    printf '%s %s\n' "$tag" "$commit" > "$root/refs/$name"
  fi
  printf '%s %s %s\n' "$name" "$version" "$(cat "$root/refs/$name")"
done < <(cat <<'PRIMARY'
django|backend|Django|django/django
drf|backend|djangorestframework|encode/django-rest-framework
drf-jsonapi|backend|djangorestframework-jsonapi|django-json-api/django-rest-framework-json-api
mui|frontend|@mui/material|mui/material-ui
react-admin|frontend|react-admin|marmelab/react-admin
PRIMARY
cat "$dir/packages.txt")

# Tools and external documentation: ref and commit are pinned in the list itself,
# mirroring how standards.txt pins publisher URLs by content hash.
while IFS='|' read -r name repo ref commit version _path _rest; do
  [[ "$commit" =~ ^[a-f0-9]{40}$ ]]
  printf '%s %s\n' "$ref" "$commit" > "$root/refs/$name"
  printf '%s %s %s\n' "$name" "$version" "$commit"
done < "$dir/tools.txt"
while IFS='|' read -r name version url rest; do
  dest="$name-$version"
  curl -fsSL --retry 2 --max-time 120 --proto '=https' --proto-redir '=https' "$url" -o "$root/standards/$dest"
  (cd "$root/standards"; sha256sum "$dest")
done < "$dir/standards.txt"
