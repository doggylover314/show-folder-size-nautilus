#!/usr/bin/env bash
# Build a .deb for show-folder-size-nautilus.
#
# Needs dpkg-deb (dpkg-dev), which Debian/Ubuntu already have, and a C compiler
# for the tracker (gcc and libc6-dev).
# Produces ./dist/show-folder-size-nautilus_<version>_<arch>.deb
#
#   ./build-deb.sh          for this computer's kind of processor
#   ./build-deb.sh arm64    for another one: amd64, arm64 or i386, with Debian's
#                           cross compiler (gcc-aarch64-linux-gnu and so on)
#   ./build-deb.sh all      for any, without the tracker: folders are then
#                           measured, and only what is on screen is watched
#
# Everything that is not dpkg-specific lives in data/ and is shared with
# build-rpm.sh: the .desktop entries, the icon, the AppStream metainfo and the
# gschema override. debian/ holds only what dpkg itself consumes -- the
# debconf templates and the maintainer scripts. Two copies of a .desktop file
# is two copies to forget to update.
#
# The package installs the extension to /usr/share/nautilus-python/extensions/,
# two commands and the tracker to /usr/bin, and desktop integration: a .desktop
# entry, an icon, AppStream metainfo, a gschema override that makes the column
# visible by default, and an /etc/xdg/autostart entry that starts the tracker.
#
# Its maintainer scripts write /etc/show-folder-size-nautilus.conf, rebuild
# three system caches (gschema, desktop, icon) and apply the higher limit for
# folder watches from /usr/lib/sysctl.d. They touch nothing in anyone's
# home directory and do not restart nautilus for you -- you do that yourself
# with `nautilus -q`.
set -euo pipefail

HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
SRC="${HERE}/show_folder_size.py"
PKG="show-folder-size-nautilus"
ARCH="${1:-$(dpkg --print-architecture 2>/dev/null || echo all)}"
MAINTAINER="doggylover314 <doggylover314@users.noreply.github.com>"
HOMEPAGE="https://github.com/doggylover314/show-folder-size-nautilus"

command -v dpkg-deb >/dev/null 2>&1 || {
    echo "error: dpkg-deb not found. Install it with: sudo apt install dpkg-dev" >&2
    exit 1
}
[[ -f "${SRC}" ]] || { echo "error: ${SRC} not found" >&2; exit 1; }

# Single source of truth for the version: __version__ in the extension.
VERSION="$(sed -n 's/^__version__ = "\(.*\)"$/\1/p' "${SRC}")"
[[ -n "${VERSION}" ]] || { echo "error: could not read __version__ from ${SRC}" >&2; exit 1; }

# Which compiler makes programs for this kind of processor.
NATIVE="$(dpkg --print-architecture)"
case "${ARCH}" in
    all)           COMPILER="" ;;
    "${NATIVE}")   COMPILER="${CC:-cc}" ;;
    amd64)         COMPILER="x86_64-linux-gnu-gcc" ;;
    arm64)         COMPILER="aarch64-linux-gnu-gcc" ;;
    i386)          COMPILER="i686-linux-gnu-gcc" ;;
    *) echo "error: do not know how to build for ${ARCH}; try all" >&2; exit 1 ;;
esac
if [[ -n "${COMPILER}" ]] && ! command -v ${COMPILER%% *} >/dev/null 2>&1; then
    echo "error: ${COMPILER} not found, which compiles the tracker for ${ARCH}." >&2
    echo "       Install it, or leave the tracker out: ./build-deb.sh all" >&2
    exit 1
fi

BUILD="${HERE}/build/${PKG}_${VERSION}_${ARCH}"
OUT="${HERE}/dist"

