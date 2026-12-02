#!/usr/bin/env bash
set -euo pipefail

folder="$(dirname -- "$0")"
managed_conda="$HOME/.mpsstudio/miniforge3"
conda_bin="${CONDA_EXE:-}"
if [[ ! -x "$conda_bin" ]]; then
    conda_bin="$(type -P conda || true)"
fi
if [[ ! -x "$conda_bin" ]]; then
    for candidate in "$HOME"/{miniconda3,miniforge3,anaconda3}/bin/conda "$managed_conda/bin/conda"; do
        if [[ -x "$candidate" ]]; then
            conda_bin="$candidate"
            break
        fi
    done
fi
if [[ ! -x "$conda_bin" ]]; then
    case "$(uname -s)-$(uname -m)" in
        Darwin-arm64) platform=MacOSX-arm64; expected=fb567612b76f4ef46de326f04425dbe381b6afc6a66c545f5043255a5ef34258 ;;
        Darwin-x86_64) platform=MacOSX-x86_64; expected=30e82ce68875fc50b917a3a541ea0516272866584187f7ea980ce8eaf715807d ;;
        Linux-x86_64) platform=Linux-x86_64; expected=bbaf16b3897da24c4be50315934ba74848f617b4495982841d6a0a60e0edbbdf ;;
        Linux-aarch64) platform=Linux-aarch64; expected=1adf18b530e4ffb00886ce6d5bd2eb1fa6311d2f14709b13bd154d8cd98d94c8 ;;
        *) printf '%s\n' 'Run the connector in a supported macOS or Linux Terminal.' >&2; exit 1 ;;
    esac
    printf 'Install Miniforge for MPsStudio in %s? [y/N] ' "$managed_conda"
    read -r answer
    case "$answer" in y|Y|yes|YES) ;; *) exit 1 ;; esac
    asset="Miniforge3-$platform.sh"
    upstream="https://github.com/conda-forge/miniforge/releases/download/26.9.4-2/$asset"
    curl -fsSL --retry 2 "$upstream" -o "$folder/$asset"
    if command -v sha256sum >/dev/null; then
        actual="$(sha256sum "$folder/$asset")"
    else
        actual="$(shasum -a 256 "$folder/$asset")"
    fi
    if [[ "${actual%% *}" != "$expected" ]]; then
        printf '%s\n' 'The Miniforge download could not be verified. Run this command again.' >&2
        exit 1
    fi
    mkdir -p "$(dirname -- "$managed_conda")"
    bash "$folder/$asset" -b -p "$managed_conda"
    conda_bin="$managed_conda/bin/conda"
fi

if ! "$conda_bin" run -n mps-omero python -c 'import omero.gateway, numpy, tifffile, PIL' >/dev/null 2>&1; then
    base="$("$conda_bin" info --base)"
    action=create
    if [[ -d "$base/envs/mps-omero/conda-meta" ]]; then action=install; fi
    "$conda_bin" "$action" --yes -n mps-omero --override-channels -c conda-forge \
        python=3.9 zeroc-ice=3.6.5 omero-py numpy tifffile pillow
fi

curl -fsSL --retry 2 'https://sctwissell.github.io/mpsstudio/omero-connector.zip?release=44' -o "$folder/connector.zip"
unzip -oq "$folder/connector.zip" -d "$folder"
"$conda_bin" run --no-capture-output -n mps-omero python "$folder/omero_workspace.py" "$@" --public-workspace
