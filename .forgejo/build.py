#!/usr/bin/env python3
# /// script
# requires-python = ">=3.12"
# dependencies = [
#   "pyyaml==6.0.4",
# ]
# ///
"""Build the schemas published at schemas.ajgon.casa.

Reads .forgejo/sources.yaml, builds everything into a temporary directory,
and only when all of it succeeded replaces the generated files in the repo
(everything except dotfiles and dot-directories).
"""

import argparse
import concurrent.futures
import copy
import json
import posixpath
import shutil
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parent.parent
SOURCES = ROOT / ".forgejo" / "sources.yaml"
STATIC = ROOT / ".forgejo" / "static"
HELMRELEASE = "helm.toolkit.fluxcd.io/helmrelease_v2.json"
USER_AGENT = "schemas-build"
RETRIES = 3


def fetch(url: str) -> bytes:
    for attempt in range(1, RETRIES + 1):
        try:
            request = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
            with urllib.request.urlopen(request, timeout=60) as response:
                return response.read()
        except urllib.error.HTTPError as exc:
            if exc.code < 500 and exc.code != 429 or attempt == RETRIES:
                raise RuntimeError(f"{url}: HTTP {exc.code} {exc.reason}") from None
        except (urllib.error.URLError, OSError) as exc:
            if attempt == RETRIES:
                raise RuntimeError(f"{url}: {getattr(exc, 'reason', exc)}") from None
        time.sleep(2**attempt)
    raise AssertionError("unreachable")


def dump(data) -> bytes:
    return (json.dumps(data, indent=2) + "\n").encode()


def to_json(url: str, body: bytes) -> bytes:
    """Return JSON bytes; YAML sources are converted, JSON is kept as is."""
    try:
        if urllib.parse.urlparse(url).path.endswith((".yaml", ".yml")):
            return dump(yaml.safe_load(body))
        json.loads(body)
    except (ValueError, yaml.YAMLError) as exc:
        raise RuntimeError(f"{url}: not valid JSON/YAML: {exc}") from None
    return body


def relative_refs(data) -> set[str]:
    """Relative document references (`other.json#/...`) anywhere in a schema."""
    found = set()
    stack = [data]
    while stack:
        value = stack.pop()
        if isinstance(value, dict):
            ref = value.get("$ref")
            if isinstance(ref, str):
                path = urllib.parse.urldefrag(ref).url
                if path and not urllib.parse.urlparse(path).scheme and not path.startswith("/"):
                    found.add(path)
            stack.extend(value.values())
        elif isinstance(value, list):
            stack.extend(value)
    return found


class CrdLoader(getattr(yaml, "CSafeLoader", yaml.SafeLoader)):
    pass


# a plain `=` is YAML 1.1's value tag, which SafeLoader can't construct
CrdLoader.add_constructor("tag:yaml.org,2002:value", lambda loader, node: str(node.value))


# CRD -> JSON schema, as kubeconform's scripts/openapi2jsonschema.py does it
def additional_properties(data, skip=False):
    if isinstance(data, dict):
        if "properties" in data and not skip and "additionalProperties" not in data:
            data["additionalProperties"] = False
        for value in data.values():
            additional_properties(value)
    return data


def replace_int_or_string(data):
    if not isinstance(data, dict):
        return data
    new = {}
    for key, value in data.items():
        if isinstance(value, dict):
            if value.get("format") == "int-or-string":
                value = {"oneOf": [{"type": "string"}, {"type": "integer"}]} | (
                    {"nullable": True} if value.get("nullable") is True else {}
                )
            else:
                value = replace_int_or_string(value)
        elif isinstance(value, list):
            value = [replace_int_or_string(item) for item in value]
        new[key] = value
    return new


# OpenAPI 3.0 `nullable: true` is no JSON Schema keyword, so validators ignore it and reject every
# null. Fold it into the type instead. Only a boolean is the keyword: under `properties` the key
# `nullable` can also be the name of a field, with a schema as its value.
def nullable(data):
    if isinstance(data, list):
        return [nullable(item) for item in data]
    if not isinstance(data, dict):
        return data
    data = {key: nullable(value) for key, value in data.items()}
    if not isinstance(data.get("nullable"), bool):
        return data
    if data.pop("nullable"):
        kind = data.get("type")
        if isinstance(kind, str):
            data["type"] = [kind, "null"]
        elif isinstance(kind, list) and "null" not in kind:
            data["type"] = [*kind, "null"]
        elif kind is None:
            for combinator in ("oneOf", "anyOf"):
                if combinator in data:
                    data[combinator] = [*data[combinator], {"type": "null"}]
        if "enum" in data and None not in data["enum"]:
            data["enum"] = [*data["enum"], None]
    return data


