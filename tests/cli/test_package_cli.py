import hashlib
import json
import tarfile
from pathlib import Path
from shutil import copytree
from unittest.mock import AsyncMock, patch
from urllib.parse import urlparse

import httpx2
import pytest
import toml
from typer.testing import CliRunner

from soar_sdk import __version__
from soar_sdk.cli.package.cli import package
from soar_sdk.cli.package.utils import (
    phantom_get_login_session,
    phantom_get_token_session,
    phantom_install_app,
)
from soar_sdk.cli.path_utils import context_directory
from soar_sdk.meta.dependencies import UvSourceDirectory, UvWheel

runner = CliRunner()


def test_package_build_command(wheel_resp_mock, sdist_build_mock, tmp_path: Path):
    example_app = Path.cwd() / "tests/example_app"
    destination = tmp_path / "example_app.tgz"

    # Create the patch for hash validation
    with (
        context_directory(tmp_path),
        patch.object(UvWheel, "validate_hash", return_value=None),
    ):
        result = runner.invoke(
            package,
            [
                "build",
                example_app.as_posix(),
            ],
        )

    assert result.exit_code == 0, result.stdout
    assert destination.is_file()
    # Verify our mock was called
    assert wheel_resp_mock.called


def test_package_build_command_specifying_outdir(
    wheel_resp_mock, sdist_build_mock, tmp_path: Path
):
    example_app = Path.cwd() / "tests/example_app"
    destination = tmp_path / "example_app.tgz"

    fake_wheel = tmp_path / "fake.whl"
    with fake_wheel.open("wb") as whl:
        whl.write(b"deadbeef")

    # Create the patch for hash validation
    with patch.object(UvWheel, "validate_hash", return_value=None):
        result = runner.invoke(
            package,
            [
                "build",
                "--output-file",
                destination.as_posix(),
                example_app.as_posix(),
                "--with-sdk-wheel-from",
                fake_wheel.as_posix(),
            ],
        )

    assert result.exit_code == 0
    assert destination.is_file()
    # Verify our mock was called
    assert wheel_resp_mock.called


def set_up_install_request_responses(mocked_session):
    """
    Setting up the expected responses for the mocked session that the install command expects.
    """
    mock_get = mocked_session.get
    mock_get.return_value.cookies.get_dict.return_value = {
        "csrftoken": "mocked_csrf_token"
    }

    mock_post = mocked_session.post
    mock_post.return_value.cookies.get_dict.return_value = {
        "csrftoken": "mocked_csrf_token",
        "sessionid": "mocked_session_id",
    }
    return mock_get, mock_post


@pytest.mark.httpx2(assert_all_called=False)
def test_install_command(mock_install_client, app_tarball: Path):
    result = runner.invoke(
        package,
        [
            "install",
            app_tarball.as_posix(),
            "10.1.23.4",
            "--username",
            "admin",
        ],
        input="test_password",
    )

    assert result.exit_code == 0

    assert mock_install_client.get("/").called
    assert mock_install_client.post("app_install").called

    app_install_call = mock_install_client.post("app_install")
    assert app_install_call.call_count == 1
    expected_csrf_header = "fake_csrf_token"
    assert (
        app_install_call.calls[0].request.headers.get("X-CSRFToken", "")
        == expected_csrf_header
    )


@pytest.mark.httpx2(assert_all_called=False)
def test_install_username_prompt_password_env_var(
    mock_install_client, app_tarball: Path, monkeypatch
):
    monkeypatch.setenv("PHANTOM_PASSWORD", "test_password")
    result = runner.invoke(
        package,
        [
            "install",
            app_tarball.as_posix(),
            "https://10.1.23.4",
        ],
        input="admin",
    )
    assert result.exit_code == 0


@pytest.mark.httpx2(assert_all_called=False)
def test_install_username_password_env_vars(
    mock_install_client, app_tarball: Path, monkeypatch
):
    monkeypatch.setenv("PHANTOM_USERNAME", "env_admin")
    monkeypatch.setenv("PHANTOM_PASSWORD", "env_password")
    result = runner.invoke(
        package,
        [
            "install",
            app_tarball.as_posix(),
            "10.1.23.4",
        ],
    )
    assert result.exit_code == 0

    csrf_request = mock_install_client.get("/").calls[0].request
    assert (
        csrf_request.headers["Authorization"]
        == "Basic ZW52X2FkbWluOmVudl9wYXNzd29yZA=="
    )


