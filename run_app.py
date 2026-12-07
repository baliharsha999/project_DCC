import hashlib
import os
import runpy
import shutil
import subprocess
import sys
from pathlib import Path


_DLL_DIRECTORY_HANDLES: list[object] = []


def _read_cmake_cache(cache_path: Path) -> dict[str, str]:
    values = {}
    if not cache_path.is_file():
        return values

    for line in cache_path.read_text(encoding="utf-8").splitlines():
        if not line or line.startswith(("#", "//")) or "=" not in line:
            continue
        key, value = line.split("=", 1)
        values[key.split(":", 1)[0]] = value
    return values


def _build_cache_is_reusable(project_root: Path, cache: dict[str, str]) -> bool:
    if not cache:
        return True

    source_directory = cache.get("CMAKE_HOME_DIRECTORY")
    if source_directory:
        cached_root = os.path.normcase(str(Path(source_directory).resolve()))
        current_root = os.path.normcase(str(project_root.resolve()))
        if cached_root != current_root:
            return False

    for key in (
        "CMAKE_C_COMPILER",
        "CMAKE_CXX_COMPILER",
        "CMAKE_MAKE_PROGRAM",
        "OPENSSL_ROOT_DIR",
        "OPENSSL_INCLUDE_DIR",
        "OPENSSL_CRYPTO_LIBRARY",
        "OPENSSL_SSL_LIBRARY",
    ):
        value = cache.get(key)
        if not value:
            continue
        if value.upper().endswith("-NOTFOUND"):
            return False
        path = Path(value)
        if path.is_absolute() and not path.exists():
            return False

    return True


def _machine_specific_build_dir(project_root: Path) -> Path:
    identity = "\0".join(
        (
            os.path.normcase(str(project_root.resolve())),
            os.path.normcase(sys.executable),
        )
    )
    digest = hashlib.sha256(identity.encode("utf-8")).hexdigest()[:12]
    return project_root / "build" / f"runtime-{sys.implementation.cache_tag}-{digest}"


def _relaunch_with_project_python(project_root: Path) -> None:
    if os.name == "nt":
        executable = Path("Scripts") / "python.exe"
    else:
        executable = Path("bin") / "python"

    for environment_name in ("env", "venv"):
        environment_root = project_root / "ui" / environment_name
        python = environment_root / executable
        if python.is_file() and Path(sys.prefix).resolve() != environment_root.resolve():
            result = subprocess.run(
                [str(python), str(Path(__file__).resolve()), *sys.argv[1:]]
            )
            raise SystemExit(result.returncode)


def _windows_runtime_directories(
    project_root: Path, cache: dict[str, str]
) -> list[Path]:
    directories = []

    def add_directory(path: Path) -> None:
        if not path.is_absolute():
            path = project_root / path
        if path.is_dir():
            resolved = path.resolve()
            if resolved not in directories:
                directories.append(resolved)

    def add_install_root(path: Path) -> None:
        if path.name.lower() in {"bin", "include", "lib", "lib64"}:
            path = path.parent
        add_directory(path / "bin")

    for key in ("OPENSSL_ROOT_DIR", "OPENSSL_DIR"):
        value = os.environ.get(key) or cache.get(key)
        if value:
            add_install_root(Path(value))

    for key in ("OPENSSL_INCLUDE_DIR", "OPENSSL_CRYPTO_LIBRARY", "OPENSSL_SSL_LIBRARY"):
        value = cache.get(key)
        if value:
            path = Path(value)
            add_install_root(path.parent.parent if path.parent.name.lower() in {"lib", "lib64"} else path)

    for prefix in cache.get("CMAKE_PREFIX_PATH", "").split(";"):
        if prefix:
            add_install_root(Path(prefix))

    for key in ("CMAKE_C_COMPILER", "CMAKE_CXX_COMPILER", "CMAKE_MAKE_PROGRAM"):
        value = cache.get(key)
        if value:
            executable_directory = Path(value).parent
            if executable_directory != Path("."):
                add_directory(executable_directory)

    return directories


def _build_environment(runtime_directories: list[Path]) -> dict[str, str]:
    environment = os.environ.copy()
    existing_path = environment.get("PATH", "").split(os.pathsep)
    seen = {os.path.normcase(path) for path in existing_path if path}
    prepended = []
    for directory in runtime_directories:
        value = str(directory)
        normalized = os.path.normcase(value)
        if normalized not in seen:
            prepended.append(value)
            seen.add(normalized)
    if prepended:
        environment["PATH"] = os.pathsep.join([*prepended, *existing_path])
    return environment


def _build_core(project_root: Path, build_dir: Path, python: str) -> list[Path]:
    cache_path = build_dir / "CMakeCache.txt"
    cache = _read_cmake_cache(cache_path)
    runtime_directories = (
        _windows_runtime_directories(project_root, cache) if os.name == "nt" else []
    )
    build_environment = _build_environment(runtime_directories)

    configure_command = [
        "cmake",
        "-S",
        str(project_root),
        "-B",
        str(build_dir),
        f"-DPYTHON_EXECUTABLE={python}",
    ]
    openssl_root = os.environ.get("OPENSSL_ROOT_DIR")
    if openssl_root:
        configure_command.append(f"-DOPENSSL_ROOT_DIR={openssl_root}")
    if (
        not cache_path.is_file()
        and not os.environ.get("CMAKE_GENERATOR")
        and shutil.which("ninja", path=build_environment.get("PATH"))
    ):
        configure_command.extend(["-G", "Ninja"])

    subprocess.run(
        configure_command,
        cwd=project_root,
        env=build_environment,
        check=True,
    )

    cache = _read_cmake_cache(cache_path)
    runtime_directories = (
        _windows_runtime_directories(project_root, cache) if os.name == "nt" else []
    )
    build_environment = _build_environment(runtime_directories)

    subprocess.run(
        [
            "cmake",
            "--build",
            str(build_dir),
            *(["--config", "Debug"] if cache.get("CMAKE_CONFIGURATION_TYPES") else []),
        ],
        cwd=project_root,
        env=build_environment,
        check=True,
    )
    return runtime_directories


def main() -> None:
    project_root = Path(__file__).resolve().parent
    _relaunch_with_project_python(project_root)

    build_dir = project_root / "build"
    cache = _read_cmake_cache(build_dir / "CMakeCache.txt")
    if not _build_cache_is_reusable(project_root, cache):
        # CMake caches absolute toolchain paths, which are invalid after copying the source folder.
        build_dir = _machine_specific_build_dir(project_root)

    runtime_directories = _build_core(project_root, build_dir, sys.executable)

    if os.name == "nt":
        for directory in runtime_directories:
            _DLL_DIRECTORY_HANDLES.append(os.add_dll_directory(str(directory)))

    cache = _read_cmake_cache(build_dir / "CMakeCache.txt")
    sys.path.insert(0, str(build_dir))
    if cache.get("CMAKE_CONFIGURATION_TYPES"):
        sys.path.insert(0, str(build_dir / "Debug"))
    runpy.run_module("ui.main", run_name="__main__")


if __name__ == "__main__":
    main()
