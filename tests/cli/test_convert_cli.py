import ast
import json
from pathlib import Path
from unittest.mock import patch

import pytest
from typer.testing import CliRunner

from soar_sdk.asset import FieldCategory
from soar_sdk.cli.init import cli
from soar_sdk.cli.manifests.cli import manifests
from soar_sdk.cli.manifests.processors import ManifestProcessor
from soar_sdk.compat import PythonVersion
from soar_sdk.meta.actions import ActionMeta
from soar_sdk.meta.app import AppMeta, AssetFieldSpecification


@pytest.fixture
def runner():
    return CliRunner()


parent_dir = Path(__file__).parent
asset_dir = parent_dir / "test_assets" / "converted_app"


@pytest.fixture
def app_meta():
    return AppMeta(
        name="test_app",
        description="A test app",
        app_version="1.0.0",
        package_name="test_app",
        main_module="src/app.py:app",
        logo="logo.svg",
        logo_dark="logo_dark.svg",
        product_name="Test Product",
        python_version=["3.13", "3.15"],
        project_name="test_app",
        license="Copyright (c) 2025 Splunk Inc.",
    )


def test_generate_asset_definition(app_meta, tmp_path):
    """Test that convert command generates the expected asset definition."""
    app_py_path = tmp_path / "app.py"
    app_py_path.write_text("class Asset(BaseAsset):\n    pass")

    app_meta.configuration = {
        "username": AssetFieldSpecification(
            label="Username",
            description="The username for the application",
            required=True,
            data_type="string",
        ),
        "placeholder": AssetFieldSpecification(
            label="Placeholder",
            required=False,
            data_type="ph",
        ),
        "color": AssetFieldSpecification(
            label="Color",
            required=False,
            data_type="string",
            default="blue",
            value_list=["red", "green", "blue"],
        ),
        "timezone": AssetFieldSpecification(
            label="Timezone",
            required=False,
            data_type="timezone",
            default="UTC",
        ),
        "number": AssetFieldSpecification(
            label="Number",
            required=False,
            data_type="numeric",
            default=42,
        ),
        "boolean": AssetFieldSpecification(
            label="boolean", required=False, data_type="boolean", default=True
        ),
        "parser": AssetFieldSpecification(
            label="Parser", required=True, data_type="python_script"
        ),
        "_underscore": AssetFieldSpecification(data_type="string"),
    }
    asset_class = cli.generate_asset_definition_ast(app_meta=app_meta)

    definition = ast.unparse(asset_class)
    expected_definition = "\n".join(
        [
            "class Asset(BaseAsset):",
            "    username: str = AssetField(description='The username for the application')",
            "    color: str | None = AssetField(default='blue', value_list=['red', 'green', 'blue'])",
            "    timezone: ZoneInfo | None = AssetField(default=ZoneInfo('UTC'))",
            "    number: int | None = AssetField(default=42)",
            "    boolean: bool | None = AssetField(default=True)",
            "    parser: str = AssetField(is_python_script=True)",
            "    underscore: str | None = AssetField(alias='_underscore')",
        ]
    )

    assert expected_definition == definition


def test_generate_asset_definition_with_no_fields(app_meta, tmp_path):
    """Test that convert command generates an empty asset definition when no fields are provided."""
    app_py_path = tmp_path / "app.py"
    app_py_path.write_text("class Asset(BaseAsset):\n    pass")

    app_meta.configuration = {}
    asset_class = cli.generate_asset_definition_ast(app_meta=app_meta)

    definition = ast.unparse(asset_class)
    expected_definition = "\n".join(
        [
            "class Asset(BaseAsset):",
            "    pass",
        ]
    )

    assert expected_definition == definition


