import importlib.util
import pathlib
import sys

sys.path.insert(0, "/workspace/scratch_verify")
import pytest_shim

sys.modules["pytest"] = pytest_shim

path = pathlib.Path(sys.argv[1]).resolve()
sys.path.insert(0, "/workspace/Lib")
sys.path.insert(0, str(path.parent))
spec = importlib.util.spec_from_file_location(path.stem, path)
mod = importlib.util.module_from_spec(spec)
sys.modules[path.stem] = mod
spec.loader.exec_module(mod)
sys.exit(pytest_shim.main(mod.__name__))
