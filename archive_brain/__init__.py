"""Archive Brain.

Three jobs, in one command-line tool:

1. Check archives (zip, tar, gz, bz2, xz) for corruption and unsafe entries.
2. Find and clean duplicate, empty, broken-link and junk files. Cleanup is a dry
   run unless you pass --apply, and it moves files to a quarantine folder instead
   of erasing them.
3. Load the text inside archives into a Claude Managed Agents memory store (the "brain").
"""

__version__ = "0.1.0"
