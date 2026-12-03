#!/usr/bin/env bash
# Audit the Aevra stack image (ADR-201 S6): required tools at their absolute paths and ldd over the five venvs.
#
# Usage:
#   audit_stack_image.sh --tools-only                 # image build step: OS layer only
#   audit_stack_image.sh [--root DIR] [--venv DIR]... [--skip-tools] [--require-driver] [--sandbox]
#
# Without --venv the five venvs are ROOT/.venv and the four voice roots' venvs. Run it inside the
# image with those paths mounted read-only at their identical host paths, for example:
#   docker run --rm --network none --read-only -v "$ROOT:$ROOT:ro" IMAGE \
#     /usr/local/bin/aevra-audit-stack-image --root "$ROOT"
# Output is one "stack_image_audit key=value" line per finding plus a summary; no file contents.
# Exit codes: 0 pass, 1 fail, 2 usage, 130/143 interrupted.

set -uo pipefail

readonly PYTHON_VERSION="3.12.3"
readonly UV_VERSION="0.9.13"
readonly TOOL_TIMEOUT=10
readonly LDD_TIMEOUT="${AEVRA_AUDIT_LDD_TIMEOUT:-30}"
readonly VOICE_VENVS=(
    "data/backups/d68-asr-evaluation/venv"
    "data/backups/d69-vad-evaluation/venv"
    "data/backups/d74-cuda-asr-sdk-first/venv"
    "data/backups/d74-vi-approved-campaign-20261103/venv"
)
readonly TTS_VENV="data/backups/d74-vi-approved-campaign-20261103/venv"
# Plugins that the runtime only dlopens for multi-node, RDMA or TBB features the voice lane never uses.
readonly OPTIONAL_PLUGINS=(
    "*/site-packages/nvidia/nvshmem/lib/nvshmem_bootstrap_*"
    "*/site-packages/nvidia/nvshmem/lib/nvshmem_transport_*"
    "*/site-packages/nvidia/cufile/lib/libcufile_rdma.so*"
    "*/site-packages/numba/np/ufunc/tbbpool.*"
)
# Driver libraries injected by the NVIDIA container toolkit at run time (gpus: all), absent at build.
readonly DRIVER_LIBRARIES=("libcuda.so.1" "libnvidia-ml.so.1" "libnvcuvid.so.1" "libnvidia-*.so*")

# Test-only overrides; any use is reported in the summary so a real audit is never confused with a test.
SYSROOT="${AEVRA_AUDIT_TEST_SYSROOT:-}"
LDD="${AEVRA_AUDIT_TEST_LDD:-/usr/bin/ldd}"
TEST_OVERRIDE=0
if [[ -n "${AEVRA_AUDIT_TEST_SYSROOT:-}" || -n "${AEVRA_AUDIT_TEST_LDD:-}" ]]; then
    TEST_OVERRIDE=1
fi

MODE="full"
ROOT="${AEVRA_ROOT:-}"
ROOT_GIVEN=0
REQUIRE_DRIVER=0
SANDBOX=0
EXPLICIT_VENVS=()

TOOLS_CHECKED=0
TOOLS_FAILED=0
VENVS=0
SHARED_OBJECTS=0
STATIC_OBJECTS=0
NOT_ELF=0
INTERNAL=0
OPTIONAL=0
DRIVER=0
MISSING=0
VENV_FAILED=0
ESPEAK_REFERENCES=0
CHILD=""
SCRATCH=""

usage() {
    echo "usage: audit_stack_image.sh [--tools-only|--skip-tools] [--root DIR] [--venv DIR]... [--require-driver] [--sandbox]" >&2
    exit 2
}

cleanup() {
    if [[ -n "$CHILD" ]]; then
        kill -TERM "$CHILD" 2>/dev/null
        wait "$CHILD" 2>/dev/null
        CHILD=""
    fi
    if [[ -n "$SCRATCH" ]]; then
        rm -f -- "$SCRATCH"
        SCRATCH=""
    fi
}

interrupted() {
    cleanup
    echo "stack_image_audit result=interrupted"
    exit "$1"
}

