"""Shared 1.8 model identity for discovery and inference."""

class ScanClientError(RuntimeError):
    """Raised when an API call or OCR job fails."""

SUPPORTED_BACKENDS = {"vllm-server", "rocm-transformers"}


def _identity(value: dict) -> dict:
    if (not isinstance(value, dict) or value.get("pipeline") != "v1.8"
            or value.get("model") != "PaddleOCR-VL-1.8-0.9B"
            or value.get("backend") not in SUPPORTED_BACKENDS
            or not isinstance(value.get("policy"), str) or not value["policy"].strip()):
        raise ScanClientError("Expected PaddleOCR-VL-1.8-0.9B with a known backend and recognition policy")
    return value


def cluster_identity(nodes: list[dict]) -> dict:
    if not nodes:
        raise ScanClientError("No OCR nodes")
    first = _identity(nodes[0].get("modelIdentity"))
    for node in nodes:
        if (node.get("modelIdentity") != first
                or node.get("pipeline_version", first["pipeline"]) != first["pipeline"]
                or node.get("vlm_backend", first["backend"]) != first["backend"]):
            raise ScanClientError("Inconsistent OCR model or policy")
    return first
