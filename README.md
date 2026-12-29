
# OpenWPM [![Documentation Status](https://readthedocs.org/projects/openwpm/badge/?version=latest)](https://openwpm.readthedocs.io/en/latest/?badge=latest) [![Build Status](https://github.com/openwpm/OpenWPM/actions/workflows/run-tests.yaml/badge.svg?branch=master)](https://github.com/openwpm/OpenWPM/actions/workflows/run-tests.yaml?query=branch%3Amaster) [![OpenWPM Matrix Channel](https://img.shields.io/matrix/OpenWPM:mozilla.org?label=Join%20us%20on%20matrix&server_fqdn=mozilla.modular.im)](https://matrix.to/#/#OpenWPM:mozilla.org?via=mozilla.org) <!-- omit in toc -->

OpenWPM is a web privacy measurement framework which makes it easy to
collect data for privacy studies on a scale of thousands to millions
of websites. OpenWPM is built on top of Firefox, with automation provided
by Selenium. It includes several hooks for data collection. Check out
the instrumentation section below for more details.

## Table of Contents <!-- omit in toc -->

- [Installation](#installation)
  - [Pre-requisites](#pre-requisites)
  - [Install](#install)
  - [Mac OSX](#mac-osx)
- [Quick Start](#quick-start)
- [Troubleshooting](#troubleshooting)
- [Documentation](#documentation)
- [Advice for Measurement Researchers](#advice-for-measurement-researchers)
- [Developer instructions](#developer-instructions)
- [Instrumentation and Configuration](#instrumentation-and-configuration)
- [Storage](#storage)
  - [Local Storage](#local-storage)
  - [Remote storage](#remote-storage)
- [Docker Deployment for OpenWPM](#docker-deployment-for-openwpm)
  - [Building the Docker Container](#building-the-docker-container)
  - [Running Measurements from inside the Container](#running-measurements-from-inside-the-container)
  - [MacOS GUI applications in Docker](#macos-gui-applications-in-docker)
- [Citation](#citation)
- [License](#license)

## Installation

OpenWPM is tested on Ubuntu 24.04 via GitHub Actions and is commonly used via the docker container
that this repo builds, which is based on Ubuntu 22.04. Although we don't officially support
other platforms, conda is a cross platform utility and the install script can be expected
to work on OSX and other linux distributions.

OpenWPM does not support windows: <https://github.com/openwpm/OpenWPM/issues/503>

### Pre-requisites

The main pre-requisite for OpenWPM is conda, a fast cross-platform package management tool.

Conda is open-source and can be installed from <https://docs.conda.io/projects/conda/en/latest/user-guide/install/index.html>.

### Install

An installation script, `install.sh` is included to: install the conda environment,
install unbranded firefox, and build the instrumentation extension.

All installation is confined to your conda environment and should not affect your machine.
The installation script will, however, override any existing conda environment named openwpm.

To run the install script, run

```bash
./install.sh
```

After running the install script, activate your conda environment by running:

```bash
conda activate openwpm
```

### Mac OSX

You may need to install `make` / `gcc` in order to build the extension.
The necessary packages are part of xcode: `xcode-select --install`

We do not run CI tests for Mac, so new issues may arise. We welcome PRs to fix
these issues and add full CI testing for Mac.

Running Firefox with xvfb on OSX is untested and will require the user to install
an X11 server. We suggest [XQuartz](https://www.xquartz.org/). This setup has not
been tested, we welcome feedback as to whether this is working.

## Quick Start

Once installed, it is very easy to run a quick test of OpenWPM. Check out
`demo.py` for an example. This will use the default setting specified in
`openwpm/config.py::ManagerParams` and
`openwpm/config.py::BrowserParams`, with the exception of the changes
specified in `demo.py`.

The demo script also includes a sample of how to use the
[Tranco](https://tranco-list.eu/) top sites list via the optional command line
flag `demo.py --tranco`. Note that since this is a real top sites list it will
include NSFW websites, some of which will be highly ranked.

More information on the instrumentation and configuration parameters is given
below.

The docs provide a more [in-depth tutorial](docs/Using_OpenWPM.md),
and a description of the [methods of data collection](docs/Configuration.md#Instruments)
available.

## Troubleshooting

1. `WebDriverException: Message: The browser appears to have exited before we could connect...`

    This error indicates that Firefox exited during startup (or was prevented from
    starting). There are many possible causes of this error:

    - If you are seeing this error for all browser spawn attempts check that:
      - Both selenium and Firefox are the appropriate versions. Run the following
      commands and check that the versions output match the required versions in
      `install.sh` and `environment.yaml`. If not, re-run the install script.

      ```sh
      cd firefox-bin/
      firefox --version
      ```

      and

      ```sh
        conda list selenium
      ```

      - If you are running in a headless environment (e.g. a remote server), ensure
      that all browsers have `display_mode` set to `"headless"` before
      launching.
    - If you are seeing this error randomly during crawls it can be caused by
    an overtaxed system, either memory or CPU usage. Try lowering the number of
    concurrent browsers.

2. In older versions of firefox (pre 74) the setting to enable extensions was called
    `extensions.legacy.enabled`. If you need to work with earlier firefox, update the
    setting name `extensions.experiments.enabled` in
    `openwpm/deploy_browsers/configure_firefox.py`.

3. Make sure your conda environment is activated (`conda activate openwpm`). You can see
    you environments and the activate one by running `conda env list` the active environment
    will have a `*` by it.

4. `make` / `gcc` may need to be installed in order to build the web extension.
    On Ubuntu, this is achieved with `apt-get install make`. On OSX the necessary
    packages are part of xcode: `xcode-select --install`.
5. On a very sparse operating system additional dependencies may need to be
    installed. See the [Dockerfile](Dockerfile) for more inspiration, or open
    an issue if you are still having problems.
6. If you see errors related to incompatible or non-existing python packages,
    try re-running the file with the environment variable
    `PYTHONNOUSERSITE` set. E.g., `PYTHONNOUSERSITE=True python demo.py`.
    If that fixes your issues, you are experiencing
    [issue 689](https://github.com/openwpm/OpenWPM/issues/689), which can be
    fixed by clearing your
    python [user site packages directory](https://www.python.org/dev/peps/pep-0370/),
    by prepending `PYTHONNOUSERSITE=True` to a specific command, or by setting
    the environment variable for the session (e.g., `export PYTHONNOUSERSITE=True`
    in bash). Please also add a comment to that issue to let us know you ran
    into this problem.

## Documentation

Further information is available at [OPENWPM's Documentation Page](https://openwpm.readthedocs.io).

## Advice for Measurement Researchers

OpenWPM is [often used](https://openwpm.readthedocs.io/Papers.html) for web
measurement research. We recommend the following for researchers using the tool:

**Use a versioned [release](https://github.com/openwpm/OpenWPM/releases).** We
aim to follow Firefox's release cadence, which is roughly once every four
weeks. If we happen to fall behind on checking in new releases, please file an
issue. Versions more than a few months out of date will use unsupported
versions of Firefox, which are likely to have known security
vulnerabilities. Versions less than v0.10.0 are from a previous architecture
and should not be used.

**Include the OpenWPM version number in your publication.** As of v0.10.0
OpenWPM pins all python, npm, and system dependencies. Including this
information alongside your work will allow other researchers to contextualize
the results, and can be helpful if future versions of OpenWPM have
instrumentation bugs that impact results.

## Developer instructions

If you want to contribute to OpenWPM have a look at our [CONTRIBUTING.md](./CONTRIBUTING.md)

## Instrumentation and Configuration

OpenWPM provides a breadth of configuration options which can be found
in [Configuration.md](docs/Configuration.md)
More detail on the output is available [below](#storage).

## Storage

OpenWPM distinguishes between two types of data, structured and unstructured.
Structured data is all data captured by the instrumentation or emitted by the platform.
Generally speaking all data you download is unstructured data.

For each of the data classes we offer a variety of storage providers, and you are encouraged
to implement your own, should the provided backends not be enough for you.

We have an outstanding issue to enable saving content generated by commands, such as
screenshots and page dumps to unstructured storage (see [#232](https://github.com/openwpm/OpenWPM/issues/232)).  
For now, they get saved to `manager_params.data_directory`.

### Local Storage

For storing structured data locally we offer two StorageProviders:

- The SQLiteStorageProvider which writes all data into a SQLite database
  - This is the recommended approach for getting started as the data is easily explorable
- The LocalArrowProvider which stores the data into Parquet files.
  - This method integrates well with NumPy/Pandas
  - It might be harder to ad-hoc process

For storing unstructured data locally we also offer two solutions:

- The LevelDBProvider which stores all data into a LevelDB
  - This is the recommended approach
- The LocalGzipProvider that gzips and stores the files individually on disk
  - Please note that file systems usually don't like thousands of files in one folder
  - Use with care or for single site visits

### Remote storage

When running in the cloud, saving records to disk is not a reasonable thing to do.
So we offer a remote StorageProviders for S3 (See [#823](https://github.com/openwpm/OpenWPM/issues/823)) and GCP.
Currently, all remote StorageProviders write to the respective object storage service (S3/GCS).
On GCS, the account needs `storage.objects.delete` (e.g. `roles/storage.objectUser`) to repeat
a failed upload. Without it, one lost answer can block all later Parquet files of the crawl.
The structured providers use the Parquet format.

**NOTE:** The tables of both the Parquet and the SQL output are defined in
`openwpm/storage/schema.py`. After changing it, run
`python -m openwpm.storage.schema` to regenerate `schema.sql` and the column
tables of the [schema documentation](docs/Schema-Documentation.md).

## Docker Deployment for OpenWPM

OpenWPM can be run in a Docker container. This is similar to running OpenWPM in
a virtual machine, only with less overhead.

### Building the Docker Container

**Step 1:** install Docker on your system. Most Linux distributions have Docker
in their repositories. It can also be installed from
[docker.com](https://www.docker.com/). For Ubuntu you can use:
`sudo apt-get install docker.io`

You can test the installation with: `sudo docker run hello-world`

_Note,_ in order to run Docker without root privileges, add your user to the
`docker` group (`sudo usermod -a -G docker $USER`). You will have to
logout-login for the change to take effect, and possibly also restart the
Docker service.

**Step 2:** to build the image, run the following command from a terminal
within the root OpenWPM directory:

```bash
    docker build --build-arg VERSION="$(git --git-dir=.git describe --tags --always)" -t openwpm .
```

After a few minutes, the container is ready to use.

### Running Measurements from inside the Container

You can run the demo measurement from inside the container, as follows:

First of all, you need to give the container permissions on your local
X-server. You can do this by running: `xhost +local:docker`

Then you can run the demo script using:

```bash
    mkdir -p docker-volume && docker run -v $PWD/docker-volume:/opt/OpenWPM/datadir \
    -e DISPLAY=$DISPLAY -v /tmp/.X11-unix:/tmp/.X11-unix --shm-size=2g \
    -it --init openwpm
```

**Note:** the `--shm-size=2g` parameter is required, as it increases the
amount of shared memory available to Firefox. Without this parameter you can
expect Firefox to crash on 20-30% of sites.

This command uses _bind-mounts_ to share scripts and output between the
container and host, as explained below (note the paths in the command assume
it's being run from the root OpenWPM directory):

- `run` starts the `openwpm` container and executes the
    `python /opt/OpenWPM/demo.py` command.

- `-v` binds a directory on the host (`$PWD/docker-volume`) to a
    directory in the container (`/opt/OpenWPM/datadir`). Binding allows the script's
    output to be saved on the host (`./docker-volume`), and also allows
    you to pass inputs to the docker container (if necessary). We first create
    the `docker-volume` direction (if it doesn't exist), as docker will
    otherwise create it with root permissions.

- The `-it` option states the command is to be run interactively (use
    `-d` for detached mode).

- The demo scripts runs instances of Firefox that are not headless. As such,
    this command requires a connection to the host display server. If you are
    running headless crawls you can remove the following options:
    `-e DISPLAY=$DISPLAY -v /tmp/.X11-unix:/tmp/.X11-unix`.

Alternatively, it is possible to run jobs as the user _openwpm_ in the container
too, but this might cause problems with none headless browers. It is therefore
only recommended for headless crawls.

### MacOS GUI applications in Docker

**Requirements**: Install XQuartz by following [these instructions](https://stackoverflow.com/a/47309184).

Given properly installed prerequisites (including a reboot), the helper script
`run-on-osx-via-docker.sh` in the project root folder can be used to facilitate
working with Docker in Mac OSX.

To open a bash session within the environment:

```bash
./run-on-osx-via-docker.sh /bin/bash
```

Or, run commands directly:

```bash
./run-on-osx-via-docker.sh python demo.py
./run-on-osx-via-docker.sh python -m test.manual_test
./run-on-osx-via-docker.sh python -m pytest
./run-on-osx-via-docker.sh python -m pytest -vv -s
```

## Citation

If you use OpenWPM in your research, please cite our CCS 2016 [publication](http://randomwalker.info/publications/OpenWPM_1_million_site_tracking_measurement.pdf)
on the infrastructure. You can use the following BibTeX.

```bibtex
@inproceedings{englehardt2016census,
    author    = "Steven Englehardt and Arvind Narayanan",
    title     = "{Online tracking: A 1-million-site measurement and analysis}",
    booktitle = {Proceedings of ACM CCS 2016},
    year      = "2016",
}
```

OpenWPM has been used in over [75 studies](https://github.com/openwpm/studies/blob/main/studies.md).

## License

OpenWPM is licensed under GNU GPLv3. Additional code has been included from
[FourthParty](https://github.com/fourthparty/fourthparty) and
[Privacy Badger](https://github.com/EFForg/privacybadgerfirefox), both of which
are licensed GPLv3+.