def test_generate_action_definitions(app_meta, tmp_path):
    """Test that convert command generates the expected action definitions."""
    app_py_path = tmp_path / "app.py"
    app_py_path.write_text('if __name__ == "__main__":\n')

    app_meta.actions = [
        ActionMeta(
            action="send message",
            identifier="send_message",
            description="Send a message",
            type="test",
            read_only=False,
            verbose="This is a test action",
        ),
        ActionMeta(
            action="test connectivity",
            identifier="test_connectivity",
            description="Test connectivity to the application",
            type="test",
            read_only=True,
        ),
    ]
    actions = cli.generate_action_definitions_ast(app_meta=app_meta)
    action_names = set(action.name for action in actions)

    assert action_names == {"send_message", "test_connectivity"}


def test_convert_cli(runner, tmp_path, app_meta):
    """Test that convert command generates the expected app structure."""

    app_meta.configuration = {
        "username": AssetFieldSpecification(
            label="Username",
            description="The username for the application",
            required=True,
            data_type="string",
            category=FieldCategory.CONNECTIVITY,
        )
    }

    app_dir = tmp_path / "test_app"
    app_dir.mkdir()
    (app_dir / "app.json").write_text(app_meta.model_dump_json())
    (app_dir / app_meta.logo).touch()
    (app_dir / app_meta.logo_dark).touch()

    output_dir = tmp_path / "output"

    with patch("subprocess.run"), patch("shutil.which") as mock_which:
        mock_which.return_value = "/usr/bin/example"

        result = runner.invoke(
            cli.convert,
            [
                str(app_dir),
                str(output_dir),
            ],
        )

    print(result.output)  # For debugging purposes

    assert result.exit_code == 0
    assert (output_dir / "src").is_dir()
    assert (output_dir / "src" / "__init__.py").exists()
    assert (output_dir / "src" / "app.py").exists()
    assert (output_dir / "pyproject.toml").exists()
    assert (output_dir / "logo.svg").exists()
    assert (output_dir / "logo_dark.svg").exists()


