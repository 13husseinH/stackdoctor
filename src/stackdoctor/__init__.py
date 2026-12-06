"""StackDoctor: integration validation and root cause analysis for containerized applications."""

from importlib.metadata import version

# The distribution (what is installed, and its name on PyPI) is not called
# like the import package: "stackdoctor" on PyPI is an unrelated project.
# Look metadata up by this name only; version("stackdoctor") would fail, or
# return that other project's version if it happens to be installed too.
DISTRIBUTION = "stackdoctor-cli"

# Single source of truth for the version is `pyproject.toml`; read it from the
# installed package metadata rather than duplicating it here.
__version__ = version(DISTRIBUTION)

__all__ = ["DISTRIBUTION", "__version__"]
