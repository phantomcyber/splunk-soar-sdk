import ast
import tomllib
from unittest.mock import Mock

import jinja2 as j2
import pytest

from soar_sdk.code_renderers import (
    app_renderer,
    asset_renderer,
    pre_commit_renderer,
    toml_renderer,
)
from soar_sdk.code_renderers.renderer import Renderer
from soar_sdk.compat import PythonVersion


class ConcreteRenderer(Renderer[str]):
    """Concrete implementation of Renderer for testing purposes."""

    def render(self) -> str:
        return f"Rendered: {self.context}"


def test_init_with_default_jinja_env():
    """Test initialization with default Jinja2 environment."""
    context = "test_context"
    renderer = ConcreteRenderer(context)

    assert renderer.context == context
    assert isinstance(renderer.jinja_env, j2.Environment)
    assert renderer.render() == "Rendered: test_context"


def test_init_with_custom_jinja_env():
    """Test initialization with custom Jinja2 environment."""
    context = "test_context"
    custom_env = j2.Environment(loader=j2.DictLoader({}))
    renderer = ConcreteRenderer(context, custom_env)

    assert renderer.context == context
    assert renderer.jinja_env is custom_env
    assert renderer.render() == "Rendered: test_context"


@pytest.fixture
def mock_jinja_env():
    mock_env = Mock(spec=j2.Environment)
    mock_env.get_template.return_value.render.return_value = "Rendered content"
    return mock_env


def test_app_renderer():
    context = app_renderer.AppContext(
        name="test_app",
        app_type="ingestion",
        logo="logo.png",
        logo_dark="logo_dark.png",
        product_vendor="Test Vendor",
        product_name="Test Product",
        publisher="Test Publisher",
        appid="test_app_123",
        fips_compliant=True,
        app_content=[
            ast.ClassDef(
                name="Asset",
                bases=[ast.Name(id="BaseAsset", ctx=ast.Load())],
                body=[ast.Pass()],
                decorator_list=[],
            ),
        ],
    )

    renderer = app_renderer.AppRenderer(context)
    rendered = renderer.render()

    classes = [
        statement for statement in rendered.body if isinstance(statement, ast.ClassDef)
    ]
    class_names = set(cls.name for cls in classes)
    assert class_names == {"Asset"}

    assignments = [
        statement for statement in rendered.body if isinstance(statement, ast.Assign)
    ]
    assignment_names = set(
        target.id
        for assign in assignments
        for target in assign.targets
        if isinstance(target, ast.Name)
    )
    assert assignment_names == {"logger", "app"}

    main_check = next(
        (stmt for stmt in rendered.body if isinstance(stmt, ast.If)), None
    )
    assert main_check is not None


def test_app_renderer_imports_action_lock_when_used():
    context = app_renderer.AppContext(
        name="test_app",
        app_type="ingestion",
        logo="logo.png",
        logo_dark="logo_dark.png",
        product_vendor="Test Vendor",
        product_name="Test Product",
        publisher="Test Publisher",
        appid="test_app_123",
        fips_compliant=True,
        app_content=[
            ast.Expr(
                value=ast.Call(
                    func=ast.Name(id="ActionLock", ctx=ast.Load()),
                    args=[],
                    keywords=[],
                )
            )
        ],
    )

    rendered = app_renderer.AppRenderer(context).render()
    imports = [
        statement
        for statement in rendered.body
        if isinstance(statement, ast.ImportFrom)
        and statement.module == "soar_sdk.meta.actions"
    ]

    assert len(imports) == 1
    assert [alias.name for alias in imports[0].names] == ["ActionLock"]