@pytest.mark.httpx2(assert_all_called=False)
def test_install_with_ph_auth_token(
    mock_install_client, app_tarball: Path, monkeypatch
):
    monkeypatch.setenv("PH_AUTH_TOKEN", "my_secret_token")
    result = runner.invoke(
        package,
        [
            "install",
            app_tarball.as_posix(),
            "10.1.23.4",
        ],
    )
    assert result.exit_code == 0

    # Verify the token was sent as a header
    app_install_call = mock_install_client.post("app_install")
    assert app_install_call.call_count == 1
    assert (
        app_install_call.calls[0].request.headers.get("ph-auth-token", "")
        == "my_secret_token"
    )


@pytest.mark.httpx2(assert_all_called=False)
def test_install_with_soar_instance_env_var(
    mock_install_client, app_tarball: Path, monkeypatch
):
    monkeypatch.setenv("SOAR_INSTANCE", "10.1.23.4")
    monkeypatch.setenv("PH_AUTH_TOKEN", "my_secret_token")
    result = runner.invoke(
        package,
        [
            "install",
            app_tarball.as_posix(),
        ],
    )
    assert result.exit_code == 0


@pytest.mark.parametrize("use_token", [False, True])
@pytest.mark.parametrize("insecure", [False, True])
def test_install_tls_verification(
    app_tarball: Path, monkeypatch, use_token: bool, insecure: bool
):
    monkeypatch.setenv("PHANTOM_USERNAME", "admin")
    monkeypatch.setenv("PHANTOM_PASSWORD", "password")
    if use_token:
        monkeypatch.setenv("PH_AUTH_TOKEN", "token")
    else:
        monkeypatch.delenv("PH_AUTH_TOKEN", raising=False)

    response = httpx2.Response(
        200,
        headers={"Set-Cookie": "csrftoken=csrf-token"},
        request=httpx2.Request("GET", "https://10.1.23.4/"),
    )
    install_response = httpx2.Response(
        201,
        request=httpx2.Request("POST", "https://10.1.23.4/app_install"),
    )

    with patch(
        "soar_sdk.cli.package.utils.httpx2.AsyncClient", autospec=True
    ) as mock_client_class:
        client = mock_client_class.return_value.__aenter__.return_value
        client.get = AsyncMock(return_value=response)
        client.post = AsyncMock(return_value=install_response)
        client.cookies = httpx2.Cookies()
        client.base_url = httpx2.URL("https://10.1.23.4")

        args = ["install", app_tarball.as_posix(), "10.1.23.4"]
        if insecure:
            args.append("--insecure")
        result = runner.invoke(package, args)

    assert result.exit_code == 0, result.stdout
    client_kwargs = mock_client_class.call_args.kwargs
    assert client_kwargs["verify"] is not insecure
    if use_token:
        assert client_kwargs["headers"] == {"ph-auth-token": "token"}
    else:
        assert client_kwargs["auth"] == ("admin", "password")


@pytest.mark.asyncio
async def test_token_session_csrf_token_missing(httpx2_mock):
    httpx2_mock.get("https://10.1.23.4/").respond(status_code=200)
    with pytest.raises(RuntimeError, match="Could not obtain CSRF token"):
        async with phantom_get_token_session("https://10.1.23.4", "some_token"):
            pass


@pytest.mark.httpx2(assert_all_called=False)
def test_install_command_with_post_error(mock_install_client, app_tarball: Path):
    mock_install_client.post("app_install").respond(
        json={"status": "failed"}, status_code=403
    )

    result = runner.invoke(
        package,
        [
            "install",
            app_tarball.as_posix(),
            "10.1.23.4",
            "--username",
            "admin",
        ],
        input="test_password",
    )

    assert result.exit_code != 0


def test_install_incorrect_file_path():
    result = runner.invoke(package, ["install", "random", "10.1.23.4"])
    assert result.exit_code != 0


def test_install_app_tarball_not_file():
    example_app = Path.cwd() / "tests/example_app"
    result = runner.invoke(package, ["install", example_app.as_posix(), "10.1.23.4"])
    assert result.exit_code != 0


@pytest.mark.asyncio
async def test_csrf_token_missing(httpx2_mock):
    httpx2_mock.get("https://10.1.23.4/").respond(status_code=200)
    with pytest.raises(RuntimeError, match="Could not obtain CSRF token"):
        async with phantom_get_login_session("https://10.1.23.4", "admin", "password"):
            pass


