"""Compile the package's modules with Cython.  Everything else is in pyproject.toml."""

from Cython.Build import cythonize
from setuptools import setup

setup(ext_modules=cythonize(
    ["gpcam_cli/*.py"],
    # `python -m gpcam_cli` needs __main__ as source, and __init__ only has the version.
    exclude=["gpcam_cli/__init__.py", "gpcam_cli/__main__.py"],
    build_dir="build/cython",
    # Annotations are documentation here, not C types.
    compiler_directives={"language_level": "3", "annotation_typing": False},
))
