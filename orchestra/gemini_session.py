"""Native Gemini connection adapter; CliWeave owns the implementation."""
from .native_plugin import module


def prepare_gemini_session(cwd, model=None):
    return module("gemini_session").prepare_gemini_session(cwd, model)


def gemini_arguments(session, **kwargs):
    return module("gemini_session").gemini_arguments(session, **kwargs)
