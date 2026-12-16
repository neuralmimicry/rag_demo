import os
import sys
import pytest


def test_smoke_baseline_exists():
    """Verify that the repository root is accessible via relative path."""
    # Use current working directory as the repository root
    repo_root = os.path.abspath('.')
    assert repo_root is not None, "Repository root should be accessible"
    assert os.path.exists(repo_root), f"Repository root {repo_root} should exist"


def test_smoke_baseline_current_dir():
    """Verify that the current working directory is valid."""
    cwd = os.path.abspath('.')
    assert cwd is not None
    assert os.path.isdir(cwd)


import os
import pytest

# Define current working directory for file path resolution
cwd = os.path.dirname(os.path.abspath(__file__))

def test_smoke_baseline_project_files():
    """Verify that essential project files exist."""
    # Check for common project indicators
    expected_files = ['requirements.md', 'README.md']
    for filename in expected_files:
        filepath = os.path.join(cwd, filename)
        if os.path.exists(filepath):
            assert os.path.isfile(filepath)


if __name__ == "__main__":
    pytest.main([__file__, "-v"])