@pytest.mark.asyncio
async def test_csrf_token_not_in_cookies():
    async with httpx2.AsyncClient(base_url="https://10.1.23.4") as client:
        with pytest.raises(RuntimeError, match="CSRF token not found"):
            await phantom_install_app(client, "/app_install", {"file": b"test"})


def test_package_build_with_app_templates(
    wheel_resp_mock, sdist_build_mock, tmp_path: Path
):
    example_app = Path.cwd() / "tests/example_app"
    destination = tmp_path / "example_app.tgz"

    with (
        context_directory(tmp_path),
        patch.object(UvWheel, "validate_hash", return_value=None),
    ):
        result = runner.invoke(
            package,
            [
                "build",
                example_app.as_posix(),
            ],
        )

    assert result.exit_code == 0
    assert "Adding app templates to package" in result.stdout

    # Verify templates are in the tarball
    with tarfile.open(destination, "r:gz") as tar:
        members = tar.getnames()
        assert any("templates/reverse_string.html" in name for name in members)


def test_package_build_with_sdk_templates(
    wheel_resp_mock, sdist_build_mock, tmp_path: Path
):
    example_app = Path.cwd() / "tests/example_app"
    destination = tmp_path / "example_app.tgz"

    with (
        context_directory(tmp_path),
        patch.object(UvWheel, "validate_hash", return_value=None),
    ):
        result = runner.invoke(
            package,
            [
                "build",
                example_app.as_posix(),
            ],
        )

        assert result.exit_code == 0
        assert "Adding SDK base template to package" in result.stdout

        with tarfile.open(destination, "r:gz") as tar:
            members = tar.getnames()
            # Check for the specific base template file
            assert any("templates/base/base_template.html" in name for name in members)


def test_package_build_writes_manifest_wheel_paths(
    wheel_resp_mock, sdist_build_mock, tmp_path: Path
) -> None:
    """Ensure built package includes a manifest with real wheel filenames."""
    example_app = Path.cwd() / "tests/example_app"
    destination = tmp_path / "example_app.tgz"

    local_wheel = "local-sdk-1.0.0.whl"

    with (
        context_directory(tmp_path),
        patch.object(UvWheel, "validate_hash", return_value=None),
        patch.object(UvSourceDirectory, "build", return_value=(local_wheel, b"data")),
    ):
        result = runner.invoke(
            package,
            [
                "build",
                example_app.as_posix(),
            ],
        )

    assert result.exit_code == 0, result.stdout

    with tarfile.open(destination, "r:gz") as tar:
        manifest_member = next(
            (m for m in tar.getmembers() if m.name.endswith("manifest.json")), None
        )
        assert manifest_member is not None

        manifest_file = tar.extractfile(manifest_member)
        assert manifest_file is not None

        manifest = json.loads(manifest_file.read())

    expected_path = f"wheels/shared/{local_wheel}"
    assert manifest["packaged_by"] == f"splunk-soar-sdk {__version__}"
    expected_wheel = {
        "module": "splunk-soar-sdk",
        "input_file": expected_path,
        "input_file_aarch64": expected_path,
    }
    for py_version in ["313", "315"]:
        section = f"pip{py_version}_dependencies"
        for wheel in manifest[section]["wheel"]:
            print(wheel)
            if wheel == expected_wheel:
                break
        else:
            raise AssertionError(f"Expected wheel not found in {section}")


def test_package_build_includes_readme(
    wheel_resp_mock, sdist_build_mock, tmp_path: Path
):
    example_app = Path.cwd() / "tests/example_app"
    destination = tmp_path / "example_app.tgz"

    with (
        context_directory(tmp_path),
        patch.object(UvWheel, "validate_hash", return_value=None),
    ):
        result = runner.invoke(
            package,
            [
                "build",
                example_app.as_posix(),
            ],
        )

    assert result.exit_code == 0
    assert "Adding README.md to package" in result.stdout
    assert "Adding LICENSE to package" in result.stdout
    assert "Adding NOTICE to package" in result.stdout

    with tarfile.open(destination, "r:gz") as tar:
        members = tar.getnames()
        assert any("README.md" in name for name in members)
        assert any("LICENSE" in name for name in members)
        assert any("NOTICE" in name for name in members)


