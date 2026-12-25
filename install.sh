#!/bin/bash

# This script automates the creation and installation
# of the conda environmnet. It's useful for working
# in the docker file and on travis, but it's not
# necessary for individual users to use it.

# Developers are encouraged to only run scripts
# that they fully understand, and may prefer to
# run aspects of this script manually to set-up
# openwpm.

# This script will remove an existing openwpm
# conda environment if it exists.

# Arguments:
# --skip-create: Doesn't change the openwpm conda environment
# --skip-firefox: Keeps the existing firefox-bin


set -e

# Check for conda before proceeding
if ! command -v conda &> /dev/null; then
  echo "Error: conda is not available. Please install it before running this script."
  exit 1
fi

# Make conda available to shell script
eval "$(conda shell.bash hook)"

SKIP_CREATE=false
SKIP_FIREFOX=false
for arg in "$@"; do
  case "$arg" in
  --skip-create) SKIP_CREATE=true ;;
  --skip-firefox) SKIP_FIREFOX=true ;;
  *)
    echo "Error: unknown argument $arg"
    exit 1
    ;;
  esac
done

if [ "$SKIP_CREATE" = false ]; then
  echo 'Creating / Overwriting openwpm conda environment.'
  # `PYTHONNOUSERSITE` set so python ignores local user site libraries when building the env
  # See: https://github.com/openwpm/OpenWPM/pull/682#issuecomment-645648939
  case "$(uname -s)" in
  Darwin)
    echo '...using the osx-64 channel for MacOS dependencies'
    CONDA_SUBDIR=osx-64 PYTHONNOUSERSITE=True conda env create --yes -q -f environment.yaml
    ;;
  *)
    PYTHONNOUSERSITE=True conda env create --yes -q -f environment.yaml
    ;;
  esac

fi

echo 'Activating environment.'
conda activate openwpm

if [ "$SKIP_FIREFOX" = false ]; then
  echo 'Installing firefox.'
  ./scripts/install-firefox.sh
fi

echo 'Building extension.'
./scripts/build-extension.sh

echo 'Installation complete, activate your new environment by running:'
echo 'conda activate openwpm'
