import importlib.util


# textual is an optional extra (e.g. missing in a free-threaded CI job without extras):
# skip these modules instead of failing at their imports
collect_ignore_glob = [] if importlib.util.find_spec("textual") else ["test_*.py"]