def test_package_build_includes_release_notes(
    wheel_resp_mock, sdist_build_mock, tmp_path: Path
):
    example_app = Path.cwd() / "tests/example_app"
    destination = tmp_path / "example_app.tgz"

    with (
        context_directory(tmp_path),
        patch.object(UvWheel, "validate_hash", return_value=None),
    ):
        result = runner.invoke(
            package,
            [
                "build",
                example_app.as_posix(),
            ],
        )

    assert result.exit_code == 0
    assert "Adding release notes to package" in result.stdout

    with tarfile.open(destination, "r:gz") as tar:
        members = tar.getnames()
        assert any("release_notes/v1.md" in name for name in members)


def test_package_build_without_readme(
    wheel_resp_mock, sdist_build_mock, tmp_path: Path
):
    example_app = Path.cwd() / "tests/example_app"

    with (
        context_directory(tmp_path),
        patch.object(UvWheel, "validate_hash", return_value=None),
        patch("soar_sdk.cli.package.cli.APP_README") as mock_app_readme,
    ):
        mock_app_readme.exists.return_value = False

        result = runner.invoke(
            package,
            [
                "build",
                example_app.as_posix(),
            ],
        )

    assert result.exit_code == 0
    assert "Adding README to package" not in result.stdout


def test_package_build_without_release_notes(
    wheel_resp_mock, sdist_build_mock, tmp_path: Path
):
    example_app = Path.cwd() / "tests/example_app"

    with (
        context_directory(tmp_path),
        patch.object(UvWheel, "validate_hash", return_value=None),
        patch("soar_sdk.cli.package.cli.APP_RELEASE_NOTES") as mock_release_notes,
    ):
        mock_release_notes.exists.return_value = False

        result = runner.invoke(
            package,
            [
                "build",
                example_app.as_posix(),
            ],
        )

    assert result.exit_code == 0
    assert "Adding release notes to package" not in result.stdout


def test_package_build_without_app_templates(
    wheel_resp_mock, sdist_build_mock, tmp_path: Path
):
    example_app = Path.cwd() / "tests/example_app"

    with (
        context_directory(tmp_path),
        patch.object(UvWheel, "validate_hash", return_value=None),
        patch("soar_sdk.cli.package.cli.APP_TEMPLATES") as mock_app_templates,
    ):
        # Mock APP_TEMPLATES to not exist
        mock_app_templates.exists.return_value = False

        result = runner.invoke(
            package,
            [
                "build",
                example_app.as_posix(),
            ],
        )

    assert result.exit_code == 0
    # Should NOT contain the app templates message
    assert "Adding app templates to package" not in result.stdout
    assert "Adding SDK base template to package" in result.stdout


def test_uv_lock_matches_declared_index():
    """Test that uv.lock contains wheel URLs matching the app's declared uv_index.

    This integration test verifies that when an app declares a uv_index in pyproject.toml,
    the uv.lock file contains wheel URLs consistent with that index declaration.
    For PyPI, wheels come from files.pythonhosted.org (PyPI's CDN).
    For custom indexes, wheels would come from that custom index's domain.
    """
    # Use the example app which has both pyproject.toml and uv.lock
    example_app = Path.cwd() / "tests/example_app"

    # Read the declared index from pyproject.toml
    with (example_app / "pyproject.toml").open() as f:
        pyproject = toml.load(f)

    declared_index = pyproject["tool"]["uv"]["index"][0]["url"]

    # Read the uv.lock file
    with (example_app / "uv.lock").open() as f:
        uv_lock = toml.load(f)

    # Verify that at least some packages have wheel URLs
    packages_with_wheels = [
        pkg
        for pkg in uv_lock.get("package", [])
        if pkg.get("wheels") and any("url" in wheel for wheel in pkg["wheels"])
    ]

    assert len(packages_with_wheels) > 0, (
        "uv.lock should contain packages with wheel URLs"
    )

    # For PyPI (the default), wheel URLs should come from PyPI's CDN (files.pythonhosted.org)
    # This verifies that the declared index in pyproject.toml is being used by uv
    if "pypi.python.org" in declared_index or "pypi.org" in declared_index:
        # Check a few packages to ensure they have PyPI CDN URLs
        for pkg in packages_with_wheels[:3]:  # Check first 3 packages
            for wheel in pkg["wheels"]:
                if "url" in wheel:
                    wheel_url = wheel["url"]
                    # PyPI wheels come from files.pythonhosted.org
                    assert (
                        "files.pythonhosted.org" in wheel_url or "pypi.org" in wheel_url
                    ), f"Package {pkg['name']}: Expected PyPI CDN URL, got: {wheel_url}"
                    break
    else:
        # For custom indexes, verify wheel URLs come from that index's domain
        declared_domain = urlparse(declared_index).netloc
        for pkg in packages_with_wheels[:3]:
            for wheel in pkg["wheels"]:
                if "url" in wheel:
                    wheel_url = wheel["url"]
                    wheel_domain = urlparse(wheel_url).netloc
                    assert declared_domain in wheel_domain, (
                        f"Package {pkg['name']}: Expected custom index domain {declared_domain}, got: {wheel_url}"
                    )
                    break


