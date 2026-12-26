import importlib.metadata


def get_version() -> str:
    """Version of the installed package, taken from git when it was built (see pyproject.toml): "1.1.0" on a tag,
    "1.1.0.post13" 13 commits after it. "unknown" when the package is not installed (run from its folder)."""
    try:
        return importlib.metadata.version("xtreamcodeserver")
    except importlib.metadata.PackageNotFoundError:
        return "unknown"
