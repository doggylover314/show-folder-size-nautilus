#!/usr/bin/env bash
# Run every test in this directory. Exits non-zero if any of them fail.
#
# Tests that need downloaded fixtures skip themselves with a message rather
# than failing, so this is safe to run on a clean clone with no network.
# For the full set, run tests/fetch-abi-fixtures.sh first.
set -uo pipefail

HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
ROOT="$(dirname "${HERE}")"

status=0

run() {
    echo "=============================================================="
    echo "  $1"
    echo "=============================================================="
    shift
    if "$@"; then
        echo
    else
        echo "  ^^ FAILED"
        echo
        status=1
    fi
}

run "compile: every python file parses" \
    python3 -m py_compile \
        "${ROOT}/show_folder_size.py" \
        "${ROOT}/show-folder-size-index" \
        "${ROOT}/show-folder-size-setup"

run "sort key: numeric ordering, and that it draws as nothing" \
    python3 "${HERE}/test_sort_key.py"

run "live updates: a change on disk reaches the cell" \
    python3 "${HERE}/test_live_updates.py"

run "delivery: every result reaches its cell, once" \
    python3 "${HERE}/test_delivery.py"

run "watches: the right folders, and how soon a change is measured" \
    python3 "${HERE}/test_watches.py"

run "grid view: nothing happens, and every size comes back in a list" \
    python3 "${HERE}/test_grid_view.py"

run "cache files: the same bytes as ever, and a sort key to match" \
    python3 "${HERE}/test_cache_files.py"

run "index: the same sizes whatever order the disk is read in" \
    python3 "${HERE}/test_index.py"

run "marks and files: totals that are too low, and the sizes of files" \
    python3 "${HERE}/test_marks_and_files.py"

run "folder watches: the limit is raised, in every way to install" \
    python3 "${HERE}/test_watch_limit.py"

run "login and packages: what is started, and for which systems" \
    python3 "${HERE}/test_packages.py"

run "tracker: the column with it, without it, and in between" \
    python3 "${HERE}/test_tracker_column.py"

run "ABI selection (no network needed)" \
    python3 "${HERE}/test_abi_selection.py"

run "ABI registration against real Nautilus libraries" \
    python3 "${HERE}/test_abi_live.py"

echo "=============================================================="
if [[ ${status} -eq 0 ]]; then
    echo "  all tests passed"
else
    echo "  SOMETHING FAILED -- see above"
fi
echo "=============================================================="
exit ${status}