def test_package_build_fetches_from_custom_index(
    wheel_resp_mock, sdist_build_mock, tmp_path: Path
):
    """Test that package building fetches wheels from the declared custom index.

    This test verifies that when building a package, wheels are fetched from the
    index URLs specified in the uv.lock file, and the process completes successfully.
    """
    example_app = Path.cwd() / "tests/example_app"
    destination = tmp_path / "example_app.tgz"

    with (
        context_directory(tmp_path),
        patch.object(UvWheel, "validate_hash", return_value=None),
    ):
        result = runner.invoke(
            package,
            [
                "build",
                example_app.as_posix(),
            ],
        )

    assert result.exit_code == 0
    assert destination.is_file()
    # Verify that wheel downloads were attempted (mocked by wheel_resp_mock)
    assert wheel_resp_mock.called


@pytest.mark.parametrize("credentials", ["index-url", "netrc", "missing"])
def test_package_build_enforces_locked_private_index_authentication(
    httpx2_mock, sdist_build_mock, tmp_path, monkeypatch, mocker, credentials
):
    example_app = tmp_path / "authenticated_index_app"
    copytree(Path("tests/example_app"), example_app)
    lockfile = example_app / "uv.lock"
    locked = toml.loads(lockfile.read_text())
    artifact_content = b"test dependency wheel"
    artifact_hash = f"sha256:{hashlib.sha256(artifact_content).hexdigest()}"
    for dependency in locked["package"]:
        for wheel in dependency.get("wheels", []):
            wheel["hash"] = artifact_hash
        if dependency["name"] == "annotated-types":
            dependency["source"]["registry"] = "https://registry.example.org/simple/"
            wheel = dependency["wheels"][0]
            wheel_name = wheel["url"].rsplit("/", 1)[1]
            private_url = f"https://registry.example.org/artifacts/{wheel_name}"
            wheel["url"] = private_url
    lockfile.write_text(toml.dumps(locked))

    system_config = tmp_path / "system" / "uv" / "uv.toml"
    system_config.parent.mkdir(parents=True)
    netrc_file = tmp_path / "credentials.netrc"
    userinfo = "user:pass@" if credentials == "index-url" else ""
    auth_policy = 'authenticate = "always"\n' if credentials == "missing" else ""
    system_config.write_text(
        f'[[index]]\nurl = "https://{userinfo}registry.example.org/simple"\n'
        f"{auth_policy}"
        '[[index]]\nurl = "https://unused.example.org/simple"\n'
        'authenticate = "always"\n'
    )
    if credentials == "netrc":
        netrc_file.write_text("machine registry.example.org login user password pass\n")
        netrc_file.chmod(0o600)
    monkeypatch.setenv("NETRC", str(netrc_file))
    monkeypatch.setenv("XDG_CONFIG_DIRS", str(system_config.parent.parent))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "user"))
    monkeypatch.delenv("UV_CONFIG_FILE", raising=False)
    monkeypatch.delenv("UV_NO_CONFIG", raising=False)

    if credentials != "missing":
        private_route = httpx2_mock.get(
            private_url, headers__contains={"Authorization": "Basic dXNlcjpwYXNz"}
        ).respond(content=artifact_content)
        if credentials == "netrc":
            httpx2_mock.get(private_url).respond(status_code=401)
        public_route = httpx2_mock.get(url__regex=r".+/.+\.whl").respond(
            content=artifact_content
        )
    output = tmp_path / "app.tgz"
    sdk_wheel = tmp_path / f"splunk_soar_sdk-{__version__}-py3-none-any.whl"
    sdk_wheel.write_bytes(b"test SDK wheel")

    send = mocker.spy(httpx2.AsyncClient, "send")
    result = runner.invoke(
        package,
        [
            "build",
            str(example_app),
            "--output-file",
            str(output),
            "--with-sdk-wheel-from",
            str(sdk_wheel),
        ],
    )

    if credentials == "missing":
        send.assert_not_called()
        assert not output.exists()
        assert result.exit_code == 2
        assert "A locked package index requires credentials" in result.stderr
        assert "registry.example.org" not in result.stderr
        return

    assert result.exit_code == 0, result.exception
    assert private_route.call_count == 1
    assert all(
        "Authorization" not in call.request.headers for call in public_route.calls
    )
    with tarfile.open(output) as archive:
        packaged_wheel = next(
            path for path in archive.getnames() if path.endswith(f"/{wheel_name}")
        )
        assert archive.extractfile(packaged_wheel).read() == artifact_content


