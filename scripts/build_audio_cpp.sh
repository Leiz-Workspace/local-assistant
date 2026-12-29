#!/usr/bin/env bash
# Build the pinned audio.cpp CLI for LatentSync 1.6 lip sync (ADR-227 WP17, ADR-227 §WP17-build),
# or with --model-set ace_music for ACE Music V1 Flash songs (ADR-234) into
# ~/.cache/aevra/audio-cpp-music, or with --model-set voxcpm2 for the voices with feeling (ADR-244)
# into ~/.cache/aevra/audio-cpp-voice; everything below holds for all three, with that directory.
#
# Operator tool, never run by the app. It fetches exactly one commit of audio.cpp (Apache-2.0,
# the runtime the audio-cpp/LatentSync-1.6-GGUF model card points to) into
# ~/.cache/aevra/audio-cpp/src-<commit>, refuses any other HEAD or a dirty tree, configures and
# builds only the audiocpp_cli target with the LatentSync loader and the CUDA backend for one
# architecture, with the network unshared for the whole configure and build (bubblewrap) and the
# compiler at nice 10, then installs the binary and any shared libraries the build placed next to
# it into ~/.cache/aevra/audio-cpp/<commit>/bin and writes BUILD.json (schema 2: commit, backend,
# arch, build type, the exact configure flags, the toolchain versions, the shared libraries the
# binary needs from the host, and the size and SHA-256 of every installed file). The app's
# lip-sync backend (src/infrastructure/lipsync.py) runs only a build whose BUILD.json matches
# configs/lipsync-model-latentsync-1.6.json and whose files still match their hashes; nothing is
# downloaded at run time.
#
# The pinned commit is on audio.cpp main (2026-12-17). LatentSync sources and its model spec are
# unchanged there since #1388 (2026-11-24); the commits after it on main do not touch LatentSync.
# The GGUF (audio-cpp/LatentSync-1.6-GGUF @ 937b95aa) was produced by audio.cpp 545b212f, a
# pre-merge branch commit of #1001 that is not on main; its tensor names (face.scrfd.*,
# face.landmarks.*, face.mask, unet.*, vae.*, whisper.encoder.*) and the embedded
# detector_config/landmark_config sidecars are what the pinned loader reads.
#
# Reproducible flags: GCC 13 for C, C++ and as the CUDA host compiler (CUDA 12.4 does not accept
# GCC 15), Ninja, Release, portable x86-64-v3 CPU kernels (AVX2/FMA/F16C/BMI2, no -march=native),
# SASS for exactly one CUDA architecture, no NCCL, no cuDNN, no tests, no examples, no model
# manager, specs compiled in (deployment build).
#
# Usage: scripts/build_audio_cpp.sh [--model-set latentsync|ace_music|voxcpm2] [--jobs N] [--cuda-arch 89] [--dry-run]
# --jobs is 1 to 4 (host policy). An existing install directory is never overwritten: remove it
# first to rebuild. Every run reconfigures build-<commit> from scratch (cmake --fresh, cleared
# environment); to also drop the object files, remove both directories:
#   rm -rf ~/.cache/aevra/audio-cpp/<commit> ~/.cache/aevra/audio-cpp/build-<commit>
# Run under a memory cap when CORE is serving, e.g.
#   systemd-run --user --scope -p MemoryMax=6G -p MemorySwapMax=0 scripts/build_audio_cpp.sh --jobs 4
set -euo pipefail

REPOSITORY="https://github.com/0xShug0/audio.cpp"
COMMIT="cc4fc23255d8184e4d1ce1a4a20fe79a17cc8ae4"
MODEL_SET="latentsync"
TARGET="audiocpp_cli"
BUILD_TYPE="Release"
CC_BIN="/usr/bin/gcc-13"
CXX_BIN="/usr/bin/g++-13"
NVCC_BIN="/usr/bin/nvcc"
JOBS=4
CUDA_ARCH=89
DRY_RUN=0

while [ "$#" -gt 0 ]; do
    case "$1" in
        --model-set)
            MODEL_SET="${2-}"
            shift 2 || { echo "build_audio_cpp: --model-set needs a value" >&2; exit 2; }
            ;;
        --jobs)
            JOBS="${2-}"
            shift 2 || { echo "build_audio_cpp: --jobs needs a value" >&2; exit 2; }
            ;;
        --cuda-arch)
            CUDA_ARCH="${2-}"
            shift 2 || { echo "build_audio_cpp: --cuda-arch needs a value" >&2; exit 2; }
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

case "$MODEL_SET" in
    latentsync) ROOT="${HOME}/.cache/aevra/audio-cpp" ;;
    ace_music) ROOT="${HOME}/.cache/aevra/audio-cpp-music" ;;
    voxcpm2) ROOT="${HOME}/.cache/aevra/audio-cpp-voice" ;;
    *)
        echo "build_audio_cpp: --model-set must be latentsync, ace_music or voxcpm2" >&2
        exit 2
        ;;
esac
case "$JOBS" in
    1 | 2 | 3 | 4) ;;
    *)
        echo "build_audio_cpp: --jobs must be 1 to 4" >&2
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

SOURCE="${ROOT}/src-${COMMIT}"
BUILD="${ROOT}/build-${COMMIT}"
INSTALL="${ROOT}/${COMMIT}"

