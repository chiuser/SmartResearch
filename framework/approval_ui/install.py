"""Install the review panel and its native signer on an existing macOS Hermes host."""
import argparse
from io import StringIO
import json
import os
from pathlib import Path
import stat
import subprocess
import sys
from tempfile import NamedTemporaryFile, TemporaryDirectory

PLUGIN = "skill-release-review"
HERE = Path(__file__).resolve().parent


def write_file(path, content, mode):
    with NamedTemporaryFile(dir=path.parent, delete=False) as output:
        staging = Path(output.name)
        try:
            output.write(content)
            output.flush()
            staging.chmod(mode)
            staging.replace(path)
        finally:
            staging.unlink(missing_ok=True)


def install(profile, hermes_source, reuse_signer=False):
    release = profile / "skill-release"
    if not (release / "workflow.json").is_file():
        raise RuntimeError("The target Profile requires an existing Skill release workflow.")
    os.environ["HERMES_HOME"] = str(profile)
    sys.path.insert(0, str(hermes_source))
    from hermes_constants import get_default_hermes_root
    from hermes_cli.plugins_activation import activate_plugin_now
    from ruamel.yaml import YAML

    server = profile / "plugins" / PLUGIN
    desktop = get_default_hermes_root() / "desktop-plugins" / PLUGIN
    signer = release / "macos-skill-signer"
    config = profile / "config.yaml"
    settings = {"framework": str(HERE.parent), "signer": str(signer)}
    # Protect a different plugin that happens to use the same id.
    if server.exists() and (not (server / "installation.json").is_file()
                            or json.loads((server / "installation.json").read_bytes()) != settings):
        raise RuntimeError(f"A different installation already owns {server}.")
    source = HERE / "hermes"
    script = (source / "desktop/plugin.js").read_bytes()
    if desktop.exists() and not (server / "installation.json").is_file():
        raise RuntimeError(f"A different installation already owns {desktop}.")

    yaml = YAML()
    original = config.read_bytes()
    parsed = yaml.load(original.decode())
    plugins = parsed.setdefault("plugins", {})
    enabled = plugins.setdefault("enabled", [])
    if PLUGIN not in enabled:
        enabled.append(PLUGIN)
    disabled = plugins.get("disabled", [])
    if PLUGIN in disabled:
        disabled.remove(PLUGIN)

    if reuse_signer:
        if not signer.is_file() or not (server / "installation.json").is_file():
            raise RuntimeError("Reusing the signer requires a matching existing installation.")
        capability = subprocess.check_output([str(signer), "available"]).strip() == b"true"
    else:
        with TemporaryDirectory(prefix="approval-ui-compile-") as directory:
            temp = Path(directory)
            executable = temp / "signer"
            subprocess.run([
                "/usr/bin/xcrun", "swiftc", "-module-cache-path", str(temp / "swift-cache"),
                "-parse-as-library", str(HERE / "macos_signer.swift"), "-o", str(executable),
            ], check=True)
            capability = subprocess.check_output([str(executable), "available"]).strip() == b"true"
            write_file(signer, executable.read_bytes(), 0o700)
    if config.read_bytes() != original:
        raise RuntimeError("The Hermes Profile configuration changed during compilation.")
    server.mkdir(parents=True, exist_ok=True)
    desktop.mkdir(parents=True, exist_ok=True)
    (server / "dashboard").mkdir(exist_ok=True)
    for name in ("plugin.yaml", "__init__.py", "dashboard/manifest.json", "dashboard/plugin_api.py"):
        write_file(server / name, (source / name).read_bytes(), 0o600)
    write_file(server / "installation.json", json.dumps(settings).encode() + b"\n", 0o600)
    write_file(desktop / "plugin.js", script, 0o600)

    output = StringIO()
    yaml.dump(parsed, output)
    write_file(config, output.getvalue().encode(), stat.S_IMODE(config.stat().st_mode))
    result = activate_plugin_now(PLUGIN, in_process=False)
    return {
        "profile": profile.name, "desktop_plugin": str(desktop),
        "secure_enclave": capability, "gateway_reloaded": result.get("gateway_reloaded"),
        "backend_error": result.get("backend_error"), "restart_required": result.get("restart_required"),
    }


def main():
    if sys.platform != "darwin":
        raise SystemExit("This desktop signer requires macOS.")
    parser = argparse.ArgumentParser()
    parser.add_argument("--profile", type=Path, required=True)
    parser.add_argument("--hermes-source", type=Path, required=True)
    parser.add_argument("--reuse-signer", action="store_true", help="Update the panel without rebuilding the existing signer.")
    args = parser.parse_args()
    print(json.dumps(install(args.profile.resolve(), args.hermes_source.resolve(), args.reuse_signer), ensure_ascii=False))


if __name__ == "__main__":
    main()
