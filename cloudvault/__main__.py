"""Run CloudVault from the command line."""

import resource
import sys

from cloudvault.cli import main

if __name__ == "__main__":
    # A crash must not write the key to a file.
    resource.setrlimit(resource.RLIMIT_CORE, (0, 0))
    sys.exit(main())