# Every cache entry that changes the binary, in a fixed order; BUILD.json records this list.
FLAGS=(
    -G Ninja
    "-DCMAKE_BUILD_TYPE=${BUILD_TYPE}"
    "-DCMAKE_C_COMPILER=${CC_BIN}"
    "-DCMAKE_CXX_COMPILER=${CXX_BIN}"
    "-DCMAKE_CUDA_COMPILER=${NVCC_BIN}"
    "-DCMAKE_CUDA_HOST_COMPILER=${CXX_BIN}"
    "-DCMAKE_CUDA_ARCHITECTURES=${CUDA_ARCH}-real"
    -DENGINE_ENABLE_CUDA=ON
    -DENGINE_ENABLE_CUDA_GRAPHS=ON
    -DENGINE_ENABLE_NATIVE_CPU=OFF
    -DGGML_AVX=ON
    -DGGML_AVX2=ON
    -DGGML_FMA=ON
    -DGGML_F16C=ON
    -DGGML_BMI2=ON
    -DGGML_AVX512=OFF
    -DGGML_CUDA_NCCL=OFF
    -DGGML_CUDA_CUDNN_CONV2D=OFF
    -DENGINE_ENABLE_OPENMP=ON
    -DAUDIOCPP_MODEL_SET=custom
    "-DAUDIOCPP_MODELS=${MODEL_SET}"
    -DAUDIOCPP_DEPLOYMENT_BUILD=ON
    -DAUDIOCPP_BUILD_NATIVE_MODEL_MANAGER=OFF
    -DAUDIOCPP_STATIC_ESPEAK=OFF
    -DAUDIOCPP_BUILD_C_API=OFF
    -DENGINE_BUILD_TESTS=OFF
    -DENGINE_BUILD_EXAMPLES=OFF
)
# --fresh drops any CMakeCache.txt a previous configure left in build-<commit> (stale entries,
# flags taken from another environment), so the cache holds exactly FLAGS; ninja still reuses an
# object file only when its recorded command line is unchanged, so a resumed build stays correct.
CONFIGURE=(cmake --fresh -S "${SOURCE}" -B "${BUILD}" "${FLAGS[@]}")
COMPILE=(nice -n 10 cmake --build "${BUILD}" --target "${TARGET}" --parallel "${JOBS}")
# No network and no GPU for configure and build: everything after the source fetch is offline, and
# a fresh minimal /dev hides the NVIDIA device nodes so CMake's CUDA probe never opens the GPU
# that CORE is using (the architecture is given explicitly, never detected). The environment is
# cleared, so CFLAGS, CXXFLAGS, CUDAFLAGS, LDFLAGS, CUDAHOSTCXX, CUDACXX or CMAKE_* from the
# operator's shell never reach CMake; only a fixed PATH, HOME and locale are set.
OFFLINE=(bwrap --dev-bind / / --dev /dev --unshare-net --die-with-parent --clearenv
    --setenv PATH /usr/bin:/bin --setenv HOME "${HOME}" --setenv LC_ALL C
    --setenv CUDA_VISIBLE_DEVICES "" --)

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

for tool in git cmake ninja bwrap python3 ldd readelf sha256sum nice "${CC_BIN}" "${CXX_BIN}" "${NVCC_BIN}"; do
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
# Shared libraries the build placed next to the binary (none for the default static ggml), copied
# as real files.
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
NEEDED="$(readelf -d "${STAGE}/bin/${TARGET}" | sed -n 's/.*(NEEDED).*\[\(.*\)\]/\1/p' | sort | tr '\n' ' ')"
TOOLCHAIN_CMAKE="$(cmake --version | head -n 1)"
TOOLCHAIN_NVCC="$("${NVCC_BIN}" --version | tail -n 1)"
TOOLCHAIN_CXX="$("${CXX_BIN}" --version | head -n 1)"

python3 -I - "${STAGE}" "${REPOSITORY}" "${COMMIT}" "${CUDA_ARCH}" "${MODEL_SET}" \
    "${BUILD_TYPE}" "${NEEDED}" "${TOOLCHAIN_CMAKE}" "${TOOLCHAIN_NVCC}" "${TOOLCHAIN_CXX}" \
    "${FLAGS[@]}" <<'PY'
import hashlib
import json
import os
import sys

stage, repository, commit, arch, model_set, build_type, needed = sys.argv[1:8]
cmake_version, nvcc_version, cxx_version = sys.argv[8:11]
flags = sys.argv[11:]
files = {}
for name in sorted(os.listdir(os.path.join(stage, "bin"))):
    path = os.path.join(stage, "bin", name)
    digest = hashlib.sha256()
    with open(path, "rb") as stream:
        for chunk in iter(lambda: stream.read(8 << 20), b""):
            digest.update(chunk)
    files[name] = {"bytes": os.path.getsize(path), "sha256": digest.hexdigest()}
receipt = {
    "schema": 2,
    "repository": repository,
    "commit": commit,
    "backend": "cuda",
    "cuda_architectures": arch,
    "model_set": model_set,
    "build_type": build_type,
    "configure": flags,
    "toolchain": {"cmake": cmake_version, "nvcc": nvcc_version, "cxx": cxx_version},
    "needed": needed.split(),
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
