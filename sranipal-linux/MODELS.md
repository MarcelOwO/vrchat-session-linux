# Local eye and mouth models

The Linux runtime includes the image preprocessing, model evaluators and expression processing code. For camera inference it reads the trained graphs and weights from your own copy of SRanipal **1.3.1.1**. The project distributes a [manifest of expected file hashes](src/sranipal_linux/assets/manifest.json). Model files stay outside the repository and Python wheel. Building the code does not require the models.

Run these commands from the `sranipal-linux` directory. Choose the section that matches your setup.

## Install from an extracted SRanipal directory

Find the directory containing both `model/EyePrediction` and `model/LPrediction`. Pass its path to the installer.

```sh
python3 tools/prepare_model_assets.py /path/to/SourceDir/SRanipal
python3 tools/prepare_model_assets.py --check
```

The installer verifies the graph and weight files, copies just those files into private storage, and verifies the copy before making it available. An existing installation is left untouched. Run `--check` to verify it again. The desktop launcher runs the same check before starting a session.

## Install from a Windows MSI

Install the system `libarchive` library. The following commands use `uv` to install the optional Python extraction dependencies and unpack your installer without running Windows executables. Substitute the path of your own MSI. The extractor creates a new directory inside the temporary folder.

```sh
uv sync --locked --extra images --extra extract
PRIVATE_DIR="$(mktemp -d)"
.venv/bin/python tools/extract_installer.py /path/to/VIVE_SRanipalInstaller_1.3.1.1.msi "$PRIVATE_DIR/extracted"
python3 tools/prepare_model_assets.py "$PRIVATE_DIR/extracted/SourceDir/SRanipal"
python3 tools/prepare_model_assets.py --check
```

Keep the MSI and private extraction out of Git. After the check passes, inference only needs the installed model files. You can remove the temporary extraction if you no longer need it.

## Data directory and overrides

By default, the launcher and Python predictors use `${XDG_DATA_HOME:-$HOME/.local/share}/sranipal-linux/assets`. The user service can find that directory without additional configuration.

To reuse an existing private model directory in place, set `SRANIPAL_LINUX_ASSETS` to its absolute path. It must contain `model/`. A shell export applies only to commands launched from that environment. For a desktop session, set the same variable in the session service environment if you choose a custom location.

```sh
export SRANIPAL_LINUX_ASSETS=/absolute/path/to/private/assets
python3 tools/prepare_model_assets.py --check
```

If you invoke the standalone Rust programs directly, pass the location explicitly with `--assets "$ASSETS"`. The wrapper `./start-tracking` sets that argument for its Rust facial producer.

```sh
ASSETS="${SRANIPAL_LINUX_ASSETS:-${XDG_DATA_HOME:-$HOME/.local/share}/sranipal-linux/assets}"
```

## Verification without a headset

With the Python environment and image dependencies installed, exercise the eye and lip pipelines using synthetic images. Model-dependent Rust tests are enabled by the `model-tests` feature. The default Rust test selection excludes those tests.

```sh
python3 tools/prepare_model_assets.py --check
.venv/bin/python -m unittest discover -s tests -p test_bundled_models.py
cargo test --manifest-path rust/Cargo.toml --locked --workspace --features model-tests
```

If verification reports an identity mismatch, check the source version and ensure the graph and parameter files are from the same supported installation. Choose a new destination for a fresh import.
