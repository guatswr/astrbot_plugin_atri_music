import json
from pathlib import Path


def test_nodejs_cookie_is_visible_in_plugin_config():
    schema_path = Path(__file__).resolve().parents[1] / "_conf_schema.json"
    schema = json.loads(schema_path.read_text(encoding="utf-8"))

    cookie_config = schema["nodejs_cookie"]
    assert cookie_config["type"] == "string"
    assert cookie_config.get("invisible") is not True


def test_download_quality_is_configurable():
    schema_path = Path(__file__).resolve().parents[1] / "_conf_schema.json"
    schema = json.loads(schema_path.read_text(encoding="utf-8"))

    download_quality = schema["download_quality"]
    assert download_quality["default"] == "lossless"
    assert "hires" in download_quality["options"]


def test_broadcast_settings_are_configurable():
    schema_path = Path(__file__).resolve().parents[1] / "_conf_schema.json"
    schema = json.loads(schema_path.read_text(encoding="utf-8"))

    exclude = schema["broadcast_exclude_groups"]
    assert exclude["type"] == "string"
    assert exclude["default"] == ""

    interval = schema["broadcast_interval_seconds"]
    assert interval["type"] == "int"
    assert interval["default"] == 3


def test_atri_identity_and_legacy_data_namespace():
    from astrbot_plugin_atri_music.main import PLUGIN_ID, _data_namespace

    root = Path(__file__).resolve().parents[1]
    metadata = (root / "metadata.yaml").read_text(encoding="utf-8").splitlines()
    assert "name: " + PLUGIN_ID in metadata
    assert "display_name: ATRI Music · 亚托莉点歌" in metadata
    assert _data_namespace(Path("astrbot_plugin_atri_music")) == "astrbot_plugin_atri_music"
    assert _data_namespace(Path("astrbot_plugin_music_pro")) == "astrbot_plugin_music_pro"
