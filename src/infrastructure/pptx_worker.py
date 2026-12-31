"""Constrain PPTX text reading before importing untrusted-content parsers."""

import json
import logging
import os
import resource
import sys

logger = logging.getLogger(__name__)


def main():
    """Apply kernel budgets and publish only a sanitized slide-text view or a finite error."""
    from src.infrastructure.file_verifier import (
        VERIFIER_CPU_SECONDS,
        VERIFIER_MEMORY_BYTES,
    )

    resource.setrlimit(
        resource.RLIMIT_AS, (VERIFIER_MEMORY_BYTES, VERIFIER_MEMORY_BYTES)
    )
    resource.setrlimit(
        resource.RLIMIT_CPU, (VERIFIER_CPU_SECONDS, VERIFIER_CPU_SECONDS + 1)
    )
    resource.setrlimit(resource.RLIMIT_FSIZE, (16 * 1024 * 1024, 16 * 1024 * 1024))
    resource.setrlimit(resource.RLIMIT_CORE, (0, 0))
    resource.setrlimit(resource.RLIMIT_NOFILE, (32, 32))
    os.umask(0o077)
    from src.application.services.file_storage_policy import StoragePolicyError
    from src.application.services.pptx_contract import MAX_READ_BYTES

    try:
        import zipfile

        from src.infrastructure.file_content_verifier import verify_ooxml
        from src.infrastructure.office_reading import read_policy
        from src.infrastructure.pptx_content import read_presentation

        policy, reading = read_policy(sys.argv[1:])
        with os.fdopen(os.dup(0), "rb") as source:
            if not 0 < os.fstat(source.fileno()).st_size <= policy.max_file_bytes:
                raise StoragePolicyError("pptx_limits_exceeded", 413)
            verify_ooxml(source, "pptx", policy, reading)
            source.seek(0)
            # ADR-222 §12.6: a marked read binds exactly {"mark_hidden": true} as its
            # request; without a request file the read is unmarked, as before.
            mark_hidden = False
            if os.path.exists("/request.json"):
                with open("/request.json", "rb") as request:
                    mark_hidden = json.loads(request.read(64)) == {"mark_hidden": True}
            with zipfile.ZipFile(source) as package:
                view = read_presentation(package, mark_hidden=mark_hidden)
        data = json.dumps(view, ensure_ascii=False, separators=(",", ":")).encode(
            "utf-8"
        )
        if len(data) > MAX_READ_BYTES:
            raise StoragePolicyError("pptx_limits_exceeded", 413)
        with os.fdopen(os.dup(1), "r+b") as output:
            output.seek(0)
            output.write(data)
            output.flush()
        logger.info("pptx_worker_completed")
        return 0
    except MemoryError:
        result = {"error": "pptx_limits_exceeded"}
    except StoragePolicyError as error:
        result = {
            "error": "pptx_limits_exceeded"
            if error.code.endswith(("exceeded", "too_large"))
            else "invalid_pptx_content"
        }
    except Exception:
        result = {"error": "invalid_pptx_content"}
    with os.fdopen(os.dup(1), "r+b") as output:
        output.seek(0)
        output.truncate()
        output.write(json.dumps(result, separators=(",", ":")).encode("utf-8"))
    logger.info("pptx_worker_rejected code=%s", result["error"])
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
