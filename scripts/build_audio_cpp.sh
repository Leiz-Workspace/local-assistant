#!/usr/bin/env bash
# Build the pinned audio.cpp CLI for LatentSync 1.6 lip sync (ADR-227 WP17).
#
# Operator tool, never run by the app. It fetches exactly one commit of audio.cpp (Apache-2.0)
# into ~/.cache/aevra/audio-cpp/src-<commit>, refuses any other HEAD, configures and builds only
# the audiocpp_cli target with the LatentSync loader and the CUDA backend for one architecture,
# with the network unshared for the whole configure and build (bubblewrap), then installs the
# binary and the shared libraries it needs into ~/.cache/aevra/audio-cpp/<commit>/bin and writes
# BUILD.json (commit, backend, arch, size and SHA-256 of every installed file). The app's lip-sync
# backend (src/infrastructure/lipsync.py) runs only a build whose BUILD.json matches
# configs/lipsync-model-latentsync-1.6.json and whose files still match their hashes; nothing is
# downloaded at run time.
#
# Usage: scripts/build_audio_cpp.sh [--jobs N] [--cuda-arch 89] [--dry-run]
# An existing install directory is never overwritten: remove it first to rebuild.
set -euo pipefail

REPOSITORY="https://github.com/0xShug0/audio.cpp"
COMMIT="cc4fc23255d8184e4d1ce1a4a20fe79a17cc8ae4"
MODEL_SET="latentsync"
TARGET="audiocpp_cli"
JOBS=4
CUDA_ARCH=89
DRY_RUN=0

while [ "$#" -gt 0 ]; do
    case "$1" in
        --jobs)
            JOBS="$2"
            shift 2
            ;;
        --cuda-arch)
            CUDA_ARCH="$2"
            shift 2
            ;;
        --dry-run)
            DRY_RUN=1
            shift
            ;;
        *)
            echo "build_audio_cpp: unknown argument" >&2
            exit 2
            ;;
    esac
done

case "$JOBS" in
    '' | *[!0-9]*)
        echo "build_audio_cpp: --jobs must be a number" >&2
        exit 2
        ;;
esac
case "$CUDA_ARCH" in
    [0-9][0-9] | [0-9][0-9][0-9]) ;;
    *)
        echo "build_audio_cpp: --cuda-arch must be two or three digits" >&2
        exit 2
        ;;
esac

ROOT="${HOME}/.cache/aevra/audio-cpp"
SOURCE="${ROOT}/src-${COMMIT}"
BUILD="${ROOT}/build-${COMMIT}"
INSTALL="${ROOT}/${COMMIT}"

CONFIGURE=(
    cmake -S "${SOURCE}" -B "${BUILD}"
    -DCMAKE_BUILD_TYPE=Release
    -DENGINE_ENABLE_CUDA=ON
    "-DCMAKE_CUDA_ARCHITECTURES=${CUDA_ARCH}"
    -DAUDIOCPP_MODEL_SET=custom
    "-DAUDIOCPP_MODELS=${MODEL_SET}"
    -DAUDIOCPP_DEPLOYMENT_BUILD=ON
    -DAUDIOCPP_BUILD_NATIVE_MODEL_MANAGER=OFF
    -DENGINE_BUILD_TESTS=OFF
    -DENGINE_BUILD_EXAMPLES=OFF
    -DFETCHCONTENT_FULLY_DISCONNECTED=ON
)
COMPILE=(cmake --build "${BUILD}" --target "${TARGET}" --parallel "${JOBS}")
# No network for configure and build: everything after the source fetch is offline.
OFFLINE=(bwrap --dev-bind / / --unshare-net --die-with-parent --)

if [ "${DRY_RUN}" = 1 ]; then
    printf 'repository %s\ncommit %s\nsource %s\nbuild %s\ninstall %s\n' \
        "${REPOSITORY}" "${COMMIT}" "${SOURCE}" "${BUILD}" "${INSTALL}"
    printf 'configure:'
    printf ' %q' "${OFFLINE[@]}" "${CONFIGURE[@]}"
    printf '\ncompile:'
    printf ' %q' "${OFFLINE[@]}" "${COMPILE[@]}"
    printf '\n'
    exit 0