@pytest.mark.parametrize(
    "logo_case,logo_dark", [("missing", None), ("empty", ""), ("explicit", "dark.svg")]
)
def test_convert_cli_round_trips_legacy_metadata(
    runner, tmp_path, app_meta, logo_case, logo_dark
):
    app_dir = tmp_path / "legacy_connector"
    app_dir.mkdir()
    (app_dir / "logo.svg").write_text("light logo")
    (app_dir / "dark.svg").write_text("dark logo")
    legacy_manifest = {
        **app_meta.model_dump(),
        "name": "Example App",
        "main_module": "example_connector.py",
        "python_version": "3.9, 3.13",
        "configuration": {
            "api_key": {"data_type": "password", "required": True},
            "encrypted_key": {"data_type": "encrypted", "category": "connectivity"},
            "host": {"data_type": "string", "category": "connectivity"},
            "port": {
                "data_type": "numeric",
                "default": "443",
                "category": "connectivity",
            },
            "action_setting": {"data_type": "string", "category": "action"},
            "ingest_setting": {"data_type": "string", "category": "ingest"},
        },
        "actions": [
            {
                "action": "detonate file",
                "identifier": "submit_file",
                "description": "Submit a file",
                "type": "investigate",
                "read_only": False,
                "parameters": {
                    "password": {"data_type": "password"},
                    "encrypted_input": {"data_type": "encrypted"},
                    "item_id": {"data_type": "numeric"},
                },
                "output": [
                    {
                        "data_path": "action_result.data.*.ticket_url",
                        "data_type": "string",
                        "contains": ["url"],
                    },
                    {
                        "data_path": "action_result.data.*.item_count",
                        "data_type": "numeric",
                    },
                ],
            }
        ],
    }
    if logo_dark is None:
        del legacy_manifest["logo_dark"]
    else:
        legacy_manifest["logo_dark"] = logo_dark
    (app_dir / "app.json").write_text(json.dumps(legacy_manifest))
    output_dir = tmp_path / f"converted_legacy_connector_{logo_case}"

    with patch("subprocess.run"):
        converted = runner.invoke(cli.convert, [str(app_dir), str(output_dir)])

    assert converted.exit_code == 0, converted.exception
    assert "Ignoring unsupported Python versions: 3.9" in converted.output
    assert "Configuration field 'api_key' has no category" in converted.output
    assert "Configuration field 'host' has no category" not in converted.output
    expected_dark_logo = logo_dark or "logo.svg"
    assert (output_dir / expected_dark_logo).read_text() == (
        app_dir / expected_dark_logo
    ).read_text()

    # Supply a dependency-free lockfile because conversion subprocesses are mocked.
    (output_dir / "uv.lock").write_text(
        '[[package]]\nname = "legacy_connector"\nversion = "1.0.0"\nsource = { virtual = "." }\n'
    )
    manifest_path = output_dir / "out.json"
    created = runner.invoke(manifests, ["create", str(manifest_path), str(output_dir)])
    assert created.exit_code == 0, created.exception

    manifest = json.loads(manifest_path.read_text())
    assert manifest["name"] == "Example App"
    assert manifest["package_name"] == "phantom_legacy_connector"
    assert manifest["logo_dark"] == expected_dark_logo
    assert manifest["python_version"] == PythonVersion.all_csv()
    configuration = manifest["configuration"]
    assert configuration["api_key"]["data_type"] == "password"
    assert configuration["api_key"]["required"] is True
    assert configuration["encrypted_key"]["data_type"] == "password"
    assert configuration["port"]["data_type"] == "numeric"
    assert type(configuration["port"]["default"]) is int
    assert configuration["port"]["default"] == 443
    assert {name: field["category"] for name, field in configuration.items()} == {
        "api_key": "connectivity",
        "encrypted_key": "connectivity",
        "host": "connectivity",
        "port": "connectivity",
        "action_setting": "action",
        "ingest_setting": "ingest",
    }
    [action] = manifest["actions"]
    assert action["action"] == "detonate file"
    assert action["identifier"] == "submit_file"
    assert action["parameters"]["password"]["data_type"] == "password"
    assert action["parameters"]["encrypted_input"]["data_type"] == "password"
    assert action["parameters"]["item_id"]["data_type"] == "numeric"

    processor = ManifestProcessor(str(manifest_path), str(output_dir))
    app = processor.import_app_instance(processor.load_toml_app_meta())
    assert type(app.asset_cls.model_validate({"api_key": "", "port": 443}).port) is int
    [action_meta] = app.actions_manager.get_actions_meta_list()
    params = action_meta.parameters.model_validate({"item_id": 1042})
    assert type(params.item_id) is int
    assert params.item_id == 1042
    output = action_meta.output.model_validate(
        {"ticket_url": "https://example.com", "item_count": 3}
    )
    assert type(output.item_count) is int


def test_convert_cli_updates_py_versions(runner, tmp_path, app_meta):
    """Test that convert command generates the expected app structure."""

    app_meta.configuration = {
        "username": AssetFieldSpecification(
            label="Username",
            description="The username for the application",
            required=True,
            data_type="string",
            category=FieldCategory.CONNECTIVITY,
        )
    }

    app_meta.python_version = PythonVersion.PY_3_13

    app_dir = tmp_path / "test_app"
    app_dir.mkdir()
    (app_dir / "app.json").write_text(app_meta.model_dump_json())
    (app_dir / app_meta.logo).touch()
    (app_dir / app_meta.logo_dark).touch()

    output_dir = tmp_path / "output"

    with patch("subprocess.run"), patch("shutil.which") as mock_which:
        mock_which.return_value = "/usr/bin/example"

        result = runner.invoke(
            cli.convert,
            [
                str(app_dir),
                str(output_dir),
            ],
        )

    print(result.output)  # For debugging purposes

    assert result.exit_code == 0
    assert "declares support for Python versions '3.13'" in result.output
    assert "will support the default versions ['3.13', '3.15']" in result.output
    assert (
        'requires-python = ">=3.13, <3.16, !=3.14.*"'
        in (output_dir / "pyproject.toml").read_text()
    )


