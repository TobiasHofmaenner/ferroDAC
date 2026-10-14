"""The generated gRPC contract stubs vs. the runtime floors we declare.

The stubs under server/gen are generated code that VALIDATES its runtime on import:
data_plane_pb2 calls ValidateProtobufRuntimeVersion(PUBLIC, major, minor, patch)
and raises VersionError on an older protobuf (or a different major); the _grpc
module raises when grpcio is older than GRPC_GENERATED_VERSION. A floor in
pyproject.toml / the hub requirements that is BELOW the gencode version therefore
resolves fine and then crashes at first import. These tests pin the declared
floors to the committed gencode, so regenerating the stubs (server/proto/gen.sh)
without moving the floors fails here instead of in the field.

They also pin the hand-mirrored CONTRACT_VERSION (app, hub, .proto comment) equal,
and the ferrodac.net._probe_grpc reporting that gates GRPC_AVAILABLE.
"""

import importlib
import os
import re
import tomllib

from packaging.requirements import Requirement
from packaging.version import Version

_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
_GEN_V1 = os.path.join(_ROOT, "server", "gen", "ferrodac_contract", "v1")
_PB2 = os.path.join(_GEN_V1, "data_plane_pb2.py")
_PB2_GRPC = os.path.join(_GEN_V1, "data_plane_pb2_grpc.py")
_PROTO = os.path.join(_ROOT, "server", "proto", "ferrodac_contract", "v1",
                      "data_plane.proto")

PB2_MODULE = "ferrodac_contract.v1.data_plane_pb2"
PB2_GRPC_MODULE = "ferrodac_contract.v1.data_plane_pb2_grpc"


def _read(path: str) -> str:
    with open(path, encoding="utf-8") as fh:
        return fh.read()


def _gencode_protobuf_version() -> Version:
    m = re.search(
        r"ValidateProtobufRuntimeVersion\(\s*_runtime_version\.Domain\.PUBLIC,"
        r"\s*(\d+),\s*(\d+),\s*(\d+),", _read(_PB2))
    assert m, "ValidateProtobufRuntimeVersion(...) call not found in data_plane_pb2.py"
    return Version(".".join(m.groups()))


def _generated_grpc_version() -> Version:
    m = re.search(r"^GRPC_GENERATED_VERSION\s*=\s*'([^']+)'", _read(_PB2_GRPC), re.M)
    assert m, "GRPC_GENERATED_VERSION not found in data_plane_pb2_grpc.py"
    return Version(m.group(1))


def _pyproject_requirements() -> list[Requirement]:
    with open(os.path.join(_ROOT, "pyproject.toml"), "rb") as fh:
        deps = tomllib.load(fh)["project"]["dependencies"]
    return [Requirement(d) for d in deps]


def _server_requirements_path() -> str:
    # The hand-edited floors live in requirements.in once the hub requirements are
    # compiled (hashed requirements.txt); until then requirements.txt holds them.
    srv = os.path.join(_ROOT, "server")
    src = os.path.join(srv, "requirements.in")
    return src if os.path.exists(src) else os.path.join(srv, "requirements.txt")


def _server_requirements() -> list[Requirement]:
    reqs = []
    for line in _read(_server_requirements_path()).splitlines():
        line = line.split("#", 1)[0].strip()
        if line and not line.startswith("-"):
            reqs.append(Requirement(line))
    return reqs


def _declared(name: str) -> dict[str, Requirement]:
    """{origin: requirement} for `name` in every place we declare runtime deps."""
    found = {}
    for origin, reqs in (("pyproject.toml", _pyproject_requirements()),
                         (os.path.relpath(_server_requirements_path(), _ROOT),
                          _server_requirements())):
        matches = [r for r in reqs if r.name.lower() == name]
        assert len(matches) == 1, f"{origin}: expected one {name} requirement, got {matches}"
        found[origin] = matches[0]
    return found


def _bound(req: Requirement, op: str) -> Version:
    vs = [Version(s.version) for s in req.specifier if s.operator == op]
    assert len(vs) == 1, f"{req}: expected exactly one '{op}' bound"
    return vs[0]


