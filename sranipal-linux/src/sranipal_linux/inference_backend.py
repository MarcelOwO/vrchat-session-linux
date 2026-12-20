"""Explicit CPU operator/preprocessing selection for the staged Rust port."""
import os


def inference_backend(backend=None):
    value=os.environ.get('SRANIPAL_LINUX_INFERENCE','python') if backend is None else backend
    if value not in ('python','rust','rust-model'):
        raise ValueError('SRANIPAL_LINUX_INFERENCE must be python, rust or rust-model')
    if value=='rust':
        from .rust_inference import operators
        operators()
    if value=='rust-model':
        from .rust_model import model_library
        from .rust_library import default_library
        model_library(str(default_library()))
    return value


def create_inference_operators(backend=None):
    if inference_backend(backend)=='python':return None
    from .rust_inference import operators
    return operators()


def load_inference_model(kind,graph,params,*,backend=None):
    selected=inference_backend(backend)
    if selected=='rust-model':
        from .rust_model import RustModel
        return RustModel(kind,graph,params)
    from .legacy_tvm import LegacyModel
    return LegacyModel(graph,params,backend=selected)
