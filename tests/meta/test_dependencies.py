import logging
from unittest import mock

from typing_extensions import TypedDict

from soar_sdk.compat import remove_when_soar_newer_than
from soar_sdk.meta.dependencies import (
    DependencyWheel,
    UvDependency,
    UvLock,
    UvPackage,
    UvSource,
    UvSourceDistribution,
    UvWheel,
)

remove_when_soar_newer_than(
    "7.0.0", "NotRequired from typing_extensions is in typing in Python 3.11+"
)

import pytest


class TestUvWheel:
    def test_parse_uvwheel(self):
        class UvWheelTest(TypedDict):
            wheel: UvWheel
            basename: str
            distribution: str
            version: str
            build_tag: str | None
            python_tags: list[str]
            abi_tags: list[str]
            platform_tags: list[str]

        tests = [
            UvWheelTest(
                wheel=UvWheel(
                    url="https://notarealurl.com/certifi-2025.1.31-py3-none-any.whl",
                    hash="sha256:ca78db4565a652026a4db2bcdf68f2fb589ea80d0be70e03929ed730746b84fe",
                    size=166393,
                ),
                basename="certifi-2025.1.31-py3-none-any",
                distribution="certifi",
                version="2025.1.31",
                build_tag=None,
                python_tags=["py3"],
                abi_tags=["none"],
                platform_tags=["any"],
            ),
            UvWheelTest(
                wheel=UvWheel(
                    url="https://example.com/fictional_package-2.2.2-32a-py3-none-any.whl",
                    hash="sha256:asdf",
                    size=9999,
                ),
                basename="fictional_package-2.2.2-32a-py3-none-any",
                distribution="fictional_package",
                version="2.2.2",
                build_tag="32a",
                python_tags=["py3"],
                abi_tags=["none"],
                platform_tags=["any"],
            ),
        ]

        for test in tests:
            assert test["wheel"].basename == test["basename"]
            assert test["wheel"].distribution == test["distribution"]
            assert test["wheel"].version == test["version"]
            assert test["wheel"].build_tag == test["build_tag"]
            assert test["wheel"].python_tags == test["python_tags"]
            assert test["wheel"].abi_tags == test["abi_tags"]
            assert test["wheel"].platform_tags == test["platform_tags"]

    @pytest.mark.asyncio
    async def test_fetch_wheel(self, wheel_resp_mock, fake_wheel: UvWheel):
        wheel_bytes = await fake_wheel.fetch()
        assert len(wheel_bytes) == fake_wheel.size
        assert wheel_resp_mock.call_count == 1

    @pytest.mark.asyncio
    async def test_fetch_wheel_hash_mismatch(
        self, wheel_resp_mock, fake_wheel: UvWheel
    ):
        fake_wheel.hash = "sha256:deadbeef"
        with pytest.raises(
            ValueError,
            match=r"Retrieved wheel.+did not match the expected checksum",
        ):
            await fake_wheel.fetch()

        assert wheel_resp_mock.call_count == 1

    def test_basename_from_filename(self):
        wheel = UvWheel(
            filename="test-1.0.0-py3-none-any.whl",
            hash="sha256:abc123",
        )
        assert wheel.basename == "test-1.0.0-py3-none-any"

    def test_basename_no_url_or_filename(self):
        wheel = UvWheel(hash="sha256:abc123")
        with pytest.raises(ValueError, match="must have either url or filename"):
            _ = wheel.basename

    @pytest.mark.asyncio
    async def test_fetch_no_url(self):
        wheel = UvWheel(filename="test-1.0.0-py3-none-any.whl", hash="sha256:abc123")
        with pytest.raises(ValueError, match="no URL provided"):
            await wheel.fetch()