def crd_schemas(crds: dict) -> dict[str, bytes]:
    files = {}
    for crd in crds["items"]:
        spec = crd["spec"]
        for version in spec.get("versions") or []:
            schema = (version.get("schema") or {}).get("openAPIV3Schema")
            if schema is None:
                continue
            name = f"{spec['group']}/{spec['names']['kind']}_{version['name']}.json".lower()
            files[name] = dump(nullable(replace_int_or_string(additional_properties(copy.deepcopy(schema), skip=True))))
    if not files:
        raise RuntimeError("no CRD schemas found")
    return files


def helmrelease_schemas(base: bytes, charts: dict[str, str]) -> dict[str, bytes]:
    files = {}
    for name, url in charts.items():
        schema = json.loads(base)
        schema["properties"]["spec"]["properties"]["values"]["$ref"] = url
        files[f"other/{name}-hr.json"] = dump(schema)
    return files


class Build:
    def __init__(self, jobs: int):
        self.files: dict[str, bytes] = {}
        self.origins: dict[str, str] = {}
        self.pool = concurrent.futures.ThreadPoolExecutor(jobs)

    def add(self, path: str, body: bytes, origin: str) -> None:
        if path in self.files and self.files[path] != body:
            raise RuntimeError(f"{path}: produced by both {self.origins[path]} and {origin}")
        self.files[path] = body
        self.origins[path] = origin

    def download(self, targets: dict[str, str]) -> None:
        """Download path -> url, and every relative $ref of what was downloaded, next to it."""
        while targets:
            futures = {path: self.pool.submit(fetch, url) for path, url in targets.items()}
            pending = {}
            for path, future in futures.items():
                url = targets[path]
                body = to_json(url, future.result())
                self.add(path, body, url)
                for ref in relative_refs(json.loads(body)):
                    ref_path = posixpath.normpath(posixpath.join(posixpath.dirname(path), ref))
                    if ref_path.startswith("../") or ref_path.split("/")[0].startswith("."):
                        raise RuntimeError(f"{url}: $ref {ref} points outside the published tree")
                    ref_url = urllib.parse.urljoin(url, ref)
                    if ref_path in self.origins:
                        if self.origins[ref_path] != ref_url:
                            raise RuntimeError(f"{ref_path}: wanted from {self.origins[ref_path]} and {ref_url}")
                    else:
                        pending[ref_path] = ref_url
            targets = pending


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--crds", type=Path, help="read `kubectl get crds -o yaml` output from this file")
    parser.add_argument("--output", type=Path, help="write here instead of replacing the files in the repo")
    parser.add_argument("--jobs", type=int, default=16, help="parallel downloads (default: %(default)s)")
    args = parser.parse_args()

    sources = yaml.safe_load(SOURCES.read_text())
    build = Build(args.jobs)

    # YAML, not JSON: kubectl sorts keys there, which keeps the output stable
    if args.crds:
        crds_yaml = args.crds.read_bytes()
    else:
        crds_yaml = subprocess.run(["kubectl", "get", "crds", "-o", "yaml"], check=True, capture_output=True).stdout
    crds = yaml.load(crds_yaml, Loader=CrdLoader)
    for path, body in crd_schemas(crds).items():
        build.add(path, body, "kubectl get crds")

    if HELMRELEASE not in build.files:
        raise RuntimeError(f"{HELMRELEASE} missing, is Flux installed in the cluster?")
    for path, body in helmrelease_schemas(build.files[HELMRELEASE], sources["helmreleases"]).items():
        build.add(path, body, HELMRELEASE)

    kubernetes = sources["kubernetes"]
    targets = {name: kubernetes["url"].format(name=name) for name in kubernetes["names"]}
    targets.update(sources["files"])
    build.download(targets)

    for static in sorted(STATIC.rglob("*")):
        if static.is_file():
            body = static.read_bytes()
            json.loads(body)
            build.add(static.relative_to(STATIC).as_posix(), body, str(static.relative_to(ROOT)))

    with tempfile.TemporaryDirectory(prefix="schemas-") as tmp:
        staging = Path(tmp)
        for path, body in build.files.items():
            target = staging / path
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(body)

        output = args.output or ROOT
        output.mkdir(parents=True, exist_ok=True)
        for entry in output.iterdir():
            if not entry.name.startswith("."):
                shutil.rmtree(entry) if entry.is_dir() and not entry.is_symlink() else entry.unlink()
        for entry in staging.iterdir():
            shutil.move(entry, output / entry.name)

    print(f"{len(build.files)} schemas written to {args.output or ROOT}")
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except (RuntimeError, subprocess.CalledProcessError, ValueError, yaml.YAMLError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        sys.exit(1)
