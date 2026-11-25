"""StackDoctor: integration validation and root cause analysis for containerized applications."""

from importlib.metadata import version

# Single source of truth for the version is `pyproject.toml`; read it from the
# installed package metadata rather than duplicating it here.
__version__ = version("stackdoctor")

__all__ = ["__version__"]