echo "Building ${PKG} ${VERSION} for ${ARCH}"
rm -rf "${BUILD}"
APPID="io.github.doggylover314.ShowFolderSizeSetup"
# Must match AUTOSTART_DESKTOP_NAME in show_folder_size.py: the setup app
# overrides this exact filename in ~/.config/autostart to switch the login
# indexer off, and an override under any other name does nothing at all.
AUTOSTART_ID="io.github.doggylover314.ShowFolderSizeIndex"

# The AppStream metainfo carries its own version list, and GNOME Software
# shows the newest entry in it rather than the dpkg version. Nothing links the
# two, so they drift silently: 0.6.0 sat in the metainfo through several
# releases and the only symptom was the wrong version in the software centre.
# Refuse to build rather than ship that.
META="${HERE}/data/${APPID}.metainfo.xml"
META_VERSION="$(sed -n 's/.*<release version="\([^"]*\)".*/\1/p' "${META}" | head -n 1)"
if [[ "${META_VERSION}" != "${VERSION}" ]]; then
    echo "error: version drift. show_folder_size.py says ${VERSION}, but the" >&2
    echo "       newest <release> in ${META##*/} says ${META_VERSION}." >&2
    echo "       Add a <release version=\"${VERSION}\" date=\"...\"> entry." >&2
    exit 1
fi

mkdir -p "${BUILD}/DEBIAN" \
         "${BUILD}/usr/share/nautilus-python/extensions" \
         "${BUILD}/usr/bin" \
         "${BUILD}/usr/share/applications" \
         "${BUILD}/usr/share/metainfo" \
         "${BUILD}/usr/share/glib-2.0/schemas" \
         "${BUILD}/usr/share/icons/hicolor/scalable/apps" \
         "${BUILD}/etc/xdg/autostart" \
         "${BUILD}/usr/lib/sysctl.d" \
         "${BUILD}/usr/share/doc/${PKG}"

install -m 0644 "${SRC}" "${BUILD}/usr/share/nautilus-python/extensions/"
install -m 0755 "${HERE}/show-folder-size-index" "${BUILD}/usr/bin/show-folder-size-index"
install -m 0755 "${HERE}/show-folder-size-setup" "${BUILD}/usr/bin/show-folder-size-setup"
if [[ -n "${COMPILER}" ]]; then
    CC="${COMPILER}" "${HERE}/tracker/build.sh" \
        "${BUILD}/usr/bin/show-folder-size-tracker"
    chmod 0755 "${BUILD}/usr/bin/show-folder-size-tracker"
    install -m 0644 "${HERE}/tracker/README.md" \
            "${BUILD}/usr/share/doc/${PKG}/tracker.md"
fi
install -m 0644 "${HERE}/README.md"  "${BUILD}/usr/share/doc/${PKG}/"
install -m 0644 "${HERE}/INSTALL.md" "${BUILD}/usr/share/doc/${PKG}/"

# Desktop integration. The .desktop gives the setup app a menu entry; the
# metainfo is what makes GNOME Software render this as an application with an
# icon and a description instead of a bare package name when the .deb is
# opened by double-clicking it.
install -m 0644 "${HERE}/data/${APPID}.desktop" \
        "${BUILD}/usr/share/applications/"
install -m 0644 "${HERE}/data/${APPID}.metainfo.xml" \
        "${BUILD}/usr/share/metainfo/"
install -m 0644 "${HERE}/data/${APPID}.svg" \
        "${BUILD}/usr/share/icons/hicolor/scalable/apps/"

# Makes Total Size a visible column by default. postinst recompiles the
# schema cache, without which an override file has no effect at all.
install -m 0644 "${HERE}/data/90_${PKG}.gschema.override" \
        "${BUILD}/usr/share/glib-2.0/schemas/"

# The login entry, for every account on the machine. It starts the tracker, or
# the indexer in a package without one. /etc/xdg/autostart
# rather than /usr/share: the XDG autostart spec looks in $XDG_CONFIG_DIRS,
# which is /etc/xdg, and a per-user file of the same name in
# ~/.config/autostart replaces it -- which is how "Folder Size Setup" can
# switch it off for one account without root.
#
# NOT a conffile: it is under /etc but it is ours, users override it in their
# own directory rather than by editing it, and listing it would mean a dpkg
# prompt on every upgrade for a file nobody was supposed to edit.
install -m 0644 "${HERE}/data/${AUTOSTART_ID}.desktop" \
        "${BUILD}/etc/xdg/autostart/"

# Lets one user watch more folders. postinst applies it, and so does every boot.
install -m 0644 "${HERE}/data/31-${PKG}.conf" "${BUILD}/usr/lib/sysctl.d/"

# The repository this package updates itself from, and its signing key, when
# the build is handed a public key (REPO_KEY). Same reason as the .rpm: install
# the downloaded .deb once and `apt upgrade` keeps it current afterwards, with
# nothing added by hand. deb822 .sources rather than a one-line .list, because
# Signed-By scopes the key to this repository alone instead of trusting it
# for everything apt installs.
REPO_URL="${REPO_URL:-https://doggylover314.github.io/show-folder-size-nautilus}"
SOURCES="/etc/apt/sources.list.d/${PKG}.sources"
KEYRING="/usr/share/keyrings/${PKG}.gpg"
if [[ -n "${REPO_KEY:-}" ]]; then
    [[ -s "${REPO_KEY}" ]] || { echo "error: REPO_KEY=${REPO_KEY} is empty or missing" >&2; exit 1; }
    command -v gpg >/dev/null 2>&1 || { echo "error: REPO_KEY needs gpg to dearmour it" >&2; exit 1; }
    install -d "${BUILD}/usr/share/keyrings" "${BUILD}/etc/apt/sources.list.d"
    # Binary, not armoured: every apt that understands Signed-By reads this.
    gpg --dearmor < "${REPO_KEY}" > "${BUILD}${KEYRING}"
    chmod 0644 "${BUILD}${KEYRING}"
    cat > "${BUILD}${SOURCES}" <<EOF
Types: deb
URIs: ${REPO_URL}
Suites: stable
Components: main
Signed-By: ${KEYRING}
EOF
    chmod 0644 "${BUILD}${SOURCES}"
    # A conffile, so someone who sets "Enabled: no" keeps that across upgrades.
    echo "${SOURCES}" > "${BUILD}/DEBIAN/conffiles"
    echo "including the self-update repository: ${REPO_URL}"
else
    echo "note: REPO_KEY not set, so this package will not update itself"
fi

# Debian wants the licence as `copyright`.
install -m 0644 "${HERE}/LICENSE" "${BUILD}/usr/share/doc/${PKG}/copyright"

gzip -9cn "${HERE}/CHANGELOG.md" > "${BUILD}/usr/share/doc/${PKG}/changelog.gz"
chmod 0644 "${BUILD}/usr/share/doc/${PKG}/changelog.gz"

# "python3-nautilus | dolphin": on a KDE system Dolphin is already there, so
# apt is satisfied and installs nothing from GNOME. It never names nautilus
# itself. The patched Dolphin is Fedora-only for now; a .deb on KDE just
# leaves Dolphin as it is.
#
# The GTK4 and libadwaita typelibs moved from Depends to Recommends, and the
# nautilus (>= 43) floor is gone. Only the setup window needs GTK4; the
# extension and the indexer do not, and the extension picks whichever
# libnautilus-extension ABI is installed (3.0, 4.0 and 4.1 all work -- see the
# ABI block in show_folder_size.py). A hard dependency on either typelib, or a
# version floor, meant the package refused to install on desktops where the
# column would have worked fine, which is the opposite of the intent.
# show-folder-size-setup exits with a message naming the missing packages
# rather than a typelib traceback.
#
# libc6 is a recommendation for the same reason: only the tracker needs that
# version. On an older system show-folder-size-index sees that and indexes at
# login instead, as it did before there was a tracker.
#
# Conflicts/Replaces/Provides on nautilus-total-size, the name this package
# used up to 0.4.0. The rename in 0.5.0 also renamed every file it ships
# (total_size_column.py -> show_folder_size.py, total-size-index ->
# show-folder-size-index), so dpkg saw two unrelated packages with no
# overlapping paths and cheerfully installed both -- nautilus then loaded two
# extensions and drew TWO "Total Size" columns. Conflicts+Replaces is the
# standard renamed-package pair and makes apt remove the old one.
RECOMMENDS="gir1.2-gtk-4.0, gir1.2-adw-1"
[[ -z "${COMPILER}" ]] || RECOMMENDS="${RECOMMENDS}, libc6 (>= 2.34)"
cat > "${BUILD}/DEBIAN/control" <<EOF
Package: ${PKG}
Version: ${VERSION}
Section: gnome
Priority: optional
Architecture: ${ARCH}
Depends: python3 (>= 3.8), python3-nautilus | dolphin, python3-gi, debconf (>= 0.5) | debconf-2.0
Recommends: ${RECOMMENDS}
Conflicts: nautilus-total-size
Replaces: nautilus-total-size
Provides: nautilus-total-size
Maintainer: ${MAINTAINER}
Homepage: ${HOMEPAGE}
Description: Total Size column for GNOME Files showing recursive folder sizes
 Adds an optional "Total Size" column to the Nautilus list view that shows the
 recursive size of a folder's contents, the same number the Properties window
 reports, instead of the built-in item count.
 .
 A small program, show-folder-size-tracker, starts at login, reads the home
 folder and the local drives once, and then follows every change the system
 reports. Sizes are therefore there at once and stay right while files change.
 Folders it does not follow, such as those on other computers, are measured in
 the background with Gio.File.measure_disk_usage, so browsing never blocks.
 .
 There is no network access. Writes are limited to a cache of measured sizes,
 one marker file recording that the column was enabled, and that column setting
 itself; the extension's header comment lists each one and how to prevent it.
 .
 The column is enabled automatically the first time the extension loads, so
 after installing you only need to run "nautilus -q". Untick it in List View
 under the view menu, Visible Columns, if you would rather not have it.
 .
 The tracker runs at low priority and uses about 1 to 5 MB of memory. Each
 user can switch it off or choose which folders it follows.
 .
 "Folder Size Setup" (show-folder-size-setup) is a small window for that, for
 choosing where sizes are cached, and for indexing whole drives on the spot.
 The same indexing is available on the command line as show-folder-size-index.
EOF

# debconf asks where to keep the size cache and postinst records the answer in
# /etc/show-folder-size-nautilus.conf. This uses debconf rather than a bare `read`
# because package installs are frequently non-interactive (unattended-upgrades,
# images, CI) and a prompt on stdin would hang them forever. debconf handles
# preseeding and non-interactive frontends properly.
#
# No restart: killing a running file manager during a package install would be
# rude. The tracker belongs to a login session, so it is started by the next
# login and not from here.
for script in config postinst postrm; do
    install -m 0755 "${HERE}/debian/${script}" "${BUILD}/DEBIAN/${script}"
done
install -m 0644 "${HERE}/debian/templates" "${BUILD}/DEBIAN/templates"

dpkg-deb --root-owner-group --build "${BUILD}" >/dev/null

mkdir -p "${OUT}"
DEB="${OUT}/${PKG}_${VERSION}_${ARCH}.deb"
mv "${BUILD}.deb" "${DEB}"
rm -rf "${HERE}/build"

echo
echo "Built: ${DEB}"
echo
dpkg-deb --info "${DEB}" | sed 's/^/  /'
echo "  Contents:"
dpkg-deb --contents "${DEB}" | sed 's/^/    /'
echo
echo "Install with:  sudo apt install ${DEB}"
echo "Then run:      nautilus -q"
