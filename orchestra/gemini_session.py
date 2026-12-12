"""Gemini 原生连接适配；实现统一由 CliWeave 持有。"""
from .native_plugin import module


def prepare_gemini_session(cwd, model=None):
    return module("gemini_session").prepare_gemini_session(cwd, model)


def gemini_arguments(session, **kwargs):
    return module("gemini_session").gemini_arguments(session, **kwargs)
