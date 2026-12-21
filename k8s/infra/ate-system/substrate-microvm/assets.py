import hashlib
import shutil
import tarfile
import urllib.request
from pathlib import Path

# Pin archives and the individual files expected by Substrate 1.1.0.
def fetch(url, target, expected):
    print('Fetching', url, flush=True)
    with urllib.request.urlopen(url, timeout=120) as response, target.open('wb') as out:
        shutil.copyfileobj(response, out)
    verify(target, expected)

def verify(path, expected):
    with path.open('rb') as data:
        if hashlib.file_digest(data, 'sha256').hexdigest() != expected:
            raise ValueError(f'Digest mismatch: {path}')

objects = Path('objects')
objects.mkdir(exist_ok=True)
base = 'https://github.com/kata-containers/kata-containers/releases/download/4.4.0/'
for bundle, checksum, prefix in [
    ('kata-static-substrate', '9f2596cd3aecf524be06036b6edf4991a8978b41a071f8676b3efd2c23d078a7', 'opt/kata/share/kata-containers/'),
    ('kata-static', 'ccbc0cbc591089d0c57012b78da64b23ef43e0bac0f869dc7bfebe8588c33986', 'opt/kata/libexec/'),
]:
    archive = Path(bundle + '-4.4.0-amd64.tar.zst')
    fetch(base + archive.name, archive, checksum)
    with tarfile.open(archive, mode='r|zst') as tar:
        for item in tar:
            if item.name.removeprefix('./').startswith(prefix) and (item.isfile() or item.issym()):
                tar.extract(item, filter='data')
    archive.unlink()

for filename, digest in {
    'opt/kata/share/kata-containers/vmlinux.container': '011100a36d401b7eff9c4ab132bd570c9a4f9bd7a70550d32b0aaa6cb1455027',
    'opt/kata/share/kata-containers/kata-containers-substrate.img': 'aa68ad3e59041b00ccaf02a67ad5a40b142eb3c3dec2e1856f73a391b3c8c220',
    'opt/kata/libexec/virtiofsd': '15b2e72a78cc08a9bd8a6943e89fb69c88cb3cbeb63069efceade835342ac7d4',
}.items():
    verify(Path(filename), digest)
    shutil.copyfile(filename, objects / digest)
ch = '417d50ed34c1b7b7ec064c16f0dacb5e14124237ee235dee4d6e08e95fbd6e22'
fetch('https://github.com/cloud-hypervisor/cloud-hypervisor/releases/download/v53.1/cloud-hypervisor-static', objects / ch, ch)
