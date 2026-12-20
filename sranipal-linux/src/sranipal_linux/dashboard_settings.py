"""Read and update the eye-tracking choices shared with the native Linux SDK."""
import codecs
from dataclasses import dataclass
import fcntl
import os
from pathlib import Path
import re
import stat
import tempfile


@dataclass(frozen=True)
class EyeSettingsState:
    read_eula: int = 0
    accepted: int = 0
    enabled: int = 0


_KEYS = {'ReadEULA': 'read_eula', 'AcceptEULA': 'accepted', 'EnableEyeTracking': 'enabled'}
_MAX_BYTES = 1024 * 1024


def _profile_int(value):
    # GetPrivateProfileInt fetches up to 29 characters, then converts to a DWORD.
    value = value.strip(' \t\r')
    if len(value) >= 2 and value[0] in "'\"" and value[-1] == value[0]:
        value = value[1:-1]
    value = value[:29].lstrip()
    negative = value.startswith('-')
    if value.startswith(('-', '+')):
        value = value[1:]
    base = {'0x': 16, '0o': 8, '0b': 2}.get(value[:2], 10)
    if base != 10:
        value = value[2:]
    result = 0
    for char in value:
        digit = '0123456789abcdef'.find(char.lower())
        if digit < 0 or digit >= base:
            break
        result = result * base + digit
    result = (-result if negative else result) & 0xffffffff
    return result - (1 << 32) if result >= (1 << 31) else result


def _load(path):
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NONBLOCK)
    except FileNotFoundError:
        return b'', 0o600
    with os.fdopen(fd, 'rb') as stream:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode):
            raise ValueError('Eye settings must be stored in a regular file')
        data = stream.read(_MAX_BYTES + 1)
    if len(data) > _MAX_BYTES:
        raise ValueError('Eye settings exceed one MiB')
    return data, stat.S_IMODE(info.st_mode)


class _Document:
    def __init__(self, data):
        # Latin-1 preserves every byte of BOM-less Windows ANSI and UTF-8
        # files, including opaque localized text outside the ASCII switches.
        self.bom, self.encoding = b'', 'latin-1'
        for bom, encoding in ((codecs.BOM_UTF16_LE, 'utf-16-le'), (codecs.BOM_UTF16_BE, 'utf-16-be'),
                              (codecs.BOM_UTF8, 'utf-8')):
            if data.startswith(bom):
                self.bom, self.encoding = bom, encoding
                break
        text = data[len(self.bom):].decode(self.encoding)
        if '\0' in text:
            raise ValueError('Unexpected NUL in eye settings')
        # splitlines() would also split Windows ANSI data on byte 0x85.
        self.lines = re.findall(r'[^\r\n]*(?:\r\n|\r|\n)|[^\r\n]+$', text)
        newline = re.search(r'\r\n|\r|\n', text)
        self.newline = newline.group() if newline else '\n'
        self.keys = {}
        self.section_end = None
        lookup = {name.lower(): field for name, field in _KEYS.items()}
        for index, line in enumerate(self.lines):
            stripped = line.strip(' \t\r\n')
            if stripped.startswith('[') and ']' in stripped:
                if self.section_end is not None:
                    self.section_end = index
                    break
                if stripped[1:stripped.rfind(']')].strip(' \t').lower() == 'userconfig':
                    self.section_end = len(self.lines)
                continue
            if self.section_end is not None and '=' in stripped:
                name = stripped.partition('=')[0].strip(' \t').lower()
                if name in lookup:
                    self.keys.setdefault(lookup[name], index)

    def state(self):
        return EyeSettingsState(**{
            field: _profile_int(self.lines[index].partition('=')[2].rstrip('\r\n'))
            for field, index in self.keys.items()
        })

    def updated_bytes(self, changes):
        additions = []
        for name, field in _KEYS.items():
            value = changes[field]
            if value is None:
                continue
            if field not in self.keys:
                additions.append(f'{name}={int(value)}{self.newline}')
                continue
            index = self.keys[field]
            prefix, _, value_text = self.lines[index].partition('=')
            # Preserve indentation, trailing comments and the original line ending.
            match = re.fullmatch(r'([ \t]*)(.*?)([ \t]+[;#][^\r\n]*|[ \t]*)([\r\n]*)', value_text)
            leading, _, trailing, end = match.groups()
            self.lines[index] = f'{prefix}={leading}{int(value)}{trailing}{end}'
        if additions:
            insert = self.section_end
            if insert is None:
                insert = len(self.lines)
                additions.insert(0, '[UserConfig]' + self.newline)
            if insert and not self.lines[insert-1].endswith(('\r', '\n')):
                self.lines[insert-1] += self.newline
            self.lines[insert:insert] = additions
        result = self.bom + ''.join(self.lines).encode(self.encoding)
        if len(result) > _MAX_BYTES:
            raise ValueError('Updated eye settings exceed one MiB')
        return result


class EyeSettings:
    def __init__(self, path):
        self.path = Path(path)

    @classmethod
    def from_environment(cls):
        explicit = os.environ.get('SRANIPAL_LINUX_USER_CONFIG')
        if explicit is not None:
            return cls(explicit)
        root = Path(os.environ.get('XDG_CONFIG_HOME', ''))
        if not root.is_absolute():
            root = Path.home() / '.config'
        return cls(root / 'sranipal-linux' / 'SRanipalConfig.ini')

    def read(self):
        data, _ = _load(self.path)
        return _Document(data).state()

    def update(self, *, read_eula=None, accepted=None, enabled=None):
        """Change only the named switches and return the saved state."""
        changes = dict(read_eula=read_eula, accepted=accepted, enabled=enabled)
        for value in changes.values():
            if value is not None and (type(value) not in (bool, int) or value not in (0, 1)):
                raise ValueError('A dashboard switch must be 0 or 1')
        if all(value is None for value in changes.values()):
            return self.read()
        # Resolve an imported symlink so atomic replacement retains the link.
        path = self.path.resolve()
        path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        directory = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY)
        try:
            # The directory remains stable across atomic replacement of the file.
            fcntl.flock(directory, fcntl.LOCK_EX)
            before, mode = _load(path)
            after = _Document(before).updated_bytes(changes)
            if before != after:
                with tempfile.NamedTemporaryFile(dir=path.parent, prefix='.eye-settings-', delete=False) as stream:
                    temporary = Path(stream.name)
                    try:
                        os.fchmod(stream.fileno(), mode)
                        stream.write(after)
                        stream.flush()
                        os.fsync(stream.fileno())
                        os.replace(temporary, path)
                        os.fsync(directory)
                    finally:
                        temporary.unlink(missing_ok=True)
            return _Document(after).state()
        finally:
            os.close(directory)
