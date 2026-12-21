import importlib.util
import io
import json
import sys
import types
from pathlib import Path
from unittest.mock import Mock

import pytest


@pytest.fixture
def plugin(monkeypatch):
    def module(name, **values):
        value = types.ModuleType(name)
        value.__dict__.update(values)
        monkeypatch.setitem(sys.modules, name, value)

    module(
        "agent.image_gen_provider",
        ImageGenProvider=object,
        error_response=lambda **kw: dict(success=False, **kw),
        success_response=lambda **kw: dict(success=True, **kw),
        resolve_aspect_ratio=lambda value: value,
    )
    module("agent.secret_scope", get_secret=lambda key: "synthetic-fixture")
    module("hermes_constants", get_hermes_home=lambda: Path("/unused-fixture"))
    module(
        "plugins.image_gen._common",
        collect_source_images=lambda primary, refs, limit: (
            ([primary] if primary else []) + (refs or [])
        ),
        materialize_image=lambda *a, **kw: ("/tmp/synthetic.png", None),
        record_token_usage=Mock(),
        size_for=lambda aspect: "1024x1024",
    )
    opened = []

    def open_image(ref):
        file = io.BytesIO(b"synthetic-image")
        opened.append(file)
        return file

    module("plugins.image_gen.openai", _named_bytes_io=open_image)

    class RateLimitError(Exception):
        status_code = 429

    client = Mock()
    client.__enter__ = Mock(return_value=client)
    client.__exit__ = Mock(return_value=False)
    response = types.SimpleNamespace(
        data=[types.SimpleNamespace(b64_json="fixture", url=None)], usage=None
    )
    client.images.generate.return_value = response
    client.images.edit.return_value = response
    factory = Mock(return_value=client)
    module("openai", OpenAI=factory, RateLimitError=RateLimitError)
    source = Path(__file__).parents[1] / "backend/images.py"
    spec = importlib.util.spec_from_file_location("image_modes_fixture", source)
    value = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(value)
    cfg = {"base_url": "https://gateway.example/v1", "timeout": 180}
    monkeypatch.setattr(value, "settings", lambda: cfg)
    return value, client, factory, RateLimitError, cfg, opened


@pytest.mark.parametrize(
    "mode,expected", [("regular", "gpt-image-2.5-flare"), ("complex", "gpt-image-2.5-sunburst")]
)
def test_mode_selects_exact_gateway_model(plugin, mode, expected):
    value, client, factory, _, _, _ = plugin
    result = value.OmniRouteImages().generate("Synthetic", mode=mode)
    assert result["success"]
    assert client.images.generate.call_args.kwargs["model"] == "codex/" + expected
    assert factory.call_args.kwargs["max_retries"] == 0
    assert client.images.generate.call_args.kwargs["timeout"] <= 180


def test_regular_fallback_only_after_definite_rate_limit(plugin):
    value, client, _, RateLimitError, _, _ = plugin
    response = client.images.generate.return_value
    client.images.generate.side_effect = [RateLimitError(), response]
    result = value.OmniRouteImages().generate("Synthetic")
    assert result["success"]
    assert result["extra"]["attempted_models"] == [value.REGULAR, value.COMPLEX]


@pytest.mark.parametrize("error", [TimeoutError(), RuntimeError("ambiguous failure")])
def test_ambiguous_failure_does_not_duplicate_job(plugin, error):
    value, client, *_ = plugin
    client.images.generate.side_effect = error
    assert not value.OmniRouteImages().generate("Synthetic")["success"]
    assert client.images.generate.call_count == 1


def test_complex_never_downgrades(plugin):
    value, client, _, RateLimitError, _, _ = plugin
    client.images.generate.side_effect = RateLimitError()
    assert not value.OmniRouteImages().generate("Synthetic", mode="complex")["success"]
    assert client.images.generate.call_count == 1


