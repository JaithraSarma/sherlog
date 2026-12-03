import os

from hypothesis import settings

# CI runs must be reproducible and must not depend on a local example database: derandomize fixes the
# examples, and no deadline avoids flaky timeouts on slow shared runners.
settings.register_profile("ci", derandomize=True, database=None, deadline=None)
if os.environ.get("CI"):
    settings.load_profile("ci")
