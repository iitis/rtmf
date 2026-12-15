from __future__ import annotations

from fastapi import FastAPI
from fastapi.testclient import TestClient

from services.matrix_generation.core.dto import (
    GenerateLinearCombinationsRequest,
    MatrixParameterDefinition,
    UploadResult,
)
from services.matrix_generation.core.matrix_generation_service import (
    MatrixGenerationService,
)
from services.matrix_generation.rest_api.routes import create_router


class _FakeMatrixUploader:
    def __init__(self) -> None:
        self.uploads: list[dict[str, str]] = []

    def upload_text(
        self,
        *,
        bucket: str,
        key: str,
        content: str,
        content_type: str = "text/plain",
    ) -> UploadResult:
        self.uploads.append(
            {
                "bucket": bucket,
                "key": key,
                "content": content,
                "content_type": content_type,
            }
        )
        return UploadResult(url=f"s3://{bucket}/{key}")


def test_generate_linear_combinations_returns_generated_matrix_file() -> None:
    uploader = _FakeMatrixUploader()
    service = MatrixGenerationService(
        matrix_uploader=uploader,
        matrix_bucket="matrices",
        matrix_output_prefix="prefix",
    )
    request = GenerateLinearCombinationsRequest(
        matrix_id="abc123",
        repetitions=3,
        parameter_definitions=[
            MatrixParameterDefinition(name="A", type="int"),
            MatrixParameterDefinition(name="B", type="float"),
        ],
        fixed_params={"A": "1"},
        sweep_params={"B": ["0.5", "1.5"]},
    )

    result = service.generate_linear_combinations(request)

    assert result is not None
    assert result.matrix_url == "s3://matrices/prefix/abc123.txt"
    assert result.matrix_rows == 2
    assert uploader.uploads == [
        {
            "bucket": "matrices",
            "key": "prefix/abc123.txt",
            "content": "3\n1 0.5\n1 1.5\n",
            "content_type": "text/plain",
        }
    ]


def test_generate_linear_combinations_reports_deduplicated_rows() -> None:
    uploader = _FakeMatrixUploader()
    service = MatrixGenerationService(
        matrix_uploader=uploader,
        matrix_bucket="matrices",
    )
    request = GenerateLinearCombinationsRequest(
        matrix_id="abc123",
        repetitions=1,
        parameter_definitions=[
            MatrixParameterDefinition(name="A", type="int"),
        ],
        sweep_params={"A": ["1", "1", "2"]},
    )

    result = service.generate_linear_combinations(request)

    assert result.matrix_rows == 2
    assert uploader.uploads[0]["content"] == "1\n1\n2\n"


def test_linear_combinations_route_returns_generated_matrix() -> None:
    uploader = _FakeMatrixUploader()
    service = MatrixGenerationService(
        matrix_uploader=uploader,
        matrix_bucket="matrices",
        matrix_output_prefix="prefix",
    )
    app = FastAPI()
    app.include_router(create_router(service))
    client = TestClient(app)

    response = client.post(
        "/matrices/linear-combinations",
        json={
            "matrix_id": "abc123",
            "repetitions": 2,
            "parameter_definitions": [
                {"name": "A", "type": "int"},
                {"name": "B", "type": "float"},
            ],
            "fixed_params": {"A": "1"},
            "sweep_params": {"B": ["0.5", "1.5"]},
        },
    )

    assert response.status_code == 200
    assert response.json() == {
        "matrix_url": "s3://matrices/prefix/abc123.txt",
        "matrix_rows": 2,
    }