fi

for tool in git cmake bwrap python3 ldd sha256sum; do
    if ! command -v "${tool}" >/dev/null 2>&1; then
        echo "build_audio_cpp: missing tool ${tool}" >&2
        exit 3
    fi
done
if [ -e "${INSTALL}" ]; then
    echo "build_audio_cpp: ${INSTALL} exists; remove it to rebuild" >&2
    exit 4
fi

umask 022
mkdir -p "${ROOT}"
chmod 0700 "${HOME}/.cache/aevra" 2>/dev/null || true

if [ ! -d "${SOURCE}/.git" ]; then
    git init --quiet "${SOURCE}"
    git -C "${SOURCE}" fetch --quiet --depth 1 --no-tags "${REPOSITORY}" "${COMMIT}"
    git -C "${SOURCE}" -c advice.detachedHead=false checkout --quiet --detach FETCH_HEAD
fi
HEAD="$(git -C "${SOURCE}" rev-parse HEAD)"
if [ "${HEAD}" != "${COMMIT}" ]; then
    echo "build_audio_cpp: source HEAD ${HEAD} is not the pinned commit" >&2
    exit 5
fi
if [ -n "$(git -C "${SOURCE}" status --porcelain --untracked-files=no)" ]; then
    echo "build_audio_cpp: source tree has local changes" >&2
    exit 5
fi

"${OFFLINE[@]}" "${CONFIGURE[@]}"
"${OFFLINE[@]}" "${COMPILE[@]}"

STAGE="$(mktemp -d "${ROOT}/install-${COMMIT}.XXXXXX")"
trap 'rm -rf "${STAGE}"' EXIT
mkdir -p "${STAGE}/bin"
install -m 0755 "${BUILD}/bin/${TARGET}" "${STAGE}/bin/${TARGET}"
# Shared libraries the build placed next to the binary (ggml backends), copied as real files.
find "${BUILD}/bin" -maxdepth 1 -name 'lib*.so*' -print0 |
    while IFS= read -r -d '' library; do
        install -m 0644 "$(readlink -f "${library}")" "${STAGE}/bin/$(basename "${library}")"
    done
MISSING="$(LD_LIBRARY_PATH="${STAGE}/bin" ldd "${STAGE}/bin/${TARGET}" | grep 'not found' || true)"
if [ -n "${MISSING}" ]; then
    echo "build_audio_cpp: unresolved shared libraries:" >&2
    echo "${MISSING}" >&2
    exit 6
fi

python3 -I - "${STAGE}" "${REPOSITORY}" "${COMMIT}" "${CUDA_ARCH}" "${MODEL_SET}" <<'PY'
import hashlib
import json
import os
import sys

stage, repository, commit, arch, model_set = sys.argv[1:6]
files = {}
for name in sorted(os.listdir(os.path.join(stage, "bin"))):
    path = os.path.join(stage, "bin", name)
    digest = hashlib.sha256()
    with open(path, "rb") as stream:
        for chunk in iter(lambda: stream.read(8 << 20), b""):
            digest.update(chunk)
    files[name] = {"bytes": os.path.getsize(path), "sha256": digest.hexdigest()}
receipt = {
    "schema": 1,
    "repository": repository,
    "commit": commit,
    "backend": "cuda",
    "cuda_architectures": arch,
    "model_set": model_set,
    "files": files,
}
with open(os.path.join(stage, "BUILD.json"), "x", encoding="utf-8") as stream:
    json.dump(receipt, stream, indent=2, sort_keys=True)
    stream.write("\n")
print(json.dumps({"ok": True, "commit": commit, "files": len(files)}))
PY

chmod -R go-w "${STAGE}"
chmod 0755 "${STAGE}" "${STAGE}/bin"
mv -T "${STAGE}" "${INSTALL}"
trap - EXIT
echo "build_audio_cpp: installed ${INSTALL}"