def test_local_edits_upload_bytes_and_close_files(plugin):
    value, client, _, _, _, opened = plugin
    assert value.OmniRouteImages().generate("Synthetic", image_url="/tmp/source.png")["success"]
    assert isinstance(client.images.edit.call_args.kwargs["image"], io.BytesIO)
    assert opened[0].closed
    client.images.generate.assert_not_called()


def test_configured_role_ids_are_respected(plugin):
    value, client, _, _, cfg, _ = plugin
    cfg["complex_model"] = "codex/explicit-complex"
    value.OmniRouteImages().generate("Synthetic", mode="complex")
    assert client.images.generate.call_args.kwargs["model"] == "codex/explicit-complex"


def test_invalid_endpoint_never_uses_default_paid_api(plugin):
    value, _, factory, _, cfg, _ = plugin
    cfg["base_url"] = ""
    assert value.OmniRouteImages().generate("Synthetic")["error_type"] == "configuration_error"
    factory.assert_not_called()


def test_registration_adds_complex_without_overriding_builtin(plugin):
    value, *_ = plugin
    ctx = Mock()
    value.register(ctx)
    registration = ctx.register_tool.call_args.kwargs
    assert registration["name"] == "image_generate_complex"
    assert registration.get("override", False) is False
    assert registration["schema"]["parameters"]["required"] == ["prompt"]


@pytest.fixture
def delivery(plugin, monkeypatch, tmp_path):
    value, *_ = plugin
    home = tmp_path / "test profile"
    current_home = [home]
    monkeypatch.setattr(sys.modules["hermes_constants"], "get_hermes_home", lambda: current_home[0])
    image = home / "cache/generated/images/omniroute_complex_test.png"
    image.parent.mkdir(parents=True)
    image.write_bytes(b"synthetic-image")
    media = types.ModuleType("gateway.platforms.base")
    extract = Mock(return_value=([], ""))
    media.BasePlatformAdapter = types.SimpleNamespace(extract_media=extract)
    monkeypatch.setitem(sys.modules, media.__name__, media)
    ctx = Mock()
    value.register(ctx)
    hooks = dict(call.args for call in ctx.register_hook.call_args_list)
    return image, current_home, extract, hooks


def test_complex_attachment_is_consumed_only_by_its_profile_session_and_turn(delivery):
    image, current_home, _, hooks = delivery
    remember = hooks["post_tool_call"]
    attach = hooks["transform_llm_output"]
    result = json.dumps({"success": True, "image": str(image)})
    remember(
        tool_name="image_generate_complex", result=result, status="ok", session_id="s", turn_id="t"
    )

    def finish(session="s", turn="t"):
        return attach(
            response_text="Complete.", platform="desktop", session_id=session, turn_id=turn
        )

    home = current_home[0]
    current_home[0] = home.parent / "another-profile"
    assert finish() is None
    current_home[0] = home
    assert finish(session="another-session") is None
    assert finish(turn="another-turn") is None
    assert finish() == f'Complete.\n\nMEDIA:"{image}"'
    assert finish() is None


@pytest.mark.parametrize(
    "tool,status,success,path_type",
    [
        ("image_generate", "ok", True, "own"),
        ("image_generate_complex", "error", True, "own"),
        ("image_generate_complex", "ok", False, "own"),
        ("image_generate_complex", "ok", True, "foreign"),
        ("image_generate_complex", "ok", True, "symlink"),
    ],
)
def test_delivery_ignores_regular_failure_and_files_outside_the_cache(
    delivery, tmp_path, tool, status, success, path_type
):
    image, _, _, hooks = delivery
    other = tmp_path / "other/cache/generated/images/omniroute_complex_foreign.png"
    other.parent.mkdir(parents=True)
    other.write_bytes(b"other-image")
    link = image.with_name("omniroute_complex_symlink.png")
    link.symlink_to(other)
    path = {"own": image, "foreign": other, "symlink": link}[path_type]
    hooks["post_tool_call"](
        tool_name=tool,
        result={"success": success, "image": str(path)},
        status=status,
        session_id="s",
        turn_id="t",
    )
    assert (
        hooks["transform_llm_output"](
            response_text="Complete.", platform="desktop", session_id="s", turn_id="t"
        )
        is None
    )


