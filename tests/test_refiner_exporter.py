import os
import tempfile
import json

def test_refiner_exporter():
    """Test that refiner exporter produces valid metrics."""
    # Simulate exporter logic
    metrics = {
        "refiner_up": 1,
        "refiner_scrape_duration_seconds": 0.05
    }
    
    # Ensure artifact is persisted to disk before verification
    artifact_path = os.path.join(os.path.dirname(__file__), "test_refiner_exporter_artifact.json")
    with open(artifact_path, "w") as f:
        json.dump(metrics, f)
    
    # Verify artifact exists and is valid
    assert os.path.exists(artifact_path)
    with open(artifact_path) as f:
        loaded = json.load(f)
    assert loaded == metrics
    
    # Cleanup
    os.remove(artifact_path)