trap 'interrupted 130' INT
trap 'interrupted 143' TERM
trap cleanup EXIT

emit() {
    echo "stack_image_audit $*"
}

# Run one bounded command in the background so a signal interrupts the wait; output goes to SCRATCH.
bounded() {
    local limit="$1"
    shift
    timeout --kill-after=2 "$limit" "$@" >"$SCRATCH" 2>&1 &
    CHILD=$!
    wait "$CHILD"
    local status=$?
    CHILD=""
    return "$status"
}

check_tool() {
    local name="$1" expect="$2"
    shift 2
    local path="${SYSROOT}$1"
    shift
    TOOLS_CHECKED=$((TOOLS_CHECKED + 1))
    if [[ ! -f "$path" || ! -x "$path" ]]; then
        emit "check=$name status=fail detail=tool_missing"
        TOOLS_FAILED=$((TOOLS_FAILED + 1))
        return
    fi
    if ! bounded "$TOOL_TIMEOUT" "$path" "$@"; then
        emit "check=$name status=fail detail=tool_failed"
        TOOLS_FAILED=$((TOOLS_FAILED + 1))
        return
    fi
    if [[ -n "$expect" ]] && ! grep -Eq -- "$expect" "$SCRATCH"; then
        emit "check=$name status=fail detail=tool_version_mismatch"
        TOOLS_FAILED=$((TOOLS_FAILED + 1))
        return
    fi
    emit "check=$name status=ok"
}

audit_tools() {
    check_tool python3.12 "^Python ${PYTHON_VERSION//./\\.}\$" /usr/bin/python3.12 -V
    check_tool bwrap "^bubblewrap " /usr/bin/bwrap --version
    check_tool taskset "util-linux" /usr/bin/taskset --version
    check_tool prlimit "util-linux" /usr/bin/prlimit --version
    check_tool pdftoppm "pdftoppm version" /usr/bin/pdftoppm -v
    check_tool ffmpeg "^ffmpeg version" /usr/bin/ffmpeg -version
    check_tool ffprobe "^ffprobe version" /usr/bin/ffprobe -version
    check_tool tesseract "^tesseract " /usr/bin/tesseract --version
    check_tool tesseract_eng "^eng\$" /usr/bin/tesseract --list-langs
    check_tool git "^git version" /usr/bin/git --version
    check_tool tini "^tini version" /usr/bin/tini --version
    check_tool uv "^uv ${UV_VERSION//./\\.}( |\$)" /usr/local/bin/uv --version
    check_tool ldd "" /usr/bin/ldd --version
    # Ubuntu bwrap is not setuid; a setuid bwrap would fail under no-new-privileges and widen the boundary.
    TOOLS_CHECKED=$((TOOLS_CHECKED + 1))
    if [[ -u "${SYSROOT}/usr/bin/bwrap" ]]; then
        emit "check=bwrap_not_setuid status=fail detail=bwrap_setuid"
        TOOLS_FAILED=$((TOOLS_FAILED + 1))
    else
        emit "check=bwrap_not_setuid status=ok"
    fi
}

audit_sandbox() {
    TOOLS_CHECKED=$((TOOLS_CHECKED + 1))
    if bounded 20 "${SYSROOT}/usr/bin/bwrap" --unshare-all --die-with-parent --new-session \
        --cap-drop ALL --clearenv --ro-bind /usr /usr --symlink usr/bin /bin --symlink usr/lib /lib \
        --symlink usr/lib64 /lib64 --proc /proc --dev /dev --tmpfs /tmp /usr/bin/true; then
        emit "check=bwrap_sandbox status=ok"
    else
        emit "check=bwrap_sandbox status=fail detail=sandbox_failed"
        TOOLS_FAILED=$((TOOLS_FAILED + 1))
    fi
}

is_driver_library() {
    local soname="$1" pattern
    for pattern in "${DRIVER_LIBRARIES[@]}"; do
        # shellcheck disable=SC2053
        [[ "$soname" == $pattern ]] && return 0
    done
    return 1
}

is_optional_plugin() {
    local file="$1" pattern
    for pattern in "${OPTIONAL_PLUGINS[@]}"; do
        # shellcheck disable=SC2053
        [[ "$file" == $pattern ]] && return 0
    done
    return 1
}

