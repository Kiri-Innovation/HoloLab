"""Exercise logical array operations against a registry-installed Type Pack."""

import json
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest
import yaml

from hololab.array_values import ArrayValue, array_item, array_slice
from hololab.gateway.registry import NodeRegistry
from hololab.locked_codecs import locked_array_outputs
from hololab.manifest.schema import load_manifest
from hololab.node.config import NodeConfig
from hololab.node.packs import scan_packs
from hololab.node.runtime import NodeRuntime
from hololab.pack_install import install
from hololab.pack_publish import publish


@pytest.fixture(params=["typed", "shell"])
def array_installation(tmp_path, request):
    type_dir = tmp_path / "type"
    type_dir.mkdir()
    ref = "logical-sequence@1.0.0"
    (type_dir / "manifest.yaml").write_text(
        yaml.safe_dump(
            dict(
                kind="Type",
                name="logical-sequence",
                version="1.0.0",
                codec="logical_sequence_codec:LogicalSequence",
                array_access=dict(
                    axis="member", element=ref, element_storage="file", sliceable=True
                ),
            )
        )
    )
    (type_dir / "logical_sequence_codec.py").write_text(
        """import json
from hololab.array_values import SliceableArrayValue

class LogicalSequence(SliceableArrayValue):
    def __init__(self, members):
        self.members = members

    @classmethod
    def read(cls, path, *, spec, io):
        return cls(json.loads(path.read_text()))

    def validate(self, *, spec):
        assert all(isinstance(item, str) for item in self.members)

    def write(self, path, *, spec, io):
        path.write_text(json.dumps(self.members))

    @classmethod
    def element_type(cls):
        return cls

    def __len__(self):
        return len(self.members)

    def at(self, position):
        return type(self)([self.members[position]])

    def select(self, positions):
        return type(self)([self.members[i] for i in positions])
"""
    )
    algorithm = tmp_path / "algorithm"
    algorithm.mkdir()
    execution = (
        {"exec": {"typed": {"api": 1, "entry": "entry.py:run", "type_packs": {"out": ref}}}}
        if request.param == "typed"
        else {
            "exec": {"shell": 'python "{{ manifest_dir }}/entry.py" "{{ outputs.out }}"'},
            "output_type_packs": {"out": ref},
        }
    )
    (algorithm / "manifest.yaml").write_text(
        yaml.safe_dump(
            dict(
                apiVersion="hololab.dev/v1",
                kind="Algorithm",
                name="test/sequence",
                version="1.0.0",
                runtime=dict(env="fixture"),
                outputs=dict(out=dict(tags=["logical-sequence"], storage="file")),
                **execution,
            )
        )
    )
    (algorithm / "entry.py").write_text(
        "from logical_sequence_codec import LogicalSequence\n"
        "def run(*, params, ctx):\n"
        "    return LogicalSequence(['first', 'second', 'last'])\n"
    )
    if request.param == "shell":
        (algorithm / "entry.py").write_text(
            "import json, sys\nfrom pathlib import Path\n"
            "Path(sys.argv[1]).write_text(json.dumps(['first', 'second', 'last']))\n"
        )
    registry = (tmp_path / "registry").as_uri()
    release = publish(type_dir, registry, "tester", publisher_scope="test")
    publish(algorithm, registry, "tester")
    installed = install("test/sequence@1.0.0", [registry], tmp_path / "installed", [])
    peer = install("test/sequence@1.0.0", [registry], tmp_path / "peer-installed", [])
    manifest = Path(peer["manifest"])
    lock = json.loads(
        (tmp_path / "peer-installed/test/sequence@1.0.0/.hololab-types.json").read_text()
    )
    identities = {ref: dict(code_sha256=release.code_sha256, **lock["files"][ref])}
    assert locked_array_outputs(manifest, load_manifest(manifest)[0]) == {
        "out": {
            "type_ref": ref,
            "type_identities": identities,
            "access": {
                "axis": "member",
                "element": ref,
                "element_storage": "file",
                "sliceable": True,
            },
        },
    }
    source = tmp_path / "source.json"
    if request.param == "typed":
        subprocess.run(
            [sys.executable, "-m", "hololab.typed_worker", installed["manifest"]],
            input=json.dumps(
                dict(
                    inputs={},
                    outputs={"out": str(source)},
                    params={},
                    scratch=str(tmp_path / "producer-scratch"),
                )
            ),
            text=True,
            check=True,
        )
    else:
        from hololab.manifest.render import RenderContext, render_manifest

        producer = Path(installed["manifest"])
        declaration = load_manifest(producer)[0]
        ctx = RenderContext(
            inputs={},
            outputs={"out": str(source)},
            params={},
            manifest_dir=str(producer.parent),
            pack_dir=str(producer.parent),
        )
        rendered = render_manifest(declaration, ctx)
        subprocess.run(rendered.shell, shell=True, check=True)
    return manifest, source, ref, identities