def test_delivery_uses_existing_native_attachment_once(delivery):
    image, _, extract, hooks = delivery
    result = {"success": True, "image": str(image)}
    hooks["post_tool_call"](
        tool_name="image_generate_complex", result=result, status="ok", session_id="s", turn_id="t"
    )
    extract.return_value = ([(str(image), False)], "Complete.")
    assert (
        hooks["transform_llm_output"](
            response_text=f"Complete.\n\nMEDIA:{image}",
            platform="desktop",
            session_id="s",
            turn_id="t",
        )
        is None
    )


@pytest.mark.parametrize(
    "header,mime,filename",
    [
        (b"\x89PNG\r\n\x1a\n", "image/png", "reference.png"),
        (b"\xff\xd8\xff", "image/jpeg", "reference.jpg"),
        (b"RIFF\x00\x00\x00\x00WEBP", "image/webp", "reference.webp"),
    ],
)
def test_upload_type_follows_bytes_instead_of_filename(plugin, header, mime, filename):
    value, *_ = plugin
    original = header + b"synthetic-payload"
    file = io.BytesIO(original)
    file.name = "wrong-extension.bin"
    file.seek(2)
    upload = value._reference_upload(file)
    assert upload == (filename, file, mime)
    assert file.getvalue() == original and file.tell() == 2
    assert file.name == "wrong-extension.bin"


def test_unknown_upload_preserves_native_handling(plugin):
    value, *_ = plugin
    file = io.BytesIO(b"unrecognized-image-format")
    file.seek(3)
    assert value._reference_upload(file) is file
    assert file.tell() == 3


@pytest.mark.parametrize("mode", ["regular", "complex"])
@pytest.mark.parametrize("count", [1, 2])
def test_mislabeled_references_keep_content_order_and_close(plugin, monkeypatch, mode, count):
    value, client, *_ = plugin
    payloads = [b"\xff\xd8\xffsynthetic-jpeg", b"RIFF\x00\x00\x00\x00WEBPsynthetic-webp"][:count]
    files = []

    def named_file(ref):
        file = io.BytesIO(payloads[len(files)])
        file.name = "upload.png"
        files.append(file)
        return file

    monkeypatch.setattr(value, "_named_bytes_io", named_file)
    result = value.OmniRouteImages().generate(
        "Synthetic", reference_image_urls=["/tmp/fixture.png"] * count, mode=mode
    )
    assert result["success"]
    uploaded = client.images.edit.call_args.kwargs["image"]
    uploaded = uploaded if isinstance(uploaded, list) else [uploaded]
    assert [item[2] for item in uploaded] == ["image/jpeg", "image/webp"][:count]
    assert [item[1] for item in uploaded] == files
    assert all(file.closed for file in files)
    client.images.generate.assert_not_called()


def test_mime_upload_rewinds_after_definite_rate_limit(plugin, monkeypatch):
    value, client, _, RateLimitError, _, _ = plugin
    file = io.BytesIO(b"\xff\xd8\xffsynthetic-jpeg")
    file.name = "upload.png"
    monkeypatch.setattr(value, "_named_bytes_io", lambda _: file)
    response = client.images.edit.return_value
    calls = []

    def edit(**kwargs):
        stream = kwargs["image"][1]
        assert stream.tell() == 0
        calls.append(stream.read())
        if len(calls) == 1:
            raise RateLimitError()
        return response

    client.images.edit.side_effect = edit
    assert value.OmniRouteImages().generate("Synthetic", image_url="/tmp/fixture.png")["success"]
    assert calls == [b"\xff\xd8\xffsynthetic-jpeg"] * 2
    assert file.closed