def test_contract_stubs_import():
    """Both stub modules import in the locked env — no protobuf VersionError and no
    grpcio-too-old RuntimeError from the generated version guards."""
    pb2 = importlib.import_module(PB2_MODULE)
    rpc = importlib.import_module(PB2_GRPC_MODULE)
    assert hasattr(pb2, "AgentMessage")
    assert hasattr(rpc, "IngestStub")


def test_protobuf_floor_covers_gencode():
    """protobuf's >= bound is at least the gencode version (a lower floor resolves
    and then raises VersionError on import), and its < bound is the next major
    (the gencode refuses a different major)."""
    gencode = _gencode_protobuf_version()
    for origin, req in _declared("protobuf").items():
        floor = _bound(req, ">=")
        assert floor >= gencode, (
            f"{origin}: {req} allows protobuf {floor} < gencode {gencode}")
        ceiling = _bound(req, "<")
        assert ceiling == Version(f"{gencode.major + 1}"), (
            f"{origin}: {req} upper bound must be <{gencode.major + 1} "
            f"(gencode major {gencode.major})")


def test_grpcio_floor_covers_generated_version():
    """grpcio's >= bound is at least GRPC_GENERATED_VERSION (the _grpc stub raises
    on an older grpcio)."""
    generated = _generated_grpc_version()
    for origin, req in _declared("grpcio").items():
        floor = _bound(req, ">=")
        assert floor >= generated, (
            f"{origin}: {req} allows grpcio {floor} < generated {generated}")


def test_contract_version_is_identical_everywhere():
    """CONTRACT_VERSION is hand-mirrored in the app, the hub and the .proto comment."""
    import hub.core
    import ferrodac.net

    m = re.search(r"^//\s*CONTRACT_VERSION\s*=\s*(\d+)", _read(_PROTO), re.M)
    assert m, "CONTRACT_VERSION comment not found in data_plane.proto"
    proto_version = int(m.group(1))
    assert ferrodac.net.CONTRACT_VERSION == hub.core.CONTRACT_VERSION == proto_version


def test_probe_grpc_reports_unimportable_contract():
    """When a contract stub fails to import (e.g. protobuf's VersionError on a
    too-old runtime), _probe_grpc reports (False, "Type: message") instead of
    raising, so GRPC_AVAILABLE goes False with a readable reason. (convert.py still
    imports data_plane_pb2 unguarded; see the ferrodac.net docstring.)"""
    from ferrodac.net import _probe_grpc

    seen = []

    def fake_import(name):
        seen.append(name)
        if name == PB2_MODULE:
            raise ImportError("simulated VersionError")
        return object()

    assert _probe_grpc(import_module=fake_import) == (
        False, "ImportError: simulated VersionError")
    assert seen[0] == "grpc" and PB2_MODULE in seen


def test_probe_grpc_catches_any_exception_from_either_stub():
    """Not just ImportError: protobuf's VersionError (an Exception subclass) from
    the pb2 module, or the grpcio-too-old RuntimeError from the _grpc module."""
    from google.protobuf.runtime_version import VersionError

    from ferrodac.net import _probe_grpc

    def failing(module, exc):
        def fake_import(name):
            if name == module:
                raise exc
            return object()
        return fake_import

    assert _probe_grpc(import_module=failing(PB2_MODULE, VersionError("too old"))) == (
        False, "VersionError: too old")
    assert _probe_grpc(import_module=failing(PB2_GRPC_MODULE, RuntimeError("grpcio"))) == (
        False, "RuntimeError: grpcio")


def test_probe_grpc_ok_in_locked_env():
    """In the locked env grpc and both stubs import: the probe reports available."""
    from ferrodac.net import GRPC_AVAILABLE, GRPC_UNAVAILABLE_REASON, _probe_grpc

    assert _probe_grpc() == (True, "")
    assert GRPC_AVAILABLE is True and GRPC_UNAVAILABLE_REASON == ""
