import os
from unittest.mock import patch

import pytest

# Bootstrap imports without requiring a developer's real provider credentials.
# Individual settings tests still clear/replace application env explicitly.
os.environ.setdefault('OPENAI_API_KEY', 'sk-fake-openai-key')


def pytest_addoption(parser):
    parser.addoption(
        "--run-docker", action="store_true", default=False, help="run docker integration tests"
    )


def pytest_configure(config):
    config.addinivalue_line("markers", "docker: mark test as requiring docker containers")


def pytest_collection_modifyitems(config, items):
    if not config.getoption("--run-docker"):
        skip_docker = pytest.mark.skip(reason="need --run-docker option to run")
        for item in items:
            if "docker" in item.keywords:
                item.add_marker(skip_docker)


@pytest.fixture
def mock_env():
    """Clear application settings while keeping the OS usable by UI/worker threads."""
    operating_system = {name: os.environ[name] for name in (
        'SYSTEMROOT', 'WINDIR', 'USERPROFILE', 'HOME', 'HOMEDRIVE', 'HOMEPATH', 'TEMP', 'TMP', 'PATH'
    ) if name in os.environ}
    with patch.dict(os.environ, operating_system, clear=True):
        yield
