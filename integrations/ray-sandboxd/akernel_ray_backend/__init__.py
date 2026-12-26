"""Worker plugin for the Ray SandboxRuntime backend registry."""

from .backend import SandboxdSandboxBackend

__all__ = ["SandboxdSandboxBackend"]
