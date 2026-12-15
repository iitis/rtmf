import hashlib
import json
import os
from pathlib import Path
import subprocess
import sys

import pytest

from adapters.slurm_adapter.slurm_job_submit_request_builder import (
    SlurmJobSubmitDefaults,
    SlurmJobSubmitRequestBuilder,
)


@pytest.mark.parametrize(
    "field", ["simulator_uri", "matrix_uri", "simulator_path", "base_workdir"]
)
def test_job_script_passes_shell_metacharacters_as_literal_arguments(tmp_path, field):
    marker = tmp_path / "unexpected-command-execution"
    captured = tmp_path / "arguments.json"
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    apptainer = bin_dir / "apptainer"
    apptainer.write_text(
        f"#!{sys.executable}\n"
        "import json, os, sys\n"
        "from pathlib import Path\n"
        "args = sys.argv[1:]\n"
        "capture = Path(os.environ['CAPTURED_ARGUMENTS'])\n"
        "invocations = json.loads(capture.read_text()) if capture.exists() else []\n"
        "invocations.append({'args': args, 'repetition': os.environ['RTMF_REPETITION']})\n"
        "capture.write_text(json.dumps(invocations))\n"
        "if args and args[0] == 'pull':\n"
        "    Path(args[2]).write_text('')\n",
        encoding="utf-8",
    )
    apptainer.chmod(0o755)
    payload = "spaces ' \" ; $(touch \"$AUDIT_MARKER\") `touch \"$AUDIT_MARKER\"`\nnext"
    values = {
        "simulator_uri": "docker://registry.example/simulator:local",
        "matrix_uri": "s3://tmp/matrix.txt",
        "simulator_path": "/opt/simulator/start_sim.sh",
        "base_workdir": str(tmp_path / "work"),
    }
    values[field] += payload
    user = subprocess.run(
        ["id", "-un"], capture_output=True, text=True, check=True
    ).stdout.strip()
    uri_hash = hashlib.sha256(values["simulator_uri"].encode()).hexdigest()[:16]
    sif = Path("/tmp") / f"rtmf-{user}-{uri_hash}.sif"
    for cached in (sif, Path(f"{sif}.tmp"), Path(f"{sif}.lock")):
        cached.unlink(missing_ok=True)
    builder = SlurmJobSubmitRequestBuilder(None, defaults=SlurmJobSubmitDefaults())
    script = tmp_path / "job.sh"
    script.write_text(
        builder.build_array_script(**values, combinations=3, repetitions=2),
        encoding="utf-8",
    )

    result = subprocess.run(
        ["bash", str(script)],
        cwd=tmp_path,
        env={
            **os.environ,
            "PATH": str(bin_dir) + os.pathsep + os.environ["PATH"],
            "CAPTURED_ARGUMENTS": str(captured),
            "AUDIT_MARKER": str(marker),
            "SLURM_ARRAY_JOB_ID": "12",
            "SLURM_ARRAY_TASK_ID": "5",
        },
        capture_output=True,
        text=True,
        timeout=10,
    )

    assert result.returncode == 0, result.stderr
    assert not marker.exists()
    invocations = json.loads(captured.read_text(encoding="utf-8"))
    pull = next(item for item in invocations if item["args"][0] == "pull")
    run = next(item for item in invocations if item["args"][0] == "run")
    assert pull["args"][-1] == values["simulator_uri"]
    assert run["args"][run["args"].index("--") + 1] == str(sif)
    for option, value in {
        "--matrix-uri": values["matrix_uri"],
        "--simulator-path": values["simulator_path"],
        "--row-index": "2",
        "--job-id": "12",
        "--sub-job-id": "5",
        "--workdir": str(Path(values["base_workdir"]) / "12" / "5"),
    }.items():
        assert run["args"][run["args"].index(option) + 1] == value
    assert Path(run["args"][run["args"].index("--workdir") + 1]).is_dir()
    assert pull["repetition"] == "2"
    assert run["repetition"] == "2"