def test_package_build_reports_invalid_uv_config_without_disclosing_credentials(
    tmp_path, monkeypatch
):
    config = tmp_path / "uv.toml"
    config.write_text('[[index]]\nurl = "https://user:secret@registry.example.org')
    monkeypatch.setenv("UV_CONFIG_FILE", str(config))
    monkeypatch.delenv("UV_NO_CONFIG", raising=False)

    result = runner.invoke(package, ["build", str(tmp_path)])

    assert result.exit_code == 2
    assert "Could not read uv index configuration" in result.stderr
    assert "secret" not in result.stderr


def test_package_build_fails_with_clear_error_on_fetch_failure(
    httpx2_mock, tmp_path: Path
):
    """Test that package building produces a comprehensible error when wheel fetching fails.

    This test verifies that when a wheel cannot be fetched (due to connectivity issues,
    authentication failures, or other network problems), the error message is clear
    and actionable for the user.
    """
    example_app = Path.cwd() / "tests/example_app"

    # Mock wheel downloads to return 403 Forbidden
    wheel_route = httpx2_mock.get(url__regex=r".+/.+\.whl")
    wheel_route.respond(
        status_code=403, json={"error": "Forbidden - authentication required"}
    )

    with (
        context_directory(tmp_path),
        patch.object(UvWheel, "validate_hash", return_value=None),
    ):
        result = runner.invoke(
            package,
            [
                "build",
                example_app.as_posix(),
            ],
        )

    # The build should fail with a non-zero exit code
    assert result.exit_code != 0

    # The error message should be comprehensible and mention the issue
    # It should contain information about the HTTP error
    output = result.stdout + str(getattr(result, "exception", ""))
    assert "403" in output or "Forbidden" in output


def test_package_build_fails_with_clear_error_on_connection_timeout(
    httpx2_mock, tmp_path: Path
):
    """Test that package building produces a clear error when connection times out.

    This test verifies that network timeout errors are handled gracefully with
    user-friendly error messages.
    """
    example_app = Path.cwd() / "tests/example_app"

    # Mock wheel downloads to raise a timeout error
    wheel_route = httpx2_mock.get(url__regex=r".+/.+\.whl")
    wheel_route.side_effect = httpx2.ReadTimeout("Connection timed out")

    with (
        context_directory(tmp_path),
        patch.object(UvWheel, "validate_hash", return_value=None),
    ):
        result = runner.invoke(
            package,
            [
                "build",
                example_app.as_posix(),
            ],
        )

    # The build should fail
    assert result.exit_code != 0

    # Error should mention timeout or connection issue
    output = result.stdout + str(getattr(result, "exception", ""))
    assert "timeout" in output.lower() or "connection" in output.lower()


