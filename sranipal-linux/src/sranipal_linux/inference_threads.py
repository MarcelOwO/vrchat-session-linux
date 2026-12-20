"""Choose a modest BLAS thread count before importing the inference stack."""
import os


def configure_blas_threads():
    # Preserve explicit user policies, including OpenMP and older GOTO names.
    settings = ('OPENBLAS_NUM_THREADS', 'OPENBLAS_DEFAULT_NUM_THREADS', 'GOTO_NUM_THREADS', 'OMP_NUM_THREADS')
    if any(name in os.environ for name in settings):
        return
    try:
        available = len(os.sched_getaffinity(0))
    except (AttributeError, OSError):
        available = os.cpu_count() or 1
    os.environ['OPENBLAS_NUM_THREADS'] = str(max(1, min(4, available)))