class TestUvPackage:
    @pytest.mark.parametrize(
        "python_tag,abi_tag", [("cp315", "cp315"), ("cp311", "abi3"), ("py3", "none")]
    )
    def test_resolve_py315_for_both_architectures(self, python_tag, abi_tag):
        filenames = [
            f"sample-1.0.0-{python_tag}-{abi_tag}-manylinux_2_28_{arch}.whl"
            for arch in ("x86_64", "aarch64")
        ]
        package = UvPackage(
            name="sample",
            version="1.0.0",
            wheels=[UvWheel(filename=name, hash="sha256:test") for name in filenames],
            source=UvSource(registry="https://pypi.python.org/simple"),
        )

        wheel = package.resolve_py315()

        assert wheel.input_file == filenames[0]
        assert wheel.input_file_aarch64 == filenames[1]

    def test_resolve_py315_rejects_python314_binary_wheel(self):
        package = UvPackage(
            name="sample",
            version="1.0.0",
            wheels=[
                UvWheel(
                    filename="sample-1.0.0-cp314-cp314-manylinux_2_28_x86_64.whl",
                    hash="sha256:test",
                )
            ],
            source=UvSource(registry="https://pypi.python.org/simple"),
        )

        with pytest.raises(
            FileNotFoundError, match="Could not find a suitable x86_64 wheel"
        ):
            package.resolve_py315()

    def test_find_wheel(self):
        package = UvPackage(
            name="certifi",
            version="2025.1.31",
            dependencies=[],
            wheels=[
                UvWheel(
                    url="https://notarealurl.com/certifi-2025.1.31-py3-none-any.whl",
                    hash="sha256:ca78db4565a652026a4db2bcdf68f2fb589ea80d0be70e03929ed730746b84fe",
                    size=166393,
                )
            ],
            source=UvSource(registry="https://pypi.python.org/simple"),
        )
        wheel = package._find_wheel(
            abi_precedence=["cp313", "abi3", "none"],
            python_precedence=["cp313", "pp313", "py3"],
            platform_precedence=[
                "manylinux_2_28_x86_64",
                "manylinux_2_17_x86_64",
                "manylinux2014_x86_64",
                "any",
            ],
        )
        assert wheel.basename == "certifi-2025.1.31-py3-none-any"

    def test_find_wheel_abi3_compatibility(self):
        """Test that abi3 wheels match correctly with newer Python versions.

        abi3 wheels specify a minimum Python version. For example, cp311-abi3
        means the wheel works with Python 3.11 and all later versions (3.12, 3.13, etc.).
        """
        package = UvPackage(
            name="cryptography",
            version="46.0.3",
            dependencies=[],
            wheels=[
                # cp38-abi3 wheel: works with Python 3.8+
                UvWheel(
                    url="https://notarealurl.com/cryptography-46.0.3-cp38-abi3-manylinux_2_28_x86_64.whl",
                    hash="sha256:abc123",
                    size=1000000,
                ),
                # cp311-abi3 wheel: works with Python 3.11+
                UvWheel(
                    url="https://notarealurl.com/cryptography-46.0.3-cp311-abi3-manylinux_2_28_x86_64.whl",
                    hash="sha256:def456",
                    size=1000000,
                ),
            ],
            source=UvSource(registry="https://pypi.python.org/simple"),
        )

        # Python 3.13 should match both abi3 wheels since 3.13 >= 3.8 and 3.13 >= 3.11
        # Should prefer cp311-abi3 (highest compatible minimum version)
        wheel = package._find_wheel(
            abi_precedence=["cp313", "abi3", "none"],
            python_precedence=["cp313", "py3"],
            platform_precedence=["manylinux_2_28_x86_64", "any"],
        )

        # Should match cp311-abi3 (prefer higher minimum version over cp38-abi3)
        assert "abi3" in wheel.basename
        assert wheel.basename == "cryptography-46.0.3-cp311-abi3-manylinux_2_28_x86_64"

    def test_resolve_no_aarch64_available(self):
        package = UvPackage(
            name="mypy",
            version="1.2.0",
            wheels=[
                UvWheel(
                    url="https://notarealurl.com/mypy-1.2.0-cp313-cp313-manylinux_2_17_x86_64.manylinux2014_x86_64.whl",
                    hash="sha256:023fe9e618182ca6317ae89833ba422c411469156b690fde6a315ad10695a521",
                    size=12190233,
                )
            ],
            source=UvSource(registry="https://pypi.python.org/simple"),
        )
        wheel = package.resolve_py313()
        wheel.add_platform_prefix("python313")

        assert (
            wheel.input_file
            == "wheels/python313/mypy-1.2.0-cp313-cp313-manylinux_2_17_x86_64.manylinux2014_x86_64.whl"
        )
        assert wheel.input_file_aarch64 is None

    @pytest.mark.parametrize("package_name", ["splunk-sdk", "pythonwhois-alt"])
    def test_resolve_allowed_sdist(self, package_name):
        package = UvPackage(
            name=package_name,
            version="2.1.0",
            sdist=UvSourceDistribution(
                url=f"https://example.com/{package_name}-2.1.0.tar.gz",
                hash="sha256:deadbeef",
                size=123456,
            ),
            source=UvSource(registry="https://pypi.python.org/simple"),
        )

        wheel = package.resolve_py313()
        assert wheel.sdist is not None

    def test_resolve_forbidden_sdist_fails(self):
        package = UvPackage(
            name="foobar",
            version="2.1.0",
            sdist=UvSourceDistribution(
                url="https://example.com/foobar-0.1.0.tar.gz",
                hash="sha256:deadbeef",
                size=123456,
            ),
            source=UvSource(registry="https://pypi.python.org/simple"),
        )

        with pytest.raises(
            FileNotFoundError,
            match="Could not find a suitable x86_64 wheel or source distribution",
        ):
            package.resolve_py313()

    def test_resolve_sdist_warns_once(self):
        package = UvPackage(
            name="splunk-sdk",
            version="2.1.0",
            sdist=UvSourceDistribution(
                url="https://example.com/splunk-sdk-2.1.0.tar.gz",
                hash="sha256:deadbeef",
                size=123456,
            ),
            source=UvSource(registry="https://pypi.python.org/simple"),
        )

        logger = logging.getLogger("soar_sdk.meta.dependencies")
        with mock.patch.object(logger, "warning") as mock_warn:
            package.resolve_py313()
            package.resolve_py315()

        mock_warn.assert_called_once()


