import pytest

from atlabel.project import create_project


@pytest.fixture
def project(tmp_path):
    return create_project(tmp_path / "proj", "test-project")
