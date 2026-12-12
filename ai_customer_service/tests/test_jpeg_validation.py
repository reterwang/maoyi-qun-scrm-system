"""JPEG compatibility using synthetic images only; no external services."""
import base64
from io import BytesIO
import json
from types import SimpleNamespace

from fastapi.testclient import TestClient
from PIL import Image
import pytest

from app.config import Settings
from app.input_images import input_image_data_url, prepare_input_images
from app.retrieval_media import image_info


TRAILER = bytes(range(24))


def jpeg_bytes(*, progressive=False):
    with BytesIO() as output, Image.new("RGB", (3, 2), (40, 80, 120)) as image:
        image.save(output, format="JPEG", progressive=progressive)
        return output.getvalue()


def chat_request(data):
    return {
        "input_format": "multimodal_v1",
        "conversation": {"conversation_id": "synthetic-jpeg-session"},
        "sender": {"sender_id": "synthetic-user"},
        "current_message": {
            "content": "Please explain this picture.",
            "message_ids": ["synthetic-image"],
            "images": [{
                "message_id": "synthetic-image", "mime_type": "image/jpeg",
                "data_url": "data:image/jpeg;base64," + base64.b64encode(data).decode(),
            }],
        },
        "recent_messages": [],
    }


@pytest.mark.parametrize("progressive", [False, True])
@pytest.mark.parametrize("trailer", [b"", TRAILER])
def test_decodable_jpeg_accepts_optional_trailer(progressive, trailer):
    assert image_info(jpeg_bytes(progressive=progressive) + trailer, "image/jpeg") == ("jpg", 3, 2)


@pytest.mark.parametrize("kind", ["fake", "missing_end", "truncated_scan"])
def test_damaged_jpeg_is_rejected(kind):
    data = jpeg_bytes()
    damaged = {
        "fake": b"\xff\xd8\xffnot-a-jpeg\xff\xd9",
        "missing_end": data[:-2],
        "truncated_scan": data[:100] + b"\xff\xd9",
    }[kind]
    with pytest.raises(ValueError):
        image_info(damaged, "image/jpeg")


def test_jpeg_dimensions_are_limited_before_pixel_decode():
    data = bytearray(jpeg_bytes())
    frame = data.index(b"\xff\xc0")
    data[frame + 5:frame + 9] = (10000).to_bytes(2, "big") * 2
    with pytest.raises(ValueError, match="dimensions"):
        image_info(bytes(data), "image/jpeg")


def test_jpeg_trailer_roundtrip_keeps_original_bytes_and_safe_trace(tmp_path):
    config = Settings(_env_file=None, input_media_dir=tmp_path)
    data = jpeg_bytes() + TRAILER
    incoming = chat_request(data)
    source = incoming["current_message"]["images"][0]["data_url"]
    prepared = prepare_input_images(incoming, "synthetic-jpeg-trace", config)
    image = prepared["current_message"]["images"][0]
    assert (image["width"], image["height"], image["byte_size"]) == (3, 2, len(data))
    assert source not in json.dumps(prepared)
    assert next(tmp_path.rglob("*.jpg")).read_bytes() == data
    assert input_image_data_url({**image, "trace_id": "synthetic-jpeg-trace"}, config) == source


@pytest.mark.parametrize("valid", [True, False])
def test_chat_accepts_jpeg_trailer_and_rejects_truncated_image(tmp_path, monkeypatch, valid):
    import app.main as main
    from app.trace_service import TraceService

    monkeypatch.setattr(main, "settings", Settings(_env_file=None, input_media_dir=tmp_path))
    received = []

    def invoke(state):
        received.append(state["request"])
        return {**state, "query": "synthetic question", "final_action": "clarify",
                "control_state": "clarification_required", "final_answer": "Which part?",
                "answer_level": "clarification", "auto_send": False}

    monkeypatch.setattr(main, "runtime_graph", SimpleNamespace(invoke=invoke))
    monkeypatch.setattr(main, "trace_service", SimpleNamespace(
        create=lambda *args, **kwargs: None, finish=lambda *args: None,
        response_from_state=TraceService.response_from_state,
    ))
    data = jpeg_bytes() + TRAILER if valid else jpeg_bytes()[:-2]
    client = TestClient(main.app)
    try:
        response = client.post("/api/chat", json=chat_request(data))
        assert response.status_code == (200 if valid else 422)
        if valid:
            assert len(received) == 1
            assert received[0]["current_message"]["images"][0]["width"] == 3
        else:
            assert response.json()["detail"] == "input_image_signature_invalid"
            assert received == []
    finally:
        client.close()