class TestUvLock:
    @pytest.mark.parametrize(
        ("python_versions", "add_new_x86_wheel", "expected_313", "expected_315"),
        [
            (None, True, "cp311-abi3", "cp311-abi3"),
            (None, False, "cp311-abi3", "cp311-abi3"),
            (["3.13"], True, "cp311-abi3", None),
            (["3.15"], True, None, "cp315-abi3.abi3t"),
        ],
    )
    def test_reuses_compatible_stable_abi_wheels(
        self, python_versions, add_new_x86_wheel, expected_313, expected_315
    ):
        package = UvPackage(
            name="sample",
            version="1.0.0",
            wheels=[
                UvWheel(
                    filename=f"sample-1.0.0-{tag}-manylinux_2_28_{arch}.whl",
                    hash="sha256:test",
                )
                for tag in ("cp311-abi3", "cp315-abi3.abi3t")
                for arch in ("x86_64", "aarch64")
                if tag == "cp311-abi3" or arch == "aarch64" or add_new_x86_wheel
            ],
            source=UvSource(registry="https://pypi.python.org/simple"),
        )

        py313, py315 = UvLock.resolve_dependencies([package], python_versions)

        for dependencies, expected in ((py313, expected_313), (py315, expected_315)):
            if expected is None:
                assert dependencies.wheel == []
                continue
            (dependency,) = dependencies.wheel
            assert dependency.input_file == (
                f"wheels/shared/sample-1.0.0-{expected}-manylinux_2_28_x86_64.whl"
            )
            assert dependency.input_file_aarch64 == (
                f"wheels/shared/sample-1.0.0-{expected}-manylinux_2_28_aarch64.whl"
            )

    @pytest.mark.parametrize(
        ("tag_313", "tag_315"),
        [
            ("cp313-cp313", "cp315-abi3"),
            ("cp311-abi3", "cp315-cp315"),
            ("cp311-abi3", "cp315-cp315.abi3"),
            ("pp313-abi3", "cp315-abi3"),
            (None, "cp315-abi3"),
            ("cp313-cp313", None),
        ],
    )
    def test_keeps_separate_wheels_when_an_architecture_cannot_share(
        self, tag_313, tag_315
    ):
        package = UvPackage(
            name="sample",
            version="1.0.0",
            wheels=[
                UvWheel(
                    filename=f"sample-1.0.0-{tag}-manylinux_2_28_{arch}.whl",
                    hash="sha256:test",
                )
                for tag, arch in (
                    ("cp311-abi3", "x86_64"),
                    ("cp315-abi3", "x86_64"),
                    (tag_313, "aarch64"),
                    (tag_315, "aarch64"),
                )
                if tag is not None
            ],
            source=UvSource(registry="https://pypi.python.org/simple"),
        )

        py313, py315 = UvLock.resolve_dependencies([package])

        assert py313.wheel[0].input_file == (
            "wheels/python313/sample-1.0.0-cp311-abi3-manylinux_2_28_x86_64.whl"
        )
        assert py315.wheel[0].input_file == (
            "wheels/python315/sample-1.0.0-cp315-abi3-manylinux_2_28_x86_64.whl"
        )
        assert py313.wheel[0].input_file_aarch64 == (
            f"wheels/python313/sample-1.0.0-{tag_313}-manylinux_2_28_aarch64.whl"
            if tag_313
            else None
        )
        assert py315.wheel[0].input_file_aarch64 == (
            f"wheels/python315/sample-1.0.0-{tag_315}-manylinux_2_28_aarch64.whl"
            if tag_315
            else None
        )

    def test_missing_package_entry(self):
        lock = UvLock(package=[])

        with pytest.raises(LookupError, match="No package 'requests' found in uv.lock"):
            lock.get_package_entry("requests")

    def test_keeps_the_wheel_that_supports_an_older_manylinux_platform(self):
        package = UvPackage(
            name="sample",
            version="1.0.0",
            wheels=[
                UvWheel(filename=filename, hash="sha256:test")
                for arch in ("x86_64", "aarch64")
                for filename in (
                    f"sample-1.0.0-cp311-abi3-manylinux_2_28_{arch}.whl",
                    f"sample-1.0.0-cp315-abi3-manylinux_2_28_{arch}.manylinux_2_17_{arch}.whl",
                )
            ],
            source=UvSource(registry="https://pypi.python.org/simple"),
        )

        py313, py315 = UvLock.resolve_dependencies([package])

        assert py313.wheel[0].input_file == (
            "wheels/python313/sample-1.0.0-cp311-abi3-manylinux_2_28_x86_64.whl"
        )
        assert py315.wheel[0].input_file == (
            "wheels/python315/sample-1.0.0-cp315-abi3-manylinux_2_28_x86_64.manylinux_2_17_x86_64.whl"
        )
        assert py315.wheel[0].input_file_aarch64 == (
            "wheels/python315/sample-1.0.0-cp315-abi3-manylinux_2_28_aarch64.manylinux_2_17_aarch64.whl"
        )

    def test_build_package_list(self, fake_uv_lockfile: UvLock):
        packages = fake_uv_lockfile.build_package_list("example-app")
        assert len(packages) == 1
        assert packages[0].name == "fakepkg"

    def test_build_package_list_with_equivalent_name(self, fake_uv_lockfile: UvLock):
        packages = fake_uv_lockfile.build_package_list("eXaMpLe_ApP")
        assert len(packages) == 1
        assert packages[0].name == "fakepkg"

    def test_rejected_dependency(self, fake_wheel: UvWheel, fake_uv_lockfile: UvLock):
        fake_uv_lockfile.package.append(
            UvPackage(
                name="simplejson",
                version="3.20.1",
                wheels=[fake_wheel],
                source=UvSource(registry="https://pypi.python.org/simple"),
            )
        )
        fake_uv_lockfile.package[0].dependencies.append(UvDependency(name="simplejson"))

        with pytest.raises(
            ValueError,
            match="The 'simplejson' package is not allowed in a SOAR connector. Please remove it from your app's dependencies.",
        ):
            fake_uv_lockfile.build_package_list("example-app")


