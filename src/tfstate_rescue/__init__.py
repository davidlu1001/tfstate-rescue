"""tfstate-rescue: rebuild a lost Terraform state by importing what already exists."""

from importlib.metadata import PackageNotFoundError, version

try:
    __version__ = version("tfstate-rescue")
except PackageNotFoundError:  # running from a source tree
    __version__ = "0.0.0+local"
