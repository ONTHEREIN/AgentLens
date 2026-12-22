"""外部 Trace 协议接入层（OTLP / OpenInference / GenAI SemConv）。"""

from .otel import (
    RECORDING_FORMAT,
    OtelIngestError,
    build_recording,
    create_otel_server,
    extract_case_id,
    extract_suite,
    flatten_attributes,
    import_otel_file,
    load_recording,
    save_recording,
    serve_otel,
    translate_otlp,
)

__all__ = [
    "RECORDING_FORMAT",
    "OtelIngestError",
    "build_recording",
    "create_otel_server",
    "extract_case_id",
    "extract_suite",
    "flatten_attributes",
    "import_otel_file",
    "load_recording",
    "save_recording",
    "serve_otel",
    "translate_otlp",
]
