"""bay-api configuration: config.example.toml (the documented defaults) overlaid by
config.toml (this machine's values, git-ignored). Standard library only (3.11+).

    import api_config as cfg
    cfg.get("server.port")
    cfg.path("paths.db")

    python api_config.py              # show what is in effect
    python api_config.py --get server.port
"""
import json
import os
import sys
import tomllib
from pathlib import Path

ROOT = Path(__file__).resolve().parent
EXAMPLE = ROOT / "config.example.toml"
LOCAL = Path(os.environ["GSPRO_API_CONFIG"]) if os.environ.get("GSPRO_API_CONFIG") else ROOT / "config.toml"

_MISSING = object()


def _merge(base, over):
    for k, v in over.items():
        if isinstance(v, dict) and isinstance(base.get(k), dict):
            _merge(base[k], v)
        else:
            base[k] = v
    return base


def _load():
    cfg = tomllib.loads(EXAMPLE.read_text(encoding="utf-8"))
    source = None
    if LOCAL.is_file():
        _merge(cfg, tomllib.loads(LOCAL.read_text(encoding="utf-8")))
        source = LOCAL
    return cfg, source


CFG, SOURCE = _load()


def get(dotted, default=_MISSING):
    node = CFG
    for part in dotted.split("."):
        if not isinstance(node, dict) or part not in node:
            if default is _MISSING:
                raise KeyError("No setting %r in %s or %s" % (dotted, EXAMPLE.name, LOCAL.name))
            return default
        node = node[part]
    return node


def path(dotted):
    """A path setting as an absolute Path: ~ and %VARS% expanded, relative to the folder of
    the file that set it (this folder for the defaults)."""
    p = Path(os.path.expandvars(os.path.expanduser(str(get(dotted)))))
    base = LOCAL.parent if SOURCE is not None and dotted in _local_keys() else ROOT
    return p if p.is_absolute() else (base / p).resolve()


def _local_keys():
    if SOURCE is None:
        return set()
    keys = set()
    for table, body in tomllib.loads(SOURCE.read_text(encoding="utf-8")).items():
        if isinstance(body, dict):
            keys |= {"%s.%s" % (table, k) for k in body}
    return keys


if __name__ == "__main__":
    if len(sys.argv) == 3 and sys.argv[1] == "--get":
        print(get(sys.argv[2]))
    else:
        print("defaults: %s" % EXAMPLE)
        print("override: %s" % (SOURCE or "(none -- using defaults only)"))
        print(json.dumps(CFG, indent=2))