def test_generated_manifest_and_static_resources(
    tmp_path, wheel_resp_mock, sdist_build_mock
):
    project = tmp_path / "generated_example"
    copytree("tests/example_app", project)
    metadata = json.loads((project / "app.json").read_text())
    metadata["actions"][0]["requires_es_saa_integration"] = True
    metadata["actions"][0]["display_name"] = "Existing action display name"
    metadata["configuration"]["verify_ssl"] = {"data_type": "boolean", "default": True}
    metadata["python_version"] = "3.9"
    metadata["pip39_dependencies"] = {"wheel": [{"input_file": "old.whl"}]}
    metadata["custom_metadata"] = {"origin": "openapi"}
    generated = tmp_path / "generated.json"
    generated.write_text(json.dumps(metadata))
    (project / "container.json").write_text("{}")
    (project / "src/resource.json").write_text('{"test": true}')
    archive = tmp_path / "generated.tgz"
    sdk_wheel = tmp_path / "sdk.whl"
    sdk_wheel.touch()

    with patch.object(UvWheel, "validate_hash", return_value=None):
        result = runner.invoke(
            package,
            [
                "build",
                str(project),
                "-o",
                str(archive),
                "--generated-manifest",
                str(generated),
                "--with-sdk-wheel-from",
                str(sdk_wheel),
                "--static-resource",
                "container.json",
                "--static-resource",
                "src/resource.json",
            ],
        )

    assert result.exit_code == 0, (result.stdout, result.exception)
    with tarfile.open(archive) as tar:
        manifest_name = next(
            name for name in tar.getnames() if name.endswith("/manifest.json")
        )
        root = manifest_name.removesuffix("/manifest.json")
        manifest = json.load(tar.extractfile(manifest_name))
        assert tar.extractfile(f"{root}/container.json").read() == b"{}"
        assert tar.extractfile(f"{root}/src/resource.json").read() == b'{"test": true}'
    assert manifest["actions"] == metadata["actions"]
    assert manifest["configuration"] == metadata["configuration"]
    assert manifest["custom_metadata"] == metadata["custom_metadata"]
    assert manifest["python_version"] != "3.9"
    assert "pip39_dependencies" not in manifest
    assert manifest["pip313_dependencies"]["wheel"]


@pytest.mark.parametrize(
    ("transform", "message"),
    [
        (lambda _: "{", "Could not read generated manifest"),
        (lambda _: "[]", "manifest with configuration"),
        (
            lambda m: json.dumps(m | {"configuration": []}),
            "manifest with configuration",
        ),
        (lambda m: json.dumps(m | {"appid": "other"}), "must identify the SDK app"),
        (lambda m: json.dumps(m | {"name": "other"}), "must identify the SDK app"),
        (lambda m: json.dumps(m | {"actions": {}}), "actions must have identifiers"),
        (
            lambda m: json.dumps(m | {"actions": [None]}),
            "actions must have identifiers",
        ),
        (lambda m: json.dumps(m | {"actions": [{}]}), "actions must have identifiers"),
        (
            lambda m: json.dumps(m | {"actions": [{"identifier": ""}]}),
            "actions must have identifiers",
        ),
        (
            lambda m: json.dumps(m | {"actions": m["actions"] * 2}),
            "must match the SDK",
        ),
        (lambda m: json.dumps(m | {"actions": []}), "must match the SDK"),
    ],
)
def test_invalid_generated_manifest(tmp_path, transform, message):
    example = Path.cwd() / "tests/example_app"
    metadata = json.loads((example / "app.json").read_text())
    generated = tmp_path / "generated.json"
    generated.write_text(transform(metadata))
    result = runner.invoke(
        package, ["build", str(example), "--generated-manifest", str(generated)]
    )
    assert result.exit_code == 2
    assert message in result.output


@pytest.mark.parametrize(
    "resources",
    [
        ["/outside"],
        ["../outside"],
        ["."],
        ["wheels/resource"],
        ["manifest.json"],
        ["dir\\outside"],
        ["nonexistent"],
        ["linked.json"],
        ["container.json", "container.json"],
    ],
)
def test_invalid_static_resources(tmp_path, resources):
    (tmp_path / "container.json").write_text("{}")
    (tmp_path / "linked.json").symlink_to(tmp_path / "container.json")
    args = [arg for file in resources for arg in ("--static-resource", file)]
    result = runner.invoke(package, ["build", str(tmp_path), *args])
    assert result.exit_code == 2
    assert "static resource" in result.output.lower()


def test_static_resource_cannot_shadow_packaged_file(
    tmp_path, wheel_resp_mock, sdist_build_mock
):
    example = Path.cwd() / "tests/example_app"
    archive = tmp_path / "collision.tgz"
    with patch.object(UvWheel, "validate_hash", return_value=None):
        result = runner.invoke(
            package,
            [
                "build",
                str(example),
                "-o",
                str(archive),
                "--static-resource",
                "src/app.py",
            ],
        )
    assert result.exit_code == 2
    assert "Static resource already packaged" in result.output