class TestDependencyWheel:
    @pytest.mark.asyncio
    async def test_collect_no_aarch64_wheel(self, wheel_resp_mock, fake_wheel: UvWheel):
        wheel = DependencyWheel(
            module="mypy",
            input_file="wheels/python313/mypy-1.2.0-cp313-cp313-manylinux_2_17_x86_64.manylinux2014_x86_64.whl",
            wheel=fake_wheel,
        )

        results = []
        async for item in wheel.collect_wheels():
            results.append(item)
        assert len(results) == 1

    def test_hash(self, fake_wheel: UvWheel):
        wheel1 = DependencyWheel(
            module="mypy",
            input_file="wheels/python313/mypy-1.2.0-cp313-cp313-manylinux_2_17_x86_64.manylinux2014_x86_64.whl",
            wheel=fake_wheel,
        )
        wheel2 = DependencyWheel(
            module="mypy",
            input_file="wheels/python313/mypy-1.2.0-cp313-cp313-manylinux_2_17_x86_64.manylinux2014_x86_64.whl",
            wheel=fake_wheel,
        )

        assert hash(wheel1) == hash(wheel2)

    @pytest.mark.asyncio
    async def test_collect_sdist(
        self, sdist_resp_mock, fake_sdist: UvSourceDistribution
    ):
        wheel = DependencyWheel(module="splunk_sdk", sdist=fake_sdist)

        results = []
        async for item in wheel.collect_wheels():
            results.append(item)
        assert len(results) == 1

    @pytest.mark.asyncio
    async def test_collect_wheel_with_no_sources(self):
        wheel = DependencyWheel(module="broken-pkg")

        with pytest.raises(
            ValueError, match="Could not find a suitable wheel or source distribution"
        ):
            async for _ in wheel.collect_wheels():
                pass


class TestUvSourceDistribution:
    @pytest.mark.asyncio
    async def test_fetch_and_build_sdist(
        self,
        sdist_resp_mock,
        fake_sdist: UvSourceDistribution,
    ):
        wheel_name, wheel = await fake_sdist.fetch_and_build()

        assert wheel_name == "splunk_sdk-2.1.0-py3-none-any.whl"
        assert len(wheel) > 0

        assert sdist_resp_mock.called

    @pytest.mark.asyncio
    async def test_fetch_and_build_sdist_hash_mismatch(
        self,
        sdist_resp_mock,
        fake_sdist: UvSourceDistribution,
    ):
        fake_sdist.hash = "sha256:deadbeef"

        with pytest.raises(ValueError, match="did not match the expected checksum"):
            await fake_sdist.fetch_and_build()
