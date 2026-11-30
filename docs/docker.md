# Running from a Docker Image

You can run PhotoMapAI from a image registered with [DockerHub](https://hub.docker.com/explore). Alternatively, you can build and customize [Docker](https://docker.com) image from PhotoMapAI's source code.

## Running from DockerHub

There are two versions of PhotoMapAI available on DockerHub. The first, `photomapai-demo` is a demo version that comes prepackaged with a series of copyright-free images from [Open Images](https://storage.googleapis.com/openimages/web/index.html). In this version, the ability to add, remove and edit albums has been disabled, as well as the ability to set the LocationIQ API key that is used to generate map thumbnails to display photograph GPS metadata. (Because LocationIQ grants licenses for personal use, this key cannot be incorporated into a public demo.)

The second image is `photomapai`. This is the full-featured version of the application, that comes without any pre-configured albums. 

Assuming you have [Docker](https://docker.com installed on your system, run the following command to launch the demo version:

```
docker run -p 8050:8050 lstein/photomapai-demo:latest
```

This will download the latest version of PhotoMapAI from DockerHub and run it, while mapping your desktop's network port 8050 to port 8050 running inside the container. You will see some startup messages. When they finish, point your browser to http://localhost:8050. You will see the PhotoMapAI user interface.

Running the full version is almost as easy:

```
docker run -p 8050:8050 -v /path/to/my/pictures:/Pictures lstein/photomapai:latest
```

The additional `-v` option maps a folder on your desktop machine to the `/Pictures` folder in the container. Replace `/path/to/my/pictures` with the appropriate folder path on your system. You may provide multiple `-v` options to map more directories. Once PhotoMapAI is running, point your browser to http://localhost:8050 and proceed to define an album as described in [Managing Albums](user-guide/albums.md).

You may find earlier versions of PhotoMapAI on DockerHub. Just do `docker search photomapai` to see all the available versions.

## Keeping Your Albums Between Runs

PhotoMapAI stores your album definitions and settings inside the container, so they disappear whenever the container is deleted. That happens every time if you start it with `docker run --rm`, or if a service script removes the old container before starting a new one. Most album indexes are safe, because they're saved in a `photomap_index` folder next to your photos, but you'd have to define your albums again each time.

To keep them, mount two folders from your computer into the container:

```
docker run -p 8050:8050 \
  -v /path/to/my/pictures:/Pictures \
  -v /path/to/photomap/config:/root/.config/photomap \
  -v /path/to/photomap/data:/root/.local/share/photomap \
  lstein/photomapai:latest
```

The first new folder holds the configuration file with your albums and settings. The second holds the indexes that can't go next to the photos, such as those for InvokeAI board albums. Docker creates both folders if they don't exist yet. You can also mount `/root/.cache/photomap` to keep the video and thumbnail caches across runs, but don't mount all of `/root/.cache`: that would hide the CLIP model built into the image, and PhotoMapAI would download it again on every start.

## Video Support

The PhotoMapAI Docker images do **not** include [ffmpeg](https://ffmpeg.org), the program PhotoMapAI uses to index videos and to convert videos that your browser can't play. (The ffmpeg build that comes with a normal PhotoMapAI installation is GPL-licensed, so it's removed from the published images rather than redistributed with them.) Photos work exactly as usual, but video files in your albums are skipped during indexing, and PhotoMapAI shows a message saying that it could not find a working ffmpeg.

Earlier PhotoMapAI images did include ffmpeg. If you indexed videos with one of those and then upgrade, the videos stay in your album, but ones your browser can't play natively will no longer play, and their thumbnails may go blank. Adding ffmpeg as described below restores them. Don't use **Rebuild Index** on such an album without ffmpeg, because that removes the videos from the index.

!!! note "Installing ffmpeg on your computer won't help the container"
    A Docker container only sees programs inside its own image. An ffmpeg installed on your Linux, macOS or Windows desktop is invisible to it, so installing one there won't enable video in the container. The system ffmpeg instructions in [Video support and ffmpeg](installation.md#video-support-and-ffmpeg) apply when you run PhotoMapAI directly on your computer, not in Docker.

To handle videos in Docker, build your own image on top of the published one and add ffmpeg inside it. Create an empty folder, and in it a file named `Dockerfile` containing:

```dockerfile
FROM lstein/photomapai:latest
RUN apt-get update \
 && apt-get install -y --no-install-recommends ffmpeg \
 && rm -rf /var/lib/apt/lists/*
```

Then build and run it from that folder:

```
docker build -t photomapai-video .
docker run -p 8050:8050 -v /path/to/my/pictures:/Pictures photomapai-video
```

The image is based on Debian, and this installs Debian's ffmpeg package, which PhotoMapAI finds automatically. Videos that were skipped earlier are picked up the next time you run **Update Index** on the album. Debian's ffmpeg is itself GPL-licensed. That doesn't matter for your own use, but if you publish the resulting image you take on the GPL's obligations for it.

Alternatively, skip Docker for video-heavy albums: the [desktop installer](installation.md#recommended-the-desktop-installer) and the [PyPI install](installation.md#alternative-install-from-pypi) both include a working ffmpeg automatically.

## GPU Acceleration

The published images use the CPU-only version of PyTorch, which keeps them several gigabytes smaller. Indexing works, but it is much slower than on a GPU, and adding `--gpus all` to `docker run` doesn't change that. To index with a graphics card, you need a GPU-enabled image built from `docker/Dockerfile.gpu`, and a host that can hand the GPU to Docker. NVIDIA cards and AMD cards each need their own build and setup, described below.

Docker on macOS can't use the Mac's GPU at all. Use the [desktop installer](installation.md#recommended-the-desktop-installer) instead if you want GPU acceleration on a Mac.

### NVIDIA GPUs

This works on Linux PCs (x86-64), and on Windows with Docker Desktop's WSL 2 backend (which comes with GPU support, so you can skip step 1 there).

#### 1. Set up the host

Install the NVIDIA driver for your card, then the [NVIDIA Container Toolkit](https://docs.nvidia.com/datacenter/cloud-native/container-toolkit/latest/install-guide.html). On Ubuntu or Debian:

```bash
curl -fsSL https://nvidia.github.io/libnvidia-container/gpgkey \
  | sudo gpg --dearmor -o /usr/share/keyrings/nvidia-container-toolkit-keyring.gpg
curl -s -L https://nvidia.github.io/libnvidia-container/stable/deb/nvidia-container-toolkit.list \
  | sed 's#deb https://#deb [signed-by=/usr/share/keyrings/nvidia-container-toolkit-keyring.gpg] https://#g' \
  | sudo tee /etc/apt/sources.list.d/nvidia-container-toolkit.list
sudo apt-get update && sudo apt-get install -y nvidia-container-toolkit
```

Then tell Docker about it and restart Docker:

```bash
sudo nvidia-ctk runtime configure --runtime=docker
sudo nvidia-ctk cdi generate --output=/etc/cdi/nvidia.yaml
sudo systemctl restart docker
```

The `cdi generate` step writes a description of your GPU that recent Docker versions read when you pass `--gpus`. Run it again whenever you update the NVIDIA driver. Check that the setup works before going further:

```bash
docker run --rm --gpus all ubuntu nvidia-smi
```

This should print a table showing your graphics card. Note the **CUDA Version** in its top-right corner: it's the newest CUDA your driver supports, and you'll need it in the next step.

#### 2. Build the GPU image

From the root of the PhotoMapAI source code (see [Building a Customized Docker Image](#building-a-customized-docker-image)):

```bash
docker build -f docker/Dockerfile.gpu -t photomapai-gpu .
```

The image is 7 to 9 GB, most of it NVIDIA's CUDA libraries. It uses the newest PyTorch, which currently comes with CUDA 13. That needs `nvidia-smi` to show CUDA Version 13.0 or higher (driver 580 or later), and a GeForce RTX 20-series or GTX 16-series card or newer. If your driver or card is older, choose an older CUDA build of PyTorch with `--build-arg`:

| Your setup | Build option |
|---|---|
| Driver shows CUDA 13.0 or higher, RTX 20 / GTX 16 series or newer | (none needed) |
| RTX 50 series, driver shows CUDA 12.8 or 12.9 | `--build-arg TORCH_INDEX=cu128` |
| GTX 900 or 10 series, or any card whose driver shows CUDA 12.6 or 12.7 | `--build-arg TORCH_INDEX=cu126` |

For example:

```bash
docker build -f docker/Dockerfile.gpu --build-arg TORCH_INDEX=cu126 -t photomapai-gpu .
```

If you have `make`, `make docker-gpu` (or `make docker-gpu TORCH_INDEX=cu126`) runs the same build and tags the image `<your user name>/photomapai-gpu` with the current version and `latest`.

If you don't have the source code, you can turn the published image into a GPU image. Create an empty folder containing a file named `Dockerfile`:

```dockerfile
FROM lstein/photomapai:latest
RUN pip uninstall -y torch torchvision \
 && pip install --no-cache-dir torch torchvision
```

and run `docker build -t photomapai-gpu .` in that folder. For an older driver or card, add `--index-url https://download.pytorch.org/whl/cu126` (or `cu128`) to the `pip install` line.

#### 3. Run it

Add `--gpus all` to the usual command:

```bash
docker run --gpus all -p 8050:8050 -v /path/to/my/pictures:/Pictures photomapai-gpu
```

When PhotoMapAI starts, its log should say `CUDA detected. Using GPU acceleration for indexing.` instead of `CUDA not detected. Using CPU for indexing.`

#### Troubleshooting

- **`failed to discover GPU vendor from CDI: no known GPU vendor found`** or **`could not select device driver "" with capabilities: [[gpu]]`**: the NVIDIA Container Toolkit isn't installed or Docker hasn't been told about it. Repeat step 1.
- **`libcudart.so` ... `cannot open shared object file`**: PyTorch was installed without the NVIDIA libraries it depends on, usually because `pip install` was given `--no-deps`. Install it again without that option.
- **`no kernel image is available for execution on the device`**: the image's PyTorch doesn't support your card. Rebuild it with the option from the table above.
- **The log says `CUDA not detected`, or warns that the driver is too old**: check that you passed `--gpus all` and are running the GPU image rather than `lstein/photomapai`. If you are, your driver is older than the image's CUDA version; rebuild with the option from the table above, or update the driver.

### AMD GPUs (ROCm)

AMD graphics cards are supported on Linux through AMD's ROCm software. ROCm officially supports only some cards: the Radeon Pro W7800 and W7900, the Radeon RX 7900 and RX 9070 series, and AMD Instinct accelerators (see AMD's [ROCm compatibility list](https://rocm.docs.amd.com/en/latest/compatibility/compatibility-matrix.html)). PhotoMapAI has been tested on the Radeon Pro W7900. Other recent Radeon cards often work too, but AMD doesn't support them.

#### 1. Check the host

The host needs AMD's `amdgpu` kernel driver, which is built into current Linux kernels. You don't need to install ROCm itself, or any container toolkit: the image brings its own copy of ROCm. Check that the GPU's device files exist:

```bash
ls -l /dev/kfd /dev/dri/render*
```

If `/dev/kfd` is missing, the `amdgpu` driver isn't loaded, and the container won't be able to see the GPU.

#### 2. Build the ROCm image

From the root of the PhotoMapAI source code:

```bash
docker build -f docker/Dockerfile.gpu --build-arg TORCH_INDEX=rocm7.14 -t photomapai-rocm .
```

or, if you have `make`, run `make docker-rocm`. The ROCm image is large, about 30 GB on disk, so make sure you have the space. `rocm7.14` picks ROCm 7.14. To use a different ROCm release, replace it with another `rocm` name listed at [download.pytorch.org/whl](https://download.pytorch.org/whl/) (`make docker-rocm ROCM_INDEX=...`).

#### 3. Run it

AMD GPUs don't use `--gpus`. Pass the GPU's device files to the container instead:

```bash
docker run --device /dev/kfd --device /dev/dri \
  --group-add video --group-add $(stat -c %g /dev/kfd) \
  -p 8050:8050 -v /path/to/my/pictures:/Pictures photomapai-rocm
```

The `--group-add` options let PhotoMapAI open those device files. `$(stat -c %g /dev/kfd)` fills in the number of the host's `render` group: give the number, not the name, because the container doesn't have a group called `render`.

When PhotoMapAI starts, its log should say `ROCm (AMD GPU) detected. Using GPU acceleration for indexing.` The first batch of images takes a few extra seconds while ROCm prepares the GPU code, and the log may show an MIOpen warning that a file `is unreadable`. That warning is harmless.

#### Troubleshooting

- **`unable to find group render`**: give `--group-add` the group's number, as shown above, not its name.
- **The log says `CUDA not detected`**: check that you passed both `--device` options and the two `--group-add` options, and that you're running the ROCm image. If you are, your card may not be supported by ROCm.

## Building a Customized Docker Image

To build a customized image, you will need the PhotoMapAI source code. Download the zip or tar source code file from [GitHub](https://github.com/lstein/PhotoMapAI) and unpack it. You will find three Docker build files in the `docker` folder: `Dockerfile` builds the full application, `Dockerfile.gpu` builds the full application with NVIDIA or AMD GPU support (see [GPU Acceleration](#gpu-acceleration)), and `Dockerfile.demo` builds the demo version.

To build the full application, run this command from inside the root of the source code repository (the one with README.md):

```
docker build -f docker/Dockerfile -t photomapai .
```

This will build the image and register it locally. You can then run it with `docker run -p 8050:8050 photomapai`.

Building the demo version is almost the same, except that you have the option of preloading a collection of images for the demo. To do this, locate the (empty) `demo_images` folder in the source code repository, and copy a series of images into it. Then build the demo image with this command:

```
docker build -f docker/Dockerfile.demo -t photomapai-demo .
```

The image will be built as before, but now you should see messages about loading and indexing the demo images.