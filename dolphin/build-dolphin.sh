#!/usr/bin/env bash
# Build Fedora's own Dolphin with show-folder-size.patch applied.
#
# Run inside a Fedora container of the release to build for, as root:
#
#     dolphin/build-dolphin.sh OUT_DIR
#
# Takes the Dolphin source package Fedora ships for this release right now,
# adds the patch and three lines to its spec, and builds it.  The result is
# Fedora's Dolphin, same version, with a release of <fedora's>.sfs<N>, so it
# sorts above the build it replaces and below Fedora's next one.  When Fedora
# updates Dolphin before this is rebuilt, Fedora's newer build simply wins
# and the system runs stock Dolphin until the next build: never broken, only
# temporarily unpatched.
#
# Writes dolphin, dolphin-libs and dolphin-devel RPMs to OUT_DIR, and prints
# the Dolphin version it built.  Fails, building nothing, if the patch does
# not apply to this Dolphin version.
set -euo pipefail

HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
OUT="${1:?usage: build-dolphin.sh OUT_DIR}"
mkdir -p "${OUT}"
OUT="$(cd "${OUT}" && pwd)"

# Bump when the patch changes, so a rebuild of the same Dolphin version
# still sorts above the previous one.
PATCH_REVISION="$(cat "${HERE}/PATCH_REVISION")"

DNF=(dnf -y --setopt=install_weak_deps=False)
"${DNF[@]}" install rpm-build rpmdevtools 'dnf5-command(builddep)' >/dev/null 2>&1 \
    || "${DNF[@]}" install rpm-build rpmdevtools dnf-plugins-core >/dev/null

WORK="$(mktemp -d)"
trap 'rm -rf "${WORK}"' EXIT
cd "${WORK}"
dnf download --source dolphin >/dev/null
SRPM="$(ls dolphin-*.src.rpm)"
echo "source: ${SRPM}" >&2

TOP="${WORK}/rpmbuild"
mkdir -p "${TOP}"/{SOURCES,SPECS}
(cd "${TOP}/SOURCES" && rpm2cpio "${WORK}/${SRPM}" | cpio -id --quiet)
mv "${TOP}/SOURCES/dolphin.spec" "${TOP}/SPECS/"
cp "${HERE}/show-folder-size.patch" "${TOP}/SOURCES/"

python3 - "${TOP}/SPECS/dolphin.spec" "${PATCH_REVISION}" <<'PYEOF'
import re, sys
path, revision = sys.argv[1], sys.argv[2]
spec = open(path).read()

def once(pattern, replacement):
    global spec
    spec, n = re.subn(pattern, replacement, spec, count=1, flags=re.M)
    if n != 1:
        sys.exit("spec layout changed, cannot find: %s" % pattern)

# <fedora's release>.sfsN: above the build it replaces, below Fedora's next.
once(r"^(Release:\s*\S+)$", r"\g<1>.sfs" + revision)
once(r"^(Source0:.*)$", r"\g<1>\n\n# show-folder-size: several counting threads, no depth limit,\n"
                         r"# sizes kept across sessions.\nPatch100:       show-folder-size.patch")
# Never replace Dolphin on a GNOME desktop.
once(r"^(%description\s*)$", "Conflicts:      gnome-shell\nProvides:       dolphin-show-folder-size = %{version}-%{release}\n\n\\g<1>")
once(r"^(%package\s+libs\nSummary:.*)$", "\\g<1>\nConflicts:      gnome-shell")
# Fedora runs the tests with "|| :", so they cannot fail a build; under a
# container they only add time.
spec = re.sub(r"^%global tests 1$", "%global tests 0", spec, flags=re.M)
# %autosetup -p1 applies every PatchN, ours included; check that is still so.
if not re.search(r"^%autosetup.*-p1", spec, flags=re.M):
    sys.exit("spec no longer uses %autosetup -p1; the patch would not be applied")
open(path, "w").write(spec)
PYEOF

"${DNF[@]}" builddep "${TOP}/SPECS/dolphin.spec" >/dev/null

rpmbuild --define "_topdir ${TOP}" -bb "${TOP}/SPECS/dolphin.spec" >&2

find "${TOP}/RPMS" -name 'dolphin-*.rpm' ! -name '*debug*' -exec cp {} "${OUT}/" \;
ls "${OUT}" >&2
rpm -qp --qf '%{VERSION}-%{RELEASE}\n' "${OUT}"/dolphin-libs-*.rpm | head -1
