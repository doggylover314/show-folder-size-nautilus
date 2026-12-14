#!/usr/bin/env bash
# Publish patched Dolphin builds as signed dnf repositories, one per Fedora
# release, for the "-dolphin" section of show-folder-size-nautilus.repo:
#
#     ./build-dolphin-repo.sh --key KEYID --from DIR --out site/rpm/dolphin
#
# DIR holds one directory per release, named fedora-<N>, each with the RPMs
# dolphin/build-dolphin.sh made for it.  Writes <OUT>/fedora-<N>/x86_64/.
# Signs every package and the metadata, the same way build-dnf-repo.sh does.
set -euo pipefail

KEY="" FROM="" OUT=""
while [[ $# -gt 0 ]]; do
    case "$1" in
        --key)  KEY="$2"; shift 2 ;;
        --from) FROM="$2"; shift 2 ;;
        --out)  OUT="$2"; shift 2 ;;
        *) echo "error: unknown argument: $1" >&2; exit 1 ;;
    esac
done
[[ -n "${KEY}" && -n "${FROM}" && -n "${OUT}" ]] || {
    echo "usage: $0 --key KEYID --from DIR --out DIR" >&2; exit 1; }

shopt -s nullglob
for release_dir in "${FROM}"/fedora-*/; do
    release="$(basename "${release_dir}")"
    rpms=("${release_dir}"*.rpm)
    [[ ${#rpms[@]} -gt 0 ]] || continue
    repo="${OUT}/${release}/x86_64"
    rm -rf "${repo}"
    mkdir -p "${repo}/packages"
    cp "${rpms[@]}" "${repo}/packages/"
    rpmsign --define "_gpg_name ${KEY}" --addsign "${repo}/packages/"*.rpm >/dev/null
    for rpm in "${repo}/packages/"*.rpm; do
        case "$(rpm -Kv "${rpm}" 2>/dev/null || true)" in
            *Signature*) ;;
            *) echo "error: $(basename "${rpm}") is unsigned after rpmsign." >&2; exit 1 ;;
        esac
    done
    createrepo_c --quiet "${repo}"
    gpg --batch --yes --default-key "${KEY}" --detach-sign --armor \
        -o "${repo}/repodata/repomd.xml.asc" "${repo}/repodata/repomd.xml"
    gpg --batch --verify "${repo}/repodata/repomd.xml.asc" \
        "${repo}/repodata/repomd.xml" 2>/dev/null || {
        echo "error: ${release} metadata signature does not verify." >&2; exit 1; }
    echo "  dolphin: ${release} ($(ls "${repo}/packages" | wc -l) packages)"
done