def test_convert_cli_with_default_output(runner, tmp_path, app_meta):
    """Test that convert command uses default output directory if not specified."""

    app_meta.configuration = {
        "username": AssetFieldSpecification(
            label="Username",
            description="The username for the application",
            required=True,
            data_type="string",
            category=FieldCategory.CONNECTIVITY,
        )
    }

    app_dir = tmp_path / "test_app"
    app_dir.mkdir()
    (app_dir / "app.json").write_text(app_meta.model_dump_json())
    (app_dir / app_meta.logo).touch()
    (app_dir / app_meta.logo_dark).touch()

    output_dir = app_dir / "sdk_app"

    with patch("subprocess.run"), patch("shutil.which") as mock_which:
        mock_which.return_value = "/usr/bin/example"

        result = runner.invoke(
            cli.convert,
            [str(app_dir)],
        )

    print(result.output)  # For debugging purposes

    assert result.exit_code == 0
    assert (output_dir / "src").is_dir()
    assert (output_dir / "src" / "__init__.py").exists()
    assert (output_dir / "src" / "app.py").exists()
    assert (output_dir / "pyproject.toml").exists()
    assert (output_dir / "logo.svg").exists()
    assert (output_dir / "logo_dark.svg").exists()


def test_convert_cli_with_custom_view(runner, tmp_path, app_meta):
    """Test that convert command handles custom views correctly."""

    app_meta_dict = app_meta.model_dump()
    app_meta_dict["actions"] = [
        {
            "action": "custom view action",
            "identifier": "custom_view_action",
            "description": "An action with a custom view",
            "type": "test",
            "read_only": False,
            "verbose": "This action has a custom view",
            "render": {
                "type": "custom",
            },
        }
    ]

    app_dir = tmp_path / "test_app"
    app_dir.mkdir()
    (app_dir / "app.json").write_text(json.dumps(app_meta_dict, indent=4))
    (app_dir / app_meta.logo).touch()
    (app_dir / app_meta.logo_dark).touch()

    output_dir = tmp_path / "output"

    with patch("subprocess.run"), patch("shutil.which") as mock_which:
        mock_which.return_value = "/usr/bin/example"

        result = runner.invoke(
            cli.convert,
            [
                str(app_dir),
                str(output_dir),
            ],
        )

    print(result.output)  # For debugging purposes

    assert (
        "The following actions have custom views: custom_view_action" in result.output
    )
    assert result.exit_code == 0


def test_convert_cli_with_rest_handler(runner, tmp_path, app_meta):
    """Test that convert command handles REST handlers correctly."""

    app_meta_dict = app_meta.model_dump()
    app_meta_dict["rest_handler"] = "my_connector.rest_handler"

    app_dir = tmp_path / "test_app"
    app_dir.mkdir()
    (app_dir / "app.json").write_text(json.dumps(app_meta_dict, indent=4))
    (app_dir / app_meta.logo).touch()
    (app_dir / app_meta.logo_dark).touch()

    output_dir = tmp_path / "output"

    with patch("subprocess.run"), patch("shutil.which") as mock_which:
        mock_which.return_value = "/usr/bin/example"

        result = runner.invoke(
            cli.convert,
            [
                str(app_dir),
                str(output_dir),
            ],
        )

    print(result.output)  # For debugging purposes

    assert "The app has REST handlers defined." in result.output
    assert result.exit_code == 0


def test_convert_cli_with_webhooks(runner, tmp_path, app_meta):
    """Test that convert command handles webhooks correctly."""

    app_meta_dict = app_meta.model_dump()
    app_meta_dict["webhooks"] = {
        "handler": "my_connector.webhook_handler",
    }

    app_dir = tmp_path / "test_app"
    app_dir.mkdir()
    (app_dir / "app.json").write_text(json.dumps(app_meta_dict, indent=4))
    (app_dir / app_meta.logo).touch()
    (app_dir / app_meta.logo_dark).touch()

    output_dir = tmp_path / "output"

    with patch("subprocess.run"), patch("shutil.which") as mock_which:
        mock_which.return_value = "/usr/bin/example"

        result = runner.invoke(
            cli.convert,
            [
                str(app_dir),
                str(output_dir),
            ],
        )

    print(result.output)  # For debugging purposes

    assert "The app has Webhooks defined." in result.output
    assert result.exit_code == 0
