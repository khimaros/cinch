## install

### linux / macos (reap)

```sh
reap install github.com/khimaros/cinch
```

### manual

download the archive for your platform from the assets below, verify checksums, and extract:

```sh
sha256sum -c SHA256SUMS --ignore-missing
tar -xzf cinch-<version>-<target>.tar.gz
```

## quick start

```sh
cinch --version
cinch -n push
cinch -y push
cinch run health
```