def test_toml_renderer(mock_jinja_env):
    context = toml_renderer.TomlContext(
        name="test_app",
        version="1.0.0",
        description="A test application",
        uv_index="https://fake-index.com/simple",
        copyright="2023 Test Company",
        python_versions=PythonVersion.all(),
    )

    context_dict = context.to_dict()
    assert context_dict["requires_python"] == PythonVersion.to_requires_python(
        context.python_versions
    )
    assert [str(py) for py in PythonVersion.all()] == context_dict["python_versions"]

    renderer = toml_renderer.TomlRenderer(context, mock_jinja_env)
    rendered = renderer.render()
    mock_jinja_env.get_template.assert_called_once_with("pyproject.toml.jinja")
    assert rendered == "Rendered content"


def test_toml_renderer_treats_scaffold_metadata_as_values():
    context = toml_renderer.TomlContext(
        name="test_app",
        version="1.0.0",
        description='A description with "quotes", Unicode ☃, and\nmultiple lines.',
        uv_index="https://example.test/simple",
        copyright='Example "license"',
        python_versions=[PythonVersion.PY_3_13],
        authors=['An "author"'],
        dependencies=['requests; python_version >= "3.13"'],
    )
    project = tomllib.loads(toml_renderer.TomlRenderer(context).render())["project"]
    assert project["description"] == context.description
    assert project["license"] == context.copyright
    assert project["authors"] == [{"name": context.authors[0]}]
    assert project["dependencies"] == context.dependencies


def test_pre_commit_config_renderer(mock_jinja_env):
    context = pre_commit_renderer.PreCommitConfigContext(private=True)

    context_dict = context.to_dict()
    assert context_dict == {"private": True}

    renderer = pre_commit_renderer.PreCommitConfigRenderer(context, mock_jinja_env)
    rendered = renderer.render()
    mock_jinja_env.get_template.assert_called_once_with("pre-commit-config.yaml.jinja")
    assert rendered == "Rendered content"


def test_pre_commit_config_private_omits_static_tests():
    context = pre_commit_renderer.PreCommitConfigContext(private=True)
    rendered = pre_commit_renderer.PreCommitConfigRenderer(context).render()

    assert "- id: release-notes" in rendered
    assert "- id: static-tests" not in rendered


def test_pre_commit_config_public_includes_static_tests():
    context = pre_commit_renderer.PreCommitConfigContext(private=False)
    rendered = pre_commit_renderer.PreCommitConfigRenderer(context).render()

    assert "- id: release-notes" in rendered
    assert "- id: static-tests" in rendered


@pytest.mark.parametrize(
    ("data_type", "is_str", "py_type"),
    (
        ("string", True, "str"),
        ("password", True, "str"),
        ("python_script", True, "str"),
        ("numeric", False, "int"),
        ("boolean", False, "bool"),
    ),
)
def test_asset_context_properties(data_type: str, is_str: bool, py_type: str):
    """Test AssetContext properties."""
    context = asset_renderer.AssetContext(
        name="test_field",
        description="Test field description",
        required=True,
        default="default_value",
        data_type=data_type,
        value_list=["option1", "option2"],
    )

    assert context.is_str is is_str
    assert context.py_type == py_type


def test_asset_renderer():
    """Test AssetRenderer with asset fields context."""
    asset_fields = [
        asset_renderer.AssetContext(
            name="username",
            description="Username for authentication",
            required=True,
            default=None,
            data_type="string",
            value_list=None,
        ),
        asset_renderer.AssetContext(
            name="port",
            description="Port number",
            required=False,
            default=443,
            data_type="numeric",
            value_list=None,
        ),
        asset_renderer.AssetContext(
            name="parser",
            description="Python parser",
            required=True,
            default=None,
            data_type="python_script",
            value_list=None,
        ),
    ]

    renderer = asset_renderer.AssetRenderer(asset_fields)
    rendered = renderer.render_ast()
    asset_class = next(rendered)

    expected_output = "\n".join(
        [
            "class Asset(BaseAsset):",
            "    username: str = AssetField(description='Username for authentication')",
            "    port: int | None = AssetField(description='Port number', default=443)",
            "    parser: str = AssetField(description='Python parser', is_python_script=True)",
        ]
    )

    assert ast.unparse(asset_class) == expected_output