@pytest.mark.parametrize(
    ("operation", "params", "expected"),
    [
        ("index", {"idx": 0}, ["first"]),
        ("index", {"idx": 2}, ["last"]),
        ("index", {"idx": 3}, "out of range"),
        ("index", {"idx": True}, "out of range"),
        ("slice", {"start": 0, "end": -1, "step": 2}, ["first", "last"]),
        ("slice", {"start": 6, "end": -1, "step": 1}, []),
        ("slice", {"start": 0, "end": -1, "step": 0}, "step >= 1"),
        ("length", {}, 3),
        ("bad-lock", {}, "Type Pack lock differs"),
    ],
)
def test_array_worker(array_installation, tmp_path, operation, params, expected):
    manifest, source, ref, identities = array_installation
    output = tmp_path / "operation-output"
    request = dict(
        port="out",
        input=str(source),
        output=str(output),
        scratch=str(tmp_path / "scratch"),
        operation=operation,
        params=params,
        type_ref=ref,
        type_identities=identities,
    )
    if operation == "bad-lock":
        request.update(operation="length", type_identities={ref: {"code_sha256": "f" * 64}})
    result = subprocess.run(
        [sys.executable, "-m", "hololab.array_worker", manifest],
        input=json.dumps(request),
        text=True,
        capture_output=True,
    )
    if isinstance(expected, str):
        assert result.returncode != 0
        assert expected in result.stderr
        assert not output.exists()
    else:
        assert result.returncode == 0, result.stderr
        assert json.loads(output.read_text()) == expected


def test_indexable_codec_does_not_need_subset_or_aggregation():
    class OnlyIndex(ArrayValue):
        def __len__(self):
            return 1

        def at(self, position):
            assert position == 0
            return self

        @classmethod
        def element_type(cls):
            return cls

        @classmethod
        def read(cls, path, *, spec, io):
            return cls()

        def validate(self, *, spec):
            pass

        def write(self, path, *, spec, io):
            raise AssertionError("this test does not serialize")

    value = OnlyIndex()
    assert array_item(value, 0) is value
    with pytest.raises(ValueError, match="does not support slices"):
        array_slice(value, 0, -1, 1)


def test_catalog_array_evidence_is_per_installation(array_installation, tmp_path):
    manifest, _, ref, identities = array_installation
    runtime = NodeRuntime(NodeConfig(workspace_root=tmp_path / "node"))
    pack = scan_packs(manifest)[0]
    runtime._packs = {(pack.manifest.name, pack.manifest.version): pack}
    inventory = runtime._pack_inventory()[0]
    assert inventory.array_outputs["out"].type_ref == ref
    registry = NodeRegistry(None)
    registry._sessions.update(
        locked=SimpleNamespace(node_id="locked", packs=[inventory], pack_dirs=[], envs={}),
        legacy=SimpleNamespace(
            node_id="legacy",
            packs=[inventory.model_copy(update={"array_outputs": {}})],
            pack_dirs=[],
            envs={},
        ),
    )
    catalog = registry.catalog_json()
    offers = catalog[0]["array_outputs_by_node"]
    assert set(offers) == {"locked"}
    assert offers["locked"]["out"]["type_identities"] == identities


@pytest.mark.parametrize("array_installation", ["shell"], indirect=True)
def test_array_worker_imports_only_selected_output_codec(array_installation, tmp_path):
    manifest, source, ref, _ = array_installation
    registry = (tmp_path / "registry").as_uri()
    other = tmp_path / "other-type"
    other.mkdir()
    (other / "manifest.yaml").write_text(
        "kind: Type\nname: other-type\nversion: 1.0.0\ncodec: other_type_codec:OtherType\n"
    )
    (other / "other_type_codec.py").write_text("raise ImportError('unrelated output dependency')\n")
    publish(other, registry, "tester", publisher_scope="test")
    algorithm = tmp_path / "algorithm"
    new = yaml.safe_load(manifest.read_text())
    new["version"] = "1.0.1"
    new["outputs"]["other"] = {"tags": ["other-type"], "storage": "file"}
    new["output_type_packs"]["other"] = "other-type@1.0.0"
    (algorithm / "manifest.yaml").write_text(yaml.safe_dump(new))
    publish(algorithm, registry, "tester")
    installed = install("test/sequence@1.0.1", [registry], tmp_path / "installed", [])
    manifest = Path(installed["manifest"])
    offer = locked_array_outputs(manifest, load_manifest(manifest)[0])["out"]
    assert set(offer["type_identities"]) == {ref, "other-type@1.0.0"}
    output = tmp_path / "length"
    subprocess.run(
        [sys.executable, "-m", "hololab.array_worker", manifest],
        input=json.dumps(
            dict(
                port="out",
                input=str(source),
                output=str(output),
                scratch=str(tmp_path / "isolated-scratch"),
                operation="length",
                type_ref=ref,
                type_identities=offer["type_identities"],
            )
        ),
        text=True,
        check=True,
    )
    assert json.loads(output.read_text()) == 3