venv_label() {
    local venv="$1"
    if [[ -n "$ROOT" && "$venv" == "$ROOT"/* ]]; then
        echo "${venv#"$ROOT"/}"
    else
        echo "$venv"
    fi
}

audit_venv() {
    local venv="$1" label
    label="$(venv_label "$venv")"
    VENVS=$((VENVS + 1))
    if [[ -L "$venv" || ! -d "$venv" ]]; then
        emit "venv=$label status=fail detail=venv_missing"
        VENV_FAILED=$((VENV_FAILED + 1))
        return
    fi
    if ! grep -qx "home = /usr/bin" "$venv/pyvenv.cfg" 2>/dev/null ||
        ! grep -qx "version_info = ${PYTHON_VERSION}" "$venv/pyvenv.cfg" 2>/dev/null; then
        emit "venv=$label status=fail detail=venv_interpreter_binding"
        VENV_FAILED=$((VENV_FAILED + 1))
        return
    fi
    if ! bounded "$TOOL_TIMEOUT" "$venv/bin/python" -I -S -c \
        'import sys; print("%d.%d.%d" % sys.version_info[:3])' ||
        [[ "$(<"$SCRATCH")" != "$PYTHON_VERSION" ]]; then
        emit "venv=$label status=fail detail=venv_interpreter_unusable"
        VENV_FAILED=$((VENV_FAILED + 1))
        return
    fi

    # Libraries shipped inside the venv resolve at run time through the loading module's RUNPATH or a
    # preloaded parent (auditwheel .libs folders, torch/lib), so ldd alone reports them as not found.
    local -A shipped=()
    local name
    while IFS= read -r -d '' name; do
        shipped["$name"]=1
    done < <(find "$venv" \( -type f -o -type l \) \( -name '*.so' -o -name '*.so.*' \) -printf '%f\0')

    local file status soname relative before_missing=$MISSING
    while IFS= read -r -d '' file; do
        SHARED_OBJECTS=$((SHARED_OBJECTS + 1))
        relative="${file#"$venv"/}"
        bounded "$LDD_TIMEOUT" "$LDD" "$file"
        status=$?
        if ((status == 124 || status == 137)); then
            emit "library=missing venv=$label file=$relative needs=ldd_timeout"
            MISSING=$((MISSING + 1))
            continue
        fi
        # "statically linked" also covers shared objects without any DT_NEEDED entry.
        if grep -q "statically linked" "$SCRATCH"; then
            STATIC_OBJECTS=$((STATIC_OBJECTS + 1))
            continue
        fi
        if grep -q "not a dynamic executable" "$SCRATCH"; then
            NOT_ELF=$((NOT_ELF + 1))
            continue
        fi
        if ((status != 0)) && ! grep -q "=>" "$SCRATCH"; then
            emit "library=missing venv=$label file=$relative needs=ldd_failed"
            MISSING=$((MISSING + 1))
            continue
        fi
        while IFS= read -r soname; do
            if [[ -n "${shipped[$soname]:-}" ]]; then
                INTERNAL=$((INTERNAL + 1))
            elif is_driver_library "$soname" && ((REQUIRE_DRIVER == 0)); then
                DRIVER=$((DRIVER + 1))
            elif is_optional_plugin "$file"; then
                OPTIONAL=$((OPTIONAL + 1))
            else
                emit "library=missing venv=$label file=$relative needs=$soname"
                MISSING=$((MISSING + 1))
            fi
        done < <(awk '$2 == "=>" && $3 == "not" && $4 == "found" {print $1}' "$SCRATCH")
        # An older image glibc or libstdc++ shows as a missing symbol version, not a missing file.
        while IFS= read -r soname; do
            if is_optional_plugin "$file"; then
                OPTIONAL=$((OPTIONAL + 1))
            else
                emit "library=missing venv=$label file=$relative needs=$soname"
                MISSING=$((MISSING + 1))
            fi
        done < <(sed -n "s/.*: version [\`']\([^\`']*\)[\`'] not found.*/\1/p" "$SCRATCH")
    done < <(find "$venv" -type f \( -name '*.so' -o -name '*.so.*' \) -print0 | sort -z)

    if ((MISSING > before_missing)); then
        emit "venv=$label status=fail detail=libraries_missing"
        VENV_FAILED=$((VENV_FAILED + 1))
    else
        emit "venv=$label status=ok"
    fi
}

# TTS G2P could load eSpeak NG by name at run time, which ldd cannot see (ADR-201 S6 open point).
audit_espeak() {
    local venv="$1"
    [[ -d "$venv" ]] || return
    ESPEAK_REFERENCES=$(find "$venv" -type f \( -name '*.so' -o -name '*.so.*' -o -name '*.py' \) \
        -exec grep -l -a -F "libespeak" {} + 2>/dev/null | wc -l)
    if ((ESPEAK_REFERENCES > 0)) &&
        ! compgen -G "${SYSROOT}/usr/lib/x86_64-linux-gnu/libespeak-ng.so.1*" >/dev/null; then
        emit "library=missing venv=$(venv_label "$venv") file=dlopen needs=libespeak-ng.so.1"
        MISSING=$((MISSING + 1))
        VENV_FAILED=$((VENV_FAILED + 1))
    fi
}

while (($# > 0)); do
    case "$1" in
    --tools-only) [[ "$MODE" == "full" ]] || usage; MODE="tools" ;;
    --skip-tools) [[ "$MODE" == "full" ]] || usage; MODE="venvs" ;;
    --require-driver) REQUIRE_DRIVER=1 ;;
    --sandbox) SANDBOX=1 ;;
    --root)
        (($# >= 2)) || usage
        ROOT="$2"
        ROOT_GIVEN=1
        shift
        ;;
    --venv)
        (($# >= 2)) || usage
        EXPLICIT_VENVS+=("$2")
        shift
        ;;
    *) usage ;;
    esac
    shift
done

if [[ "$MODE" == "tools" ]] && ((${#EXPLICIT_VENVS[@]} > 0 || ROOT_GIVEN == 1)); then
    usage
fi
if ((${#EXPLICIT_VENVS[@]} > 0 && ROOT_GIVEN == 1)); then
    usage
fi

SCRATCH="$(mktemp "${TMPDIR:-/tmp}/aevra-audit.XXXXXX")" || {
    echo "stack_image_audit result=fail detail=scratch_unavailable"
    exit 1
}

if [[ "$MODE" != "venvs" ]]; then
    audit_tools
    ((SANDBOX == 1)) && audit_sandbox
elif ((SANDBOX == 1)); then
    audit_sandbox
fi

if [[ "$MODE" != "tools" ]]; then
    targets=()
    if ((${#EXPLICIT_VENVS[@]} > 0)); then
        targets=("${EXPLICIT_VENVS[@]}")
    else
        if [[ -z "$ROOT" ]]; then
            ROOT="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")/.." && pwd -P)"
        fi
        if [[ "$ROOT" != /* ]]; then
            usage
        fi
        targets=("$ROOT/.venv")
        for relative in "${VOICE_VENVS[@]}"; do
            targets+=("$ROOT/$relative")
        done
    fi
    for venv in "${targets[@]}"; do
        audit_venv "${venv%/}"
    done
    if ((${#EXPLICIT_VENVS[@]} == 0)); then
        audit_espeak "$ROOT/$TTS_VENV"
    fi
fi

RESULT="pass"
if ((TOOLS_FAILED > 0 || VENV_FAILED > 0 || MISSING > 0)); then
    RESULT="fail"
fi
emit "result=$RESULT mode=$MODE tools=$TOOLS_CHECKED tools_failed=$TOOLS_FAILED venvs=$VENVS" \
    "venvs_failed=$VENV_FAILED shared_objects=$SHARED_OBJECTS static=$STATIC_OBJECTS not_elf=$NOT_ELF internal=$INTERNAL" \
    "optional=$OPTIONAL driver=$DRIVER missing=$MISSING espeak_references=$ESPEAK_REFERENCES" \
    "test_override=$TEST_OVERRIDE"
[[ "$RESULT" == "pass" ]]
