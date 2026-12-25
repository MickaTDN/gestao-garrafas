"""Write-once, seekable scratch storage with no persistent plaintext or key."""

from tempfile import TemporaryFile

from cryptography.hazmat.primitives.ciphers.aead import AESGCM

BLOCK = 1024 * 1024
TAG = 16


class EncryptedSpool:
    """Sequential writes followed by indexed reads of independently sealed blocks."""

    def __init__(self, directory):
        self._file = TemporaryFile(dir=directory)
        self._cipher = AESGCM(AESGCM.generate_key(bit_length=256))
        self._pending = bytearray()
        self._position = self._size = self._blocks = 0
        self._cache = (-1, b"")

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self._file.close()

    def _seal(self, block):
        self._file.write(self._cipher.encrypt(self._blocks.to_bytes(12, "big"), bytes(block), None))
        self._blocks += 1

    def write(self, data):
        if self._pending is None:
            raise OSError("Encrypted scratch file is sealed")
        size = len(data)
        data = memoryview(data)
        while data:
            take = min(len(data), BLOCK - len(self._pending))
            self._pending.extend(data[:take])
            data = data[take:]
            if len(self._pending) == BLOCK:
                self._seal(self._pending)
                self._pending.clear()
        self._size += size
        self._position = self._size
        return size

    def tell(self):
        return self._position

    def seek(self, offset, whence=0):
        if self._pending is not None:
            if self._pending:
                self._seal(self._pending)
            self._pending = None
        position = offset + {0: 0, 1: self._position, 2: self._size}[whence]
        if position < 0:
            raise OSError("Invalid encrypted scratch offset")
        self._position = position
        return position

    def read(self, size=-1):
        self.seek(0, 1)
        remaining = max(0, self._size - self._position)
        size = remaining if size < 0 else min(remaining, size)
        result = bytearray()
        while len(result) < size:
            index, offset = divmod(self._position, BLOCK)
            if self._cache[0] != index:
                self._file.seek(index * (BLOCK + TAG))
                length = min(BLOCK, self._size - index * BLOCK)
                sealed = self._file.read(length + TAG)
                self._cache = (index, self._cipher.decrypt(index.to_bytes(12, "big"), sealed, None))
            block = self._cache[1][offset:offset + size - len(result)]
            result.extend(block)
            self._position += len(block)
        return bytes(result)
